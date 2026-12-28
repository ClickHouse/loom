"""Type direct Go range calls from an exact sibling declaration.

Field signatures discard container layers. A bare field type cannot distinguish
a slice of T from a slice of slices of T or a channel.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from server.code.domain.extract.edges_treesitter import Edge
from server.code.domain.extract.go_receivers import (
    _local_type,
    _method_receiver,
    _package_path,
    unique_local_method_at,
)
from server.code.domain.extract.lang_go import go_build_constraint, parse_go
from server.code.domain.extract.spans import last_span_at
from server.code.domain.extract.tree_walk import named_descendants
from server.code.domain.extract.treesitter import ParsedFile, node_text
from server.code.domain.index.overlay_merge import build_constrained


@dataclass(frozen=True)
class _Call:
    field: str
    method: str
    field_line: int


_Sites = dict[tuple[int, str], _Call]
_Table = dict[str, list[tuple[str, str, str]]]


def _eligible(pf: ParsedFile) -> bool:
    root = pf.tree.root_node
    return (
        not root.has_error
        and _package_path(pf.path, pf.path)
        and not build_constrained(pf.path, ())
        and not go_build_constraint(pf.source)
        and not any(
            c.type == "dot"
            for imp in root.named_children
            if imp.type == "import_declaration"
            for c in named_descendants(imp)
        )
    )


def _range_calls(loop: Any, src: bytes, params: dict[str, str]) -> tuple[str, _Sites]:
    clause = next((n for n in loop.named_children if n.type == "range_clause"), None)
    if not clause or not any(n.type == ":=" for n in clause.children):
        return "", {}
    left = clause.child_by_field_name("left")
    right = clause.child_by_field_name("right")
    if not left or left.named_child_count != 2 or not right or right.type != "selector_expression":
        return "", {}
    head = right.child_by_field_name("operand")
    owner = params.get(node_text(head, src)) if head and head.type == "identifier" else None
    if not owner or any(n.type != "identifier" for n in left.named_children):
        return "", {}
    name = node_text(left.named_children[1], src)
    if name in ("_", node_text(left.named_children[0], src)):
        return "", {}
    field = right.child_by_field_name("field")
    if field is None:
        return "", {}
    sites: _Sites = {}
    # A new declaration, assignment or capture can shadow the range value.
    # Require every use to be a direct method call on its own line in the body.
    for n in named_descendants(loop.child_by_field_name("body")):
        if n.type == "func_literal" or (n.type == "type_identifier" and node_text(n, src) == name):
            return "", {}
        if n.type != "identifier" or node_text(n, src) != name:
            continue
        sel = n.parent
        line = n.start_point[0]
        if (
            sel.type != "selector_expression"
            or sel.parent.type != "call_expression"
            or not loop.start_point[0] < line < loop.end_point[0]
            or (line + 1, name) in sites
        ):
            return "", {}
        sites[line + 1, name] = _Call(
            node_text(field, src),
            node_text(sel.child_by_field_name("field"), src),
            field.start_point[0] + 1,
        )
    return owner, sites


def _loops(pf: ParsedFile) -> Iterator[tuple[str, _Sites]]:
    """Only top-level loops over a method receiver or an explicit parameter."""
    for fn in pf.tree.root_node.named_children:
        if fn.type not in ("function_declaration", "method_declaration") or fn.child_by_field_name(
            "type_parameters"
        ):
            continue
        # A generic receiver can declare a type parameter with the owner's name.
        if fn.type == "method_declaration" and not _method_receiver(fn, pf.source)[1]:
            continue
        body = fn.child_by_field_name("body")
        if not body:
            continue
        params = {
            node_text(name, pf.source): _local_type(p.child_by_field_name("type"), pf.source)
            for key in ("parameters", "receiver")
            if (ps := fn.child_by_field_name(key))
            for p in ps.named_children
            if p.type == "parameter_declaration"
            for name in p.children_by_field_name("name")
        }
        for statements in body.named_children:
            if statements.type == "statement_list":
                for n in statements.named_children:
                    if n.type == "for_statement":
                        yield _range_calls(n, pf.source, params)


@dataclass(frozen=True)
class RangeLookup:
    owner: tuple[str, str]
    sites: _Sites
    methods: set[tuple[str, str]]
    extra: list[tuple[str, str]]


def range_candidates(
    pf: ParsedFile, table: _Table, wanted: list[tuple[str, str]]
) -> RangeLookup | None:
    """Only supplement an existing owner lookup for an ambiguous range call."""
    own = next((s.qualified_name.partition("::")[0] for s in pf.symbols), "")
    if not pf.tree or not own or not _eligible(pf):
        return None
    methods = Counter(
        name
        for name, entries in table.items()
        for _, qn, kind in entries
        if kind == "function" and qn.startswith(own + "::") and qn.count("::") == 2
    )
    if not any(n > 1 for n in methods.values()):
        return None
    sites: _Sites = {}
    owners: set[str] = set()
    for owner, calls in _loops(pf):
        for key, call in calls.items():
            if methods[call.method] > 1:
                sites[key] = call
                owners.add(owner)
    if len(owners) != 1:
        return None
    owner = owners.pop()
    qn = f"{own}::{owner}"
    hits = [item for item in table.get(owner, []) if item[1] == qn]
    if len(hits) != 1 or hits[0][2] != "struct" or (qn, hits[0][0]) not in wanted:
        return None
    candidates = [
        (target, sid)
        for method in {call.method for call in sites.values()}
        for sid, target, kind in table[method]
        if kind == "function" and target.startswith(own + "::") and target.count("::") == 2
    ]
    counts = Counter(target for target, _ in candidates)
    keys = {(target, sid) for target, sid in candidates if counts[target] == 1}
    local = {(s.qualified_name, s.id) for s in pf.symbols}
    if not keys:
        return None
    return RangeLookup((qn, hits[0][0]), sites, keys, sorted(keys.difference(local, wanted)))


def range_owner(
    pf: ParsedFile, lookup: RangeLookup, rows: list[dict[str, Any]], verified: set[tuple[str, str]]
) -> tuple[dict[str, Any], dict[str, str]] | None:
    qn, sid = lookup.owner
    hits = [r for r in rows if r["qualified_name"] == qn]
    if len(hits) != 1:
        return None
    row = hits[0]
    path = str(row.get("path") or "")
    if (
        row.get("tier") != "treesitter"
        or row.get("symbol_id") != sid
        or row.get("kind") != "struct"
        or row.get("name") != qn.rpartition("::")[2]
        or path == pf.path
        or not _package_path(path, pf.path)
        or build_constrained(path, (row,))
    ):
        return None
    targets = dict(lookup.methods & verified)
    return (row, targets) if targets else None


def _elements(pf: ParsedFile, owner: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    specs = (
        s
        for d in pf.tree.root_node.named_children
        if d.type == "type_declaration"
        for s in d.named_children
        if s.type == "type_spec"
    )
    for spec in specs:
        name = node_text(spec.child_by_field_name("name"), pf.source)
        if name != owner or spec.child_by_field_name("type_parameters"):
            continue
        for fd in named_descendants(spec, stop_at="field_declaration"):
            if fd.type != "field_declaration":
                continue
            t = fd.child_by_field_name("type")
            key = {"slice_type": "element", "map_type": "value"}.get(t.type)
            elem = _local_type(t.child_by_field_name(key), pf.source) if key else ""
            for n in fd.children_by_field_name("name"):
                name = node_text(n, pf.source)
                fields[name] = "" if name in fields else elem
    return fields


def range_elements(
    row: dict[str, Any],
    sites: _Sites,
    text: str,
    table: _Table,
    targets: dict[str, str],
    caller: ParsedFile,
) -> tuple[dict[tuple[int, str], str], list[Edge]]:
    """The named element of a direct slice or map, only at a proven call site."""
    pf = parse_go(row["path"], text.encode())
    qn = row["qualified_name"]
    own = qn.partition("::")[0]
    structs = [s for s in pf.symbols if s.qualified_name == qn]
    if (
        not _eligible(pf)
        or len(structs) != 1
        or structs[0].id != row["symbol_id"]
        or structs[0].start_line != row.get("start_line")
        or structs[0].end_line != row.get("end_line")
    ):
        return {}, []
    fields = _elements(pf, row["name"])
    # A type alias may point into another package. Require a unique local struct.
    counts = Counter(s.name for s in pf.symbols if s.qualified_name.count("::") == 1)
    local = {s.name for s in pf.symbols if s.kind == "struct" and counts[s.name] == 1}
    for name in set(fields.values()) - {""}:
        kinds = [k for _, q, k in table.get(name, []) if q == f"{own}::{name}"]
        if kinds == ["struct"] and not counts[name]:
            local.add(name)
        elif kinds and kinds != ["struct"]:
            local.discard(name)
    direct = unique_local_method_at(caller)
    caller_at = last_span_at(
        [(s.start_line, s.end_line, s) for s in caller.symbols if s.kind == "function"]
    )
    declared = {s.qualified_name: s for s in pf.symbols if s.kind == "field"}
    types = {}
    reads = {}
    for site, call in sites.items():
        element = fields.get(call.field, "")
        key = f"{own}::{element}::{call.method}"
        if element not in local or key not in targets or direct(site[0], (key, targets[key])):
            continue
        field = declared.get(f"{qn}::{call.field}")
        fn = caller_at(call.field_line)
        if not field or not fn:
            continue
        types[site] = element
        # A changed element type retires the field ID. Its readers must be
        # re-derived even if the caller and both method IDs are unchanged.
        reads[call.field_line] = Edge(
            "reads",
            fn.id,
            field.id,
            fn.qualified_name,
            field.qualified_name,
            caller.path,
            call.field_line,
            0.9,
        )
    return types, list(reads.values())

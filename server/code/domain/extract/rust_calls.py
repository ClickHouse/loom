"""Verify weak calls through a Rust library's plain, file-backed modules."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import replace
from typing import TYPE_CHECKING, Any, NamedTuple
from unicodedata import normalize

from server.code.domain.extract import bounded_parse, lang_rust
from server.code.domain.extract.edges_treesitter import (
    REPO_WIDE_CONFIDENCE,
    TYPED_RECEIVER_CONFIDENCE,
    Edge,
)
from server.code.domain.extract.tree_walk import named_descendants
from server.code.domain.extract.treesitter import file_symbol_id, node_text, symbol_id

if TYPE_CHECKING:
    from collections.abc import Iterator

    from server.code.domain.extract.treesitter import ParsedFile

ROOT = "src/lib.rs"
_NAME = r"[a-zA-Z_][a-zA-Z_0-9]{0,127}"
_FILE = re.compile(rf"src/({_NAME})\.rs")
_MEMBER = re.compile(rf"crate::({_NAME})::({_NAME})")
# Keep sibling probes and the live symbol check to one batch each.
# not a setting: a file whose calls bind to more sibling files has none verified, so the
# value decides the stored edges
_MAX_MODULES = 3
# not a setting: a file with more candidate calls has none verified, so the value decides
# the stored edges
_MAX_SITES = 64


class Site(NamedTuple):
    edge: int
    name: str
    arity: int


def caller_path(path: str) -> bool:
    return bool(_FILE.fullmatch(path)) and path not in ("src/main.rs", "src/mod.rs")


def binding_paths(path: str) -> tuple[str, ...]:
    """An alternate module file can invalidate both the target and the importer."""
    if m := re.fullmatch(rf"src/({_NAME})/mod\.rs", path):
        return ROOT, f"src/{m[1]}.rs"
    if path == "src/main.rs":
        return (ROOT,)
    return (path,) if _FILE.fullmatch(path) else ()


def _plain(parent: Any, source: bytes) -> Iterator[Any]:
    # A conditional item, a redirected module or a procedural attribute can
    # change which definition is visible. Comments do not clear attributes.
    marked = False
    for node in parent.named_children:
        if node.is_extra:
            continue
        if node.type == "attribute_item":
            marked |= node_text(node, source) != "#[inline]"
            continue
        # An inner attribute can disable the enclosing function or impl.
        if node.type in ("function_item", "impl_item"):
            body = node.child_by_field_name("body")
            marked |= body is None or any(
                n.type == "inner_attribute_item" for n in body.named_children
            )
        if not marked:
            yield node
        marked = False


def _available(root: Any, source: bytes) -> bool:
    if root.has_error or root.descendant_count > 32_768:
        return False
    return not any(
        n.type in ("macro_invocation", "expression_statement")
        or (n.type == "inner_attribute_item" and re.search(r"\bcfg\b", node_text(n, source)))
        or (n.type == "attribute_item" and re.search(r"\bpath\b", node_text(n, source)))
        for n in root.named_children
    )


def _binding(name: str) -> str:
    # Raw identifiers and canonically equivalent spellings can shadow a plain name.
    return normalize("NFC", name.removeprefix("r#"))


def _bindings(pf: ParsedFile) -> dict[str, str]:
    """A plain import or module must be the only possible binding of its name."""
    root, source = pf.tree.root_node, pf.source
    names: Counter[str] = Counter()
    for node in named_descendants(root, stop_at="mod_item"):
        if node.type == "use_wildcard":
            return {}
        if node.type == "mod_item":
            node = node.child_by_field_name("name")
        if node.type not in ("identifier", "type_identifier", "shorthand_field_identifier"):
            continue
        # Count every other occurrence as a possible shadow, even in a pattern.
        head = node.parent if node.parent.type == "scoped_identifier" else node
        if (
            head.parent.type == "call_expression"
            and head.parent.child_by_field_name("function") == head
        ):
            continue
        names[_binding(node_text(node, source))] += 1

    out: dict[str, str] = {}
    for node in _plain(root, source):
        if pf.path == ROOT and node.type == "mod_item" and not node.child_by_field_name("body"):
            name = node_text(node.child_by_field_name("name"), source)
            if names[name] == 1:
                out[name] = name
        if pf.path != ROOT and node.type == "use_declaration":
            arg = node.child_by_field_name("argument")
            if any(n.type == "use_as_clause" for n in (arg, *named_descendants(arg))):
                continue
            uses: dict[str, None] = {}
            lang_rust._collect_use_paths(arg, source, "", uses)
            for use in uses:
                if (m := _MEMBER.fullmatch(use)) and names[m[2]] == 1:
                    out[m[2]] = m[1]
    return out


def _functions(root: Any, source: bytes) -> Iterator[Any]:
    for item in _plain(root, source):
        if item.type == "function_item":
            yield item
        if item.type == "impl_item" and not item.child_by_field_name("trait"):
            body = item.child_by_field_name("body")
            for method in _plain(body, source):
                if method.type == "function_item":
                    yield method


def _calls(pf: ParsedFile) -> Iterator[tuple[Any, str]]:
    functions = [s for s in pf.symbols if s.kind == "function"]
    by_span = {(s.start_line, s.end_line): s for s in functions}
    if len(by_span) != len(functions):
        return
    ids = Counter(s.id for s in functions)
    for fn in _functions(pf.tree.root_node, pf.source):
        name = node_text(fn.child_by_field_name("name"), pf.source)
        owner = by_span.get((fn.start_point[0] + 1, fn.end_point[0] + 1))
        if not owner or owner.name != name or ids[owner.id] != 1:
            continue
        calls = []
        for n in named_descendants(fn):
            if n.type in (
                "function_item",
                "macro_invocation",
                "attribute_item",
                "inner_attribute_item",
                "closure_expression",
            ):
                break
            if n.type == "call_expression":
                calls.append(n)
        else:
            for call in calls:
                yield call, owner.id


def sites(
    pf: ParsedFile, edges: list[Edge], table: dict[str, list[tuple[str, str, str]]]
) -> dict[str, list[Site]]:
    """Only a single observed call with its actual enclosing function can move."""
    if not caller_path(pf.path) or len(pf.source) > 128 * 1024:
        return {}
    wanted = {
        edge.site_ranges[0]: (i, m[1], m[2])
        for i, edge in enumerate(edges)
        if edge.edge_kind == "calls"
        and edge.confidence == REPO_WIDE_CONFIDENCE
        and len(edge.site_ranges) == 1
        and (m := _MEMBER.fullmatch(edge.to_qualified_name))
    }
    if not wanted or len(wanted) > _MAX_SITES:
        return {}
    if not _available(pf.tree.root_node, pf.source):
        return {}
    try:
        pf.source.decode("utf-8")
    except UnicodeDecodeError:
        return {}
    bindings = _bindings(pf)
    includes = set(pf.includes)
    found: dict[str, list[Site]] = {}
    for call, sid in _calls(pf):
        key = (call.start_byte, call.end_byte)
        if key not in wanted:
            continue
        i, module, name = wanted[key]
        path = f"src/{module}.rs"
        if (
            path not in includes
            or module in ("lib", "main", "mod")
            or edges[i].from_symbol_id != sid
        ):
            continue
        fn = call.child_by_field_name("function")
        if pf.path == ROOT:
            if bindings.get(module) != module or node_text(fn, pf.source) != f"{module}::{name}":
                continue
        elif bindings.get(name) != module or node_text(fn, pf.source) != name:
            continue
        # The generic call ladder collapses compiler and parser rows by name.
        qn = edges[i].to_qualified_name
        if [s for s in table[name] if s[1] == qn] != [(edges[i].to_symbol_id, qn, "function")]:
            continue
        args = call.child_by_field_name("arguments")
        found.setdefault(path, []).append(
            Site(i, name, sum(not a.is_extra for a in args.named_children))
        )
    return found if len(found) <= _MAX_MODULES else {}


def _unique(root: Any, source: bytes) -> Iterator[tuple[str, Any]]:
    names = Counter(
        _binding(node_text(n, source))
        for item in root.named_children
        if (n := item.child_by_field_name("name"))
    )
    for item in root.named_children:
        if item.type == "impl_item":
            names[_binding(lang_rust._type_name(item.child_by_field_name("type"), source))] += 1
    for item in _plain(root, source):
        if item.child_by_field_name("name"):
            name = node_text(item.child_by_field_name("name"), source)
            if names[name] == 1:
                yield name, item


def modules(pf: ParsedFile, source: bytes) -> set[str]:
    root = (
        pf.tree.root_node
        if pf.path == ROOT
        else bounded_parse.parse(lang_rust._parser(), source).root_node
    )
    if not _available(root, source):
        return set()
    return {
        f"src/{name}.rs"
        for name, node in _unique(root, source)
        if node.type == "mod_item" and not node.child_by_field_name("body")
    }


def definitions(path: str, source: bytes) -> dict[tuple[str, int], tuple[str, int, int]]:
    """Public, top-level, fixed-arity functions in the pinned sibling."""
    root = bounded_parse.parse(lang_rust._parser(), source).root_node
    if not _available(root, source):
        return {}
    out = {}
    for name, fn in _unique(root, source):
        if fn.type != "function_item":
            continue
        vis = fn.named_children[0]
        params = [p for p in fn.child_by_field_name("parameters").named_children if not p.is_extra]
        if node_text(vis, source) not in ("pub", "pub(crate)", "pub(super)"):
            continue
        if any(p.type != "parameter" for p in params):
            continue
        sid = symbol_id(
            f"{lang_rust.module_scope_rust(path)}::{name}", lang_rust._signature(fn, source)
        )
        out[name, len(params)] = sid, fn.start_point[0] + 1, fn.end_point[0] + 1
    return out


def root_dependency(path: str) -> Edge:
    """A crate import depends on the root's module declarations even at 0.6."""
    return Edge("includes", file_symbol_id(path), file_symbol_id(ROOT), path, ROOT, path, 0, 1.0)


def promote(
    edges: list[Edge],
    checked: dict[int, tuple[str, int, int]],
    rows: list[dict[str, Any]],
) -> list[Edge]:
    owners = {
        (r["qualified_name"], r["symbol_id"]): (r["path"], r["start_line"], r["end_line"])
        for r in rows
        if r["kind"] == "function" and r["tier"] == "treesitter"
    }
    if len(owners) != len(rows):
        return edges
    result = list(edges)
    for i, owner in checked.items():
        e = edges[i]
        if owners.get((e.to_qualified_name, e.to_symbol_id)) == owner:
            result[i] = replace(e, confidence=TYPED_RECEIVER_CONFIDENCE)
    return result

"""Compare a field set before an indexed call with a check in its target."""

from __future__ import annotations

import re
from collections.abc import Mapping
from math import isclose
from typing import TYPE_CHECKING, NamedTuple

from loom import file_linked_preview as preview
from loom import file_passage_links as links
from loom import file_passage_terms as terms
from loom.file_catalog import FileCatalog, _Declaration
from loom.file_links import Link
from loom.file_options import (
    _child,
    _items,
    _nodes,
    _parser,
    _rebound,
    _receiver,
    _text,
    go_loader,
    go_variants,
)
from loom.file_passage_pairs import competing_caller
from loom.file_passages import SECTION_LINES, Match
from loom.file_selection import LinkedPair, _locations
from loom.file_sources import _FILE_BYTES, SourceCatalog, _digest

if TYPE_CHECKING:
    from tree_sitter import Node

_BIND = r"(?:(?:const|let|var) )?"
_Lines = tuple[int, int, int]


class _Peak(NamedTuple):
    lines: range
    words: set[str]


def _peak(match: Match, doc: terms.Document, words: set[str]) -> _Peak | None:
    scores = match.windows
    if not scores:
        return None
    n = max(scores, key=scores.__getitem__)
    if sum(isclose(v, scores[n], rel_tol=1e-12) for v in scores.values()) != 1:
        return None
    hits = {w for w in words if preview._in_code(doc, ((n, n + 1),), {_digest(w)})}
    if len(hits) < 2:
        return None
    return _Peak(range(n * SECTION_LINES + 1, (n + 2) * SECTION_LINES + 1), hits)


def _incoming(request: preview.Assessment, lead: _Peak) -> Link | None:
    catalog = request.sources.catalog
    path, symbol = next(iter(request.preview.items()))
    # Short declarations can share a passage. Keep the actual lines inside
    # the declaration and never choose between two incoming calls.
    edges = [
        e
        for e in catalog._links
        if e.kind == "calls"
        and e.target.path == path
        and e.target.start < lead.lines.stop
        and e.target.end >= lead.lines.start
    ]
    if len(edges) != 1 or catalog._links_omitted:
        return None
    edge = edges[0]
    source, target = edge.caller.path, edge.target
    if (
        not path.endswith((".go", ".js"))
        or source.rpartition(".")[2] != path.rpartition(".")[2]
        or len(catalog._owners[target.name]) != 1
    ):
        return None
    if symbol and symbol not in (target.name, target.qualified.replace("::", ".")):
        return None
    groups = request.sources._passage_links
    name = _digest(target.name)
    sites = [
        site
        for site in groups.get((min(source, path), max(source, path)), ())
        if site.from_left == (source < path) and site.symbol == name
    ]
    if (
        len(sites) != 1
        or sites[0].kind != "typed"
        or competing_caller(sites[0], (d.path for d in request.sources._passage_docs), groups)
    ):
        return None
    return edge


class Comparison(NamedTuple):
    edge: Link
    writer: range
    reader: range
    prefixes: tuple[str, ...]
    compounds: set[str]
    actions: set[str]
    report: set[str]

    @property
    def paths(self) -> tuple[str, str]:
        return self.edge.caller.path, self.edge.target.path


def plan(request: preview.Assessment, questions: tuple[str, str]) -> Comparison | None:
    """Check both questions before requesting either source text."""
    matches = request.matches
    if (
        len(request.preview) != 1
        or len(matches) < 2
        or matches[0].path not in request.preview
        or isclose(matches[0].score, matches[1].score, rel_tol=1e-12)
        or request.pair
    ):
        return None
    docs = {d.path: d for d in request.sources._passage_docs}
    whole = set(terms._parts(request.query))
    lead = _peak(matches[0], docs[matches[0].path], whole)
    if not lead or not (edge := _incoming(request, lead)):
        return None
    caller = edge.caller.path
    report = set(terms._parts(request.query.partition(questions[0])[0]))
    match = next((m for m in matches if m.path == caller), None)
    other = _peak(match, docs[caller], whole) if match else None
    if not other or not (other.words - lead.words) & report:
        return None
    first, second = (set(terms._parts(part)) for part in questions)
    # Only complete a whole word that neither passage already explains.
    missing = first - second - lead.words - other.words
    prefixes = tuple(
        w.lower()
        for w in re.findall(r"\b[a-zA-Z]+\b", questions[0])
        if links._WORD.fullmatch(w) and terms._base(w.lower()) in missing
    )
    actions = (second - first) & lead.words
    if not prefixes or not actions:
        return None
    words = re.findall(r"\b[a-z]+\b", questions[0].lower())
    compounds = {a + b for a, b in zip(words, words[1:], strict=False) if a in prefixes}
    result = Comparison(edge, other.lines, lead.lines, prefixes, compounds, actions, report)
    return result if _locations(request.query, result.paths) else None


def _parse(text: str, go: bool) -> Node | None:
    if go:
        parser = _parser()
    else:
        try:
            import tree_sitter_javascript
            from tree_sitter import Language, Parser

            parser = Parser(Language(tree_sitter_javascript.language()))
        except (ImportError, OSError, TypeError, ValueError):
            return None
    if not parser:
        return None
    try:
        root = parser.parse(text.encode()).root_node
    except (ValueError, OverflowError):
        return None
    return None if root.has_error else root


def _routine(root: Node, row: _Declaration) -> Node | None:
    if row.end - row.start >= 64:
        return None
    for item in _items(root):
        if item.type == "export_statement":
            item = item.child_by_field_name("declaration") or item
        if (
            item.type in {"method_declaration", "function_declaration"}
            and (item.type == "function_declaration" or bool(_receiver(item)[0]))
            and item.start_point.row + 1 == row.start
            and item.end_point.row + 1 == row.end
            and _child(item, "name") == row.name
            and not any(len(s) > terms._MAX_LINE for s in _text(item).split("\n"))
            and not next(
                _nodes(item, "arrow_function", "func_literal", "function_expression"), None
            )
        ):
            return item
    return None


def _steps(fn: Node, field: str = "body") -> list[Node]:
    body = _items(fn.child_by_field_name(field))
    return _items(body[0]) if body and body[0].type == "statement_list" else body


def _line(node: Node) -> str:
    return _text(node).removesuffix(";") if node.start_point.row == node.end_point.row else ""


def _early(node: Node, ref: str) -> bool:
    if node.type != "if_statement":
        return False
    guard = _child(node, "condition")
    branch = _steps(node, "consequence")
    return (
        guard in {f'{ref} == ""', f"(!{ref})"}
        and len(branch) == 1
        and _line(branch[0]) == "return"
        and not node.child_by_field_name("initializer")
        and not node.child_by_field_name("alternative")
    )


def _unchanged(steps: list[Node], receiver: str, field: str) -> bool:
    for step in steps:
        if _early(step, f"{receiver}.{field}"):
            continue
        bare = False
        for node in _nodes(step, "identifier", "shorthand_property_identifier_pattern"):
            if _text(node) != receiver:
                continue
            parent = node.parent
            if parent and parent.type in ("selector_expression", "member_expression"):
                # Passing a field by value in Go reads the field.
                args = parent.parent
                if args and args.type == "argument_list" and _text(parent) == f"{receiver}.{field}":
                    continue
                if not re.fullmatch(rf"{receiver}\.(?!{field}\b)\w+", _text(parent)):
                    return False
            elif not parent or parent.type not in ("argument_list", "expression_list"):
                return False
            else:
                bare = True
        if bare and _rebound(step, receiver):
            return False
    return True


def _consumer(fn: Node, case: Comparison) -> tuple[str, _Lines] | None:
    args = _items(fn.child_by_field_name("parameters"))
    if len(args) != 1:
        return None
    receiver = _child(args[0], "name") or _text(args[0])
    if not receiver.isidentifier():
        return None
    steps = _steps(fn)
    read = re.compile(rf"{_BIND}(\w+)\s*:?=\s*{receiver}\.(\w+)(?:\[\d+\])?")
    reads = [
        (i, m[1], m[2])
        for i, s in enumerate(steps)
        if s.start_point.row + 1 in case.reader
        and (m := read.fullmatch(_line(s)))
        and m[2].lower().startswith(case.prefixes)
        and m[2].lower() not in case.prefixes
    ]
    if len(reads) != 1:
        return None
    i, local, field = reads[0]
    if i + 2 >= len(steps) or not _unchanged(steps[:i], receiver, field):
        return None
    lookup, guard = steps[i + 1 : i + 3]
    m = re.fullmatch(
        rf"{_BIND}(?:\w+,\s*)?(\w+)\s*:?=\s*([\w.]+)(?:\[{local}\]|\({local}\))", _line(lookup)
    )
    if (
        not m
        or not case.report.intersection(terms._parts(_line(lookup)))
        or guard.type != "if_statement"
        or guard.child_by_field_name("initializer")
        or _child(guard, "condition") not in (m[1], f"({m[1]})")
    ):
        return None
    # A scalar and a similarly named collection may both refer to a
    # different compound. Only consider an abbreviated key when a guard
    # checks the field before the lookup uses one of its elements.
    if field.lower() not in case.compounds:
        collection = m[2].rsplit(".", 1)[-1].lower()
        if (
            collection not in {field.lower(), field.lower() + "s"}
            or not _line(steps[i]).endswith("]")
            or not any(_early(s, f"{receiver}.{field}") for s in steps[:i])
        ):
            return None
    branch = _steps(guard, "consequence")
    if not branch or any(
        s.type not in {"short_var_declaration", "assignment_statement", "lexical_declaration"}
        for s in branch[:-1]
    ):
        return None
    op = re.fullmatch(r"(\w+)\([^()]*\)", _line(branch[-1]))
    if (
        not op
        or terms._base(op[1].lower()) not in case.actions
        or branch[-1].start_point.row + 1 not in case.reader
    ):
        return None
    lines = steps[i].start_point.row + 1, lookup.start_point.row + 1, branch[-1].start_point.row + 1
    return (field, lines) if lines[0] < lines[1] < lines[2] else None


def _unique(fn: Node, name: str) -> bool:
    return (
        sum(
            _text(n) == name
            for n in _nodes(
                fn, "identifier", "field_identifier", "shorthand_property_identifier_pattern"
            )
        )
        == 1
    )


def _write(body: list[Node], name: str, field: str, case: Comparison) -> tuple[int, int] | None:
    # Limit the object to one top-level declaration. Before it is passed
    # or returned, allow member access but no shadow, alias or second write.
    if not body or not re.match(
        rf"(?:var {name}\s+|(?:const|let|var) {name}\s*=|{name}\s*:=)", _text(body[0])
    ):
        return None
    hits = []
    for step in body[1:]:
        if next(
            _nodes(
                step,
                "return_statement",
                "throw_statement",
                "goto_statement",
                "break_statement",
                "continue_statement",
            ),
            None,
        ):
            return None
        for node in _nodes(step, "identifier", "shorthand_property_identifier_pattern"):
            if _text(node) != name:
                continue
            obj = node.parent
            if not obj or obj.type not in {"selector_expression", "member_expression"}:
                return None
            if _text(obj) == f"{name}.{field}":
                hits.append(step)
            elif not re.fullmatch(rf"{name}\.\w+", _text(obj)):
                return None
    if len(hits) != 1 or hits[0].type != "if_statement":
        return None
    branch = _steps(hits[0], "consequence")
    if len(branch) != 1 or not re.match(rf"{name}\.{field}\s*=(?![=>])", _line(branch[0])):
        return None
    a, b = hits[0].start_point.row + 1, branch[0].start_point.row + 1
    if (
        b not in case.writer
        or b != a + 1
        or not case.report.intersection(
            terms._parts(_child(hits[0], "condition")), terms._parts(_line(branch[0]))
        )
    ):
        return None
    return a, b


def _producer(
    catalog: FileCatalog, root: Node, case: Comparison, owner: str, field: str
) -> _Lines | None:
    edge = case.edge
    fn = _routine(root, edge.caller)
    if not fn or _receiver(fn)[1] != owner or not _unique(fn, edge.target.name):
        return None
    body = _steps(fn)
    if len(body) < 2:
        return None
    call = body.pop()
    name = re.escape(edge.target.name)
    callee = rf"{_receiver(fn)[0]}\.{name}" if owner else name
    arg = re.fullmatch(rf"{callee}\((\w+)\)", _line(call))
    line = call.start_point.row + 1
    if not arg or line >= case.writer.stop + SECTION_LINES:
        return None
    obj = arg[1]
    factory = re.fullmatch(rf"{_BIND}{obj}\s*:?=\s*(\w+)\(\w*\)", _line(body[-1]))
    if factory:
        rows = catalog._owners.get(factory[1], ())
        if len(rows) != 1 or rows[0].path != edge.caller.path or not _unique(fn, factory[1]):
            return None
        source = _routine(root, rows[0])
        if not source or source.type != "function_declaration":
            return None
        body = _steps(source)
        if not body or not (ret := re.fullmatch(r"return (\w+)", _line(body.pop()))):
            return None
        obj = ret[1]
    found = _write(body, obj, field, case)
    return (*found, line) if found and found[1] < line else None


def suggest(
    sources: SourceCatalog, comparison: Comparison, checked: Mapping[str, str]
) -> tuple[tuple[str, tuple[int, ...]], ...]:
    if (
        checked.keys() != set(comparison.paths)
        or sum(len(s.encode()) for s in checked.values()) > _FILE_BYTES
        or any("\r" in s.replace("\r\n", "") for s in checked.values())
    ):
        return ()
    caller, path = comparison.paths
    go = path.endswith(".go")
    target = _parse(checked[path], go)
    if not target or not (fn := _routine(target, comparison.edge.target)):
        return ()
    found = _consumer(fn, comparison)
    if not found or not (source := _parse(checked[caller], go)):
        return ()
    setup = _producer(sources.catalog, source, comparison, _receiver(fn)[1], found[0])
    if not setup:
        return ()
    result = ((caller, setup), (path, found[1]))
    for p, numbers in result:
        lines = checked[p].split("\n")
        rows = [lines[i - 1].strip() for i in numbers]
        if sum(len(r.encode()) for r in rows) > 124 or any(
            not r or not r.replace("\t", " ").isprintable() for r in rows
        ):
            return ()
    return result


def method_pair(
    catalog: FileCatalog,
    comparison: Comparison,
    checked: Mapping[str, str],
    opening_kind: str,
    body: str,
) -> LinkedPair | None:
    """After the field comparison succeeds, check the receiver of a Go call."""
    caller, target = comparison.edge.caller, comparison.edge.target
    scope, _, kind = target.qualified.rpartition("::")[0].partition("::")
    if (
        not kind
        or not target.path.endswith(".go")
        or caller.qualified != f"{scope}::{kind}::{caller.name}"
        or caller.path.rpartition("/")[0] != target.path.rpartition("/")[0]
        or len(catalog._owners.get(kind, ())) != 1
    ):
        return None
    # A matching field name cannot establish a binding. Both methods
    # must belong to the same unconditional type in the checked files.
    try:
        decls = go_loader(catalog, checked, variants=go_variants(checked))()
    except (ValueError, OverflowError):
        return None
    owner = decls.get(kind)
    if not owner or owner.row.qualified != f"{scope}::{kind}":
        return None
    for row in (caller, target):
        site = decls.get(f"{kind}::{row.name}")
        if not site or site.row is not row:
            return None
        receiver, typ = _receiver(site.node)
        if typ != kind or _rebound(site.node.child_by_field_name("body"), receiver):
            return None
        if any(
            step.type in {"return_statement", "goto_statement"}
            or re.match(r"panic\s*\(", _line(step))
            for step in _steps(site.node)[:-1]
        ):
            return None
    # A section outside the method can introduce the field. Require its
    # exact spelling there instead of using any hit in the target file.
    if opening_kind == "other":
        effect = _consumer(decls[f"{kind}::{target.name}"].node, comparison)
        if not effect or not re.search(r"\b" + re.escape(effect[0]) + r"\b", body):
            return None
    elif opening_kind != target.kind:
        return None
    return LinkedPair(caller.path, target.path, "indexed_call")

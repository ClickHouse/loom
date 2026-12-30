"""Inspect the calls beside an observation that names two operations."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple

from loom import file_passage_terms as terms
from loom.file_candidate_lines import _verified
from loom.file_catalog import FileCatalog, _Declaration
from loom.file_linked_preview import Assessment, _in_code
from loom.file_options import _child, _items, _nodes, _text
from loom.file_passage_links import Link, _language, _Ranges, _span
from loom.file_passage_pairs import competing_caller
from loom.file_passages import SECTION_LINES, Match, action_text
from loom.file_script_errors import _imports
from loom.file_selection import LinkedPair, _locations
from loom.file_sources import _digest

if TYPE_CHECKING:
    from tree_sitter import Node


class _Plan(NamedTuple):
    edge: Link
    neighbors: tuple[_Declaration, ...] = ()
    actions: tuple[tuple[set[bytes], set[bytes]], ...] = ()


def _parallel(parts: tuple[str, str, str]) -> bool:
    """An unnamed helper needs two operations tied to the same report."""
    observed = terms.terms(parts[0], _digest)
    return all(
        observed & terms.terms(part, _digest)
        or re.search(r"\b(?:both|two|either|each|other)\b", part, re.I)
        for part in parts[1:]
    )


def _ends(edge: Link) -> tuple[str, str]:
    return (edge.a, edge.b) if edge.from_left else (edge.b, edge.a)


def _shared_name(request: Assessment, head: str, parts: tuple[str, str, str]) -> _Plan | None:
    matches = request.matches
    if len(matches) < 2:
        return None
    first, second = matches[:2]
    if (
        first.path != head
        or first.local < 2
        or first.score <= second.score
        or second.path in request.preview
        or (len(matches) > 2 and second.score <= matches[2].score)
    ):
        return None
    left, right = sorted((first, second), key=lambda m: m.path)
    words = terms.terms(parts[0], _digest)
    candidates = [
        edge
        for edge in request.sources._passage_links.get((left.path, right.path), ())
        if edge.kind in ("typed", "named")
        and edge.terms & words
        and left.near(edge.left) > 0.5
        and right.near(edge.right) > 0.5
    ]
    if len(candidates) != 1:
        return None
    edge = candidates[0]
    if edge.kind == "named" and competing_caller(
        edge, (m.path for m in matches if m.score), request.sources._passage_links
    ):
        return None
    # A repeated name can rank both files highly. Each end must also
    # contain code that matches a question beside the link.
    docs = {d.path: d for d in request.sources._passage_docs}
    a, b = (terms.terms(action_text(part), _digest) - edge.terms for part in parts[1:])
    actions = tuple(
        (left_words, right_words) if edge.from_left else (right_words, left_words)
        for left_words, right_words in ((a - b, b - a), (b - a, a - b))
        if _in_code(docs[edge.a], edge.left, left_words)
        and _in_code(docs[edge.b], edge.right, right_words)
    )
    return _Plan(edge, actions=actions) if actions else None


def _nearby_call(request: Assessment, head: str, peak: int) -> Link | None:
    candidates = []
    for pair, links in request.sources._passage_links.items():
        if head not in pair:
            continue
        for edge in links:
            if _ends(edge)[0] != head or edge.kind != "typed":
                continue
            span = edge.left if edge.from_left else edge.right
            if any(a <= peak < b for a, b in span):
                candidates.append(edge)
    return candidates[0] if len(candidates) == 1 else None


def _neighbors(request: Assessment, head: str, parts: tuple[str, str, str]) -> _Plan | None:
    if head != next(iter(request.preview)):
        return None
    full = next((m for m in request.matches[:2] if m.path == head), None)
    if not full or not full.windows or not full.local or not full.literals:
        return None
    peak = max(full.windows, key=full.windows.__getitem__)
    edge = _nearby_call(request, head, peak)
    if not edge or _ends(edge)[1] in request.preview:
        return None
    # A shared helper may have no words from the query. Require two
    # distinct callers of that exact target beside the same diagnostic.
    callers = [
        item
        for item in request.sources.catalog._links
        if item.kind == "calls"
        and item.caller.path == head
        and item.target.path == _ends(edge)[1]
        and _digest(item.target.name) == edge.symbol
        and item.caller.start <= (peak + 2) * SECTION_LINES
        and item.caller.end > peak * SECTION_LINES
    ]
    if (
        len(callers) != 2
        or callers[0].target != callers[1].target
        or callers[0].target.kind != "function"
    ):
        return None
    left, right = sorted((item.caller for item in callers), key=lambda c: c.start)
    if left.end >= right.start or left.name == right.name:
        return None
    common = terms.terms(left.name, _digest) & terms.terms(right.name, _digest)
    if not common & terms.terms(request.query, _digest):
        return None
    for part in parts[1:]:
        hits = terms.ranked(request.sources._passage_docs, (part,), _digest)
        if len(hits) < 2 or hits[0].path != head or hits[0].score <= hits[1].score:
            continue
        scores = hits[0].windows
        if scores and scores.get(peak) == max(scores.values()):
            return _Plan(edge, (left, right))
    return None


_CALL = re.compile(rb"[\w$](?=[ \t]*\()")


def _iteration(fn: Node, arrow: Node) -> bool:
    """A literal array runs a synchronous callback that can use the helper's input."""
    args = arrow.parent
    call = args.parent if args and args.type == "arguments" else None
    method = call.child_by_field_name("function") if call else None
    array = method.child_by_field_name("object") if method else None
    if (
        not call
        or not call.parent
        or call.parent.type not in ("expression_statement", "return_statement")
        or call.parent.parent != fn.child_by_field_name("body")
        or _items(args) != [arrow]
        or any(c.type == "async" for c in arrow.children)
        or not method
        or _child(method, "property") not in ("forEach", "map", "filter", "flatMap")
        or not array
        or array.type != "array"
        or not any(n.type != "spread_element" for n in _items(array))
    ):
        return False
    params = _items(fn.child_by_field_name("parameters"))
    return len(params) <= 8 and any(
        param.type == "required_parameter"
        and (name := _child(param, "pattern"))
        and (use := terms._sole_use(arrow, name))
        and use.parent
        and use.parent.type == "arguments"
        and terms._routine(use) == arrow
        for param in params
    )


def _body_words(fn: Node, spans: _Ranges, *, helper: bool = False) -> set[bytes]:
    """Count identifiers in the routine's own body within the matched passages."""
    words = set()
    stack = _items(fn.child_by_field_name("body"))
    while stack:
        node = stack.pop()
        if helper and node.type == "arrow_function" and _iteration(fn, node):
            stack.extend(_items(node.child_by_field_name("body")))
            continue
        if node.type in terms._ROUTINES or node.type in (
            "class_definition",
            "class_declaration",
            "import_statement",
            "import_from_statement",
        ):
            continue
        if node.type in (
            "identifier",
            "field_identifier",
            "property_identifier",
            "shorthand_property_identifier",
        ):
            section = node.start_point.row // SECTION_LINES
            if any(start <= section <= stop for start, stop in spans):
                words.update(terms.terms(_text(node), _digest))
        else:
            stack.extend(_items(node))
    return words


def _target(edge: Link, path: str, source: str, row: _Declaration | None) -> Node | None:
    root = terms._root(path, source.encode())
    if not root:
        return None
    matches = [
        fn
        for fn in _nodes(root, *terms._ROUTINES)
        if _digest(_child(fn, "name")) == edge.symbol
        and not terms._nested(fn)
        and (row is None or _matches(row, fn))
    ]
    return matches[0] if len(matches) == 1 else None


def _matches(row: _Declaration, fn: Node) -> bool:
    return (
        row.start == fn.start_point.row + 1
        and row.end == fn.end_point.row + 1
        and row.name == _child(fn, "name")
    )


def _imported_owner(edge: Link, catalog: FileCatalog, fn: Node, helper: Node) -> Node | None:
    """Only the import and call may use the name, including in enclosing scopes."""
    caller, target = _ends(edge)
    export = helper.parent
    if (
        _language(caller) != "script"
        or not export
        or export.type != "export_statement"
        or not export.parent
        or export.parent.type != "program"
        or export.child_by_field_name("declaration") != helper
    ):
        return None
    root = owner = fn
    while parent := root.parent:
        if parent.type in terms._ROUTINES:
            owner = parent
        root = parent
    name = _child(helper, "name")
    exported = "default" if any(c.type == "default" for c in export.children) else name
    paths = [path for path, key, alias in _imports(root) if key == exported and alias == name]
    if len(paths) != 1 or not paths[0].startswith(("./", "../")):
        return None
    path = posixpath.normpath(posixpath.join(posixpath.dirname(caller), paths[0]))
    choices = {path}
    if path.endswith((".js", ".mjs", ".cjs")):
        # A script import can name the emitted file of a TypeScript source.
        choices.add(path[:-2] + "ts")
    if {m.path for m in catalog._modules if m.path in choices} != {target}:
        return None
    count = 0
    for item in _nodes(
        root, "identifier", "type_identifier", "shorthand_property_identifier_pattern"
    ):
        text = _text(item)
        if "\\" in text:
            return None
        count += text == name
    return owner if count == 2 else None


def _predicate(call: Node) -> bool:
    # A caller can forward a value without ever testing it.
    node = call
    while (parent := node.parent) and parent.type in (
        "not_operator",
        "unary_expression",
        "parenthesized_expression",
    ):
        if parent.type != "parenthesized_expression" and _text(parent.children[0]) not in (
            "!",
            "not",
        ):
            return False
        node = parent
    if not parent:
        return False
    if parent.type == "conditional_expression":
        # Python gives the test no field name. Its other two children
        # produce the result and cannot establish the branch condition.
        previous, following = node.prev_sibling, node.next_sibling
        return bool(previous and previous.type == "if" and following and following.type == "else")
    if parent.type in ("if_statement", "ternary_expression"):
        return parent.child_by_field_name("condition") == node
    return False


def _calls(plan: _Plan, source: bytes) -> Iterator[tuple[Node, Node, Node]]:
    edge = plan.edge
    spans = edge.left if edge.from_left else edge.right
    checked_names = set()
    for node in terms._nodes(_ends(edge)[0], source, _CALL):
        if _digest(source[node.start_byte : node.end_byte].decode()) != edge.symbol:
            continue
        n = node.start_point.row + 1
        if _span(n, n) not in spans and not any(
            row.start <= n <= row.end for row in plan.neighbors
        ):
            continue
        call = terms._invocation(node)
        if not call or not (fn := terms._routine(call)):
            continue
        if node.parent == call:
            if fn.start_byte in checked_names:
                continue
            checked_names.add(fn.start_byte)
            if terms._sole_use(fn, _text(node)) != node:
                continue
        elif plan.neighbors:
            # A call on an object cannot verify a free function with the
            # same spelling, even when both appear inside one caller.
            continue
        elif edge.kind == "named" and (
            not node.parent or _child(node.parent, "object") not in ("self", "this")
        ):
            continue
        yield node, call, fn


def _action_call(plan: _Plan, checked: dict[str, str], catalog: FileCatalog) -> bool:
    edge = plan.edge
    caller, target = _ends(edge)
    links = [
        link
        for link in catalog._links
        if link.kind == "calls"
        and link.caller.path == caller
        and link.target.path == target
        and _digest(link.target.name) == edge.symbol
    ]
    # A single passage can cover methods on different receivers. Only the
    # indexed declaration can distinguish their bodies.
    row = None
    if edge.kind == "typed":
        if not links or any(link.target is not links[0].target for link in links):
            return False
        row = links[0].target
    helper = _target(edge, target, checked[target], row)
    if not helper:
        return False
    spans, other = (edge.left, edge.right) if edge.from_left else (edge.right, edge.left)
    target_words = _body_words(helper, other, helper=True)
    needed = {word for a, b in plan.actions if b & target_words for word in a}
    if not needed:
        return False
    seen = set()
    checked_import = False
    for node, call, fn in _calls(plan, checked[caller].encode()):
        if fn.start_byte in seen:
            continue
        owner = fn
        if terms._nested(fn):
            if node.parent != call or checked_import:
                continue
            checked_import = True
            if not (outer := _imported_owner(edge, catalog, fn, helper)):
                continue
            owner = outer
        seen.add(fn.start_byte)
        # Several callers can invoke different helpers with the same name
        # in one passage. Only the indexed caller can support a typed link.
        if edge.kind == "typed" and not any(_matches(link.caller, owner) for link in links):
            continue
        if needed & _body_words(fn, spans):
            return True
    return False


def _called(plan: _Plan, checked: dict[str, str], catalog: FileCatalog) -> bool:
    if plan.actions:
        return _action_call(plan, checked, catalog)
    edge = plan.edge
    spans = edge.left if edge.from_left else edge.right
    found = False
    used: set[_Declaration] = set()
    for node, call, fn in _calls(plan, checked[_ends(edge)[0]].encode()):
        if terms._nested(fn):
            continue
        n = node.start_point.row + 1
        if _span(n, n) in spans:
            found = True
        if _predicate(call):
            used.update(row for row in plan.neighbors if _matches(row, fn))
    return found and len(used) == len(plan.neighbors)


def suggest(
    request: Assessment,
    parts: tuple[str, str, str],
    code: list[Match],
    intent: str,
    texts: Mapping[str, str],
    openings: dict[str, dict[str, Any]],
) -> LinkedPair | None:
    if (
        request.sources.catalog._links_omitted
        or not request.sources._passage_links
        or len(code) < 2
        or code[0].score <= code[1].score
        or code[0].path not in request.preview
    ):
        return None
    head = code[0].path
    plan = _shared_name(request, head, parts)
    if not plan:
        if not _parallel(parts):
            return None
        plan = _neighbors(request, head, parts)
    if not plan:
        from loom import file_call_flags

        return file_call_flags.suggest(request, head, parts[0], intent, texts, openings)
    edge = plan.edge
    caller, target = _ends(edge)
    docs = request.sources._passage_docs
    pair_docs = tuple(d for d in docs if d.path in (caller, target))
    if (
        _language(caller) != _language(target)
        or not _locations(intent, (caller, target))
        or any(d.type_only for d in pair_docs)
        or not terms.observed_names(pair_docs, parts[0], _digest)
    ):
        return None
    paths = tuple(dict.fromkeys((*request.preview, caller, target)))
    checked = _verified(paths, docs, texts, openings)
    if not checked or not _called(plan, checked, request.sources.catalog):
        return None
    return LinkedPair(caller, target, "indexed_call" if edge.kind == "typed" else "unique_name")

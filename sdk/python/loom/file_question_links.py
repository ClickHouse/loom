"""Inspect the calls beside an observation that names two operations."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, NamedTuple

from loom import file_passage_terms as terms
from loom.file_candidate_lines import _verified
from loom.file_catalog import _Declaration
from loom.file_linked_preview import Assessment, _in_code
from loom.file_options import _child, _items, _nodes, _text
from loom.file_passage_links import Link, _language, _Ranges, _span
from loom.file_passage_pairs import competing_caller
from loom.file_passages import SECTION_LINES, Match, action_text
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


def _body_words(fn: Node, spans: _Ranges) -> set[bytes]:
    """Count identifiers in the routine's own body within the matched passages."""
    words = set()
    stack = _items(fn.child_by_field_name("body"))
    while stack:
        node = stack.pop()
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


def _target_words(edge: Link, path: str, source: str) -> set[bytes]:
    root = terms._root(path, source.encode())
    if not root:
        return set()
    spans = edge.right if edge.from_left else edge.left
    matches = [
        fn
        for fn in _nodes(root, *terms._ROUTINES)
        if _digest(_child(fn, "name")) == edge.symbol and not terms._nested(fn)
    ]
    return _body_words(matches[0], spans) if len(matches) == 1 else set()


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


def _called(plan: _Plan, checked: dict[str, str]) -> bool:
    edge = plan.edge
    caller, target = _ends(edge)
    source = checked[caller].encode()
    spans = edge.left if edge.from_left else edge.right
    if plan.actions:
        target_words = _target_words(edge, target, checked[target])
        needed = {word for a, b in plan.actions if b & target_words for word in a}
        if not needed:
            return False
    found = False
    used = set()
    for node in terms._nodes(caller, source, _CALL):
        if _digest(source[node.start_byte : node.end_byte].decode()) != edge.symbol:
            continue
        n = node.start_point.row + 1
        if _span(n, n) not in spans and not any(
            row.start <= n <= row.end for row in plan.neighbors
        ):
            continue
        call = terms._invocation(node)
        if not call or not (fn := terms._routine(call)) or terms._nested(fn):
            continue
        if node.parent == call:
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
        if plan.actions:
            if needed & _body_words(fn, spans):
                return True
            continue
        if _span(n, n) in spans:
            found = True
        if plan.neighbors and _predicate(call):
            for row in plan.neighbors:
                if (
                    row.start == fn.start_point.row + 1
                    and row.end == fn.end_point.row + 1
                    and row.name == _child(fn, "name")
                ):
                    used.add(row)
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
    if not checked or not _called(plan, checked):
        return None
    return LinkedPair(caller, target, "indexed_call" if edge.kind == "typed" else "unique_name")

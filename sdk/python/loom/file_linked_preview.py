"""Rank a pair of related source files for a host inspecting an open search preview."""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from math import sqrt
from typing import NamedTuple

from loom import file_declaration_evidence, file_passage_pairs
from loom import file_passage_terms as terms
from loom import file_passages as passages
from loom.file_passage_links import Link, Links
from loom.file_selection import (
    _EXCLUSION,
    _ONE_LOCATION,
    _OTHER_INTENT,
    _OTHER_OWNER,
    LinkedPair,
    _context_only,
    _file_match,
    _locations,
    _ordered_anchors,
    _requested_count,
)
from loom.file_sources import SourceCatalog, _claimed, _digest


def _questions(query: str) -> tuple[str, str] | None:
    if (
        not 1 <= len(query) <= 256
        or not query.isprintable()
        or not query.endswith("?")
        or query.count("?") > 2
        or any(c in query for c in ("/", "\\", "=", "\x60"))
        or _ONE_LOCATION.search(query)
        or passages._SEARCH_SCOPE.search(query)
        or _OTHER_INTENT.search(query)
        or _OTHER_OWNER.search(query)
        or _EXCLUSION.search(query)
        or _context_only(query)
        or _requested_count(query)
    ):
        return None
    asks = list(passages._ASK.finditer(query))
    if len(asks) != 2:
        return None
    first, second = asks
    if not passages._observed(query[: first.start(1)].strip(" ,.;")):
        return None
    if not re.search(
        r"\b(?:and|plus|then|also)\b|[?;]", query[second.start() : second.start(1)], re.I
    ):
        return None
    left, right = query[first.start(1) : second.start()], query[second.start(1) : -1]
    if min(len(left.split()), len(right.split())) < 3 or any(
        passages._SCOPE.search(ask)
        or passages._LIMITED.search(ask)
        or passages._DIFFERENT_REQUEST.search(ask)
        or passages._DIRECTIVE.search(ask)
        for ask in (left, right)
    ):
        return None
    return left, right


class _Support(NamedTuple):
    whole: float
    first: float
    second: float


class _Ranks(NamedTuple):
    files: Mapping[str, passages.Match]
    best: float

    def at(self, path: str, span: tuple[tuple[int, int], ...]) -> float:
        match = self.files[path]
        return match.score * (match.near(span) if span else 1.0) / self.best


class _Survey(NamedTuple):
    whole: _Ranks
    first: _Ranks
    second: _Ranks

    def support(self, path: str, span: tuple[tuple[int, int], ...] = ()) -> _Support:
        return _Support(*(r.at(path, span) for r in self))


def _connection(
    ranking: _Survey, edge: Link, pool: set[str], lead: str, words: set[bytes]
) -> tuple[float, LinkedPair] | None:
    if edge.kind not in ("typed", "named"):
        return None
    a, b = edge.a, edge.b
    u, v = ranking.support(a, edge.left), ranking.support(b, edge.right)
    if not edge.from_left:
        a, b, u, v = b, a, v, u
    if not max(u.first, u.second) or not max(v.first, v.second):
        return None
    start, end = ranking.support(a), ranking.support(b)
    if a not in pool or b not in pool:
        # Only an indexed call from the lead can bring in an outside file.
        # The target's own declaration must explain the second question better.
        if a != lead or edge.kind != "typed":
            return None
        if min(u.whole, v.second, end.whole, start.first) < 0.5 or v.second <= start.second:
            return None
    together = sqrt(u.whole * v.whole)
    if min(u.whole, v.whole) < (
        0.5 if edge.kind == "named" and not (edge.terms & words) else 1 / 3
    ):
        return None
    # Reward a different endpoint for each clause. An indexed call and
    # a matching identifier each add a quarter to the lexical score.
    # Both questions need support in different files. Discount evidence
    # elsewhere in a file compared with evidence beside the actual link.
    across = max(start.first * end.second, end.first * start.second)
    if not across:
        return None
    nearby = max(u.first * v.second, v.first * u.second)
    score = (together + max(sqrt(nearby), sqrt(across) / 2)) / 2
    indexed = edge.kind == "typed"
    score *= 1 + 0.25 * (indexed + bool(edge.terms & words))
    return score, LinkedPair(a, b, "indexed_call" if indexed else "unique_name")


def _ambiguous(survey: _Survey, edge: Link, links: Links, words: set[bytes]) -> bool:
    target = edge.b if edge.from_left else edge.a
    if survey.support(target).whole < 1 or (edge.kind == "typed" and edge.terms & words):
        return False
    # A preview can repeat a pair the local ranking already declined.
    others = (p for p, m in survey.whole.files.items() if m.score > 0)
    if not file_passage_pairs.competing_caller(edge, others, links):
        return False
    return not file_passage_pairs.connects_actions(
        (survey.first.files[edge.a], survey.first.files[edge.b]),
        (survey.second.files[edge.a], survey.second.files[edge.b]),
        (edge,),
    )


def _in_code(doc: terms.Document, spans: tuple[tuple[int, int], ...], words: set[bytes]) -> bool:
    ends = doc.layout.ends
    for start, stop in spans:
        if start >= len(ends):
            continue
        # A passage covers its starting section and the next one.
        lo = ends[start - 1] if start else 0
        hi = ends[min(stop, len(ends) - 1)]
        for word in words:
            positions = doc.positions.get(word, ())
            for i in range(bisect_left(positions, lo), bisect_left(positions, hi)):
                if doc.layout.code[positions[i]] == 1:
                    return True
    return False


def _mentions(doc: terms.Document, words: set[bytes]) -> bool:
    return any(doc.layout.code[i] == 1 for word in words for i in doc.positions.get(word, ()))


def _previewed_call(
    sources: SourceCatalog,
    edge: Link,
    symbol: str,
    caller: terms.Document,
    a: set[bytes],
    b: set[bytes],
) -> bool:
    # A preview can identify the exact operation. Its only caller file must
    # contain a verified call from a declaration naming the same operand.
    operands = edge.terms - a - b
    if (
        edge.kind != "typed"
        or not operands
        or not any(
            helper & edge.terms and _mentions(caller, other - edge.terms)
            for helper, other in ((a, b), (b, a))
        )
    ):
        return False
    name = symbol.rpartition(".")[2]
    rows = sources.catalog._owners.get(name, ())
    if (
        len(rows) != 1
        or rows[0].qualified.replace("::", ".") != symbol
        or _digest(name) != edge.symbol
        or not file_declaration_evidence._supported(sources, rows[0])
        or file_passage_pairs.competing_caller(
            edge, (d.path for d in sources._passage_docs), sources._passage_links
        )
    ):
        return False
    callers = [e.caller for e in sources.catalog._links if e.target is rows[0]]
    return {c.path for c in callers} == {edge.a if edge.from_left else edge.b} and any(
        file_declaration_evidence._supported(sources, c)
        and edge.symbol in sources._declaration_sites[c.qualified].sole_calls
        and operands <= terms.terms(c.name, _digest)
        for c in callers
    )


@dataclass(frozen=True, eq=False, repr=False)
class Assessment:
    """Share work only while inspecting one validated preview."""

    query: str
    sources: SourceCatalog
    preview: dict[str, str]

    @cached_property
    def matches(self) -> list[passages.Match]:
        return terms.ranked(self.sources._passage_docs, (self.query,), _digest)

    @cached_property
    def pair(self) -> LinkedPair | None:
        return _pair(self)


def _pair(request: Assessment) -> LinkedPair | None:
    query, sources, preview = request.query, request.sources, request.preview
    parts = _questions(query)
    if not parts or not sources._passage_links or _file_match(query, preview):
        return None
    if _claimed(query, sources.catalog):
        # A named request needs evidence from the declaration that owns it.
        facts = file_declaration_evidence.associations(sources, query, preview=True)
        if len(facts) != 1:
            return None
        caller, target = facts[0].origin.path, facts[0].related.path
        if caller not in preview and target not in preview:
            return None
        return LinkedPair(caller, target, "indexed_call")
    plans = []
    for part in (query, *parts):
        matches = (
            request.matches
            if part == query
            else terms.ranked(sources._passage_docs, (part,), _digest)
        )
        if not matches or matches[0].score <= 0:
            return None
        plans.append(_Ranks({m.path: m for m in matches}, matches[0].score))
    survey = _Survey(*plans)
    order = [p for p, m in survey.whole.files.items() if m.score > 0]
    head = next(iter(preview))
    if head in order and survey.support(head).whole >= 0.5:
        lead = head
    elif len(order) > 1 and survey.support(order[1]).whole == 1:
        return None
    else:
        lead = order[0]
    # Match the preview's three-file limit. Avoid breaking a tie by file name.
    pool = list(dict.fromkeys([lead, *order]))
    if len(pool) > 3 and survey.support(pool[2]).whole == survey.support(pool[3]).whole:
        return None
    candidates = set(pool[:3])
    words = terms.terms(query, _digest)
    choices: dict[tuple[str, str], tuple[float, LinkedPair, Link]] = {}
    for paths, links in sources._passage_links.items():
        if paths[0] not in preview and paths[1] not in preview:
            continue
        for link in links:
            if candidate := _connection(survey, link, candidates, lead, words):
                key = candidate[1].caller, candidate[1].target
                if key not in choices or candidate[0] > choices[key][0]:
                    choices[key] = (*candidate, link)
    ranked = sorted(choices.values(), key=lambda x: -x[0])
    if not ranked:
        return None
    top, pair, edge = ranked[0]
    first, second = (terms.terms(part, _digest) for part in parts)
    if _ambiguous(survey, edge, sources._passage_links, first | second):
        return None
    if len(ranked) > 1 and ranked[1][0] >= top:
        return None
    if pair.basis == "unique_name":
        # A class name alone cannot confirm a second question about a named
        # operand inside its initializer. Check both bodies in inspect_preview.
        if (
            pair.caller in preview
            and pair.target.endswith(".py")
            and preview.get(pair.target, "").endswith(".__init__")
            and query.count("?") == 2
            and _ordered_anchors(parts[1])
        ):
            return None
        if (pair.caller not in preview or pair.target not in preview) and top < 1:
            return None
        # An unverified call spelling cannot add a weaker target when
        # neither question points to it more strongly than to the caller.
        origin, destination = survey.support(pair.caller), survey.support(pair.target)
        if (
            destination.whole < origin.whole
            and destination.first <= origin.first
            and destination.second <= origin.second
        ):
            return None
    if not _locations(query, (pair.caller, pair.target)):
        return None
    return pair if _supported_call(request, pair, edge, survey, parts, first, second) else None


def _supported_call(
    request: Assessment,
    pair: LinkedPair,
    edge: Link,
    survey: _Survey,
    parts: tuple[str, str],
    first: set[bytes],
    second: set[bytes],
) -> bool:
    sources, preview = request.sources, request.preview
    docs = {d.path: d for d in sources._passage_docs}
    call, definition = (edge.left, edge.right) if edge.from_left else (edge.right, edge.left)
    # A target can answer both questions in a different function. If the
    # caller only repeats the report or callee, check the selected spans.
    caller, target = docs[pair.caller], docs[pair.target]
    report = terms.terms(request.query.partition(parts[0])[0], _digest)
    a, b = first - second, second - first
    if pair.caller in preview:
        return not (
            _mentions(target, a)
            and _mentions(target, b)
            and not _in_code(caller, call, (a | b) - report - edge.terms)
            and any(
                _mentions(target, part)
                and not _in_code(caller, call, part)
                and not _in_code(target, definition, part)
                for part in (a - report, b - report)
            )
        )
    # A caller outside the preview needs independent support on
    # opposite sides, or both actions in the exact helper's caller.
    a, b = a - report, b - report
    nearby = any(
        _in_code(caller, call, left - edge.terms) and _in_code(target, definition, right)
        for left, right in ((a, b), (b, a))
    )
    return nearby or (
        bool(survey.first.files[pair.caller].local)
        and bool(survey.second.files[pair.caller].local)
        and _previewed_call(sources, edge, preview[pair.target], caller, a, b)
    )

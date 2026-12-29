"""The pure steps of a content namespace's reads by address on its shards
(docs/architecture/content-shards.md#get-list-and-grep): a document's served text from its
opened segments, the terms grep's narrowing reads, the merge of shards' windows read in
key order, and the documents that fit a grep page. No I/O.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import re2

from server.code.domain.index import grep_plan
from server.core.bm25 import is_separator
from server.knowledge.domain import content_postings, hidden_text, segments
from server.knowledge.domain.grep_match import Mode
from server.knowledge.domain.hidden_text import Served
from server.knowledge.domain.segments import Segment

if TYPE_CHECKING:
    from _typeshed import SupportsDunderLT


def served(found: Sequence[Segment], visible: Collection[int], *, include_hidden: bool) -> Served:
    """A version's text, its `found` segments joined in chunk order, as main's reads serve a
    document (`hidden_text.served`) under the hidden passages its segments carry: a passage
    is cut unless the newest head shows it (`visible`, passage ids) or a person asked for
    hidden text, and a labelled one is kept and listed."""
    spans = [h for s in found for h in s.spans]
    ids = set(visible)
    shown = {h.passage_sha256 for h in spans if segments.passage_id(h.passage_sha256) in ids}
    return hidden_text.served_checked(segments.join(found), spans, shown, include=include_hidden)


def _interior(literal: str) -> list[str]:
    """The words of `literal` that a text holding it holds whole: each with a separator on
    both sides inside the literal. Its first and last words may be parts of longer words."""
    found = content_postings.words(literal)
    if not found:
        return []
    first = 0 if is_separator(literal[0]) else 1
    last = len(found) if is_separator(literal[-1]) else len(found) - 1
    return [w for w in found[first:last] if content_postings.is_term(w)]


def _terms(plan: grep_plan.Plan) -> list[frozenset[int]] | None:
    if isinstance(plan, grep_plan.And):
        words = {w for lit in plan.literals for w in _interior(lit)}
        return [frozenset(content_postings.term_id(w) for w in words)] if words else None
    if isinstance(plan, grep_plan.Or):
        out: list[frozenset[int]] = []
        for branch in plan.branches:
            found = _terms(branch)
            if found is None:
                return None
            out.extend(found)
        return out
    return None


def grep_terms(pattern: str, mode: Mode, ignore_case: bool) -> list[frozenset[int]] | None:
    """The term ids grep's narrowing reads, as branches, a document passing when its
    postings of one version hold every term of one branch; None when the pattern requires no
    whole word, and grep reads every document. The plan is the matcher's own
    (`grep_match.build`): the literals a matching line holds, each branch of an alternation
    one. A posting is a whole word lowered, so a term is a literal's word bounded by
    separators inside it: a match holds it whole, whatever the case mode."""
    if mode == "literal" and not ignore_case:
        plan = grep_plan.plan_literal(pattern)
    else:
        source = re2.escape(pattern) if mode == "literal" else pattern
        plan = grep_plan.plan_regex(source, ignore_case=ignore_case)
    return _terms(plan)


@dataclass(frozen=True)
class Window[K, R]:
    """What one shard's window answered: the rows it passed in key order, the last key it
    read, and whether it was full, so keys past `last` on that shard were not read."""

    rows: list[R]
    last: K | None
    full: bool


def fitted[R](rows: Sequence[R], size: Callable[[R], int], room: int) -> list[R]:
    """The leading `rows` whose sizes add up to at most `room`, and at least the first."""
    out: list[R] = []
    total = 0
    for r in rows:
        total += size(r)
        if out and total > room:
            break
        out.append(r)
    return out


def merged[K: SupportsDunderLT[Any], R](
    windows: Sequence[Window[K, R]], key: Callable[[R], K]
) -> tuple[list[R], K | None]:
    """The windows' rows in key order up to the cut, and the cut: the least last key of a
    full window, past which a key may be on a shard not read that far (None when every
    window ended its shard's keys)."""
    ends = [w.last for w in windows if w.full and w.last is not None]
    cut = min(ends) if ends else None
    rows = sorted((r for w in windows for r in w.rows), key=key)
    if cut is not None:
        rows = [r for r in rows if not cut < key(r)]
    return rows, cut


__all__ = ["Window", "fitted", "grep_terms", "merged", "served"]

"""What the facts a search found replaced.

"What did we use before chDB?" names only the new value, so the old one is far from the
question and the legs can miss it. The replaced row stores the link to its successor. A
search sent `include_superseded` by an op that follows the link (`_follow_replaced`) reads
the facts its best ones replaced, one step back (`bring_replaced`), and ranks each behind
the fact that replaced it (`place_replaced`). The pool's trims and the read that names each
successor run between the two, on the added rows as on the others."""

from __future__ import annotations

import logging
import math
from collections import Counter
from collections.abc import Sequence
from heapq import nlargest
from operator import attrgetter
from typing import Any

from server.core.ch import get_client
from server.core.vectors.private_first import each
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.retrieval.label import labelled
from server.memory.app.search.context import SearchContext
from server.memory.app.search.key_match import _key_match_hit
from server.memory.app.search.sql import replaced_facts_sql
from server.memory.app.search.vector_legs import _search_query_for
from server.memory.app.search_tag_filter import tagged_row_hit
from server.memory.app.served_superseded import speaks_for
from server.memory.domain.search_sql import _build_where, names_key_sql
from server.memory.domain.search_types import (
    REPLACED_LIFT,
    RowKey,
    hit_row_key,
    is_replaced,
    names_row,
)
from server.observability import degradations

log = logging.getLogger(__package__)

_rank = attrgetter("rank_score")


def _asked(input: MemorySearchInput) -> bool:
    return input._follow_replaced and input.include_superseded


def _is_fact(hit: _MemorySearchHit) -> bool:
    return tagged_row_hit(hit) and names_row(hit)


def _clears_chosen_floor(input: MemorySearchInput, hit: _MemorySearchHit) -> bool:
    """Whether no floor the request or its namespace set is above `hit`. The floor reads the
    page once it is cut: a row under it that had moved up would leave or go last there, after
    it cost a current fact its place."""
    return input.min_similarity is None or 1.0 - hit.distance >= input.min_similarity


def _replaced_hit(ns: str, row: dict[str, Any]) -> _MemorySearchHit:
    """A replaced row as a fact with no score of its own: `place_replaced` gives it one."""
    hit = _key_match_hit(ns, row, 0.0, 0.0)
    hit.source, hit.rank_score, hit.score_components = "fact", 0.0, {}
    return hit


async def bring_replaced(ctx: SearchContext) -> list[_MemorySearchHit]:
    """Add to the pool the facts that its first `top_k` facts replaced, less the keys the
    caller excludes, and return the added ones; [] when the search does not ask or the read
    fails. One statement for each namespace those facts are in, under the fact leg's own
    conditions there."""
    input = ctx.input
    if not _asked(input):
        return []
    found: dict[str, set[RowKey]] = {}
    excluded = set(input.exclude_keys)
    facts = (h for h in ctx.all_hits if _is_fact(h) and h.memory_key not in excluded)
    for h in nlargest(input.top_k, facts, key=_rank):
        # by the name the search reads: a labelled row's own is its target's shadow
        ns = h.namespace or input.namespace
        found.setdefault(ns, set()).add(hit_row_key(h, input.namespace))

    async def read(ns: str) -> list[_MemorySearchHit]:
        q = await labelled(_search_query_for(ctx, ns))
        where, params = _build_where(q)
        names = names_key_sql(q, params, alias="")
        params |= {"qv": params.pop("q"), "page": sorted(found[ns]), "top_k": input.top_k}
        rows = await get_client().query_all(replaced_facts_sql(" AND ".join(where), names), params)
        return [_replaced_hit(ns, row) for row in rows]

    try:
        read_hits = await each(read)(list(found))
    except Exception as e:  # noqa: BLE001 — the pool answers without the replaced facts
        degradations.partial("memory.search", "replaced_unread", e)
        log.warning("memory.search: the read of replaced facts failed: %s", e)
        return []
    new = {hit_row_key(h, input.namespace): h for hits in read_hits for h in hits}
    for h in filter(_is_fact, ctx.all_hits):
        if new.pop(hit_row_key(h, input.namespace), None):
            # An anchor is not told what replaced it, and the block can drop it as a near repeat.
            h.source = "fact"
    brought = [h for h in new.values() if _clears_chosen_floor(input, h)]
    ctx.all_hits += brought
    ctx.actual_work["replaced_followed"] = len(brought)
    return brought


def place_replaced(ctx: SearchContext, brought: Sequence[_MemorySearchHit]) -> None:
    """Order the pool by rank with each replaced fact directly behind the fact that replaced
    it, just below that one's score, and what it replaced in turn behind it. A fact the search
    found itself keeps a better place of its own. At most half of the hits the caller serves
    move, so a page keeps room for what holds. An added row that takes no place leaves the
    pool: its link was not confirmed, its successor left, or the half was used up."""
    input = ctx.input
    if not _asked(input):
        return
    behind: dict[tuple[str, str], list[_MemorySearchHit]] = {}
    for h in ctx.all_hits:
        if is_replaced(h) and h.superseded_by:
            behind.setdefault((h.namespace or input.namespace, h.superseded_by), []).append(h)
    added = {id(h) for h in brought}
    placed: dict[int, _MemorySearchHit] = {}
    # A role's ceiling can lower `top_k` below what the caller keeps.
    room = min(input._kept_hits or input.top_k, input.top_k) // 2
    ties = Counter(map(_rank, ctx.all_hits))
    last = 0.0  # the score of the row placed last

    def move(old: _MemorySearchHit, h: _MemorySearchHit) -> None:
        # Below the last score, since `hit_sort_key` breaks a tie by distance; equal to it when
        # another row ties, which would else come between.
        score = last if ties[last] > 1 else math.nextafter(last, -math.inf)
        comps = old.score_components
        comps[REPLACED_LIFT] = score - old.rank_score
        # The digests take their scores from the band of the raw ones, which the move leaves as
        # it was: a found row keeps its own, and an added one has none but its successor's.
        scored = h if id(old) in added else old
        comps["rank_score_raw"] = scored.score_components.get("rank_score_raw", scored.rank_score)
        comps["rank_score"] = old.rank_score = score

    def place(h: _MemorySearchHit) -> None:
        nonlocal room, last
        placed[id(h)] = h
        last = h.rank_score
        if not _is_fact(h):
            return
        for old in behind.get((h.namespace or input.namespace, h.memory_key), ()):
            if id(old) in placed or not speaks_for(h, old):
                continue
            if not _clears_chosen_floor(input, old):
                continue
            if id(old) in added or old.rank_score < h.rank_score:
                if not room:
                    return
                room -= 1
                move(old, h)
            place(old)

    for h in sorted(ctx.all_hits, key=_rank, reverse=True):
        if id(h) not in placed and id(h) not in added:
            place(h)
    ctx.all_hits = list(placed.values())

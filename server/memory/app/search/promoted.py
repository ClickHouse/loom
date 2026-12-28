"""The current fact behind a replaced one that a search's words name.

"What does REDIS_URL point to?" finds nothing once "sessions live in Valkey" replaced the
fact that named the variable: the default search leaves the replaced row out, and the one
that stands does not repeat the old name. When the query uses a specific name that no fact
of the pool mentions, this step looks for replaced rows that do, follows `superseded_by` to
the live fact and seats that fact, which names the replaced key in `matched_via_superseded`.
The replaced row itself is never served here (`include_superseded` serves it)."""

from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from dataclasses import replace
from operator import attrgetter
from typing import Final, NamedTuple

from server.core.ch import get_client
from server.core.naming import target_of
from server.core.vectors.private_first import each
from server.identity.app.request_scope import request_scope
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.retrieval.label import labelled
from server.memory.app.search.context import SearchContext, reached_namespaces
from server.memory.app.search.knobs import tag_demoted
from server.memory.app.search.replaced import _clears_chosen_floor, _is_fact, _replaced_hit
from server.memory.app.search.sql import superseded_naming_sql
from server.memory.app.search.vector_legs import _search_query_for
from server.memory.app.served_duplicates import _canonicals, _matching_canonicals, _substitute
from server.memory.app.served_superseded import hide_superseded, speaks_for
from server.memory.domain.context_block import is_tier0
from server.memory.domain.replaced_names import TEXT_MAX, Name, mentions, names, tokens_of
from server.memory.domain.search_sql import _build_where, names_key_sql
from server.memory.domain.search_types import hit_row_key, is_replaced, record_row_key
from server.memory.domain.temporal_sql import past_end
from server.memory.store.dedup import CanonicalRow
from server.memory.store.names_replaced import naming_sql
from server.observability import degradations

log = logging.getLogger(__package__)

# not a setting: the names of a query looked up, the replaced rows read a namespace, the
# facts promoted on one page and the links followed from one replaced row
NAMES_PROBED: Final = 4
ROWS_READ: Final = 20
PROMOTED_MAX: Final = 3
HOPS_MAX: Final = 4

_rank = attrgetter("rank_score")


class _Match(NamedTuple):
    """A replaced row that uses a name of the query, and the names it uses."""

    hit: _MemorySearchHit
    names: tuple[str, ...]


class _Found(NamedTuple):
    """A match and the live fact at the end of its chain."""

    match: _Match
    row: CanonicalRow


def _asked(input: MemorySearchInput) -> bool:
    return (
        input._follow_replaced
        and hide_superseded(input)
        and not input._merged_into_parent
        and input.recipe != "fast"
        and input.scope == "private"
        and (input.legs is None or "memory" in input.legs)
    )


def unmentioned(query: str, hits: Sequence[_MemorySearchHit]) -> list[Name]:
    """The first names of `query` that no current fact of `hits` mentions, in any case, in
    its key or its excerpt."""
    asked = names(query[:TEXT_MAX])[:NAMES_PROBED]
    for h in hits if asked else ():
        if is_replaced(h):
            continue
        text = f"{h.memory_key} {h.content_excerpt}"
        tokens = tokens_of(text)
        asked = [n for n in asked if n.probe not in tokens or not mentions(text, n, any_case=True)]
        if not asked:
            break
    return asked


async def _matches(ctx: SearchContext, asked: list[Name]) -> list[_Match]:
    """The replaced rows that use one of `asked`, nearest to the query first, under the fact
    leg's own conditions in each namespace the search reached."""

    async def read(ns: str) -> list[_Match]:
        # The request leaves replaced rows out; this read alone looks among them.
        asks = replace(_search_query_for(ctx, ns), include_superseded=True)
        q = await labelled(asks)
        where, params = _build_where(q)
        in_names = names_key_sql(q, params, alias="")
        uses = naming_sql(asked, params)
        params |= {"qv": params.pop("q"), "top_k": ROWS_READ}
        rows = await get_client().query_all(
            superseded_naming_sql(" AND ".join(where), in_names, uses), params
        )
        found = []
        for row in rows:
            hit = _replaced_hit(ns, row)
            used = tuple(n.shown for n in asked if mentions(hit.content_excerpt, n))
            if used and _clears_chosen_floor(ctx.input, hit):
                found.append(_Match(hit, used))
        return found

    per_ns = await each(read)(reached_namespaces(ctx))
    return sorted((m for found in per_ns for m in found), key=lambda m: m.hit.distance)


async def _current(ctx: SearchContext, matches: list[_Match]) -> list[_Found]:
    """Each match whose chain ends at a live active fact this request may read, and that
    fact. The memory authority confirms the first link and the last row, both inside the
    read scope and the label scope; a chain that leaves them ends there."""
    import server.memory.store as memory_repo
    from server.memory.store.reads import statuses_by_ids

    input, scope, home = ctx.input, request_scope(), str(ctx.input.namespace)
    links = await memory_repo.superseded_successors(
        input.org, [hit_row_key(m.hit, home) for m in matches], scope=scope
    )
    # A link with no key left the request's scope, or its row is gone.
    ids = {record_row_key(r): r.superseded_by for r in links if r.successor_key}
    at = {i: ids[k] for i, m in enumerate(matches) if (k := hit_row_key(m.hit, home)) in ids}
    space = [target_of(m.hit.namespace or home) for m in matches]
    ends: dict[int, CanonicalRow] = {}
    for hop in range(HOPS_MAX):
        rows = await _canonicals(input.org, sorted({space[i] for i in at}), [*at.values()], scope)
        ends |= {i: rows[space[i], mid] for i, mid in at.items() if (space[i], mid) in rows}
        # An active row past its end is no current fact, and its chain ends there too.
        at = {i: mid for i, mid in at.items() if i not in ends}
        if not at or hop == HOPS_MAX - 1:
            break
        for ns in {space[i] for i in at}:
            here = [i for i in at if space[i] == ns]
            states = await statuses_by_ids(input.org, ns, [at[i] for i in here], scope=scope)
            by = {s["memory_id"]: s["superseded_by"] for s in states if s["status"] == "superseded"}
            for i in here:
                if following := by.get(at.pop(i)):
                    at[i] = following
        if not at:
            break
    current = {i: r for i, r in ends.items() if not past_end(r.expires_at, r.valid_to)}
    kept = await _matching_canonicals(
        input, {(space[i], row.canonical_id): row for i, row in current.items()}
    )
    return [
        _Found(matches[i], row)
        for i, row in sorted(ends.items())
        if (space[i], row.canonical_id) in kept
    ]


def _competes(hit: _MemorySearchHit) -> bool:
    """Whether a row is cut to the page by its score as it stands (`_seat`)."""
    return not is_tier0(hit) and hit.source not in ("summary", "entity_summary")


def _seated(found: _Found, home: str) -> _MemorySearchHit:
    """The live fact as a hit. It carries the similarity of the text that matched, as the
    canonical of a duplicate does: its own text is far from the old name."""
    out = _substitute(found.match.hit, found.row, found.match.hit.namespace or home)
    out.resolved_from = None
    return out


def _seat(ctx: SearchContext, found: list[_Found]) -> int:
    """Give each live fact a place on the page and name the replaced key on it. One the page
    already holds stays there. The others take the free places, else the last ones, at most
    `PROMOTED_MAX` and half the page, behind every other row the page keeps. Passages compete
    for the page as facts do; the assembler scores the digests later, so one can still take a
    place from the last row."""
    input, home = ctx.input, str(ctx.input.namespace)
    ranked = sorted((h for h in ctx.all_hits if _competes(h)), key=_rank, reverse=True)
    page = {id(h) for h in ranked[: input.top_k]}
    pooled = {hit_row_key(h, home): h for h in reversed(ranked) if _is_fact(h)}
    room = min(PROMOTED_MAX, max(input.top_k // 2, input.top_k - len(ranked)))
    marked: set[int] = set()
    moved: list[_MemorySearchHit] = []
    for f in found:
        old = f.match.hit
        held = pooled.get(record_row_key(f.row))
        if held is not None and id(held) in marked:
            continue
        hit = held or _seated(f, home)
        # One user's replaced fact speaks only for a fact of that user.
        if not speaks_for(hit, old) or tag_demoted(input, hit):
            continue
        if held is None or id(held) not in page:
            if len(moved) == room:
                continue
            moved.append(hit)
        if old.similarity > hit.similarity:
            hit.similarity, hit.distance = old.similarity, old.distance
        hit.matched_via_superseded = old.memory_key
        hit._superseded_names = f.match.names
        pooled[record_row_key(f.row)] = hit
        marked.add(id(hit))
    taken = {id(h) for h in moved}
    others = [h for h in ranked if id(h) not in taken]
    kept = input.top_k - len(moved)
    above = others[:kept][-1] if others else None
    score = above.rank_score if above else 0.0
    for hit in moved:
        score = math.nextafter(score, -math.inf) if above else hit.similarity
        hit.rank_score = score
        # The digests take their scores from the band of the raw ones: stay inside it.
        raw = above.score_components.get("rank_score_raw", score) if above else score
        hit.score_components |= {"rank_score": score, "rank_score_raw": raw}
    for h in others[kept:] if moved else ():  # one that tied with the last row kept
        if h.rank_score >= score:
            h.rank_score = h.score_components["rank_score"] = math.nextafter(score, -math.inf)
    held_ids = {id(h) for h in ctx.all_hits}
    ctx.all_hits += [h for h in moved if id(h) not in held_ids]
    return len(marked)


async def promote_successors(ctx: SearchContext) -> None:
    """Seat the live facts whose replaced versions use a name of the query that no fact of
    the pool mentions. A query with no such name costs no statement. A failed read leaves
    the pool as it was and says so in `degraded`."""
    if not _asked(ctx.input):
        return
    asked = unmentioned(ctx.input.query, ctx.all_hits)
    if not asked:
        return
    try:
        matches = await _matches(ctx, asked)
        found = await _current(ctx, matches) if matches else []
    except Exception as e:  # noqa: BLE001 — the pool answers without the promoted facts
        degradations.partial("memory.search", "successors_unread", e)
        log.warning("memory.search: the read of replaced facts by name failed: %s", e)
        return
    ctx.actual_work["successors_promoted"] = _seat(ctx, found) if found else 0

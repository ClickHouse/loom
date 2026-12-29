"""The current fact behind a replaced one that a search's words name.

"What does REDIS_URL point to?" finds nothing once "sessions live in Valkey" replaced the
fact that named the variable: the default search leaves the replaced row out, and the one
that stands does not repeat the old name. When the query uses a specific name that no fact
of the pool mentions, this step looks for replaced rows that do, follows `superseded_by` to
the live fact and serves that fact, which names the replaced key in `matched_via_superseded`.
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
from server.memory.app.search import date_window, review_filter, type_check
from server.memory.app.search.context import SearchContext, reached_namespaces
from server.memory.app.search.knobs import tag_demoted
from server.memory.app.search.replaced import _clears_chosen_floor, _is_fact, _replaced_hit
from server.memory.app.search.sql import superseded_naming_sql
from server.memory.app.search.tiers import _apply_min_body_chars
from server.memory.app.search.vector_legs import _search_query_for
from server.memory.app.served_duplicates import _canonicals, _matching_canonicals, _substitute
from server.memory.app.served_superseded import hide_superseded, speaks_for
from server.memory.domain.context_block import PROMOTED_MAX, is_tier0
from server.memory.domain.replaced_names import (
    TEXT_MAX,
    Name,
    mentions,
    names,
    tokens_of,
    written,
)
from server.memory.domain.search_sql import _build_where, names_key_sql
from server.memory.domain.search_types import (
    RowKey,
    SupersededMatch,
    hit_row_key,
    is_replaced,
    names_row,
    record_row_key,
)
from server.memory.domain.temporal_sql import past_end
from server.memory.store.dedup import CanonicalRow
from server.memory.store.names_replaced import naming_sql
from server.observability import degradations

log = logging.getLogger(__package__)

# not a setting: the names of a query looked up, the replaced rows read a namespace and the
# links followed from one replaced row
NAMES_PROBED: Final = 4
ROWS_READ: Final = 20
HOPS_MAX: Final = 4

_rank = attrgetter("rank_score")


class _Match(NamedTuple):
    """A replaced row that uses a name of the query, and how its text writes the names."""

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
            text = hit.content_excerpt
            used = [n for n in asked if mentions(text, n)]
            if used and _clears_chosen_floor(ctx.input, hit):
                shown = dict.fromkeys(run for n in used for run in written(text, n))
                found.append(_Match(hit, tuple(shown)))
        return found

    per_ns = await each(read)(reached_namespaces(ctx))
    matches = sorted((m for found in per_ns for m in found), key=lambda m: m.hit.distance)
    return await _admitted(ctx, matches)


async def _admitted(ctx: SearchContext, matches: list[_Match]) -> list[_Match]:
    """The matches the search's window, entity type and `reviewed_only` keep. The statement
    narrows by the search copy, a superset of those rows; these checks decide by the heads,
    as they do for the pool. What they drop is no hit, so the counts leave it out."""
    input, hits = ctx.input, [m.hit for m in matches]
    if hits and date_window.asked(input):
        hits = await date_window.enforce_date_window(hits, input, {})
    if hits and type_check.asked(input):
        hits = await type_check.enforce_entity_type(replace(ctx, actual_work={}), hits)
    if hits and input.reviewed_only:
        hits = await review_filter.reviewed_when_replaced(hits, input)
    kept = {id(h) for h in hits}
    return [m for m in matches if id(m.hit) in kept]


async def _current(ctx: SearchContext, matches: list[_Match]) -> list[_Found]:
    """Each match whose chain ends at a live active fact this request may read, and that
    fact. The memory authority names every link and the last row, all inside the read
    scope and the label scope; a chain that leaves them ends there."""
    import server.memory.store as memory_repo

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
        following = await memory_repo.successor_ids(
            input.org, sorted({space[i] for i in at}), [*at.values()], scope=scope
        )
        at = {i: by for i, mid in at.items() if (by := following.get((space[i], mid)))}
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


def _seated(found: _Found, home: str) -> _MemorySearchHit:
    """The live fact as a hit. It carries the similarity of the text that matched, as the
    canonical of a duplicate does: its own text is far from the old name."""
    out = _substitute(found.match.hit, found.row, found.match.hit.namespace or home)
    out.resolved_from = None
    return out


def _join(ctx: SearchContext, found: list[_Found]) -> list[_MemorySearchHit]:
    """Name the replaced key on each live fact the pool holds, add the others behind every
    row and return those. The trims can drop some, so `cap_promoted` bounds them later; the
    page keeps places for them where it is cut (`seat_promoted`), since the trims in between
    score the pool again."""
    input, home = ctx.input, str(ctx.input.namespace)
    # Every copy of a row: `collapse_rows` keeps the best one, whichever leg brought it.
    pooled: dict[RowKey, list[_MemorySearchHit]] = {}
    for h in ctx.all_hits:
        if names_row(h) and not is_replaced(h):
            pooled.setdefault(hit_row_key(h, home), []).append(h)
    last = min((h for h in ctx.all_hits if not is_tier0(h)), key=_rank, default=None)
    score = last.rank_score if last else 0.0
    # The digests take their scores from the band of the raw ones: stay inside it.
    facts = [h for h in ctx.all_hits if _is_fact(h)]
    raws = [h.score_components.get("rank_score_raw", h.rank_score) for h in facts]
    added: list[_MemorySearchHit] = []
    for f in found:
        old, key = f.match.hit, record_row_key(f.row)
        held = pooled.get(key, [])
        if any(h.matched_via_superseded for h in held):
            continue
        copies = held or [_seated(f, home)]
        # One user's replaced fact speaks only for a fact of that user.
        if any(not speaks_for(h, old) or tag_demoted(input, h) for h in copies):
            continue
        if not held:
            hit = copies[0]
            score = math.nextafter(score, -math.inf) if last else hit.similarity
            hit.rank_score = score
            raw = min(raws, default=score)
            hit.score_components |= {"rank_score": score, "rank_score_raw": raw}
            added.append(hit)
        for hit in copies:
            own = hit.similarity if held else None
            hit._superseded_match = SupersededMatch(hit_row_key(old, home), own)
            if old.similarity > hit.similarity:
                hit.similarity, hit.distance = old.similarity, old.distance
            hit.matched_via_superseded = old.memory_key
            hit._superseded_names = f.match.names
        pooled[key] = copies
    ctx.all_hits += added
    return added


def cap_promoted(ctx: SearchContext, added: list[_MemorySearchHit]) -> None:
    """Keep the best `PROMOTED_MAX` of the `added` facts the trims left in the pool."""
    ids = {id(h) for h in added}
    left = sorted((h for h in ctx.all_hits if id(h) in ids), key=_rank, reverse=True)
    if over := {id(h) for h in left[PROMOTED_MAX:]}:
        ctx.all_hits = [h for h in ctx.all_hits if id(h) not in over]


async def recheck_promoted(input: MemorySearchInput, hits: Sequence[_MemorySearchHit]) -> None:
    """Withhold from the hits of a parked page what came from a replaced row this reader may
    not read: its key, and the similarity it lent. Another reader's search can have parked
    the page, and the hit's own identity says nothing of the row it was found through. A
    match that is not confirmed, by a failed read too, is withheld."""
    import server.memory.store as memory_repo

    promoted = [h for h in hits if h.matched_via_superseded]
    if not promoted:
        return
    readable: set[RowKey] = set()
    try:
        links = await memory_repo.superseded_successors(
            input.org,
            [h._superseded_match.row for h in promoted if h._superseded_match],
            scope=request_scope(),
        )
        readable = {record_row_key(r) for r in links}
    except Exception as e:  # noqa: BLE001 — a match left unread is withheld, the page is served
        degradations.partial("memory.search", "successors_unread", e)
        log.warning("memory.search: the match of a parked hit was not read: %s", e)
    for h in promoted:
        match = h._superseded_match
        if match and match.row in readable:
            continue
        h.matched_via_superseded = h._superseded_match = None
        h.similarity = (match and match.similarity) or 0.0
        h.distance = 1.0 - h.similarity
        h.below_threshold = True if match is None or match.weak else None
        if match is None or match.similarity is None:
            # Brought by the match alone: in an empty pool its rank is the match's too.
            h.rank_score, h.score_components = 0.0, {}


async def promote_successors(ctx: SearchContext) -> list[_MemorySearchHit]:
    """Bring to the pool the live facts whose replaced versions use a name of the query that
    no fact of the pool mentions, and return the ones the pool did not hold. A row the
    caller excludes or the body filter drops answers for no name. A query with no such name
    costs no statement. A failed read leaves the pool as it was and says so in `degraded`."""
    input = ctx.input
    if not _asked(input):
        return []
    excluded = set(input.exclude_keys)
    served = [h for h in ctx.all_hits if h.memory_key not in excluded]
    asked = unmentioned(input.query, _apply_min_body_chars(served, input))
    if not asked:
        return []
    try:
        matches = await _matches(ctx, asked)
        found = await _current(ctx, matches) if matches else []
    except Exception as e:  # noqa: BLE001 — the pool answers without the promoted facts
        degradations.partial("memory.search", "successors_unread", e)
        log.warning("memory.search: the read of replaced facts by name failed: %s", e)
        return []
    ctx.actual_work["successors_promoted"] = 0  # counted once the page is cut
    return _join(ctx, found)

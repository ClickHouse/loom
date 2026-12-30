"""Fill mirror leg pools after admission, retaining no denied chunk text."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from collections.abc import Set as AbstractSet
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from typing import Any

from server.core import ch_params, per_item_scope, pg, request_work
from server.core.ch import query_tag, sequential_reads, set_query_tag
from server.core.datetimes import parse_iso_dt
from server.core.diagnostics import private_work
from server.core.error_summary import error_summary
from server.core.vectors.index import access_sets
from server.knowledge.app import coverage_tally
from server.knowledge.app.search import (
    HybridSearchQuery,
    _common_where,
    filtered,
    literal_dropped,
    rewrite_dropped,
    rewrite_query,
)
from server.knowledge.app.source_access import Admitted, ReadPlan
from server.knowledge.domain.search_order import copy_position
from server.knowledge.domain.vector_index import CANDIDATE_SPARE_KEYS
from server.knowledge.store import source_candidates as store
from server.knowledge.store import vector_copy as copy_repo
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# The legs whose failed discovery drops their own pool alone, and how each records it.
_ADDITIVE: dict[store.Leg, Callable[[], None]] = {
    "literal": literal_dropped,
    "rewrite": rewrite_dropped,
}


@dataclass(frozen=True)
class Hydrated:
    admitted: Admitted
    row: dict[str, Any]


def served_family(item: Admitted) -> tuple[str, str]:
    """The document an admitted copy is served as: the namespace that reads it and the
    copy's address without its source suffix, so the copies of one item count once."""
    return item.namespace, item.candidate["source_uri"].rsplit("#", 1)[0]


def _stored(item: Admitted) -> tuple[str, str]:
    """The copy's own address: its mirror and its source URI."""
    return item.candidate["namespace"], item.candidate["source_uri"]


def _chunk(item: Admitted) -> tuple[str, str, int]:
    """The chunk a copy holds, under the address it is served at, which the copies of
    one item in several sources share."""
    return *served_family(item), int(item.candidate["chunk_idx"])


async def collect_leg(
    plan: ReadPlan,
    query: HybridSearchQuery,
    leg: store.Leg,
    *,
    limit: int,
    ordinary: set[tuple[str, str]] | None = None,
    filled: dict[store.Leg, Admitted] | None = None,
    written_after: datetime | None = None,
) -> list[Admitted]:
    """Close one ranked discovery stream when its admitted pool fills or it ends
    (`_first_admitted`). The pool fills at `limit` chunks, and keeps each source's copy of
    a chunk in the stream's order: `discover` serves the first one its source admits. A
    pool that fills names its last copy in `filled`: the stream was closed there, so
    copies may follow it. `written_after` keeps the recent leg's copies written in that
    time's second or after (`recent_statement`), for whether a listing changed since it
    was read.

    With a tally open, the leg also counts the copies of the sources whose listing is
    past the bound (`ReadPlan.stale_sources`) from a statement of its own, closed at
    `limit` rows (`_count_stale`): the stream never reads them.

    A failed statement leaves every mirror unread, except the literal and rewrite legs':
    each is additive, so its failure drops its own pool and the other legs still serve,
    as on the ordinary scan (`search.literal_scan`, `search.rewrite_search`)."""
    sources = _asked(plan.discovery_sources, query)
    stale = _asked(plan.stale_sources, query) if coverage_tally.counting() else {}
    if not (sources or stale) or limit <= 0:
        return []
    set_query_tag("knowledge.mirror.search")
    out: list[Admitted] = []
    try:
        with sequential_reads(), private_work():
            if sources:
                # A copy past its source's recheck age is asked about once the stream is
                # closed and the copy kept (`recheck`): the open stream holds one of the
                # process's stream slots.
                out = await _first_admitted(
                    plan,
                    query,
                    leg,
                    sources,
                    partial(plan.check, live=False),
                    limit=limit,
                    ordinary=ordinary,
                    written_after=written_after,
                    each_source=True,
                )
            if stale:
                after = query.after if leg == "recent" else None
                await _count_stale(plan, query, leg, stale, limit=limit, after=after)
    except Exception:  # noqa: BLE001 — a discovery failure invalidates every mirror leg
        if leg in _ADDITIVE:
            # An additive leg: it drops alone, named without its error as `mirror_unread`
            # is, since the read spans copies the caller may not see.
            _ADDITIVE[leg]()
            return []
        degradations.partial("knowledge", "mirror_unread")
        plan.failed = plan.unread = True
        request_work.mark_mirrored()
    if plan.failed or plan.unread:
        return []
    if filled is not None and len({_chunk(item) for item in out}) >= limit:
        filled[leg] = out[-1]
    return out


def _asked(
    sources: dict[tuple[str, str], str], query: HybridSearchQuery
) -> dict[tuple[str, str], str]:
    """The `(mirror, source id)` entries of `sources` registered on a namespace `query` reads."""
    return {key: original for key, original in sources.items() if original in query.namespaces}


async def _statement(
    plan: ReadPlan,
    query: HybridSearchQuery,
    leg: store.Leg,
    sources: dict[tuple[str, str], str],
    *,
    after: tuple[datetime, str, str, int] | None,
    limit: int | None = None,
    written_after: datetime | None = None,
) -> tuple[str, dict[str, Any]]:
    """The discovery statement of `leg` over the copies of `sources` in their mirrors,
    ended at `limit` rows when one is given, of copies written in the second of
    `written_after` or after when one is given. The literal leg's keeps the copies
    holding one of the query's literal terms; the rewrite leg's ranks by the query's
    rewrite vector and measures each copy from the query too (`search.rewrite_query`), so
    discovery and both counts rank that leg alike."""
    # served: hidden_text.served
    mirrors = tuple(sorted({ns for ns, _sid in sources}))
    # A mirror copy of a source assigned to a worker subject is judged by its own list's
    # age (`ReadPlan.current`), so this read takes the scope without the copy stamp check
    # of `search._where`.
    leg_query = replace(
        rewrite_query(query) if leg == "rewrite" else query,
        namespaces=mirrors,
        literal_leg=leg == "literal",
    )
    where, params = await _common_where(leg_query)
    where.append("hasAny(tags, {source_tags:Array(String)})")
    params.update(
        source_tags=sorted({"source-id:" + sid for _ns, sid in sources}),
        toks=query.tokens,
        keys=query.keys,
    )
    coarse = None if pg.enabled() else plan.discovery_keys()
    return store.statement(
        where,
        params,
        leg=leg,
        access_keys=coarse,
        observed_tags=plan.discovery_tags(),
        after=after,
        limit=limit,
        list_all=query.list_all,
        written_after=written_after,
        measured_from=leg_query.measured_from,
    )


async def _first_admitted(
    plan: ReadPlan,
    query: HybridSearchQuery,
    leg: store.Leg,
    sources: dict[tuple[str, str], str],
    check: Callable[..., Awaitable[list[Admitted]]],
    *,
    limit: int,
    ordinary: set[tuple[str, str]] | None,
    written_after: datetime | None = None,
    each_source: bool = False,
) -> list[Admitted]:
    """The first `limit` copies of `sources` that `leg` ranks, each chunk once, that
    `check` admits and search would show (`ReadPlan.discoverable`), 64 chunks a check. A
    semantic leg reads the key ranges of the reader's access sets first, in rounds
    (`_ranged`); unless they fill the pool or read every row of the ranges, it then reads
    the whole mirrors from one statement, closed once the copies are found or it ends,
    without the rows the rounds read. Every other leg reads that statement alone. With
    `each_source`, each source's copy of those chunks, the copies of one chunk counted
    once toward `limit`. The bound falls after the check, so a copy the reader cannot
    open takes no place in it. A copy of a document the ordinary scan ranked
    (`ordinary`) is left out, and on a later page of a search ordered by date
    (`query.after`) a copy counts only when the date and the address it is served under
    sort after the position (`search_order.copy_position`): a copy at the position's
    own address and second is left out whatever its version, as one answered or
    shadowed there. `written_after` keeps the copies written in that time's second or
    after."""
    after = query.after if leg == "recent" else None
    ordinary = ordinary or set()
    out: list[Admitted] = []
    chunks: set[tuple[str, str, int]] = set()  # the chunks in `out`
    copies: set[tuple[str, str, int]] = set()  # and the copies of them it holds

    async def take(batch: list[dict[str, Any]]) -> None:
        for item in await check(batch, chunks=True):
            if not plan.discoverable(item):
                continue  # a fetch by address still serves it
            family, key = served_family(item), _chunk(item)
            if after is not None:
                dated_at = parse_iso_dt(item.candidate.get("dated_at"))
                if copy_position(dated_at, *family) >= after:
                    continue  # answered on an earlier page, under its original address
            copy = (*_stored(item), key[2]) if each_source else key
            if family not in ordinary and copy not in copies:
                copies.add(copy)
                chunks.add(key)
                out.append(item)
                if len(chunks) >= limit:
                    break

    async def drain(
        rows: AsyncIterator[dict[str, Any]], read: AbstractSet[store.VersionKey] = frozenset()
    ) -> bool:
        """`take` the copies of `rows` 64 at a time, but those `read` holds, until the
        pool fills or a check fails; whether it did."""
        batch = []
        async for row in rows:
            if store.version_key(row) in read:
                continue
            batch.append(row)
            if len(batch) == 64:
                await take(batch)
                batch = []
                if len(chunks) >= limit or plan.failed or plan.unread:
                    return True  # a failed check admits nothing more
        if batch and len(chunks) < limit:
            await take(batch)
        return len(chunks) >= limit or plan.failed or plan.unread

    ranged = None
    if written_after is None:  # a read of the copies written since a time reads them whole
        ranged = await _ranged(plan, query, leg, sources, limit=limit)
    if ranged is not None:
        async with aclosing(ranged.rows()) as rows:
            if await drain(rows) or not ranged.short:
                return out
    # Open and consume in this coroutine: acquiring all streams first can deadlock when
    # selected legs exceed the available stream slots.
    statement = await _statement(
        plan, query, leg, sources, after=after, written_after=written_after
    )
    async with store.candidates(*statement) as stream:
        await drain(stream, ranged.seen if ranged is not None else frozenset())
    return out


@dataclass
class _Ranged:
    """A semantic leg's read of its mirrors' coded copies over the reader's access-set
    key ranges (`access_sets.reader_sets`), codes first: rounds of the nearest copy rows,
    `count` first, then four times as many up to `ceiling`, each round's new rows read at
    their keys for their revisions under the leg's scope, 64 at a time, before the check.
    A round of fewer rows than it asked for read every row of the ranges. The rounds end
    `short` at a round at the ceiling that filled, and at a read that fails: the leg then
    reads the whole mirrors, but the copies `seen` here, those whose revisions were
    read."""

    plan: ReadPlan
    query: HybridSearchQuery
    sources: dict[tuple[str, str], str]
    # The (mirror, set id) key ranges (`access_sets.range_pairs`).
    pairs: list[tuple[str, int]]
    count: int
    # `vector_index_candidate_ceiling` as the leg read it, at least `count`.
    ceiling: int
    seen: set[store.VersionKey] = field(default_factory=set)
    short: bool = False

    async def rows(self) -> AsyncGenerator[dict[str, Any]]:
        mirrors = tuple(sorted({ns for ns, _set in self.pairs}))
        where, params = await _common_where(replace(self.query, namespaces=mirrors), copy=True)
        source_ids = sorted({sid for _ns, sid in self.sources})
        count = self.count
        while True:
            with query_tag("knowledge.mirror.search_sets"):
                found = await self._read(
                    copy_repo.set_candidates(
                        where, params, ranges=self.pairs, source_ids=source_ids, count=count
                    )
                )
            if found is None:
                return
            # A copy row mid-move sits in two sets, and so in two of the ranges.
            new: dict[store.VersionKey, dict[str, Any]] = {}
            for r in found:
                if (key := store.version_key(r)) not in self.seen:
                    new.setdefault(key, r)
            keys = list(new)
            for start in range(0, len(keys), store.KEYED_BATCH):
                part = keys[start : start + store.KEYED_BATCH]
                revisions = await self._read(
                    store.revisions(self.plan.org, self.query.embedding_model, part)
                )
                if revisions is None:
                    return
                self.seen.update(part)
                for key in part:
                    if (revision := revisions.get(key)) is not None:
                        yield {**new[key], "revision": revision, "lexical": 0.0, "matched": []}
            if len(found) < count:
                return
            if count >= self.ceiling:
                self.short = True
                return
            count = min(count * 4, self.ceiling)

    async def _read[T](self, read: Awaitable[T]) -> T | None:
        """`read`'s answer; None, the rounds ended `short`, when it fails."""
        try:
            return await read
        except Exception as e:  # noqa: BLE001 — a failed round reads the whole mirror, never fails the leg
            log.warning("mirror search: access-set ranges unread: %s", error_summary(e))
            self.short = True
            return None


async def _ranged(
    plan: ReadPlan,
    query: HybridSearchQuery,
    leg: store.Leg,
    sources: dict[tuple[str, str], str],
    *,
    limit: int,
) -> _Ranged | None:
    """The read of the reader's access-set key ranges of the mirrors of `sources`, for a
    semantic leg with no filter but its sources, outside the Postgres authority, whose
    access lists ClickHouse does not hold; None for the whole mirrors with the row check
    (`_statement`), the exact scan, which every other leg reads too. So does a request
    for the exact scan (`brute_force`), and a page that needs more candidates than
    `vector_index_candidate_ceiling`, which the scan ranks in every namespace; a leg one
    of whose mirrors the ranges cover past the cut (`SetRanges.fallback`), so the leg
    keeps one distance order; one whose ranges one form field cannot carry
    (`ch_params.fits`), which no narrow read binds; and one whose sets could not be
    read: the whole mirror is always a correct read."""
    count = max(limit + CANDIDATE_SPARE_KEYS, 64)
    ceiling = settings.vector_index_candidate_ceiling
    if (
        leg != "semantic"
        or pg.enabled()
        or query.brute_force
        or query.include_hidden
        or filtered(query)
        or count > ceiling
    ):
        return None
    mirrors = sorted({ns for ns, _sid in sources})
    try:
        ranges = await access_sets.reader_sets(plan.org, mirrors, plan.discovery_keys())
    except Exception as e:  # noqa: BLE001 — unread sets read the whole mirror, never fail the leg
        log.warning("mirror search: access sets unread: %s", error_summary(e))
        return None
    pairs = access_sets.range_pairs(ranges)
    if any(r.fallback for r in ranges.values()) or not ch_params.fits(pairs):
        return None
    return _Ranged(plan, query, sources, pairs, count=count, ceiling=ceiling)


async def _count_stale(
    plan: ReadPlan,
    query: HybridSearchQuery,
    leg: store.Leg,
    stale: dict[tuple[str, str], str],
    *,
    limit: int,
    after: tuple[datetime, str, str, int] | None,
) -> None:
    """Count the copies of `stale` that `leg` ranks first, at most `limit` rows, whose
    access list admits the reader (`ReadPlan.count_stale`). The statement ends at
    `limit` rows, so a source that stopped syncing costs one bounded read however many
    copies it holds, and its copies never crowd the stream of the sources served."""
    sql, params = await _statement(plan, query, leg, stale, after=after, limit=limit)
    async with store.candidates(sql, params) as stream:
        rows = [row async for row in stream]
    for start in range(0, len(rows), 64):
        await plan.count_stale(rows[start : start + 64], chunks=True)


async def count_left_out(
    plan: ReadPlan,
    query: HybridSearchQuery,
    *,
    legs: tuple[store.Leg, ...],
    ordinary: set[tuple[str, str]] | None = None,
) -> None:
    """Count the copies the request's per-item scope leaves out of a search
    (`ReadPlan.left_out_sources`) as a pass that served them gathers them
    (`collect_leg`): on each of `legs`, the first `query.top_k` its statement ranks that
    the reader's per-item check admits and search would show
    (`ReadPlan.check_left_out`), of no document in `ordinary`, the families of the
    ordinary heads such a pass reads beside them (`LegPools.serving`). The bound falls
    after the check, so the count reads the same whether or not a copy the reader cannot
    open ranks above one it can. The legs read at once, as `discover` reads them, and the
    count is taken before the page is cut. It reads no copy's row, so a pass that decides
    by the copies it found (a private-first search, a wider width) can gather another
    number. A failed read names no count, and fails only a plan that serves no copy: a
    clamped plan keeps serving the copies of the collections its limits admit
    (`discovery_sources`), each checked by the served pass's own reads."""
    left_out = _asked(plan.left_out_sources, query)
    if not left_out or query.top_k <= 0 or plan.failed:
        return
    try:
        # Runs in the search's own task: the tag ends with the count.
        with query_tag("knowledge.mirror.count_left_out"), sequential_reads(), private_work():
            async with asyncio.TaskGroup() as group:
                reads = [
                    group.create_task(
                        _first_admitted(
                            plan,
                            query,
                            leg,
                            left_out,
                            plan.check_left_out,
                            limit=query.top_k,
                            ordinary=ordinary,
                        )
                    )
                    for leg in legs
                ]
            pools = [read.result() for read in reads]
    except Exception:  # noqa: BLE001 — a failed count names no number and costs the search no copy
        if not plan.discovery_sources:
            plan.failed = True  # it serves nothing, and counts no more
        per_item_scope.note_uncounted()
        return
    per_item_scope.note_left_out(
        per_item_scope.left_out_key(item.candidate["namespace"], item.candidate["source_uri"])
        for pool in pools
        for item in pool
    )


async def discover(
    plan: ReadPlan,
    query: HybridSearchQuery,
    *,
    legs: tuple[store.Leg, ...],
    limit: int,
    ordinary: set[tuple[str, str]] | None = None,
    filled: dict[store.Leg, Admitted] | None = None,
) -> dict[store.Leg, list[Admitted]]:
    """Select all discovery queries from the request, independently of hidden matches.
    Each leg's pool holds one copy of each chunk (`_served`)."""
    pools = await asyncio.gather(
        *(
            collect_leg(plan, query, leg, limit=limit, ordinary=ordinary, filled=filled)
            for leg in legs
        )
    )
    if plan.failed or plan.unread:
        return {}
    checked = await recheck(plan, dict(zip(legs, pools, strict=True)), discovery=True, live=False)
    return await _served(plan, checked)


async def _served(
    plan: ReadPlan, pools: dict[store.Leg, list[Admitted]]
) -> dict[store.Leg, list[Admitted]]:
    """Each leg's pool with one copy of each chunk: of the copies several sources hold,
    the first in the leg's order that its source admits now (`ReadPlan.confirm`), as a
    fetch serves the item from a copy its source admits. A leg's next copy of a chunk is
    asked about only once the source of the one before it dropped it, so no source is
    asked about a copy the search would not serve."""
    chains: dict[tuple[store.Leg, tuple[str, str, int]], list[Admitted]] = {}
    for leg, pool in pools.items():
        for item in pool:
            chains.setdefault((leg, _chunk(item)), []).append(item)
    served: dict[tuple[store.Leg, tuple[str, str, int]], Admitted] = {}
    for depth in range(max(map(len, chains.values()), default=0)):
        asked = {
            key: chain[depth]
            for key, chain in chains.items()
            if key not in served and depth < len(chain)
        }
        kept = {_stored(item) for item in await plan.confirm(list(asked.values()))}
        served |= {key: item for key, item in asked.items() if _stored(item) in kept}
    if plan.failed or plan.unread:
        return {}
    return {
        leg: [item for item in pool if served.get((leg, _chunk(item))) is item]
        for leg, pool in pools.items()
    }


async def hydrate(
    plan: ReadPlan,
    pools: dict[store.Leg, list[Admitted]],
    *,
    model: str,
    discovery: bool,
    embedded_only: bool = True,
    live: bool = True,
) -> dict[store.Leg, list[Hydrated]]:
    """Keep text private until its exact key passes the post-fetch permission check;
    `discovery` and `live` as `recheck` takes them."""
    if plan.failed or plan.unread:
        return {}
    set_query_tag("knowledge.mirror.hydrate")
    try:
        with private_work(), sequential_reads():
            checked = await recheck(plan, pools, discovery=discovery, live=live)
            keys = list(
                dict.fromkeys(
                    store.chunk_key(item.candidate) for pool in checked.values() for item in pool
                )
            )
            rows = {}
            for start in range(0, len(keys), 64):
                batch = keys[start : start + 64]
                wanted = set(batch)
                for row in await store.chunks(plan.org, model, batch, embedded_only=embedded_only):
                    key = store.chunk_key(row)
                    # MergeTree retries can leave physical duplicates. Ambiguous
                    # hydration discards the leg rather than picking one payload.
                    if key not in wanted or key in rows:
                        raise ValueError("ambiguous hydrated chunk")
                    rows[key] = row
            checked = await recheck(plan, checked, discovery=discovery, live=live)
            return {
                leg: [
                    Hydrated(item, rows[store.chunk_key(item.candidate)])
                    for item in pool
                    if store.chunk_key(item.candidate) in rows
                ]
                for leg, pool in checked.items()
            }
    except Exception:  # noqa: BLE001 — conditional hydration must not expose partial mirror results
        plan.failed = True
        return {}


async def recheck(
    plan: ReadPlan, pools: dict[store.Leg, list[Admitted]], *, discovery: bool, live: bool = True
) -> dict[store.Leg, list[Admitted]]:
    """Re-read retained permissions before content use, keeping each leg's own scores.
    `discovery` for a search, which also drops a copy search leaves out (`discoverable`),
    as `collect_leg` does; a read by address keeps it. With `live`, the sources of the
    copies kept are asked then about those past their recheck age (`ReadPlan.confirm`),
    in one call outside the batches' lock. A search asks in `discover`, about each leg's
    pool before fusion cuts it to the page and about no copy it leaves out, and its later
    rechecks ask again about none. A read that holds a stream passes False and asks once
    the stream is closed."""
    set_query_tag("knowledge.mirror.recheck")
    unique = {
        store.chunk_key(item.candidate): item.candidate for pool in pools.values() for item in pool
    }
    candidates = list(unique.values())
    admitted = {}
    for start in range(0, len(candidates), 64):
        checked = await plan.check(candidates[start : start + 64], chunks=True, live=False)
        admitted.update({store.chunk_key(item.candidate): item for item in checked})
    if plan.failed or plan.unread:
        return {}
    # A listing or group snapshot may expire, or a source turn `discover_org_wide` off,
    # while another batch is rechecked.
    kept = [
        item
        for item in admitted.values()
        if plan.current(item) and (not discovery or plan.discoverable(item))
    ]
    if live:
        kept = await plan.confirm(kept)
        if plan.failed:
            return {}
    admitted = {store.chunk_key(item.candidate): item for item in kept}
    return {
        leg: [
            replace(
                admitted[store.chunk_key(item.candidate)],
                namespace=item.namespace,
                candidate=item.candidate,
            )
            for item in pool
            if store.chunk_key(item.candidate) in admitted
        ]
        for leg, pool in pools.items()
    }

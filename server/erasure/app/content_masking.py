"""The hourly masking pass on content shards
(docs/architecture/content-shards.md#the-masking-pass). Postgres mode only: a shard is
reached through the content directory, which only the Postgres authority has, and
ClickHouse-only and Loom Lite never import this module.

Each run of a shard, on its writer service:

1. reads every namespace's `placement` row: an `active` one whose directory row names it
   is masked from its watermark, and a `dropping` one no directory row names any more (its
   erasure gave the name a fresh id) is dropped whole. A namespace with an active legal
   hold is left as it is, as the erasure steps refuse one;
2. stages, in one insert into `pass_sets` under its run number, the versions whose head
   rows were inserted since each namespace's watermark and up to the recount's settle time
   ago, by their newest head; the headless versions of a batch that never reached its head
   insert, once no head insert can land for them; and the dropped namespaces;
3. sends one lightweight delete per table (`census.CONTENT_MASKS`, and every table for a
   dropped namespace), each reading the run's keys by kind; then, under the writer leases
   of the namespaces of the deleted versions it staged, one per table that takes them, but
   a deleted version a restore made live again since (`_deleted`);
4. once every delete has returned, deletes each dropped namespace's batch logs and lease
   rows and turns its `placement` row `dropped`, drops the run's partition, and only then
   advances the watermarks.

A run cut short advances nothing: the next one stages the same versions again, and the
abandoned run's rows leave with the table's 30-day TTL. While a slice's training mark is
live the namespace's watermark stays; the first run after the mark clears starts from the
watermark the training recorded when it began, if that is earlier, so a version that ended
during the training's re-list loses the code row the re-list wrote for it.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import AsyncExitStack, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from server.core import ch, content_directory, content_placement, rmt_carry
from server.core.content_directory import Entry
from server.core.content_placement import Placed
from server.erasure.store import content_passes as store
from server.erasure.store.content_passes import DELETED, DROPPING, MASKING, TRAINING, Window
from server.knowledge.app import content_erasure, content_writer, vector_training
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
NO_NONCE = UUID(int=0)


@dataclass
class Result:
    shards: int = 0
    namespaces: int = 0
    # Keys staged, and the deletes sent.
    staged: int = 0
    deletes: int = 0
    # Dropped namespaces whose rows left.
    dropped: int = 0
    # Namespaces whose watermark a live training held, those a legal hold kept, and those
    # whose writer leases were not handed over, which keep their deleted versions' rows.
    training: int = 0
    held: int = 0
    unleased: int = 0

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


@dataclass(frozen=True)
class Placements:
    """The namespaces of a shard: the `active` ones a directory row names, those of them an
    active legal hold keeps, and the `dropping` ones no directory row names."""

    active: list[Entry]
    held: set[tuple[int, int]]
    dropped: list[Placed]

    def unheld(self) -> list[Entry]:
        return [e for e in self.active if (e.org_id, e.ns_id) not in self.held]


@dataclass(frozen=True)
class _Masked:
    """An active namespace of the run: its window, and the watermark row a run that
    completes writes, unless a live training holds it (`advance` False)."""

    entry: Entry
    window: Window
    advance: bool
    nonce: UUID


def _ns(at: datetime) -> int:
    """`at` in epoch nanoseconds, the unit of a content version."""
    return (at - EPOCH) // timedelta(microseconds=1) * 1000


def orphan_lag_s() -> float:
    """How long after a version was written a head insert can still land for it: a lease
    holder's batch lands within its lease's TTL past its last renewal and the send bound."""
    return 2 * settings.content_writer_lease_ttl_seconds + rmt_carry.send_bound_s()


@contextmanager
def within() -> Iterator[None]:
    """A statement that ends with the pass; outside a supervised pass, the class
    deadline."""
    left = pass_context.time_left()
    if math.isinf(left):
        yield
        return
    if left <= 0:
        raise TimeoutError("the pass ran out of time")
    with ch.statement_timeout(left):
        yield


async def run(shards: Sequence[int] | None = None) -> Result:
    """One pass over `shards`, every registered content shard by default."""
    result = Result()
    if shards is None:
        shards = sorted((await content_directory.registry()).shards)
    for shard_id in shards:
        pass_context.check_stop()
        try:
            await mask_shard(shard_id, result)
            result.shards += 1
        except Exception as e:  # noqa: BLE001 — one shard's failure must not stop the rest
            log.warning("content masking: shard %d left for the next pass: %s", shard_id, e)
            pass_context.note_failure(e, f"content shard {shard_id}")
    if not result.staged and not result.dropped:
        pass_context.mark_idle()
    return result


async def placements(c: ch.ContentShardClient) -> Placements:
    """The namespaces of the shard behind `c` a pass works on (step 1)."""
    placed = [p for p in await content_placement.every(c) if p.state in ("active", DROPPING)]
    by_org: dict[str, list[Placed]] = defaultdict(list)
    for p in placed:
        by_org[p.org].append(p)
    active: list[Entry] = []
    held: set[tuple[int, int]] = set()
    dropped: list[Placed] = []
    for org, rows in sorted(by_org.items()):
        entries = {e.ns_id: e for e in await content_directory.org_entries(org)}
        dropped += [p for p in rows if p.state == DROPPING and p.ns_id not in entries]
        named = [
            entries[p.ns_id]
            for p in rows
            if p.state == "active" and p.ns_id in entries and entries[p.ns_id].state == "active"
        ]
        kept = await content_erasure.held_namespaces(org, [e.namespace for e in named])
        held |= {(e.org_id, e.ns_id) for e in named if e.namespace in kept}
        active += named
    return Placements(active, held, dropped)


def starts_from(
    marks: dict[tuple[int, int, str], store.Mark], key: tuple[int, int], *, held: bool = False
) -> tuple[datetime, UUID]:
    """Where a masking run of namespace `key` starts, and the nonce its watermark row keeps:
    its watermark, or, unless a live training holds the namespace (`held`), the earlier one
    a training recorded when it began that no run has started from yet, with that training's
    nonce, so no later run goes back again. Unheld, the earliest head time a run of the
    namespace can still stage."""
    own = marks.get((*key, MASKING))
    since, nonce = (own.watermark, own.nonce) if own is not None else (EPOCH, NO_NONCE)
    training = marks.get((*key, TRAINING))
    if not held and training is not None and training.nonce != nonce:
        return min(since, training.watermark), training.nonce
    return since, nonce


async def _window(
    c: ch.ContentShardClient,
    shard_id: int,
    entry: Entry,
    marks: dict[tuple[int, int, str], store.Mark],
    lag_ns: int,
) -> _Masked:
    """`entry`'s window from where its run starts (`starts_from`), which a live training
    mark keeps from advancing."""
    key = (entry.org_id, entry.ns_id)
    training = marks.get((*key, TRAINING))
    live = False
    if training is not None and not training.cleared:
        live = await vector_training.live_training(c, entry, shard_id) is not None
    since, nonce = starts_from(marks, key, held=live)
    window = Window(entry.org_id, entry.ns_id, since, max(0, _ns(since) - lag_ns))
    return _Masked(entry, window, not live, nonce)


async def mask_shard(shard_id: int, result: Result) -> None:
    """One run of shard `shard_id` (steps 1 to 4)."""
    ch.set_query_tag("content_masking")
    c = await content_directory.writer_client(shard_id)
    # Rows below a `dropped` row that a run cut short after its insert left.
    await _forget_below(c, await store.dropped_below(c))
    found = await placements(c)
    result.held += len(found.held)
    marks = await store.marks(c, [MASKING, TRAINING])
    lag_s = orphan_lag_s()
    masked = [await _window(c, shard_id, e, marks, round(lag_s * 1e9)) for e in found.unheld()]
    result.training += sum(not m.advance for m in masked)
    if not masked and not found.dropped:
        return
    result.namespaces += len(masked)
    upto = await store.now(c) - timedelta(seconds=settings.knowledge_content_recount_settle_s)
    run = store.new_run()
    with within():
        await store.stage(
            c,
            run,
            [m.window for m in masked],
            upto=upto,
            orphans_to=max(0, _ns(upto) - round(lag_s * 1e9)),
            orphan_lag_s=lag_s,
            dropping=[(p.org_id, p.ns_id) for p in found.dropped],
        )
        kinds = await store.staged(c, run)
    result.staged += sum(kinds.values())
    dropping = DROPPING in kinds
    for table in store.DROPPED:
        states = [s for s in store.MASKED.get(table, ()) if s in kinds and s != DELETED]
        if not states and not dropping:
            continue
        pass_context.check_stop()
        with within():
            await store.mask(c, table, run, states, dropping)
        result.deletes += 1
    left = await _deleted(c, shard_id, run, masked, result) if DELETED in kinds else set()
    if found.dropped:
        await _finish_drops(c, found.dropped)
        result.dropped += len(found.dropped)
    await store.drop_run(c, run)
    await store.write_marks(
        c,
        [
            store.mark_row(
                m.entry.org_id,
                m.entry.ns_id,
                {"org": m.entry.org, "namespace": m.entry.namespace},
                MASKING,
                max(upto, m.window.since),
                m.nonce,
            )
            for m in masked
            if m.advance and (m.entry.org_id, m.entry.ns_id) not in left
        ],
    )


async def _deleted(
    c: ch.ContentShardClient, shard_id: int, run: int, masked: Sequence[_Masked], result: Result
) -> set[tuple[int, int]]:
    """Step 3's deletes of the run's deleted versions, under the writer leases of their
    namespaces' buckets on the shard, all taken at once and handed back once the deletes
    returned: a restore writes its rows before its head, so with no batch running each
    delete reads the newest head of every version it takes. A namespace whose training is
    live keeps those rows for the run after its mark clears, which stages its window again,
    and one whose leases were not handed over keeps them and its watermark. The namespaces
    whose watermark stays."""
    staged = await store.deleted_in(c, run)
    entries = [m.entry for m in masked if m.advance and (m.entry.org_id, m.entry.ns_id) in staged]
    left: set[tuple[int, int]] = set()
    async with AsyncExitStack() as stack:
        taken = await asyncio.gather(
            *(
                stack.enter_async_context(
                    content_writer.operation_leases(e.org, e.namespace, e.buckets_on(shard_id))
                )
                for e in entries
            ),
            return_exceptions=True,
        )
        for e, t in zip(entries, taken, strict=True):
            if isinstance(t, BaseException):
                log.warning(
                    "content masking: %s/%s keeps its deleted rows: %s", e.org, e.namespace, t
                )
                left.add((e.org_id, e.ns_id))
        held = [(e.org_id, e.ns_id) for e in entries if (e.org_id, e.ns_id) not in left]
        for table in store.RESTORABLE if held else ():
            pass_context.check_stop()
            with within():
                await store.mask(c, table, run, [DELETED], False, among=held)
            result.deletes += 1
    result.unleased += len(left)
    return left


async def _finish_drops(c: ch.ContentShardClient, dropped: Sequence[Placed]) -> None:
    """Each dropped namespace's rows have left the shard: its batch logs, its term
    statistics and its lease rows go, then its `placement` row turns `dropped` one
    generation up with its names cleared, which keeps its ids from being issued again, and
    the rows below it go. Until the `dropped` row is in, a run that failed finds the
    namespace `dropping` again and repeats every step."""
    await store.forget_cell_rows({p.org for p in dropped}, {(p.org_id, p.ns_id) for p in dropped})
    async with content_directory.writing() as w:
        for p in dropped:
            await content_directory.forget_leases(w, p.org_id, p.ns_id)
    await content_placement.insert(
        c,
        [Placed(p.org_id, p.ns_id, p.generation + 1, "dropped", p.cell, "", "") for p in dropped],
    )
    await _forget_below(c, [(p.org_id, p.ns_id) for p in dropped])


async def _forget_below(c: ch.ContentShardClient, pairs: Sequence[tuple[int, int]]) -> None:
    """Delete the `placement` rows below each dropped namespace's `dropped` row."""
    by_org: dict[int, list[int]] = defaultdict(list)
    for org_id, ns_id in pairs:
        by_org[org_id].append(ns_id)
    for org_id, ns_ids in sorted(by_org.items()):
        await store.forget_placements(c, org_id, ns_ids)

"""The hourly masking pass on content shards
(docs/architecture/content-shards.md#the-masking-pass). Postgres mode only: a shard is
reached through the content directory, which only the Postgres authority has, and
ClickHouse-only and Loom Lite never import this module.

Each run of a shard, on its writer service:

1. reads every namespace's `placement` row: an `active` one whose directory row names it
   is masked from its watermark, and so is a move's `draining` source copy, which the
   erasure steps still write to until its drop; a `dropping` one no directory row names any
   more (its erasure gave the name a fresh id), or, on a pooled shard, one of an org being
   deleted (its deletion's content key step set it `dropping`), is dropped whole, and so is
   one a move left on its source, whose directory row places it on another shard, its
   cell's rows kept; an org deletion drops a dedicated shard's database instead. Steps 1 to
   5 read no legal holds: a hold never keeps an erased or withdrawn version, and of a
   superseded or deleted one the run deletes only its index rows;
2. stages, in one insert into `pass_sets` under its run number, the versions whose head
   rows were inserted since each namespace's watermark and up to the recount's settle time
   ago, by their newest head; the headless versions of a batch that never reached its head
   insert, once no head insert can land for them; the deleted versions of a restore that
   did not land, once it no longer can; and the dropped namespaces;
3. takes the members its delete on `vector_codes_org` names out of the org lists' sums,
   while their vectors can still be read (`org_lists.subtract`);
4. sends one lightweight delete per table (`census.CONTENT_MASKS`, and every table for a
   dropped namespace), each reading the run's keys by kind, but a deleted version a
   restore made live again or can still make live (`content_passes._restored`);
5. once every delete has returned, deletes each dropped namespace's restore markers, batch
   logs, org lists' records and lease rows and turns its `placement` row `dropped`; takes
   a namespace's members out of the sums of a model it no longer serves
   (`org_lists.retire`) and adds re-listed members to them (`org_lists.sum_relisted`), as
   a run with nothing to stage does too; hands the run's keys over to the daily step when
   it staged an ended version (`content_passes.hand_over`), whose postings and pairs no
   delete of the run names, or else drops the run's partition, and only then advances the
   watermarks;
6. deletes the originals (`document_blobs`) no namespace of the run needs any more, under
   main's sweep's guards: an upload's once no live version names it, no active legal hold
   of its namespace keeps it, no open ingestion job or unexpired upload needs it and
   `document_blob_min_age_seconds` passed since its last write, and a copy a hold kept once
   the hold is released (`content_originals`, which reads the holds and Postgres for these
   alone).

The daily step (`mask_postings`) deletes the postings and pairs of the handed runs' ended
versions (`census.CONTENT_DAILY_MASKS`) a page of keys at a time, and drops a page's runs'
partitions once both its deletes returned. The compaction pass runs it first on each shard,
so its rewrite takes what it deleted; with `erasure_reclaim_enabled` off, when no compaction
pass runs, this pass runs it on a shard after the shard's run once a
`content_compaction_interval_hours` passed since its last. A step that fails leaves the page
it failed on and those after it to the next one, which resumes there, and the shard's run
is not failed for it. The 30-day TTL of `pass_sets` takes a handed run a step never reads,
so a step whose keys have waited for that TTL less the interval and two days, and at least a
day past the interval, first stages every ended version on the shard again from its heads,
one namespace at a time in a run it hands over to itself, and again each time that long
passes with no step gone through (`restage_after`); a restage cut short goes on at the next
step from the namespaces it has not staged. A shard whose keys have waited for the interval
plus a day is late: its bound no longer holds, `loom doctor` fails it (`findings`), and a
pass whose step fails on it names it in its `late` shards.

With reclaim off the pass deletes, just before a shard's daily step, the shard's hold waits
finished more than `DONE_KEPT_DAYS` ago, the compaction pass's step 5, so an erased user's
id leaves a finished wait whether or not reclaim is on.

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
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID

from server.core import ch, content_directory, content_placement, org_registry, rmt_carry
from server.core.content_directory import Entry
from server.core.content_placement import Placed
from server.erasure.app.hold_waits import DONE_KEPT_DAYS
from server.erasure.store import content_passes as store
from server.erasure.store import org_deletions
from server.erasure.store.content_passes import (
    COMPACTION,
    DROPPING,
    EVIDENCE,
    MASKING,
    POSTINGS,
    RESTAGED,
    RETIRED_DELETED,
    RETIRED_SUPERSEDED,
    TRAINING,
    Window,
)
from server.knowledge.app import content_holds, content_originals, org_lists, vector_training
from server.knowledge.domain.org_lists import SummedVersion
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
NO_NONCE = UUID(int=0)
FAIL: Final = "FAIL"  # the grade of a late shard, a doctor finding
WARN: Final = "WARN"  # the grade of a shard that did not answer
_PROBE_S: Final = 10.0  # not a setting: a bound on one diagnostic read, not on serving
# Every shard table a namespace leaves when it is dropped, its `placement` row aside, and
# those whose delete writes a patch part.
DROPPED_TABLES = store.DROPPED
PATCHED_TABLES = store.PATCHED


@dataclass
class Result:
    shards: int = 0
    namespaces: int = 0
    # Keys staged, and the deletes sent.
    staged: int = 0
    deletes: int = 0
    # Dropped namespaces whose rows left.
    dropped: int = 0
    # Namespaces whose watermark a live training held.
    training: int = 0
    # Versions taken out of the org lists' sums, those the deletes take and those of a
    # model their namespace no longer serves, and ranges of re-listed members added.
    subtracted: int = 0
    retired: int = 0
    summed: int = 0
    # Handed runs whose postings and pairs the daily step deleted, and finished hold waits
    # deleted with it while reclaim is off.
    daily_runs: int = 0
    waits: int = 0
    # Originals no namespace of a run needs any more, which step 6's deletes named.
    originals: int = 0
    # The shards whose daily step failed once their keys had waited for it past the
    # compaction interval plus a day (`late_after`).
    late: list[int] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Placements:
    """The namespaces of a shard: the `active` ones a directory row names, a move's
    `draining` source copies among them, the `dropping` ones no directory row names or, on
    a pooled shard, of an org being deleted, and the `dropping` source copies of moves,
    whose namespace serves from another shard (`moved`)."""

    active: list[Entry]
    dropped: list[Placed]
    moved: list[Placed] = field(default_factory=list)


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
    """How long after a version was written, or a restore's marker inserted, a head insert
    can still land for it: a lease holder's batch lands within its lease's TTL past its last
    renewal and the send bound."""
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
    """One pass over `shards`, every content shard no restore replaced by default."""
    result = Result()
    if shards is None:
        shards = await content_directory.serving_shards()
    for shard_id in shards:
        pass_context.check_stop()
        try:
            await mask_shard(shard_id, result)
            result.shards += 1
        except Exception as e:  # noqa: BLE001 — one shard's failure must not stop the rest
            log.warning("content masking: shard %d left for the next pass: %s", shard_id, e)
            pass_context.note_failure(e, f"content shard {shard_id}")
        # With reclaim on, the compaction pass runs the daily step before its rewrite.
        if not settings.erasure_reclaim_enabled:
            await _daily_step(shard_id, result)
    if not result.staged and not result.dropped and not result.daily_runs and not result.waits:
        pass_context.mark_idle()
    return result


async def placements(
    c: ch.ContentShardClient, shard_id: int, *, pooled: bool = False
) -> Placements:
    """The namespaces of shard `shard_id`, behind `c`, a pass works on (step 1), on a
    `pooled` one the `dropping` namespaces of the orgs being deleted among those it drops. A
    move's source copy is taken on the shard alone: its directory row places it elsewhere. An
    org a move between cells fences is left to the cell that serves it after the flip: both
    cells reach the shard, and only one masks it. While the cell gate is shut, when this
    process's listing may be older than such a fence, every org is left."""
    worked = ("active", DROPPING, "draining")
    placed = [p for p in await content_placement.every(c) if p.state in worked]
    by_org: dict[str, list[Placed]] = defaultdict(list)
    for p in placed:
        by_org[p.org].append(p)
    deleting = set()
    if pooled and (ending := sorted({p.org for p in placed if p.state == DROPPING})):
        deleting = set(await org_deletions.retired_orgs(ending))
    active: list[Entry] = []
    dropped: list[Placed] = []
    moved: list[Placed] = []
    for org, rows in sorted(by_org.items()):
        if org_registry.gate_shut() or org_registry.fenced(org):
            continue
        entries = {e.ns_id: e for e in await content_directory.org_entries(org)}
        here = {ns_id for ns_id, e in entries.items() if shard_id in _shards_of(e)}
        dropped += [
            p for p in rows if p.state == DROPPING and (p.ns_id not in entries or org in deleting)
        ]
        moved += [
            p
            for p in rows
            if p.state == DROPPING
            and p.ns_id in entries
            and org not in deleting
            and p.ns_id not in here
        ]
        active += [
            entries[p.ns_id]
            for p in rows
            if p.state == "active" and p.ns_id in entries and entries[p.ns_id].state == "active"
        ]
        active += [
            _source_copy(entries[p.ns_id], shard_id)
            for p in rows
            if p.state == "draining" and p.ns_id in entries and p.ns_id not in here
        ]
    return Placements(active, dropped, moved)


def _shards_of(entry: Entry) -> set[int]:
    """The shards `entry`'s row places it on or moves it to."""
    return {r.shard for r in (*entry.shards, *entry.target)}


def _source_copy(entry: Entry, shard_id: int) -> Entry:
    """`entry` as a move's source copy on shard `shard_id`: every writer bucket there."""
    return replace(entry, shards=content_directory.one_entry(shard_id, entry.writer_buckets))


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
    """One run of shard `shard_id` (steps 1 to 6)."""
    ch.set_query_tag("content_masking")
    c = await content_directory.writer_client(shard_id)
    # Rows below a `dropped` row that a run cut short after its insert left.
    await _forget_below(c, await store.dropped_below(c))
    shard = await content_directory.get_shard(shard_id)
    found = await placements(c, shard_id, pooled=shard.kind == "pooled")
    gone = [*found.dropped, *found.moved]
    marks = await store.marks(c, [MASKING, TRAINING])
    lag_s = orphan_lag_s()
    masked = [await _window(c, shard_id, e, marks, round(lag_s * 1e9)) for e in found.active]
    result.training += sum(not m.advance for m in masked)
    if not masked and not gone:
        return
    result.namespaces += len(masked)
    now = await store.now(c)
    upto = now - timedelta(seconds=settings.knowledge_content_recount_settle_s)
    # The staging insert takes the markers at or before the cutoff whose restore did not
    # land, and a delete counts only those inserted after it.
    cutoff = store.marker_cutoff(upto, lag_s)
    run = store.new_run()
    with within():
        await store.stage(
            c,
            run,
            [m.window for m in masked],
            upto=upto,
            orphans_to=max(0, _ns(upto) - round(lag_s * 1e9)),
            orphan_lag_s=lag_s,
            cutoff=cutoff,
            dropping=[(p.org_id, p.ns_id) for p in gone],
        )
        kinds = await store.staged(c, run)
    result.staged += sum(kinds.values())
    dropping = DROPPING in kinds
    names = {e.org_id: e.org for e in found.active} | {p.org_id: p.org for p in gone}
    result.subtracted += await _subtract(c, shard_id, run, names, kinds, dropping)
    for table in store.DROPPED:
        states = [s for s in store.MASKED.get(table, ()) if s in kinds]
        if not states and not dropping:
            continue
        pass_context.check_stop()
        with within():
            await store.mask(c, table, run, states, dropping, cutoff=cutoff)
        result.deletes += 1
    if found.dropped:
        await finish_drops(c, shard_id, found.dropped)
    if found.moved:
        # The namespace serves from another shard: its batch logs, term statistics and
        # leases stay, and only its org lists' records of this shard go.
        pairs = {(p.org_id, p.ns_id) for p in found.moved}
        await store.forget_org_lists({p.org for p in found.moved}, shard_id, pairs)
        await finish_drops(c, shard_id, found.moved, cell_rows=False)
    result.dropped += len(gone)
    await _org_lists(c, shard_id, found, result)
    # Only once every delete has returned: the daily step drops a handed run's partition.
    if store.DAILY_STATES & kinds.keys():
        await store.hand_over(c, run)
    else:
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
            if m.advance
        ],
    )
    # Step 6, once the run's work is done: a failure here leaves it in place.
    grace = timedelta(seconds=settings.document_blob_min_age_seconds)
    with within():
        result.originals += await content_originals.sweep(c, [m.entry for m in masked], now - grace)


class LateStep(RuntimeError):
    """A daily step that failed once the shard's keys had waited for it past `late_after`,
    raised from the step's error, whose text it keeps."""


def late_after() -> timedelta:
    """How long the handed keys wait for a daily step before the shard is late: a day past
    the compaction interval, when the compaction bound no longer holds for them."""
    return timedelta(hours=settings.content_compaction_interval_hours, days=1)


def restage_after() -> timedelta:
    """How long the handed keys wait for a daily step, since the last one or since the last
    restage began, before a step stages every ended version on the shard again: the TTL of
    `pass_sets` less the compaction interval and two days, and never less than `late_after`,
    so a step that comes an interval after the last does not restage. A shard whose step is
    tried only once an interval so restages before the TTL takes a key handed since, and
    again before it takes the last restage's run."""
    interval = timedelta(hours=settings.content_compaction_interval_hours)
    return max(store.SETS_KEPT - interval - timedelta(days=2), late_after())


async def mask_postings(c: ch.ContentShardClient, shard_id: int, now: datetime) -> int:
    """The daily step on shard `shard_id` behind `c`, whose clock read `now`: the handed
    runs' keys deleted from each posting table a page at a time (`store.handed_pages`), with
    the restore markers counted from the settle time and the orphan lag before `now`, as a
    run counts them; each page's runs dropped once both its deletes returned, and then the
    shard's `postings` mark written. Returns the runs whose keys it deleted. A delete that
    fails leaves its page and the pages after it, and the next step resumes at that page.

    Once the keys have waited past `restage_after` since the last step or the last restage,
    the step first stages every ended version on the shard again (`_restage`), so the TTL of
    `pass_sets` never takes a key no later run holds. A step that fails once its keys have
    waited past `late_after` raises `LateStep`."""
    marks = await store.marks(c, [POSTINGS, RESTAGED])
    waited = await _waiting_since(c, marks)
    try:
        if waited is not None:
            restaged = marks.get((0, 0, RESTAGED))
            last = waited if restaged is None else max(waited, restaged.watermark)
            if now - last > restage_after():
                log.warning(
                    "content masking: shard %d's handed keys have waited %s for the daily "
                    "step: every ended version on it is staged again",
                    shard_id,
                    now - waited,
                )
                await _restage(c, now)
        with within():
            handed = await store.handed_runs(c)
        upto = now - timedelta(seconds=settings.knowledge_content_recount_settle_s)
        cutoff = store.marker_cutoff(upto, orphan_lag_s())
        for runs, ranged in store.handed_pages(handed):
            if ranged:
                await _delete_by_range(c, runs[0], cutoff)
            else:
                await _delete_page(c, store.HandedPage(tuple(runs)), cutoff)
            for run in runs:
                await store.drop_run(c, run)
        await store.write_marks(c, [store.shard_mark_row(POSTINGS, now)])
        return len(handed)
    except Exception as e:
        if waited is not None and now - waited > late_after():
            raise LateStep(str(e)) from e
        raise


async def _delete_by_range(c: ch.ContentShardClient, run: int, cutoff: datetime) -> None:
    """Delete the keys of run `run`, which has more than a page, one page's key range at a
    time. It starts past the last range a step recorded for the run and records each range
    once both its deletes have returned."""
    after = await store.paged_to(c, run)
    while True:
        with within():
            upto = await store.page_end(c, run, after)
        last = store.LAST_KEY if upto is None else upto
        await _delete_page(c, store.HandedPage((run,), after, last), cutoff)
        if upto is None:
            return
        await store.mark_paged(c, run, upto)
        after = upto


async def _delete_page(c: ch.ContentShardClient, page: store.HandedPage, cutoff: datetime) -> None:
    """One delete per posting table of `page`'s keys, counting the restore markers inserted
    after `cutoff`."""
    for table in store.DAILY_MASKED:
        pass_context.check_stop()
        with within():
            await store.mask_handed(c, table, page, cutoff=cutoff)


async def _restage(c: ch.ContentShardClient, now: datetime) -> None:
    """Every ended version of each `active` or `draining` namespace on the shard behind `c`,
    whose clock read `now`, staged from its heads, whenever they were written, one namespace
    at a time in one run handed over to the daily step, then the shard's `restaged` mark
    written at when the restage began: a version whose handed run the TTL took is found
    again by its newest head, an erasure's `erased` one included, which the compaction pass
    keeps until a step has deleted the version's postings. A batch that never reached its
    head insert has no head to be found by.

    The run records each namespace it has staged, so a restage cut short goes on at the
    next step from the namespaces it has not (`_restage_run`)."""
    run, began, done = await _restage_run(c, now)
    placed = await content_placement.every(c)
    left = {(p.org_id, p.ns_id) for p in placed if p.state in ("active", "draining")} - done
    for org_id, ns_id in sorted(left):
        pass_context.check_stop()
        with within():
            await store.restage(c, run, org_id, ns_id)
        await store.mark_restaged(c, run, org_id, ns_id)
    await store.hand_over(c, run)
    await store.write_marks(c, [store.shard_mark_row(RESTAGED, began)])


async def _restage_run(
    c: ch.ContentShardClient, now: datetime
) -> tuple[int, datetime, set[tuple[int, int]]]:
    """The run a restage at `now` stages in, when that restage began and the namespaces it
    has staged: the newest restage not handed over, if it began within `restage_after`, or
    a new one. An older one is not gone on with, since the TTL could take its first keys
    before a later restage stages them again; its run, never handed over and so read by no
    step, is dropped."""
    found = await store.restaging(c)
    if found is not None:
        run, began = found
        if now - began <= restage_after():
            return run, began, await store.restaged_in(c, run)
        await store.drop_run(c, run)
    run = store.new_run()
    await store.begin_restage(c, run, at=now)
    return run, now, set()


async def last_daily_step(c: ch.ContentShardClient) -> datetime:
    """When the daily step last went through on the shard behind `c`, by the shard's clock:
    its `postings` mark, or the epoch."""
    mark = (await store.marks(c, [POSTINGS])).get((0, 0, POSTINGS))
    return EPOCH if mark is None else mark.watermark


async def _waiting_since(
    c: ch.ContentShardClient, marks: Mapping[tuple[int, int, str], store.Mark]
) -> datetime | None:
    """Since when the handed keys on the shard behind `c` may have waited for a daily step,
    by the shard's clock: its `postings` mark among `marks`, or, before the shard's first
    step, its oldest handed run; None when no key waits for a first step."""
    mark = marks.get((0, 0, POSTINGS))
    return mark.watermark if mark is not None else await store.oldest_handed(c)


async def findings() -> list[tuple[str, str]]:
    """What `loom doctor` reports of the daily step, as (grade, text) pairs: a FAIL for each
    serving shard whose handed keys have waited past `late_after`, and a WARN for the shards
    that did not answer."""
    shards = await content_directory.serving_shards()
    found = await asyncio.gather(*(_waited(s) for s in shards), return_exceptions=True)
    interval = settings.content_compaction_interval_hours
    lines = []
    unread = []
    for shard_id, waited in zip(shards, found, strict=True):
        if isinstance(waited, BaseException):
            log.info("content masking: shard %d's daily step not read: %r", shard_id, waited)
            unread.append(shard_id)
        elif waited is not None and waited > late_after():
            hours = waited / timedelta(hours=1)
            lines.append(
                (
                    FAIL,
                    f"content shard {shard_id}'s handed keys have waited {hours:.1f} h for the "
                    f"daily step, more than the {interval} h compaction interval and a day: the "
                    "postings and pairs of their versions, erased ones included, stay past "
                    "the compaction bound; the content_compaction worker's status names why "
                    "its step fails (content_masking's with LOOM_ERASURE_RECLAIM_ENABLED off)",
                )
            )
    if unread:
        names = ", ".join(str(s) for s in unread)
        lines.append((WARN, f"content shards {names} did not answer: their daily step is unread"))
    return lines


async def _waited(shard_id: int) -> timedelta | None:
    """How long shard `shard_id`'s handed keys have waited for a daily step
    (`_waiting_since`), by its clock, or None when none waits."""
    async with asyncio.timeout(_PROBE_S):
        c = await content_directory.writer_client(shard_id)
        since = await _waiting_since(c, await store.marks(c, [POSTINGS]))
        return None if since is None else await store.now(c) - since


async def _daily_step(shard_id: int, result: Result) -> None:
    """The daily step on shard `shard_id`, once its `postings` mark is a compaction interval
    old (`content_compaction_interval_hours`): as often as the compaction pass runs it,
    after the shard's finished hold waits past `DONE_KEPT_DAYS` are deleted
    (`_forget_waits`). One that fails leaves the handed runs to the next pass."""
    try:
        c = await content_directory.writer_client(shard_id)
        now = await store.now(c)
        interval = timedelta(hours=settings.content_compaction_interval_hours)
        if now - await last_daily_step(c) >= interval:
            await _forget_waits(c, shard_id, now, result)
            result.daily_runs += await mask_postings(c, shard_id, now)
    except Exception as e:  # noqa: BLE001 — one shard's failure must not stop the rest
        if isinstance(e, LateStep):
            result.late.append(shard_id)
        log.warning(
            "content masking: shard %d's daily step left for the next pass: %s", shard_id, e
        )
        pass_context.note_failure(e, f"content shard {shard_id} daily step")


async def _forget_waits(
    c: ch.ContentShardClient, shard_id: int, now: datetime, result: Result
) -> None:
    """The compaction pass's step 5, which runs here while no compaction pass does: every
    row of each `hold_waits` wait on the shard behind `c`, whose clock read `now`, finished
    more than `DONE_KEPT_DAYS` ago, the erased user's id with them. One that fails is left
    to the next daily step and does not stop this one."""
    try:
        before = now - timedelta(days=DONE_KEPT_DAYS)
        result.waits += await content_holds.forget_done_waits(c, before)
    except Exception as e:  # noqa: BLE001 — the daily step must still run
        log.warning("content masking: shard %d's finished hold waits left: %s", shard_id, e)
        pass_context.note_failure(e, f"content shard {shard_id} hold waits")


async def start_over(c: ch.ContentShardClient, entries: Sequence[Entry]) -> None:
    """Each of `entries`' masking, compaction, evidence and retired-version purge
    watermarks at the epoch, for a namespace a restore brought back: its first masking run
    stages the ended versions of every head the restore left, whenever they were written,
    the compaction pass looks at every erased head again, so an erasure whose earlier rows
    the backup caught before their mask is found by its erased head, and the purge looks
    at every superseded or deleted head again, so a version it had purged that the restore
    brought back leaves again."""
    await store.write_marks(
        c,
        [
            store.mark_row(
                e.org_id,
                e.ns_id,
                {"org": e.org, "namespace": e.namespace},
                pass_,
                EPOCH,
                NO_NONCE,
            )
            for e in entries
            for pass_ in (MASKING, COMPACTION, EVIDENCE, RETIRED_SUPERSEDED, RETIRED_DELETED)
        ],
    )


async def _subtract(
    c: ch.ContentShardClient,
    shard_id: int,
    run: int,
    names: Mapping[int, str],
    kinds: Collection[str],
    dropping: bool,
) -> int:
    """Return how many versions it took out of the org lists' sums: those the run's delete
    on `vector_codes_org` names by the staged `kinds`, before it runs
    (`org_lists.subtract`), a page of versions at a time."""
    states = [s for s in store.MASKED["vector_codes_org"] if s in kinds]
    if not states and not dropping:
        return 0
    limit = settings.content_relist_page_rows
    done, batch = 0, 0
    after: SummedVersion | None = None
    while True:
        pass_context.check_stop()
        with within():
            page = await store.summed_versions(c, run, states, dropping, limit=limit, after=after)
        if page:
            done += await org_lists.subtract(
                c, shard_id, names, page, run=run, step="ended", batch=batch
            )
        if len(page) < limit:
            return done
        after, batch = page[-1], batch + 1


async def _org_lists(
    c: ch.ContentShardClient, shard_id: int, found: Placements, result: Result
) -> None:
    """The org lists' steps after the deletes, for every active namespace: their sums lose
    the members of models namespaces stopped serving and gain the members of re-listed
    ones."""
    with within():
        result.retired += await org_lists.retire(c, shard_id, found.active)
        orgs = {e.org_id: e.org for e in found.active}
        result.summed += await org_lists.sum_relisted(c, shard_id, orgs)


async def finish_drops(
    c: ch.ContentShardClient, shard_id: int, dropped: Sequence[Placed], *, cell_rows: bool = True
) -> None:
    """Each dropped namespace's rows have left shard `shard_id`: its restore markers go and,
    with `cell_rows`, its batch logs, its term statistics, its org lists' records on the
    shard and its lease rows, then its `placement` row turns `dropped` one generation up
    with its names cleared, which keeps its ids from being issued again, and the rows below
    it go. Until the `dropped` row is in, a run that failed finds the namespace `dropping`
    again and repeats every step. A restore passes `cell_rows` False for a namespace whose
    directory row places it on another shard of the cell, which still writes those rows."""
    pairs = {(p.org_id, p.ns_id) for p in dropped}
    orgs = {p.org for p in dropped}
    await store.forget_restores(c, pairs)
    if cell_rows:
        await store.forget_cell_rows(orgs, pairs)
        await store.forget_org_lists(orgs, shard_id, pairs)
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

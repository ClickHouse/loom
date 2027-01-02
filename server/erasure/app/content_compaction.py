"""The compaction pass on content shards
(docs/architecture/content-shards.md#the-compaction-pass). Postgres mode only, as the
masking pass (`content_masking`): ClickHouse-only and Loom Lite never import this module.

A pass runs once a `content_compaction_interval_hours`. Each run of a shard, on its writer
service, first runs the masking pass's daily step (`content_masking.mask_postings`): the
postings and pairs of the ended versions the hourly runs handed over leave, so step 6 of the
same run rewrites them out of their parts when the shard's bound is due. The step waits for
no writer replica: its bound is an erasure's, as the hourly deletes' is. One that fails
fails the shard once the run's other steps went through, so the worker's next look runs the
shard again, and names the shard in the pass's `late` shards once its keys have waited past
the interval plus a day. A look that runs a failed shard again runs the step only if none
went through since the pass started, and step 6 only if no rewrite did, so a step that keeps
failing does not rewrite the shard at each look. Then, over the namespaces the masking pass
works on:

1. Each slice with a version erased since its `compaction` watermark, up to the earliest
   head time a masking run of the namespace can still stage from
   (`content_masking.starts_from`), below which the masking pass has deleted the erased
   versions' code rows for good, gets its centres recomputed
   (`vector_training.recompute_slice`). A slice whose training is live keeps its
   watermark, so the first run after its mark clears recomputes it.
2. In a run whose daily step went through, the erased heads past
   `pg_erasure_evidence_hours`, inserted since each namespace's `evidence` watermark and up
   to its `compaction` watermark and its masking watermark as the step began, leave in one
   delete on `heads` that reads them from `pass_sets`: step 1 and the masking pass find an
   erased version only through its erased head, and a late daily step stages it again by
   that head, so it stays until a step has deleted the version's postings and pairs. A
   version whose erased head is its only head row loses it, and one that still has earlier
   rows loses those, and keeps its erased head for the next run, so an erased head never
   leaves while a row that holds the version's key could become its head again. The run's
   partition is dropped, then the watermark advances to the window's end, or to just below
   the earliest erased head left.
3. A group that no head row referenced at this run and at one at least a day before
   (`access_groups.unreferenced`) is deleted with its members under the writer leases of
   the namespace's buckets on the shard, handed over on request, and every bitmap that
   holds its index is rebuilt (`vector_codes.rebuild_bitmaps`) before they are released.
   The groups no head row references now are recorded for a later run; the records the run
   read leave with their partitions.
4. The rows of each org list whose members were all erased, which no search probes, move
   to their nearest remaining lists (`org_lists.move_emptied`).
5. Each user erasure's `hold_waits` rows whose done row is older than `DONE_KEPT_DAYS`
   leave, every row of the wait written before then, by key
   (`content_holds.forget_done_waits`): a wait the release leg finished keeps its erased
   user's id no longer than the cell's waits do. With reclaim off the masking pass runs this
   step with its daily step.
6. Once the shard's compaction bound (`compaction_bound`, from its orgs' metered stored
   bytes) is due since its last rewrite, every table with masked parts, but the sealed
   ones, whose masked rows merges remove, takes `APPLY DELETED MASK`; a table with patch
   parts (`heads`, `vectors`, `chunk_terms`) takes `DELETE WHERE _row_exists = 0` over the
   parts they may mask, `content_compaction_part_batch` parts a statement, each applied
   before the next. It rewrites what the steps before it deleted, supersessions' masks
   and the retired-version purge's deletes with erasures'. Where the directory records
   more than one replica for the warehouse's writer service (`Warehouse.writer_replicas`,
   the least the service keeps), each statement first reads how many of its replicas
   answer; while fewer than that do, or the read fails, the step starts no further
   statement and keeps the shard's `rewrite` mark, and the worker's looks run step 6 alone
   on the shard (`rewrite_shard`) until it goes through, so the rewrite yields the replicas
   left to inserts and the masking pass. One interval past the bound it runs whatever the
   replicas (`compaction_bound.overdue`).
7. Once `content_space_pass_days` passed since the last, the space pass: each `segments`
   partition whose masked share passed `content_space_pass_masked_share` takes
   `APPLY DELETED MASK` (docs/architecture/content-shards.md#the-space-pass). It waits
   for the writer replicas as step 6 does, with no deadline: too few answering keeps the
   shard's `space` mark, and the next pass runs it.
8. `vector_codes_merge.forced_merge` merges the `vector_codes` partitions that are due.

A run cut short leaves its watermarks: the next one repeats what it had not finished. A
pass takes the shards in id order from the first past the last shard the pass before it
finished, round to that one, so passes cut short each time still reach every shard in turn.
A look that runs a failed shard again takes the bound the pass took for it, which the
worker's cursor keeps, and reads no stored bytes.
"""

from __future__ import annotations

import bisect
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import batched
from typing import Any

from server.core import ch, content_directory
from server.core.content_directory import Entry
from server.erasure.app.content_masking import (
    EPOCH,
    NO_NONCE,
    LateStep,
    mask_postings,
    placements,
    starts_from,
    within,
)
from server.erasure.app.hold_waits import DONE_KEPT_DAYS
from server.erasure.domain import compaction_bound
from server.erasure.store import content_passes as store
from server.erasure.store.content_passes import (
    COMPACTION,
    EVIDENCE,
    HEAD,
    MASKING,
    POSTINGS,
    REWRITE,
    SPACE,
    TRAINING,
    Span,
)
from server.knowledge.app import (
    content_holds,
    group_deletion,
    org_lists,
    vector_codes_merge,
    vector_training,
)
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

# How far below an erased head that kept earlier rows its evidence watermark stays: the
# resolution of `ins_time`, so the next run's window holds it.
_BELOW = timedelta(milliseconds=1)


@dataclass
class Result:
    shards: int = 0
    namespaces: int = 0
    # Handed masking runs whose postings and pairs the daily step deleted, and the shards
    # whose step failed once their keys had waited for it past the compaction interval plus
    # a day (`content_masking.late_after`).
    daily_runs: int = 0
    late: list[int] = field(default_factory=list)
    # Slices whose centres were recomputed, and those a live training held.
    centres: int = 0
    training: int = 0
    # Head rows deleted: erased heads past their evidence window and the rows below them.
    heads: int = 0
    # Access groups deleted with their members, and finished hold waits deleted.
    groups: int = 0
    waits: int = 0
    # Org list rows moved out of emptied lists.
    moved: int = 0
    # Tables rewritten, the statements that rewrote them and the code partitions merged.
    tables: int = 0
    statements: int = 0
    merged: int = 0
    # Shards whose rewrite waited for their compaction bound or a writer replica, and
    # `segments` partitions the space pass rewrote.
    waiting: int = 0
    partitions: int = 0
    # The shards whose run failed, each with the compaction bound it ran with, in hours:
    # the worker's next look runs them again with that bound.
    failed: dict[int, int] = field(default_factory=dict)
    # The shards whose rewrite waits for a writer replica, each with when its compaction
    # bound ends, Unix seconds: the worker's next look runs their rewrite again.
    deferred: dict[int, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


async def run(*, after: int | None = None, finished: Callable[[int], None] | None = None) -> Result:
    """One pass over every content shard no restore replaced, in id order from the first
    past shard `after` round to it, with `finished` called on each shard whose run returned,
    failed or not."""
    result = Result()
    shards = sorted(set(await content_directory.serving_shards()))
    bounds = await _bounds(shards)
    # A pass cut short every time still reaches each shard: the next starts where it left.
    cut = 0 if after is None else bisect.bisect_right(shards, after)
    for shard_id in shards[cut:] + shards[:cut]:
        work = partial(compact_shard, shard_id, result, bounds[shard_id])
        if not await _guarded(shard_id, result, work):
            result.failed[shard_id] = bounds[shard_id]
        if finished is not None:
            finished(shard_id)
    return result


async def retry(failed: Mapping[int, int], waiting: Mapping[int, int], started: datetime) -> Result:
    """A look between two passes, the last of which started at `started`: each shard of
    `failed` run again with the compaction bound the pass took for it (hours), its daily
    step and step 6 only if none went through since `started`, and step 6 alone on each of
    `waiting`, whose rewrite waits for a writer replica, with when its bound ends (Unix
    seconds); one whose rewrite fails keeps waiting. The pass that left a shard waiting ran
    its other steps. A look reads no stored bytes: a bound counts an org's bytes on every
    shard, which a look that runs a few of them cannot."""
    result = Result()
    serving = set(await content_directory.serving_shards())
    for shard_id in sorted(failed.keys() & serving):
        work = partial(compact_shard, shard_id, result, failed[shard_id], since=started)
        if not await _guarded(shard_id, result, work):
            result.failed[shard_id] = failed[shard_id]
    for shard_id in sorted((waiting.keys() & serving) - failed.keys()):
        ends = datetime.fromtimestamp(waiting[shard_id], UTC)
        if not await _guarded(shard_id, result, partial(rewrite_shard, shard_id, result, ends)):
            result.deferred[shard_id] = waiting[shard_id]
    return result


async def _guarded(shard_id: int, result: Result, work: Callable[[], Awaitable[None]]) -> bool:
    """`work` on shard `shard_id`: False when it failed, with its error logged and noted on
    the worker's status, and the shard left to the next look."""
    pass_context.check_stop()
    try:
        await work()
    except Exception as e:  # noqa: BLE001 — one shard's failure must not stop the rest
        log.warning("content compaction: shard %d left for the next look: %s", shard_id, e)
        pass_context.note_failure(e, f"content shard {shard_id}")
        return False
    result.shards += 1
    return True


async def compact_shard(
    shard_id: int, result: Result, bound_hours: int, *, since: datetime | None = None
) -> None:
    """One run of shard `shard_id` (the daily step, then steps 1 to 8), whose compaction
    bound is `bound_hours`; with `since`, the daily step and step 6 only if the last of each
    went through before then."""
    ch.set_query_tag("content_compaction")
    c = await content_directory.writer_client(shard_id)
    handed, daily_error = await _daily_step(c, shard_id, result, since)
    # Read after the daily step, whose deletes can run long: the bound is judged by it.
    now = await store.now(c)
    found = await placements(c, shard_id)
    entries = found.active
    if entries:
        result.namespaces += len(entries)
        marks = await store.marks(c, [MASKING, TRAINING, COMPACTION, EVIDENCE])
        compacted = await _centres(c, shard_id, entries, marks, result)
        before = now - timedelta(hours=settings.pg_erasure_evidence_hours)
        await _erased_heads(c, entries, marks, compacted, handed, before, result)
        await _groups(c, shard_id, entries, now, result)
        with within():
            result.moved += await org_lists.move_emptied(
                c, shard_id, {e.org_id: e.org for e in entries}
            )
    waits_before = now - timedelta(days=DONE_KEPT_DAYS)
    result.waits += await content_holds.forget_done_waits(c, waits_before)
    last = await store.marks(c, [REWRITE, SPACE])
    rewritten = _last(last, REWRITE)
    interval = settings.content_compaction_interval_hours
    replicas = await _writer_replicas(shard_id)
    # A look rewrites only a shard no run rewrote since the pass started: a daily step that
    # keeps failing would otherwise rewrite the masks of the last 10 minutes at each look.
    if since is None or rewritten < since:
        if compaction_bound.due(rewritten, now, bound_hours, interval):
            ends = rewritten + timedelta(hours=bound_hours)
            await _rewrite_due(c, shard_id, now, ends, replicas, result)
        else:
            result.waiting += 1
    if now - _last(last, SPACE) >= timedelta(days=settings.content_space_pass_days):
        if await _space(c, replicas, result):
            await store.write_marks(c, [store.shard_mark_row(SPACE, now)])
    result.merged += await vector_codes_merge.forced_merge(shard_id, found.active)
    if daily_error is not None:
        # The next look runs a failed shard again, so the step gets another try within
        # minutes rather than at the next pass.
        raise RuntimeError(f"daily step failed: {daily_error}") from daily_error


async def _daily_step(
    c: ch.ContentShardClient, shard_id: int, result: Result, since: datetime | None
) -> tuple[dict[tuple[int, int], datetime], Exception | None]:
    """The masking pass's daily step on shard `shard_id`, with `since` only if its last one
    went through before then. Returns, when the step went through, each namespace's masking
    watermark as it began: every masking run that staged a head below it handed its keys
    over before writing it, so the step deleted their postings and pairs, and step 2 may
    delete those of the heads that are erased. Returns too the exception a failed step
    raised; `compact_shard` fails the shard with it after its other steps, none of which
    waits on the step."""
    try:
        marks = await store.marks(c, [MASKING, POSTINGS])
        # The pass's start is the worker's clock and the mark the shard's: a shard clock
        # behind it can run the step twice in a pass, the second with little to delete.
        if since is not None and _last(marks, POSTINGS) >= since:
            return {}, None
        result.daily_runs += await mask_postings(c, shard_id, await store.now(c))
    except Exception as e:  # noqa: BLE001 — every other step must still meet its bound
        if isinstance(e, LateStep):
            result.late.append(shard_id)
        # Logged here: a later step that fails leaves the run before it raises this one.
        log.warning("content compaction: shard %d's daily step failed: %s", shard_id, e)
        return {}, e
    masked = [m for m in marks.values() if m.pass_ == MASKING]
    return {(m.org_id, m.ns_id): m.watermark for m in masked}, None


async def rewrite_shard(shard_id: int, result: Result, ends: datetime) -> None:
    """Step 6 alone on shard `shard_id`, whose rewrite waits for a writer replica and whose
    compaction bound ends at `ends`."""
    ch.set_query_tag("content_compaction")
    c = await content_directory.writer_client(shard_id)
    now = await store.now(c)
    await _rewrite_due(c, shard_id, now, ends, await _writer_replicas(shard_id), result)


async def _rewrite_due(
    c: ch.ContentShardClient,
    shard_id: int,
    now: datetime,
    ends: datetime,
    replicas: int,
    result: Result,
) -> None:
    """Step 6 on a shard whose rewrite is due and whose bound ends at `ends`: the `rewrite`
    mark moves once every table is rewritten. While fewer than the recorded `replicas` of
    the writer service answer, until one interval past `ends`, the shard waits with its
    mark kept."""
    overdue = compaction_bound.overdue(ends, now, settings.content_compaction_interval_hours)
    # Past that the rewrite runs on the replicas that answer, with no replica read.
    if await _rewrite(c, result, 1 if overdue else replicas):
        await store.write_marks(c, [store.shard_mark_row(REWRITE, now)])
        return
    log.info("content compaction: shard %d's rewrite waits for a writer replica", shard_id)
    result.waiting += 1
    result.deferred[shard_id] = int(ends.timestamp())


async def _writer_replicas(shard_id: int) -> int:
    """The least replicas the shard's writer service keeps, as the directory records it."""
    shard = await content_directory.get_shard(shard_id)
    return (await content_directory.get_warehouse(shard.warehouse)).writer_replicas


async def _bounds(shards: Collection[int]) -> dict[int, int]:
    """Each of `shards`' compaction bound in hours, from the stored bytes each org placed on
    it meters over all of them. A shard whose metering read fails takes
    `content_compaction_interval_hours`, the shortest, and its bytes count for no org."""
    interval = settings.content_compaction_interval_hours
    placed: dict[int, dict[int, int]] = {}
    for shard_id in sorted(shards):
        pass_context.check_stop()
        try:
            c = await content_directory.writer_client(shard_id)
            placed[shard_id] = await store.org_stored(c)
        except Exception as e:  # noqa: BLE001 — a shard read must not stop every bound
            log.warning("content compaction: shard %d's stored bytes unread: %s", shard_id, e)
    stored: dict[int, int] = {}
    for orgs in placed.values():
        for org_id, n in orgs.items():
            stored[org_id] = stored.get(org_id, 0) + n
    pb_bytes, pb_a_day = settings.content_source_pb_bytes, settings.content_compaction_pb_a_day
    return {
        s: compaction_bound.shard_hours(interval, placed[s].keys(), stored, pb_bytes, pb_a_day)
        if s in placed
        else interval
        for s in shards
    }


def _last(marks: dict[tuple[int, int, str], store.Mark], pass_: str) -> datetime:
    """When the shard's `pass_` last ran (`EPOCH` before its first run)."""
    own = marks.get((0, 0, pass_))
    return EPOCH if own is None else own.watermark


async def _space(c: ch.ContentShardClient, replicas: int, result: Result) -> bool:
    """Step 7: each `segments` partition past the masked share rewritten without its masked
    rows. Each statement waits for at least `replicas` of the writer service's replicas to
    answer: False once fewer do, with no further statement sent."""
    share = settings.content_space_pass_masked_share
    for found in await store.space_shares(c):
        if found.total and found.masked / found.total > share:
            pass_context.check_stop()
            if not await _writers_answer(c, replicas):
                return False
            with within():
                await store.apply_partition_mask(c, found.partition_id)
            result.partitions += 1
    return True


def _since(marks: dict[tuple[int, int, str], store.Mark], entry: Entry, pass_: str) -> datetime:
    mark = marks.get((entry.org_id, entry.ns_id, pass_))
    return EPOCH if mark is None else mark.watermark


def _mark(entry: Entry, pass_: str, watermark: datetime) -> dict[str, object]:
    names = {"org": entry.org, "namespace": entry.namespace}
    return store.mark_row(entry.org_id, entry.ns_id, names, pass_, watermark, NO_NONCE)


async def _centres(
    c: ch.ContentShardClient,
    shard_id: int,
    entries: Sequence[Entry],
    marks: dict[tuple[int, int, str], store.Mark],
    result: Result,
) -> dict[tuple[int, int], datetime]:
    """Step 1: the slices with a version erased after their `compaction` watermark and up
    to where a masking run of their namespace starts (`starts_from`): a training's re-list
    may write code rows again above the watermark it recorded, which a run deletes only
    once it starts from there. Each namespace's `compaction` watermark after the step."""
    compacted = {(e.org_id, e.ns_id): _since(marks, e, COMPACTION) for e in entries}
    spans = {}
    for e in entries:
        key = (e.org_id, e.ns_id)
        if compacted[key] < (masked := starts_from(marks, key)[0]):
            spans[key] = (e, Span(e.org_id, e.ns_id, compacted[key], masked))
    erased = await store.erased_in(c, [s for _, s in spans.values()])
    done = []
    for key, (entry, span) in spans.items():
        if key in erased:
            pass_context.check_stop()
            with within():
                recomputed = await vector_training.recompute_slice(c, entry, shard_id)
            if not recomputed:
                result.training += 1
                continue
            result.centres += 1
        done.append(_mark(entry, COMPACTION, span.upto))
        compacted[key] = span.upto
    await store.write_marks(c, done)
    return compacted


async def _erased_heads(
    c: ch.ContentShardClient,
    entries: Sequence[Entry],
    marks: dict[tuple[int, int, str], store.Mark],
    compacted: dict[tuple[int, int], datetime],
    handed: Mapping[tuple[int, int], datetime],
    before: datetime,
    result: Result,
) -> None:
    """Step 2: the erased heads inserted after each namespace's `evidence` watermark and up
    to `before`, its `compaction` watermark (`compacted`), which step 1 keeps at or below
    where a masking run starts, so step 1 and the masking pass have read each of them, and
    its masking watermark as the run's daily step began, when that step went through
    (`handed`), so the step has deleted their versions' postings and pairs."""
    spans = {}
    for e in entries:
        key = (e.org_id, e.ns_id)
        upto = min(before, compacted[key], handed.get(key, EPOCH))
        if (since := _since(marks, e, EVIDENCE)) < upto:
            spans[key] = (e, Span(e.org_id, e.ns_id, since, upto))
    if not spans:
        return
    run = store.new_run()
    with within():
        left = await store.stage_erased_heads(c, run, [s for _, s in spans.values()])
        staged = (await store.staged(c, run)).get(HEAD, 0)
    if staged:
        pass_context.check_stop()
        with within():
            await store.delete_heads(c, run)
        result.heads += staged
    await store.drop_run(c, run)
    await store.write_marks(
        c,
        [
            _mark(entry, EVIDENCE, left[key] - _BELOW if key in left else span.upto)
            for key, (entry, span) in spans.items()
        ],
    )


async def _groups(
    c: ch.ContentShardClient, shard_id: int, entries: Sequence[Entry], now: datetime, result: Result
) -> None:
    """Step 3: the unreferenced groups, under a run number of their own, whose partition
    holds the record a later run reads; the partitions of the records it read are dropped."""
    with within():
        deleted, read = await group_deletion.run(c, shard_id, entries, now, store.new_run())
    for record in sorted(read):
        await store.drop_run(c, record)
    result.groups += deleted


async def _rewrite(c: ch.ContentShardClient, result: Result, replicas: int) -> bool:
    """Step 6: each table's masked rows out of its parts. Each statement waits for at
    least `replicas` of the writer service's replicas to answer: False once fewer do, with
    no further statement sent."""
    for found in await store.masked_tables(c):
        if found.table not in store.DROPPED or found.table in store.SEALED:
            continue
        pass_context.check_stop()
        # Each batch of patched parts, then None for the table's own masks.
        batches: list[tuple[str, ...] | None] = []
        if found.patched and found.table in store.PATCHED:
            parts = await store.patched_parts(c, found.table)
            batches += batched(parts, settings.content_compaction_part_batch)
        if found.masked:
            batches.append(None)
        sent = 0
        for batch in batches:
            if not await _writers_answer(c, replicas):
                break
            with within():
                if batch is None:
                    await store.apply_mask(c, found.table)
                else:
                    await store.rewrite_patched(c, found.table, batch)
            sent += 1
        if sent:
            result.tables += 1
            result.statements += sent
        if sent < len(batches):
            return False
    return True


async def _writers_answer(c: ch.ContentShardClient, replicas: int) -> bool:
    """Whether at least `replicas` of the shard's writer service's replicas answer; with
    one, no read. A read that fails counts as too few answering."""
    if replicas <= 1:
        return True
    try:
        return await store.replicas_answering(c) >= replicas
    except Exception as e:  # noqa: BLE001 — an unread replica count holds the statement back
        log.info("content compaction: the writer's replicas were not read: %s", e)
        return False

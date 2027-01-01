"""The compaction pass on content shards
(docs/architecture/content-shards.md#the-compaction-pass). Postgres mode only, as the
masking pass (`content_masking`): ClickHouse-only and Loom Lite never import this module.

A pass runs once a `content_compaction_interval_hours`. Each run of a shard, on its writer
service, over the namespaces the masking pass works on:

1. Each slice with a version erased since its `compaction` watermark, up to the earliest
   head time a masking run of the namespace can still stage from
   (`content_masking.starts_from`), below which the masking pass has deleted the erased
   versions' code rows for good, gets its centres recomputed
   (`vector_training.recompute_slice`). A slice whose training is live keeps its
   watermark, so the first run after its mark clears recomputes it.
2. The erased heads past `pg_erasure_evidence_hours`, inserted since each namespace's
   `evidence` watermark and up to its `compaction` watermark, leave in one delete on
   `heads` that reads them from `pass_sets`: step 1 and the masking pass find an erased
   version only through its erased head. A version whose erased head is its only head row
   loses it, and one that still has earlier rows loses those, and keeps its erased head for
   the next run, so an erased head never leaves while a row that holds the version's key
   could become its head again. The run's partition is dropped, then the watermark advances
   to the window's end, or to just below the earliest erased head left.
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
   user's id no longer than the cell's waits do.
6. Once the shard's compaction bound (`compaction_bound`, from its orgs' metered stored
   bytes) is due since its last rewrite, every table with masked parts, but the sealed
   ones, whose masked rows merges remove, takes `APPLY DELETED MASK`; a table with patch
   parts (`heads`, `vectors`, `chunk_terms`) takes `DELETE WHERE _row_exists = 0` over the
   parts they may mask, `content_compaction_part_batch` parts a statement, each applied
   before the next. It rewrites what the steps before it deleted, supersessions' masks
   and the retired-version purge's deletes with erasures'. With `content_writer_replicas`
   above 1, each statement first reads how many of the writer service's replicas answer;
   while fewer do, or the read fails, the step starts no further statement, keeps the
   shard's `rewrite` mark and leaves the shard to the worker's next look, so the rewrite
   yields the one replica left to inserts and the masking pass. One interval past the
   bound it runs whatever the replicas (`compaction_bound.overdue`).
7. Once `content_space_pass_days` passed since the last, the space pass: each `segments`
   partition whose masked share passed `content_space_pass_masked_share` takes
   `APPLY DELETED MASK` (docs/architecture/content-shards.md#the-space-pass).
8. `vector_codes_merge.forced_merge` merges the `vector_codes` partitions that are due.

A run cut short leaves its watermarks: the next one repeats what it had not finished.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from functools import partial
from itertools import batched
from typing import Any

from server.core import ch, content_directory
from server.core.content_directory import Entry
from server.erasure.app.content_masking import EPOCH, NO_NONCE, placements, starts_from, within
from server.erasure.app.hold_waits import DONE_KEPT_DAYS
from server.erasure.domain import compaction_bound
from server.erasure.store import content_passes as store
from server.erasure.store.content_passes import (
    COMPACTION,
    EVIDENCE,
    HEAD,
    MASKING,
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
    # The shards whose run failed, which the worker runs again at its next look.
    failed: list[int] = field(default_factory=list)
    # The shards whose rewrite waits for a writer replica, each with when its compaction
    # bound ends, Unix seconds: the worker runs them again at its next look too.
    deferred: dict[int, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


async def run(only: Collection[int] | None = None) -> Result:
    """One pass over every content shard no restore replaced, or over those of `only`."""
    result = Result()
    serving = set(await content_directory.serving_shards())
    bounds = await _bounds(serving)
    shards = serving if only is None else serving & set(only)
    for shard_id in sorted(shards):
        pass_context.check_stop()
        try:
            await compact_shard(shard_id, result, bounds[shard_id])
            result.shards += 1
        except Exception as e:  # noqa: BLE001 — one shard's failure must not stop the rest
            log.warning("content compaction: shard %d left for the next look: %s", shard_id, e)
            pass_context.note_failure(e, f"content shard {shard_id}")
            result.failed.append(shard_id)
    return result


async def compact_shard(shard_id: int, result: Result, bound_hours: int) -> None:
    """One run of shard `shard_id` (steps 1 to 8), whose compaction bound is `bound_hours`."""
    ch.set_query_tag("content_compaction")
    c = await content_directory.writer_client(shard_id)
    now = await store.now(c)
    found = await placements(c, shard_id)
    entries = found.active
    if entries:
        result.namespaces += len(entries)
        marks = await store.marks(c, [MASKING, TRAINING, COMPACTION, EVIDENCE])
        compacted = await _centres(c, shard_id, entries, marks, result)
        before = now - timedelta(hours=settings.pg_erasure_evidence_hours)
        await _erased_heads(c, entries, marks, compacted, before, result)
        await _groups(c, shard_id, entries, now, result)
        with within():
            result.moved += await org_lists.move_emptied(
                c, shard_id, {e.org_id: e.org for e in entries}
            )
    waits_before = now - timedelta(days=DONE_KEPT_DAYS)
    result.waits += await content_holds.forget_done_waits(c, waits_before)
    last = await store.marks(c, [REWRITE, SPACE])
    interval = settings.content_compaction_interval_hours
    rewritten = _last(last, REWRITE)
    if not compaction_bound.due(rewritten, now, bound_hours, interval):
        result.waiting += 1
    elif await _rewrite(c, result, compaction_bound.overdue(rewritten, now, bound_hours, interval)):
        await store.write_marks(c, [store.shard_mark_row(REWRITE, now)])
    else:
        log.info("content compaction: shard %d's rewrite waits for a writer replica", shard_id)
        result.waiting += 1
        result.deferred[shard_id] = int((rewritten + timedelta(hours=bound_hours)).timestamp())
    if now - _last(last, SPACE) >= timedelta(days=settings.content_space_pass_days):
        await _space(c, result)
        await store.write_marks(c, [store.shard_mark_row(SPACE, now)])
    result.merged += await vector_codes_merge.forced_merge(shard_id, found.active)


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


async def _space(c: ch.ContentShardClient, result: Result) -> None:
    """Step 7: each `segments` partition past the masked share rewritten without its masked
    rows."""
    share = settings.content_space_pass_masked_share
    for found in await store.space_shares(c):
        if found.total and found.masked / found.total > share:
            pass_context.check_stop()
            with within():
                await store.apply_partition_mask(c, found.partition_id)
            result.partitions += 1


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
    before: datetime,
    result: Result,
) -> None:
    """Step 2: the erased heads inserted after each namespace's `evidence` watermark and up
    to `before` and its `compaction` watermark (`compacted`), which step 1 keeps at or
    below where a masking run starts, so step 1 and the masking pass have read each of
    them."""
    spans = {}
    for e in entries:
        key = (e.org_id, e.ns_id)
        upto = min(before, compacted[key])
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


async def _rewrite(c: ch.ContentShardClient, result: Result, overdue: bool) -> bool:
    """Step 6: each table's masked rows out of its parts. Unless `overdue`, each statement
    waits for every writer replica to answer: False once one does not, with no further
    statement sent."""
    for found in await store.masked_tables(c):
        if found.table not in store.DROPPED or found.table in store.SEALED:
            continue
        pass_context.check_stop()
        statements = []
        if found.patched and found.table in store.PATCHED:
            parts = await store.patched_parts(c, found.table)
            for batch in batched(parts, settings.content_compaction_part_batch):
                statements.append(partial(store.rewrite_patched, c, found.table, batch))
        if found.masked:
            statements.append(partial(store.apply_mask, c, found.table))
        sent = 0
        for statement in statements:
            if not overdue and not await _writers_answer(c):
                break
            with within():
                await statement()
            sent += 1
        if sent:
            result.tables += 1
            result.statements += sent
        if sent < len(statements):
            return False
    return True


async def _writers_answer(c: ch.ContentShardClient) -> bool:
    """Whether each of the `content_writer_replicas` replicas of the shard's writer service
    answers; with one, no read. A read that fails counts as a replica down."""
    replicas = settings.content_writer_replicas
    if replicas <= 1:
        return True
    try:
        return await store.replicas_answering(c) >= replicas
    except Exception as e:  # noqa: BLE001 — an unread replica count defers the rewrite
        log.info("content compaction: the writer's replicas were not read: %s", e)
        return False

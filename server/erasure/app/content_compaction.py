"""The compaction pass on content shards
(docs/architecture/content-shards.md#the-compaction-pass). Postgres mode only, as the
masking pass (`content_masking`): ClickHouse-only and Loom Lite never import this module.

A pass runs once an `erasure_compaction_interval_hours`. Each run of a shard, on its writer
service, over the namespaces the masking pass works on:

1. The erased heads past `pg_erasure_evidence_hours`, inserted since each namespace's
   `evidence` watermark, leave in one delete on `heads` that reads them from `pass_sets`:
   a version whose erased head is its only head row loses it, and one that still has
   earlier rows loses those, and keeps its erased head for the next run, so an erased head
   never leaves while a row that holds the version's key could become its head again. The
   run's partition is dropped, then the watermark advances to the window's end, or to just
   below the earliest erased head left.
2. Each slice with a version erased since its `compaction` watermark, up to its masking
   watermark, below which the masking pass has deleted the erased versions' code rows, gets
   its centres recomputed (`vector_training.recompute_slice`). A slice whose training is
   live keeps its watermark, so the first run after its mark clears recomputes it.
3. A group that no head row referenced at this run and at one at least a day before
   (`access_groups.unreferenced`) is deleted with its members under the writer leases of
   the namespace's buckets on the shard, handed over on request, and every bitmap that
   holds its index is rebuilt (`vector_codes.rebuild_bitmaps`) before they are released.
   The groups no head row references now are recorded for a later run; the record a run
   read leaves with its partition.
4. Every table with masked parts, but the sealed ones, whose masked rows merges remove,
   takes `APPLY DELETED MASK`; a table with patch parts (`heads`, `vectors`,
   `chunk_terms`) takes `DELETE WHERE _row_exists = 0` over the parts they may mask,
   `content_compaction_part_batch` parts a statement, each applied before the next. It
   rewrites what the steps before it deleted.
5. `vector_codes_merge.forced_merge` merges the `vector_codes` partitions that are due.

A run cut short leaves its watermarks: the next one repeats what it had not finished.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import batched

from server.core import ch, content_directory
from server.core.content_directory import Entry
from server.erasure.app.content_masking import EPOCH, NO_NONCE, placements, within
from server.erasure.store import content_passes as store
from server.erasure.store.content_passes import COMPACTION, EVIDENCE, HEAD, MASKING, Span
from server.knowledge.app import group_deletion, vector_codes_merge, vector_training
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
    # Head rows deleted: erased heads past their evidence window and the rows below them.
    heads: int = 0
    # Slices whose centres were recomputed, and those a live training held.
    centres: int = 0
    training: int = 0
    # Access groups deleted with their members.
    groups: int = 0
    # Tables rewritten, the statements that rewrote them and the code partitions merged.
    tables: int = 0
    statements: int = 0
    merged: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "shards": self.shards,
            "namespaces": self.namespaces,
            "heads": self.heads,
            "centres": self.centres,
            "training": self.training,
            "groups": self.groups,
            "tables": self.tables,
            "statements": self.statements,
            "merged": self.merged,
        }


async def run(shards: Sequence[int] | None = None) -> Result:
    """One pass over `shards`, every registered content shard by default."""
    result = Result()
    if shards is None:
        shards = sorted((await content_directory.registry()).shards)
    for shard_id in shards:
        pass_context.check_stop()
        try:
            await compact_shard(shard_id, result)
            result.shards += 1
        except Exception as e:  # noqa: BLE001 — one shard's failure must not stop the rest
            log.warning("content compaction: shard %d left for the next pass: %s", shard_id, e)
            pass_context.note_failure(e, f"content shard {shard_id}")
    return result


async def compact_shard(shard_id: int, result: Result) -> None:
    """One run of shard `shard_id` (steps 1 to 5)."""
    ch.set_query_tag("content_compaction")
    c = await content_directory.writer_client(shard_id)
    found = await placements(c)
    entries = found.unheld()
    if entries:
        result.namespaces += len(entries)
        marks = await store.marks(c, [MASKING, COMPACTION, EVIDENCE])
        now = await store.now(c)
        before = now - timedelta(hours=settings.pg_erasure_evidence_hours)
        await _erased_heads(c, entries, marks, before, result)
        await _centres(c, shard_id, entries, marks, result)
        await _groups(c, shard_id, entries, now, result)
    await _rewrite(c, result)
    result.merged += await vector_codes_merge.forced_merge(shard_id, found.active)


def _since(marks: dict[tuple[int, int, str], store.Mark], entry: Entry, pass_: str) -> datetime:
    mark = marks.get((entry.org_id, entry.ns_id, pass_))
    return EPOCH if mark is None else mark.watermark


def _mark(entry: Entry, pass_: str, watermark: datetime) -> dict[str, object]:
    names = {"org": entry.org, "namespace": entry.namespace}
    return store.mark_row(entry.org_id, entry.ns_id, names, pass_, watermark, NO_NONCE)


async def _erased_heads(
    c: ch.ContentShardClient,
    entries: Sequence[Entry],
    marks: dict[tuple[int, int, str], store.Mark],
    before: datetime,
    result: Result,
) -> None:
    """Step 1: the erased heads inserted after each namespace's `evidence` watermark and
    up to `before`."""
    spans = {
        (e.org_id, e.ns_id): (e, Span(e.org_id, e.ns_id, since, before))
        for e in entries
        if (since := _since(marks, e, EVIDENCE)) < before
    }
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


async def _centres(
    c: ch.ContentShardClient,
    shard_id: int,
    entries: Sequence[Entry],
    marks: dict[tuple[int, int, str], store.Mark],
    result: Result,
) -> None:
    """Step 2: the slices with a version erased after their `compaction` watermark and up
    to their masking watermark."""
    spans = {
        (e.org_id, e.ns_id): (e, Span(e.org_id, e.ns_id, since, masked))
        for e in entries
        if (since := _since(marks, e, COMPACTION)) < (masked := _since(marks, e, MASKING))
    }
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
    await store.write_marks(c, done)


async def _groups(
    c: ch.ContentShardClient, shard_id: int, entries: Sequence[Entry], now: datetime, result: Result
) -> None:
    """Step 3: the unreferenced groups, under a run number of their own, whose partition
    holds the record a later run reads."""
    with within():
        result.groups += await group_deletion.run(c, shard_id, entries, now, store.new_run())


async def _rewrite(c: ch.ContentShardClient, result: Result) -> None:
    """Step 4: each table's masked rows out of its parts."""
    for found in await store.masked_tables(c):
        if found.table not in store.DROPPED or found.table in store.SEALED:
            continue
        pass_context.check_stop()
        if found.patched and found.table in store.PATCHED:
            parts = await store.patched_parts(c, found.table)
            for batch in batched(parts, settings.content_compaction_part_batch):
                with within():
                    await store.rewrite_patched(c, found.table, batch)
                result.statements += 1
        if found.masked:
            with within():
                await store.apply_mask(c, found.table)
            result.statements += 1
        result.tables += 1

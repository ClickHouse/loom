"""The compaction pass's deletion of a content namespace's unreferenced access groups
(docs/architecture/content-shards.md#access-groups), run by
`server/erasure/app/content_compaction.py` under the Postgres authority alone.

A group goes with its members only when no head row referenced it at a compaction run and at
the namespace's newest record at least `access_groups.PASSES_APART` older
(`access_groups.unreferenced`). It is read again, and deleted, under the writer leases of
the namespace's buckets on the shard, each handed over by its live holder or taken once it
expired (`content_writer.operation_leases`), and every bitmap that holds one of the groups'
indexes is rebuilt (`vector_codes.rebuild_bitmaps`) before the leases go back, so a take
after it that issues one of those indexes again finds no bitmap holding it. A batch inserts
the group, member and bitmap rows of every group it references, so one that lands after the
deletion restores what it removed.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.core import ch
from server.core.content_directory import Entry
from server.knowledge.app import content_writer
from server.knowledge.store import access_groups, vector_codes
from server.settings import settings
from server.workers import pass_context


async def run(
    c: ch.ContentShardClient, shard_id: int, entries: Sequence[Entry], now: datetime, run: int
) -> int:
    """For each of `entries`, delete the groups its newest record at least a day before
    `now` (the shard's clock) found unreferenced that no head row references now, then
    record under run `run` the groups no head row references now, up to
    `content_compaction_group_page` a namespace; the records read leave with their
    partitions. The groups deleted."""
    records = await access_groups.records(c, now - access_groups.PASSES_APART)
    limit = settings.content_compaction_group_page
    deleted = 0
    rows: list[dict[str, Any]] = []
    for entry in entries:
        pass_context.check_stop()
        key = (entry.org_id, entry.ns_id)
        if (record := records.get(key)) is not None:
            deleted += await _delete_unreferenced(c, shard_id, entry, record, now, limit)
        found = await access_groups.unreferenced_now(c, *key, limit=limit)
        rows += access_groups.record_rows(
            *key, run, found, org=entry.org, namespace=entry.namespace
        )
    await access_groups.insert_record(c, rows)
    for record in sorted(set(records.values())):
        await access_groups.drop_record(c, record)
    return deleted


async def _delete_unreferenced(
    c: ch.ContentShardClient, shard_id: int, entry: Entry, record: int, now: datetime, limit: int
) -> int:
    key = (entry.org_id, entry.ns_id)
    if not await access_groups.unreferenced(c, *key, record=record, now=now, limit=limit):
        return 0
    buckets = [b for r in entry.shards if r.shard == shard_id for b in range(r.first, r.last + 1)]
    async with content_writer.operation_leases(entry.org, entry.namespace, buckets):
        gone = await access_groups.unreferenced(c, *key, record=record, now=now, limit=limit)
        if not gone:
            return 0
        indexes = await access_groups.indexes_of(c, *key, gone)
        await access_groups.delete(c, *key, gone)
        await vector_codes.rebuild_bitmaps(c, *key, indexes)
    return len(gone)

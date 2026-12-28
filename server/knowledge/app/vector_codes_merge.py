"""The forced merge of a content shard's `vector_codes`
(docs/architecture/content-shards.md#the-vector-leg). Postgres mode only: ClickHouse-only and
Loom Lite have no content shard, so nothing here runs there.

A probed list reads whole granules of the small parts beside its partition's big one, so
the compaction pass merges each partition whose rows outside its largest part pass
`content_codes_merge_share` into one part, on the warehouse's writer service, which runs
every merge (`forced_merge`).
"""

from __future__ import annotations

from collections.abc import Sequence

from server.core import content_directory
from server.knowledge.app.vector_training import live_training
from server.knowledge.domain import vector_lists
from server.knowledge.store import vector_codes as store
from server.settings import settings


async def forced_merge(shard_id: int, entries: Sequence[content_directory.Entry]) -> int:
    """Merge the `vector_codes` partitions of shard `shard_id` that are due, one at a time
    and each once a call; `entries` are the namespaces on the shard. None starts while a
    training mark of the shard is live, a mark of a namespace not in `entries` counting as
    live, or while a due partition merges on any replica. After each `OPTIMIZE` the
    partitions are read again, and a call ends while the partition it merged is still due:
    on ClickHouse Cloud `OPTIMIZE` returns before its merge lands, and a merge not yet
    listed would let a second start beside it. The partitions merged."""
    client = await content_directory.writer_client(shard_id)
    known = {(e.org_id, e.ns_id): e for e in entries}
    merged: set[str] = set()
    while True:
        for key in await store.training_marks(client):
            entry = known.get(key)
            if entry is None or await live_training(client, entry, shard_id):
                return len(merged)
        share = settings.content_codes_merge_share
        due = [
            p
            for p in await store.code_partitions(client)
            if vector_lists.merge_due(p.rows, p.largest, share=share)
        ]
        if not due or any(p.merging or p.partition_id in merged for p in due):
            return len(merged)
        await store.merge_partition(client, due[0].partition_id)
        merged.add(due[0].partition_id)


__all__ = ["forced_merge"]

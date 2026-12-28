"""The forced merge of a content shard's `vector_codes`
(docs/architecture/content-shards.md#the-vector-leg). Postgres mode only: ClickHouse-only and
Loom Lite have no content shard, so nothing here runs there.

A probed list reads whole granules of the small parts beside its partition's big one, so
the compaction pass merges each partition whose rows outside its largest part pass
`content_codes_merge_share` into one part, on the warehouse's writer service, which runs
every merge (`forced_merge`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from server.core import content_directory
from server.knowledge.app.vector_training import live_training
from server.knowledge.domain import vector_lists
from server.knowledge.store import vector_codes as store
from server.settings import settings


def _may_merge(p: store.Partition, before: Mapping[str, int]) -> bool:
    """Whether partition `p` may be merging: a merge of it is listed, or this call merged it
    and it holds no fewer rows outside its largest part than `before` it, so its merge may
    not have landed. With fewer it landed, and writers refilled it since."""
    if p.merging:
        return True
    outside = before.get(p.partition_id)
    return outside is not None and p.rows - p.largest >= outside


async def forced_merge(shard_id: int, entries: Sequence[content_directory.Entry]) -> int:
    """Merge the `vector_codes` partitions of shard `shard_id` that are due, one at a time
    and each once a call; `entries` are the namespaces on the shard. None starts while a
    training mark of the shard is live, a mark of a namespace not in `entries` counting as
    live, or while a due partition may be merging (`_may_merge`) on any replica: on
    ClickHouse Cloud `OPTIMIZE` returns before its merge lands, and a merge not yet listed
    would let a second start beside it. The partitions are read again after each `OPTIMIZE`.
    The partitions merged."""
    client = await content_directory.writer_client(shard_id)
    known = {(e.org_id, e.ns_id): e for e in entries}
    # Each partition merged, by its rows outside its largest part before the merge.
    before: dict[str, int] = {}
    while True:
        for key in await store.training_marks(client):
            entry = known.get(key)
            if entry is None or await live_training(client, entry, shard_id):
                return len(before)
        share = settings.content_codes_merge_share
        due = [
            p
            for p in await store.code_partitions(client)
            if vector_lists.merge_due(p.rows, p.largest, share=share)
        ]
        if any(_may_merge(p, before) for p in due):
            return len(before)
        left = [p for p in due if p.partition_id not in before]
        if not left:
            return len(before)
        await store.merge_partition(client, left[0].partition_id)
        before[left[0].partition_id] = left[0].rows - left[0].largest


__all__ = ["forced_merge"]

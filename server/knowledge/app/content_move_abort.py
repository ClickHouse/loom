"""The end of a content namespace's move that does not flip
(docs/architecture/content-shards.md#moving-a-namespace): its abort under the namespace's
writer leases, and the drop of what it copied to its target. A namespace erasure and an org
deletion's key step abort an unflipped move (`content_erasure.stop_move`); a move run aborts
one whose target a restore replaced, and finishes one an erasure aborted, before it starts
another (`content_move`). Postgres mode only: ClickHouse-only and Loom Lite have no content
shards.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from server.core import content_directory, content_placement
from server.core.content_directory import Entry
from server.knowledge.app import content_writer
from server.knowledge.store import content_moves
from server.knowledge.store.content_moves import Move

POLL_S: Final = 1.0  # not a setting: the pace of a wait's reads, which changes no outcome


async def abort(entry: Entry) -> None:
    """Abort `entry`'s unflipped move under the namespace's writer leases, which its run
    holds from its handover to the flip, so the move never flips after: the directory row
    `active` on the source again and the move `aborted`, in one transaction. The leases go
    back once it commits: the wait for the run's last write is `drop_aborted`'s."""
    org, namespace = entry.org, entry.namespace
    async with content_writer.operation_leases(
        org, namespace, range(entry.writer_buckets), entry=entry
    ):
        async with content_directory.writing() as w:
            await content_directory.abort_move(w, org, namespace, entry.ns_id)
            await content_moves.abort(w.conn, org, namespace, entry.ns_id)


async def drop_aborted(entry: Entry, move: Move) -> None:
    """Once the write the aborted `move` last announced to its target answered, or its
    deadline passed, the target's `placement` row of the moved id `dropping` one generation
    above it, so the target's masking pass drops what the move copied; then the move ends.
    `entry` is the namespace's row now. A target a restore replaced only ends the move: no
    pass reaches it, and the restore deleted what the move copied from the copy that
    replaced it. A namespace erasure that stopped before this leaves the move open, and the
    next erasure or move of the namespace calls it."""
    shard = await content_directory.read_shard(move.target)
    if shard.state != content_directory.REPLACED:
        await _sent_out(move.org, move.move_id)
        c = await content_directory.writer_client(move.target)
        found = (await content_placement.rows(c, entry.org_id, [move.ns_id])).get(move.ns_id)
        if found is None or found.state not in ("dropping", "dropped"):
            copied = replace(entry, ns_id=move.ns_id)
            generation = max(entry.generation, found.generation if found else 0) + 1
            await content_placement.insert(
                c, [content_placement.placed_row(copied, "dropping", generation)]
            )
    await content_moves.end_aborted(move)


async def _sent_out(org: str, move_id: UUID) -> None:
    """Wait until the write an aborted move announced to its target answered, or its
    deadline passed."""
    while (until := await content_moves.sending_until(org, move_id)) is not None:
        left = (until - datetime.now(UTC)).total_seconds()
        if left <= 0:
            return
        await asyncio.sleep(min(left, POLL_S))


__all__ = ["abort", "drop_aborted"]

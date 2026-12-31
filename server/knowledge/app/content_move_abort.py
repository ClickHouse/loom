"""The end of a content namespace's move that does not flip
(docs/architecture/content-shards.md#moving-a-namespace): its abort under the namespace's
writer leases, and the drop of what it copied to its target. A namespace erasure and an org
deletion's key step abort an unflipped move (`content_erasure.stop_move`); a move run aborts
one whose target a restore replaced, and finishes one an erasure aborted, before it starts
another (`content_move`). An org deletion passes the time it has left: an abort whose lease
takes may run longer (`lease_wait_s`), or a drop whose wait for the move's last announced
write is longer, is left to a later call (StillSending). Postgres mode only: ClickHouse-only
and Loom Lite have no content shards.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from server.core import content_directory, content_placement
from server.core.content_directory import Entry
from server.knowledge.app import content_writer
from server.knowledge.store import content_moves
from server.knowledge.store.content_moves import Move
from server.settings import settings

POLL_S: Final = 1.0  # not a setting: the pace of a wait's reads, which changes no outcome


class StillSending(Exception):
    """A write of the move may still land on its target after the caller's time: the abort
    or the drop that waits for it is left to a later call."""


def lease_wait_s() -> float:
    """The longest `abort`'s lease takes run for a move run that stopped: its rows go stale
    within a lease TTL of its last renewal, then each take waits what it owes. A take of a
    row that a live run still holds answers WriterStarting at its deadline, which is as
    long (`content_writer.take_for_operation`)."""
    return settings.content_writer_lease_ttl_seconds + content_writer.take_wait_s(None)


async def abort(entry: Entry, *, left_s: Callable[[], float] | None = None) -> None:
    """Abort `entry`'s unflipped move under the namespace's writer leases, which its run
    holds from its handover to the flip, so the move never flips after: the directory row
    `active` on the source again and the move `aborted`, in one transaction. The leases go
    back once it commits: the wait for the run's last announced write is `drop_aborted`'s.

    Its lease takes wait what a take owes (`content_writer.take_wait_s`), for an org
    deletion past its stop wait too: a move run is not a writer that wait counts, and one
    that stopped unheard may still have a write to the target under way that it never
    announced, such as its flip's `placement` row. StillSending, with nothing taken, when
    the time `left_s` gives is shorter than the takes may run (`lease_wait_s`)."""
    wait_s = lease_wait_s()
    if left_s is not None and left_s() < wait_s:
        raise StillSending(f"the abort's lease takes may wait {wait_s:.0f}s for the move's run")
    org, namespace = entry.org, entry.namespace
    async with content_writer.operation_leases(
        org, namespace, range(entry.writer_buckets), entry=entry
    ):
        async with content_directory.writing() as w:
            await content_directory.abort_move(w, org, namespace, entry.ns_id)
            await content_moves.abort(w.conn, org, namespace, entry.ns_id)


async def drop_aborted(
    entry: Entry, move: Move, *, left_s: Callable[[], float] | None = None
) -> None:
    """Once the write the aborted `move` last announced to its target answered, or its
    deadline passed, the target's `placement` row of the moved id `dropping` one generation
    above it, so the target's masking pass drops what the move copied; then the move ends.
    `entry` is the namespace's row now. A target a restore replaced only ends the move: no
    pass reaches it, and the restore deleted what the move copied from the copy that
    replaced it. A namespace erasure that stopped before this leaves the move open, and the
    next erasure or move of the namespace calls it. StillSending, with nothing written, when
    that deadline is further away than the time `left_s` gives."""
    shard = await content_directory.read_shard(move.target)
    if shard.state != content_directory.REPLACED:
        await _sent_out(move.org, move.move_id, left_s)
        c = await content_directory.writer_client(move.target)
        found = (await content_placement.rows(c, entry.org_id, [move.ns_id])).get(move.ns_id)
        if found is None or found.state not in ("dropping", "dropped"):
            copied = replace(entry, ns_id=move.ns_id)
            generation = max(entry.generation, found.generation if found else 0) + 1
            await content_placement.insert(
                c, [content_placement.placed_row(copied, "dropping", generation)]
            )
    await content_moves.end_aborted(move)


async def _sent_out(org: str, move_id: UUID, left_s: Callable[[], float] | None) -> None:
    """Wait until the write an aborted move announced to its target answered, or its
    deadline passed; StillSending, before any wait, when that deadline is further away than
    the time `left_s` gives."""
    while (until := await content_moves.sending_until(org, move_id)) is not None:
        left = (until - datetime.now(UTC)).total_seconds()
        if left <= 0:
            return
        if left_s is not None and left > left_s():
            raise StillSending(f"the aborted move's last write may land in {left:.0f}s")
        await asyncio.sleep(min(left, POLL_S))


__all__ = ["StillSending", "abort", "drop_aborted", "lease_wait_s"]

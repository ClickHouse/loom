"""I5 on content shards: each shard has a complete backup at the run's store, and no backup
to it failed.

A failed backup shows only in the workers' logs: `back_up` reports it and the server goes on
serving. `look` runs in a child under the deployment's settings (child.py `backups`), so it
lists the store with the servers' keys, while each shard writes its backups with its own
(dev/clickhouse-shard/backups.xml). `judge` is pure.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from scripts.gates.testsupport.fault_gate.oracle import Report

# How long a shard's backup may take to complete: seconds for the few rows the cases write.
WAIT_S: Final = 300.0
_POLL_S: Final = 2.0
# A shard keeps this table in memory, so it lists the backups since its container started,
# the workers' among them, and none is lost while the container runs.
_FAILED: Final = (
    # The message without the server's stack trace.
    "SELECT name, status, splitByString(', Stack trace', error)[1] AS why FROM system.backups "
    "WHERE status IN ('BACKUP_FAILED', 'BACKUP_CANCELLED') "
    "AND position(name, {under:String}) > 0 ORDER BY start_time"
)


@dataclass(frozen=True)
class ShardBackups:
    """What `look` found of one shard's backups: whether one is complete, each that failed,
    and the error of a read of them that failed."""

    shard: str
    complete: bool = False
    failed: tuple[str, ...] = ()
    unread: str = ""


def loaded(rows: Iterable[Mapping[str, Any]]) -> list[ShardBackups]:
    """The child's JSON answer (`look`)."""
    return [
        ShardBackups(str(r["shard"]), bool(r["complete"]), tuple(r["failed"]), str(r["unread"]))
        for r in rows
    ]


def shard_ref(shard: str) -> str:
    """How a violation names a shard."""
    return f"backups of {shard}"


def judge(shards: Iterable[str], found: Iterable[ShardBackups], report: Report) -> None:
    """I5 over the run's `shards`: one `found` leaves out has no backup. A shard with a failed
    backup is named for it alone, since its read did not wait for another to complete."""
    by_shard = {f.shard: f for f in found}
    for shard in shards:
        f = by_shard.get(shard, ShardBackups(shard))
        for line in f.failed:
            report.add("I5", shard_ref(shard), f"failed: {line}")
        if f.unread:
            report.add("I5", shard_ref(shard), f"not read: {f.unread}")
        elif not f.complete and not f.failed:
            report.add("I5", shard_ref(shard), "none is complete")


async def look(shards: Mapping[str, int]) -> list[dict[str, Any]]:
    """Each of `shards` (container name -> shard id) as `ShardBackups`, after one look of the
    `content_backups` worker, which starts the backup a shard is due: the workers' own hourly
    look may not have come yet. A shard is read until a backup of it is complete, or one
    failed, or `WAIT_S` passed."""
    from server.knowledge.app import content_backups

    await content_backups.run()
    until = time.monotonic() + WAIT_S
    return list(await asyncio.gather(*(_read(name, s, until) for name, s in shards.items())))


async def _read(name: str, shard: int, until: float) -> dict[str, Any]:
    from server.core import content_backups as backups
    from server.core import content_directory
    from server.knowledge.store import content_backups as store
    from server.settings import settings

    dest = backups.destination(settings.content_backup_destination)
    path = backups.shard_path(settings.cell_number, shard)
    found: dict[str, Any] = {"shard": name, "complete": False, "failed": [], "unread": ""}
    try:
        client = await content_directory.writer_client(shard)
        while True:
            listed = await store.listed(dest, path)
            rows = await client.query_all(_FAILED, {"under": f"{dest.url}/"})
            found["complete"] = any(b.complete for b in listed)
            found["failed"] = [f"{r['name']} {r['status']}: {r['why']}" for r in rows]
            if found["complete"] or found["failed"] or time.monotonic() >= until:
                return found
            await asyncio.sleep(_POLL_S)
    except Exception as e:  # noqa: BLE001 — a shard or a store not read is a violation of I5
        return {**found, "unread": f"{type(e).__name__}: {e}"}

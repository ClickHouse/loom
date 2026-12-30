"""I5 on content shards: each shard has a complete backup at the run's store, and no backup
to it failed.

A failed backup stops no request: `back_up` logs it and notes it on the worker's pass, whose
outcome and metric show it, and `loom doctor` fails once a shard has had no complete backup
for two intervals. The gate reads each shard and the store itself. Its second oracle has every
shard take a new backup, so the one the first oracle found does not pass it.

`look` runs in a child under the deployment's settings (child.py `backups`), so it lists the
store with the servers' keys, while each shard writes its backups with its own
(dev/clickhouse-shard/backups.xml). `judge` is pure.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import Any, Final

from scripts.gates.testsupport.fault_gate.oracle import Report

# How long the looks may take; then how long the shards are read, side by side, before the
# last read starts, which may take CALL_S as each read may: under 300 s in all. A backup of the few
# rows the cases write takes seconds. The reads' time starts once the looks end, so a backup
# the last look started late has all of it.
LOOK_S: Final = 120.0
READ_S: Final = 145.0
CALL_S: Final = 30.0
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
    """What `look` found of one shard's backups: whether one it asks for is complete, each
    that failed, why they could not be read, why the look at the shard failed where none it
    asks for is complete, and the newest complete one."""

    shard: str
    complete: bool = False
    failed: tuple[str, ...] = ()
    unread: str = ""
    look_error: str = ""
    newest: str = ""


def loaded(rows: Iterable[Mapping[str, Any]]) -> list[ShardBackups]:
    """The child's JSON answer (`look`)."""
    return [
        ShardBackups(
            shard=str(r["shard"]),
            complete=bool(r["complete"]),
            failed=tuple(r["failed"]),
            unread=str(r["unread"]),
            look_error=str(r["look_error"]),
            newest=str(r["newest"]),
        )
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
        elif f.look_error:
            report.add("I5", shard_ref(shard), f"none is complete, its look failed: {f.look_error}")
        elif not f.complete and not f.failed:
            report.add("I5", shard_ref(shard), "none is complete")


async def look(shards: Mapping[str, int], over: Mapping[str, str]) -> list[dict[str, Any]]:
    """Each of `shards` (container name -> shard id) as `ShardBackups`, after a look of the
    `content_backups` worker, which starts the backup a shard is due: the workers' own hourly
    look may not have come yet. `over`: each shard's newest backup at the look before this
    one, which does not count again, so every shard is due one now, whatever
    `content_backup_hours` says. The worker looks again while another process looks at a
    shard; looks not done after LOOK_S are cut, which counts as an error of the look at each
    shard. A shard is then read until a backup that counts is complete, or one failed, or
    READ_S passed; one that does not answer a read in CALL_S is `unread`. One whose look
    failed is read on only while it takes a backup, which that look or an earlier one
    started; without one that counts it then answers the `look_error`. An error of the
    look as a whole is raised: no shard was looked at."""
    from server.knowledge.app import content_backups
    from server.settings import settings
    from server.workers import pass_context

    if over:
        settings.content_backup_hours = 0  # this child's alone: it runs one command
    noted = pass_context.begin("content_backups")
    failed: dict[str, str] = {}
    try:
        async with asyncio.timeout(LOOK_S) as bound:
            while (await content_backups.run()).busy:
                await asyncio.sleep(_POLL_S)
                noted = pass_context.begin("content_backups")
    except TimeoutError:
        if not bound.expired():
            raise
        failed = dict.fromkeys(map(_failure_key, shards.values()), f"not done after {LOOK_S:g} s")
    # What the look reports of a shard's backups is judged from the shard and the store.
    reports = {
        c.__name__
        for c in (
            content_backups.BackupFailed,
            content_backups.BackupOverdue,
            content_backups.BackupLate,
        )
    }
    failed |= {what: f"{cls}: {msg}" for what, cls, msg in noted.failures if cls not in reports}
    reads = (
        _read(name, s, over.get(name, ""), failed.get(_failure_key(s), ""))
        for name, s in shards.items()
    )
    return list(await asyncio.gather(*reads))


def _failure_key(shard: int) -> str:
    """What the worker's pass notes a failure of its look at `shard` as."""
    return f"content shard {shard}"


async def _read(name: str, shard: int, over: str, look_error: str) -> dict[str, Any]:
    from server.core import content_directory

    found = asdict(ShardBackups(name))
    last = time.monotonic() + READ_S
    try:
        async with asyncio.timeout(CALL_S):
            client = await content_directory.writer_client(shard)
        while True:
            late = time.monotonic() >= last
            async with asyncio.timeout(CALL_S):
                running = await _read_once(found, client, shard, over)
            if found["complete"] or found["failed"]:
                return found
            if late or (look_error and not running):
                return {**found, "look_error": look_error}
            await asyncio.sleep(_POLL_S)
    except Exception as e:  # noqa: BLE001 — a shard or a store not read is a violation of I5
        return {**found, "unread": f"{type(e).__name__}: {str(e) or 'no answer'}"}


async def _read_once(found: dict[str, Any], client: Any, shard: int, over: str) -> bool:
    """Read the state of `shard` into `found`; whether it is taking a backup."""
    from server.core import content_backups as backups
    from server.knowledge.store import content_backups as store
    from server.settings import settings

    dest = backups.destination(settings.content_backup_destination)
    path = backups.shard_path(settings.cell_number, shard)
    # Before the listing, so a backup that ends in between is listed complete.
    running = await store.running(client, f"{dest.url}/{path}/")
    listed = await store.listed(dest, path)
    rows = await client.query_all(_FAILED, {"under": f"{dest.url}/"})
    # A backup's name starts with the time it started, so names sort by it.
    found["newest"] = max((b.name for b in listed if b.complete), default="")
    found["complete"] = found["newest"] > over
    found["failed"] = [f"{r['name']} {r['status']}: {r['why']}" for r in rows]
    return bool(running)

"""Backups of content shards (docs/architecture/content-shards.md#backups). Postgres
authority only: ClickHouse-only and Loom Lite have no content shards, never reach this
module and never read its settings.

A warehouse whose registry row names its ClickHouse Cloud service (`cloud_service`) is
backed up by that service, every table of every shard database in it, on the schedule its
backup configuration holds. Every other warehouse's shards are backed up here, by the
`content_backups` worker, to `content_backup_destination` (`server.core.content_backups`):
each look at a shard, under the shard's lease, reads the backups its service is taking,
lists the shard's backups at the destination, starts the backup the schedule calls for
(sent async: the service goes on with it after the statement returns) unless
`content_backup_concurrency` others run on that service, and deletes those no restore in
the window needs. A shard a restore runs on or restores into is left alone, and a shard's
first look after a restore of it ended starts a backup
(`server.knowledge.app.content_restore`). A shard a whole shard's restore replaced takes
no backup, and its backups are deleted once the shard it was restored into has one of its
own (`forget`). It reports a shard whose newest backup on its service failed, one whose
newest complete backup started more than two intervals ago, and one whose due backup waits
or starts once that newest complete one is an interval and two hours old.

`check_at_boot` refuses to start a deployment with such a warehouse and no destination (or
no boto3 to list and delete with), or with a Cloud warehouse and no API key to read its
backup configuration with, and logs a Cloud configuration that falls short of
`content_backup_hours` or `content_backup_window_days`. `loom doctor` fails on each of
these and on a shard with no complete backup in two intervals, and warns on a replaced
shard's database that its service, answering, still holds (`findings`).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from server.clients import clickhouse_cloud
from server.core import ch, content_directory, datetimes, leases, object_store, pg
from server.core import content_backups as backups
from server.core.content_directory import REPLACED, Shard, Warehouse
from server.knowledge.app import content_restore
from server.knowledge.store import content_backups as store
from server.knowledge.store import content_restores
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

# A look holds its shard's lease, `content-backup:<shard>`, while it lists, starts and
# deletes; it waits on no backup.
LEASE_KINDS: Final = ("content-backup",)
LEASE_TTL_S: Final = 60.0  # not a setting: renewed every sixth of it while held
NO_DESTINATION: Final = (
    "LOOM_CONTENT_BACKUP_DESTINATION is unset: name the object store prefix Loom backs "
    "content shards up to"
)
FAIL: Final = "FAIL"
WARN: Final = "WARN"
# Each replaced shard's read for `loom doctor`: a connect to a host that does not answer
# takes over 20 s, and the doctor's other findings must not wait on it.
_PROBE_S: Final = 10.0  # not a setting: a bound on one diagnostic read, not on serving


class BackupFailed(Exception):
    """A shard's newest backup on its service ended without being written."""


class BackupOverdue(Exception):
    """A shard's newest complete backup started more than two intervals ago."""


class BackupLate(Exception):
    """A shard's due backup waits or starts more than two hours after it fell due: later
    than the settings' check of the batch logs counts (`backups.late`)."""


@dataclass
class Result:
    shards: int = 0
    started: int = 0
    deleted: int = 0
    # Shards another process held the lease of.
    busy: int = 0
    # Shards whose due backup waits for the others running on their service.
    waiting: int = 0
    # Shards whose newest backup on their service failed.
    failed: int = 0
    # Shards whose newest complete backup started more than two intervals ago.
    overdue: int = 0
    # Shards not overdue whose due backup waits or starts more than two hours after it fell
    # due.
    late: int = 0


def _every() -> timedelta:
    return timedelta(hours=settings.content_backup_hours)


def _window() -> timedelta:
    return timedelta(days=settings.content_backup_window_days)


async def _warehouses() -> list[Warehouse]:
    """The registered warehouses by name, but those that hold only shards a restore
    replaced."""
    registry = await content_directory.registry()
    serving = {s.warehouse for s in registry.shards.values() if s.state != REPLACED}
    replaced = {s.warehouse for s in registry.shards.values()} - serving
    return [registry.warehouses[n] for n in sorted(registry.warehouses) if n not in replaced]


async def _walked() -> tuple[list[Shard], list[Shard], content_restores.Restores]:
    """The shards of the warehouses no ClickHouse Cloud service backs up, by id, but those
    an unfinished restore runs on or restores into: those a look backs up, and those a
    whole shard's restore replaced, whose backups it deletes; and the restores read."""
    registry = await content_directory.registry()
    ours = [
        s
        for _, s in sorted(registry.shards.items())
        if not registry.warehouses[s.warehouse].cloud_service
    ]
    if not ours:
        return [], [], content_restores.Restores()
    found = await content_restores.restores()
    left = [s for s in ours if s.shard not in found.skipped]
    serving = [s for s in left if s.state != REPLACED]
    return serving, [s for s in left if s.state == REPLACED], found


async def run() -> Result:
    """One look at every shard of the warehouses Loom backs up, and at the backups of each
    shard a restore replaced there."""
    result = Result()
    ours, replaced, restores = await _walked()
    if ours and not settings.content_backup_destination:
        raise RuntimeError(f"content backups: {NO_DESTINATION}")
    # With no destination, none holds a replaced shard's backups.
    if not ours and not (replaced and settings.content_backup_destination):
        pass_context.mark_idle()
        return result
    dest = backups.destination(settings.content_backup_destination)
    backed_up = {s.shard for s in ours}
    for shard in [*ours, *replaced]:
        pass_context.check_stop()
        try:
            async with leases.cluster_lease(f"content-backup:{shard.shard}", ttl_s=LEASE_TTL_S):
                if shard.state == REPLACED:
                    into = restores.replaced.get(shard.shard, 0)
                    await forget(shard, dest, result, into, backed_up)
                else:
                    await back_up(shard, dest, result, restores.ended.get(shard.shard))
            result.shards += 1
        except leases.LeaseBusy:
            result.busy += 1
        except Exception as e:  # noqa: BLE001 — one shard's failure must not stop the rest
            log.warning("content backups: shard %d left for the next look: %s", shard.shard, e)
            pass_context.note_failure(e, f"content shard {shard.shard}")
    return result


async def forget(
    shard: Shard,
    dest: backups.Destination,
    result: Result,
    into: int,
    backed_up: Collection[int],
) -> None:
    """Delete the backups of `shard`, which a whole shard's restore replaced by shard
    `into`, once `into` has a complete backup of its own or is not a shard this look backs
    up (`backed_up`): one replaced or being restored itself, whose run needed such a backup,
    or one its ClickHouse Cloud service backs up. No restore reads a replaced shard's
    backups, but until then they and the batch logs are the only copy of what `into`
    holds."""
    path = backups.shard_path(settings.cell_number, shard.shard)
    listed = await store.listed(dest, path)
    if not listed:
        return
    if into in backed_up:
        own = await store.listed(dest, backups.shard_path(settings.cell_number, into))
        if not any(b.complete for b in own):
            return
    for b in listed:
        pass_context.check_stop()
        await store.delete(dest, f"{path}/{b.name}")
        result.deleted += 1


async def forget_dropped(shard: Shard, c: ch.ContentShardClient) -> bool:
    """Delete every backup of `shard`, a dedicated shard an org deletion dropped, which holds
    no other org, under the shard's lease, through `c` on its warehouse's writer service:
    False, deleting none, while a look at the shard holds the lease, which may start one, or
    that service still takes one of them, since it would land after the deletion. True with
    no destination, which holds none."""
    if not settings.content_backup_destination:
        return True
    dest = backups.destination(settings.content_backup_destination)
    path = backups.shard_path(settings.cell_number, shard.shard)
    try:
        async with leases.cluster_lease(f"content-backup:{shard.shard}", ttl_s=LEASE_TTL_S):
            if any(p.startswith(f"{path}/") for p in await store.running(c, f"{dest.url}/")):
                return False
            for b in await store.listed(dest, path):
                await store.delete(dest, f"{path}/{b.name}")
    except leases.LeaseBusy:
        return False
    return True


# -- an org's move between cells (docs/architecture/cells.md#content-shards) ---------------


async def backed_up_since(shard: int, since: datetime | None) -> bool:
    """Whether this cell holds a complete backup of shard `shard` that started after
    `since`, any when None; never with no destination."""
    if not settings.content_backup_destination:
        return False
    dest = backups.destination(settings.content_backup_destination)
    listed = await store.listed(dest, backups.shard_path(settings.cell_number, shard))
    return any(b.complete and (since is None or b.started_at > since) for b in listed)


async def taking(c: ch.ContentShardClient, url: str, cell: int, shard: int) -> bool:
    """Whether the shard's service `c` is taking a backup of shard `shard` into cell
    `cell`'s directory at destination `url`."""
    path = backups.shard_path(cell, shard)
    running = await store.running(c, f"{backups.destination(url).url}/")
    return any(p.startswith(f"{path}/") for p in running)


async def forget_cell(url: str, cell: int, shard: int) -> int:
    """Delete every backup of shard `shard` that cell `cell` took at destination `url`, a
    cell that no longer holds the shard and so never deletes them itself. How many."""
    dest = backups.destination(url)
    path = backups.shard_path(cell, shard)
    listed = await store.listed(dest, path)
    for b in listed:
        await store.delete(dest, f"{path}/{b.name}")
    return len(listed)


async def back_up(
    shard: Shard, dest: backups.Destination, result: Result, restored: datetime | None
) -> None:
    """One look at `shard`: start the backup its schedule calls for unless
    `content_backup_concurrency` others run on its service, delete the ones no restore in
    the window needs, and report a failed, overdue or late backup. A restore of the shard
    that ended at `restored` makes a backup due once no backup started since. The backups
    running are read before the listing, so a backup that ends in between is listed
    complete, never taken for a failed one."""
    ch.set_query_tag("content_backups")
    c = await content_directory.writer_client(shard.shard)
    path = backups.shard_path(settings.cell_number, shard.shard)
    under = f"{dest.url}/"
    running = await store.running(c, under)
    newest = await store.newest(c, f"{under}{path}/")
    listed = await store.listed(dest, path)
    now = await store.now(c)
    own = {p.removeprefix(f"{path}/") for p in running if p.startswith(f"{path}/")}
    todo = backups.plan(listed, own, now, every=_every(), window=_window(), restored=restored)
    waits = todo.take is not None and len(running) - len(own) >= settings.content_backup_concurrency
    if waits:
        result.waiting += 1
    elif todo.take is not None:
        base = dest.target(f"{path}/{todo.base}") if todo.base else None
        backup_id = f"loom-content-{settings.cell_number}-{shard.shard}-{todo.take}"
        await store.start(c, shard.database, dest.target(f"{path}/{todo.take}"), base, backup_id)
        result.started += 1
    for name in todo.drop:
        pass_context.check_stop()
        await store.delete(dest, f"{path}/{name}")
        result.deleted += 1
    if newest is not None and newest.status not in (store.RUNNING, store.CREATED):
        result.failed += 1
        _report(shard, BackupFailed(f"{newest.path} ended {newest.status}: {newest.error}"))
    # A shard with no complete backup yet runs its first one, or reports it failed above.
    if any(b.complete for b in listed) and backups.overdue(listed, now, _every()):
        result.overdue += 1
        _report(shard, BackupOverdue(_overdue_text()))
    elif todo.take is not None and backups.late(listed, now, _every()):
        result.late += 1
        _report(shard, BackupLate(_late_text(waits)))


def _late_text(waits: bool) -> str:
    if waits:
        limit = settings.content_backup_concurrency
        return f"the backup due over two hours ago waits: its service runs {limit} at once"
    return "the backup due over two hours ago starts only now"


def _overdue_text() -> str:
    return f"no complete backup started in the last {2 * settings.content_backup_hours} h"


def _report(shard: Shard, e: Exception) -> None:
    log.warning("content backups: shard %d: %s", shard.shard, e)
    pass_context.note_failure(e, f"content shard {shard.shard}")


def _destination_refusal(warehouses: list[Warehouse]) -> str | None:
    """Why Loom cannot back up the shards of the warehouses it backs up: no destination, or
    no boto3 to list and delete with."""
    ours = [w.name for w in warehouses if not w.cloud_service]
    if not ours:
        return None
    if not settings.content_backup_destination:
        return f"content warehouses {', '.join(ours)}: {NO_DESTINATION}"
    try:
        object_store.require_boto3("LOOM_CONTENT_BACKUP_DESTINATION")
    except RuntimeError as e:
        return str(e)
    return None


def _cloud_refusal(warehouses: list[Warehouse]) -> str | None:
    """Why no Cloud warehouse's backup configuration can be read: no API key."""
    clouds = [w for w in warehouses if w.cloud_service]
    if not clouds or (settings.content_cloud_api_key and settings.content_cloud_organization):
        return None
    return (
        f"content warehouses {', '.join(w.name for w in clouds)} name their ClickHouse Cloud "
        "service: set LOOM_CONTENT_CLOUD_API_KEY and LOOM_CONTENT_CLOUD_ORGANIZATION to read "
        "their backup configuration"
    )


async def _cloud_findings(warehouses: list[Warehouse]) -> list[tuple[str, str]]:
    """Each Cloud warehouse whose backup configuration falls short (FAIL), and the ones
    whose configuration was not read (WARN); none without an API key."""
    if _cloud_refusal(warehouses) is not None:
        return []
    clouds = [w for w in warehouses if w.cloud_service]
    found: list[tuple[str, str]] = []
    for i, w in enumerate(clouds):
        try:
            configured = await clickhouse_cloud.backup_configuration(w.cloud_service)
        except clickhouse_cloud.CloudApiError as e:
            # One read the API does not answer is enough to wait for: the rest are not sent.
            names = ", ".join(u.name for u in clouds[i:])
            found.append((WARN, f"content warehouses {names}: backup configuration not read: {e}"))
            break
        why = backups.schedule_refusal(
            configured.period_hours, configured.retention_hours, every=_every(), window=_window()
        )
        if why is not None:
            found.append((FAIL, f"content warehouse {w.name}: its ClickHouse Cloud service {why}"))
    return found


async def _overdue(ours: list[Shard]) -> list[tuple[str, str]]:
    """The shards Loom backs up with no complete backup started in two intervals (FAIL)."""
    if not ours:
        return []
    dest = backups.destination(settings.content_backup_destination)
    now = datetimes.utc_now()
    late = []
    for shard in ours:
        listed = await store.listed(dest, backups.shard_path(settings.cell_number, shard.shard))
        if backups.overdue(listed, now, _every()):
            late.append(str(shard.shard))
    if not late:
        return []
    return [(FAIL, f"content shards {', '.join(late)}: {_overdue_text()}")]


async def _left_over() -> list[tuple[str, str]]:
    """Each shard a whole shard's restore replaced whose database its service still holds,
    which the run could not drop or clear, with what removes it (WARN,
    `content_restore.leftover`). The shards are read side by side, each for at most
    `_PROBE_S`: a replaced shard's service is often the one whose loss caused its restore,
    and one that does not answer has nothing to report."""
    registry = await content_directory.registry()
    replaced = [s for _, s in sorted(registry.shards.items()) if s.state == REPLACED]
    if not replaced:
        return []
    # A run that has not ended drops the database itself.
    done = (await content_restores.restores()).replaced
    found = await asyncio.gather(*(_still_held(s) for s in replaced if s.shard in done))
    return [(WARN, text) for text in found if text]


async def _still_held(shard: Shard) -> str:
    """What the database of replaced shard `shard` still holds (`Leftover.describe`), or ''
    for nothing, and for a service that does not answer within `_PROBE_S`."""
    try:
        async with asyncio.timeout(_PROBE_S):
            left = await content_restore.leftover(shard)
    except Exception as e:  # noqa: BLE001 — a replaced shard's service need not answer
        log.info("content backups: replaced shard %d not read: %r", shard.shard, e)
        return ""
    return "" if left is None else left.describe()


async def findings() -> list[tuple[str, str]]:
    """What keeps the registered warehouses from a window of restorable backups, each as
    (FAIL or WARN, text), for `loom doctor`: what the boot refuses, a Cloud configuration
    that falls short and a shard Loom backs up with no complete backup started in two
    intervals (FAIL), a Cloud configuration not read (WARN), and the database a shard a
    restore replaced left on a service that answers (WARN). Empty under ClickHouse-only."""
    if not pg.enabled():
        return []
    warehouses = await _warehouses()
    destination = _destination_refusal(warehouses)
    cloud = _cloud_refusal(warehouses)
    found = [(FAIL, text) for text in (destination, cloud) if text]
    found += await _cloud_findings(warehouses)
    if destination is None:
        found += await _overdue((await _walked())[0])
    return found + await _left_over()


async def check_at_boot() -> None:
    """Refuse to start when a warehouse Loom backs up has no destination or no boto3, or a
    Cloud warehouse no API key; log a Cloud configuration that falls short or was not read,
    which a change in the Cloud console can bring about while the deployment runs."""
    warehouses = await _warehouses()
    refusals = [t for t in (_destination_refusal(warehouses), _cloud_refusal(warehouses)) if t]
    if refusals:
        raise RuntimeError("refusing to start: " + "; ".join(refusals))
    for _, text in await _cloud_findings(warehouses):
        log.warning("content backups: %s", text)

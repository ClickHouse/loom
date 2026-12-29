"""Backups of content shards (docs/architecture/content-shards.md#backups). Postgres
authority only: ClickHouse-only and Loom Lite have no content shards, never reach this
module and never read its settings.

A warehouse whose registry row names its ClickHouse Cloud service (`cloud_service`) is
backed up by that service, every table of every shard database in it, on the schedule its
backup configuration holds. Every other warehouse's shards are backed up here, by the
`content_backups` worker, to `content_backup_destination` (`server.core.content_backups`):
each look at a shard, under the shard's lease, reads the backups its service is taking,
lists the shard's backups at the destination, starts the backup the schedule calls for
(sent async: the service goes on with it after the statement returns) and deletes those no
restore in the window needs.

`check_at_boot` refuses to start a deployment with such a warehouse and no destination (or
no boto3 to list and delete with), and one with a Cloud warehouse whose backup
configuration backs up less often than `content_backup_hours` or keeps backups less than
`content_backup_window_days`; `loom doctor` reports the same (`findings`).
"""

from __future__ import annotations

import importlib.util
import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Final

from server.clients import clickhouse_cloud
from server.core import ch, content_directory, leases, pg
from server.core import content_backups as backups
from server.core.content_directory import Shard
from server.knowledge.store import content_backups as store
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

# A look holds its shard's lease, `content-backup:<shard>`, while it lists, starts and
# deletes; it waits on no backup.
LEASE_KINDS: Final = ("content-backup",)
LEASE_TTL_S: Final = 60.0  # not a setting: renewed every sixth of it while held
NO_DESTINATION: Final = (
    "LOOM_CONTENT_BACKUP_DESTINATION is unset: name the object store prefix Loom backs "
    "their shards up to"
)
FAIL: Final = "FAIL"
WARN: Final = "WARN"


@dataclass
class Result:
    shards: int = 0
    started: int = 0
    deleted: int = 0
    # Shards another process held the lease of.
    busy: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "shards": self.shards,
            "started": self.started,
            "deleted": self.deleted,
            "busy": self.busy,
        }


def _every() -> timedelta:
    return timedelta(hours=settings.content_backup_hours)


def _window() -> timedelta:
    return timedelta(days=settings.content_backup_window_days)


async def run() -> Result:
    """One look at every shard of the warehouses Loom backs up."""
    result = Result()
    registry = await content_directory.registry()
    ours = [
        s
        for _, s in sorted(registry.shards.items())
        if not registry.warehouses[s.warehouse].cloud_service
    ]
    if not ours:
        pass_context.mark_idle()
        return result
    if not settings.content_backup_destination:
        raise RuntimeError(f"content backups: {NO_DESTINATION}")
    dest = backups.destination(settings.content_backup_destination)
    for shard in ours:
        pass_context.check_stop()
        try:
            async with leases.cluster_lease(f"content-backup:{shard.shard}", ttl_s=LEASE_TTL_S):
                await back_up(shard, dest, result)
            result.shards += 1
        except leases.LeaseBusy:
            result.busy += 1
        except Exception as e:  # noqa: BLE001 — one shard's failure must not stop the rest
            log.warning("content backups: shard %d left for the next look: %s", shard.shard, e)
            pass_context.note_failure(e, f"content shard {shard.shard}")
    return result


async def back_up(shard: Shard, dest: backups.Destination, result: Result) -> None:
    """One look at `shard`: start the backup its schedule calls for and delete the ones no
    restore in the window needs. The backups running are read before the listing, so a
    backup that ends in between is listed complete, never taken for a failed one."""
    ch.set_query_tag("content_backups")
    c = await content_directory.writer_client(shard.shard)
    path = backups.shard_path(settings.cell_number, shard.shard)
    running = await store.running(c, f"{dest.url}/{path}/")
    listed = await store.listed(dest, path)
    now = await store.now(c)
    todo = backups.plan(listed, running, now, every=_every(), window=_window())
    if todo.take is not None:
        base = dest.target(f"{path}/{todo.base}") if todo.base else None
        backup_id = f"loom-content-{settings.cell_number}-{shard.shard}-{todo.take}"
        await store.start(c, shard.database, dest.target(f"{path}/{todo.take}"), base, backup_id)
        result.started += 1
    for name in todo.drop:
        pass_context.check_stop()
        await store.delete(dest, f"{path}/{name}")
        result.deleted += 1


async def findings() -> list[tuple[str, str]]:
    """What keeps the registered warehouses from a window of restorable backups, each as
    (FAIL or WARN, text): a warehouse Loom backs up with no destination or no boto3, a Cloud
    warehouse with no API key or whose configuration falls short (FAIL), one whose
    configuration could not be read (WARN). Empty under ClickHouse-only."""
    if not pg.enabled():
        return []
    registered = (await content_directory.registry()).warehouses
    warehouses = [registered[name] for name in sorted(registered)]
    found: list[tuple[str, str]] = []
    ours = [w.name for w in warehouses if not w.cloud_service]
    if ours and not settings.content_backup_destination:
        found.append((FAIL, f"content warehouses {', '.join(ours)}: {NO_DESTINATION}"))
    elif ours and importlib.util.find_spec("boto3") is None:
        found.append((FAIL, "LOOM_CONTENT_BACKUP_DESTINATION needs boto3 (the `aws` extra)"))
    clouds = [w for w in warehouses if w.cloud_service]
    if clouds and not (settings.content_cloud_api_key and settings.content_cloud_organization):
        names = ", ".join(w.name for w in clouds)
        found.append(
            (
                FAIL,
                f"content warehouses {names} name their ClickHouse Cloud service: set "
                "LOOM_CONTENT_CLOUD_API_KEY and LOOM_CONTENT_CLOUD_ORGANIZATION to read "
                "their backup configuration",
            )
        )
        return found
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


async def check_at_boot() -> None:
    """Refuse to start on a FAIL finding; log a WARN one."""
    found = await findings()
    for grade, text in found:
        if grade == WARN:
            log.warning("content backups: %s", text)
    fails = [text for grade, text in found if grade == FAIL]
    if fails:
        raise RuntimeError("refusing to start: " + "; ".join(fails))

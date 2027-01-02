"""The ClickHouse Cloud API (`content_cloud_api_url`), called with the key
`content_cloud_api_key` (`<key id>:<key secret>`, which needs the
`control-plane:service:view-backups` permission) in the organization
`content_cloud_organization`: a service's backup configuration, which the content shards'
backup check reads back (`server.knowledge.app.content_backups`), one of its backups,
whose start a content shard's restore replays its batch logs from
(`server.knowledge.app.content_restore`), and the list of its backups, in which the content
cutover waits for the first complete one since its copy
(`server.knowledge.app.content_cutover_run`)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final
from urllib.parse import quote

import httpx

from server.clients._http import new_client
from server.core.datetimes import as_aware_utc
from server.settings import settings

_TIMEOUT_S: Final = 10.0  # not a setting: a bound on one check's read, not on serving


class CloudApiError(Exception):
    """The API could not be reached, refused the call or answered no configuration."""


@dataclass(frozen=True)
class BackupConfiguration:
    """A service's backup schedule: hours between backups, and hours each is kept."""

    period_hours: float
    retention_hours: float


@dataclass(frozen=True)
class Backup:
    """One of a service's backups: its id, its status (`done` once complete) and when it
    started."""

    id: str
    status: str
    started_at: datetime


async def _get(service: str, path: str, what: str) -> Any:
    """The `result` of a GET of `path` under service `service`, which holds its `what`;
    CloudApiError for no answer."""
    key_id, _, secret = settings.content_cloud_api_key.partition(":")
    url = (
        f"{settings.content_cloud_api_url.rstrip('/')}/v1/organizations/"
        f"{quote(settings.content_cloud_organization, safe='')}/services/"
        f"{quote(service, safe='')}/{path}"
    )
    try:
        # A client of its own: the boot, `loom doctor` and a restore read once, each on its
        # own loop.
        async with new_client(timeout=_TIMEOUT_S) as client:
            resp = await client.get(url, auth=(key_id, secret))
    except httpx.HTTPError as e:
        raise CloudApiError(f"the ClickHouse Cloud API did not answer ({type(e).__name__})") from e
    if resp.status_code != 200:
        raise CloudApiError(f"the ClickHouse Cloud API answered {resp.status_code}")
    try:
        return resp.json()["result"]
    except (ValueError, KeyError, TypeError) as e:
        raise CloudApiError(f"the ClickHouse Cloud API answered no {what}") from e


def _backup(result: Any) -> Backup:
    try:
        started = datetime.fromisoformat(str(result["startedAt"]).replace("Z", "+00:00"))
        return Backup(str(result["id"]), str(result["status"]), as_aware_utc(started))
    except (ValueError, KeyError, TypeError) as e:
        raise CloudApiError("the ClickHouse Cloud API answered no backup") from e


async def backup(service: str, backup_id: str) -> Backup:
    """Backup `backup_id` of service `service`; CloudApiError for no answer."""
    return _backup(await _get(service, f"backups/{quote(backup_id, safe='')}", "backup"))


async def backups(service: str) -> list[Backup]:
    """The backups service `service` holds; CloudApiError for no answer."""
    result = await _get(service, "backups", "backups")
    if not isinstance(result, list):
        raise CloudApiError("the ClickHouse Cloud API answered no backups")
    return [_backup(r) for r in result]


async def backup_configuration(service: str) -> BackupConfiguration:
    """The backup configuration of service `service`; CloudApiError for no answer."""
    result = await _get(service, "backupConfiguration", "backup configuration")
    try:
        return BackupConfiguration(
            float(result["backupPeriodInHours"]), float(result["backupRetentionPeriodInHours"])
        )
    except (ValueError, KeyError, TypeError) as e:
        raise CloudApiError("the ClickHouse Cloud API answered no backup configuration") from e

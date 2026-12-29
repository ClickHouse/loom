"""The ClickHouse Cloud API (`content_cloud_api_url`), called with the key
`content_cloud_api_key` (`<key id>:<key secret>`, which needs the
`control-plane:service:view-backups` permission) in the organization
`content_cloud_organization`: a service's backup configuration, which the content shards'
backup check reads back (`server.knowledge.app.content_backups`)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final
from urllib.parse import quote

import httpx

from server.clients._http import new_client
from server.settings import settings

_TIMEOUT_S: Final = 10.0  # not a setting: a bound on one check's read, not on serving


class CloudApiError(Exception):
    """The API could not be reached, refused the call or answered no configuration."""


@dataclass(frozen=True)
class BackupConfiguration:
    """A service's backup schedule: hours between backups, and hours each is kept."""

    period_hours: float
    retention_hours: float


async def backup_configuration(service: str) -> BackupConfiguration:
    """The backup configuration of service `service`; CloudApiError for no answer."""
    key_id, _, secret = settings.content_cloud_api_key.partition(":")
    url = (
        f"{settings.content_cloud_api_url.rstrip('/')}/v1/organizations/"
        f"{quote(settings.content_cloud_organization, safe='')}/services/"
        f"{quote(service, safe='')}/backupConfiguration"
    )
    try:
        # A client of its own: the boot and `loom doctor` read once, each on its own loop.
        async with new_client(timeout=_TIMEOUT_S) as client:
            resp = await client.get(url, auth=(key_id, secret))
    except httpx.HTTPError as e:
        raise CloudApiError(f"the ClickHouse Cloud API did not answer ({type(e).__name__})") from e
    if resp.status_code != 200:
        raise CloudApiError(f"the ClickHouse Cloud API answered {resp.status_code}")
    try:
        result = resp.json()["result"]
        return BackupConfiguration(
            float(result["backupPeriodInHours"]), float(result["backupRetentionPeriodInHours"])
        )
    except (ValueError, KeyError, TypeError) as e:
        raise CloudApiError("the ClickHouse Cloud API answered no backup configuration") from e

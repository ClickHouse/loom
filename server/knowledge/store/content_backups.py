"""The statements of a content shard's backups (`server.core.content_backups`): on the
shard's writer service, its clock, the backups it has taken or is taking under
`content_backup_destination` and the `BACKUP DATABASE` that starts one; at the destination,
through the S3 API, the listing of the shard's backups and the deletion of one.

The S3 calls block and run in a thread, and so does the client's first build, which imports
boto3 and walks its credential chain. A versioned bucket keeps a deleted backup's objects as
noncurrent versions until its lifecycle rule expires them
(docs/architecture/content-shards.md#backups)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final

from clickhouse_connect.driver.binding import quote_identifier

from server.core import ch, object_store
from server.core.content_backups import Backup, Destination, parse
from server.core.datetimes import as_aware_utc

# The file ClickHouse writes last: a backup without it is running or failed.
MARKER: Final = ".backup"
# The `system.backups` statuses of a backup running and of one written whole.
RUNNING: Final = "CREATING_BACKUP"
CREATED: Final = "BACKUP_CREATED"

_NOW = "/* content:backup_now */ SELECT now64(3) AS now"
# The backups this server is taking whose target names `under`.
_RUNNING = (
    "/* content:backups_running */ SELECT name FROM system.backups "
    "WHERE status = 'CREATING_BACKUP' AND position(name, {under:String}) > 0"
)
# The newest backup this server has taken or is taking since it started whose target names
# `under`. A restore's row names its backup the same way, and is left out by its status.
_NEWEST = (
    "/* content:backup_newest */ SELECT name, status, error FROM system.backups "
    "WHERE status IN ('CREATING_BACKUP', 'BACKUP_CREATED', 'BACKUP_FAILED', 'BACKUP_CANCELLED') "
    "AND position(name, {under:String}) > 0 ORDER BY start_time DESC LIMIT 1"
)


@dataclass(frozen=True)
class Taken:
    """A backup the shard's service has taken or is taking: its path under the URL it was
    read by, and its status and error in `system.backups`."""

    path: str
    status: str
    error: str


async def now(c: ch.ContentShardClient) -> datetime:
    """The clock of the shard's service, which names each backup by its start."""
    row = await c.query_one(_NOW)
    if row is None:
        raise RuntimeError("a content shard did not answer its clock")
    at: datetime = row["now"]
    return as_aware_utc(at)


def _path(target: str, under: str) -> str:
    # A target reads `S3('<under><path>/'…)`, and no path holds a quote.
    return target.partition(under)[2].partition("'")[0].rstrip("/")


async def running(c: ch.ContentShardClient, under: str) -> set[str]:
    """The paths under the destination URL `under` of the backups the shard's service is
    taking."""
    rows = await c.query_all(_RUNNING, {"under": under})
    return {_path(str(r["name"]), under) for r in rows}


async def newest(c: ch.ContentShardClient, under: str) -> Taken | None:
    """The newest backup under the destination URL `under` that the shard's service has
    taken or is taking since it started; None for none."""
    row = await c.query_one(_NEWEST, {"under": under})
    if row is None:
        return None
    return Taken(_path(str(row["name"]), under), str(row["status"]), str(row["error"]))


def backup_sql(database: str, target: str, base: str | None, backup_id: str) -> str:
    """The `BACKUP` of every table of `database` to `target`, incremental on `base` where
    given, sent async: the server goes on with it after the statement returns."""
    on = f", base_backup = {base}" if base else ""
    return (
        f"/* content:backup */ BACKUP DATABASE {quote_identifier(database)} TO {target} "
        f"SETTINGS id = '{backup_id}'{on} ASYNC"
    )


async def start(
    c: ch.ContentShardClient, database: str, target: str, base: str | None, backup_id: str
) -> None:
    await c.execute(backup_sql(database, target, base, backup_id), settings=ch.UNTIMED)


async def _client(dest: Destination) -> Any:
    return await asyncio.to_thread(object_store.client_at, dest.endpoint, dest.region)


async def listed(dest: Destination, path: str) -> list[Backup]:
    """The backups under the shard directory `path` at `dest`, each complete where its
    `.backup` file is there; a directory of another name is not a backup."""
    client = await _client(dest)
    prefix = dest.key(path) + "/"
    names: list[str] = []
    page: dict[str, Any] = {"IsTruncated": True}
    request: dict[str, Any] = {"Bucket": dest.bucket, "Prefix": prefix, "Delimiter": "/"}
    while page.get("IsTruncated"):
        if page.get("NextContinuationToken"):
            request["ContinuationToken"] = page["NextContinuationToken"]
        page = await asyncio.to_thread(client.list_objects_v2, **request)
        names += [p["Prefix"][len(prefix) :].rstrip("/") for p in page.get("CommonPrefixes", [])]
    found = []
    for name in names:
        backup = parse(name, complete=False)
        if backup is not None:
            complete = await _exists(client, dest.bucket, f"{prefix}{name}/{MARKER}")
            found.append(replace(backup, complete=complete))
    return found


async def _exists(client: Any, bucket: str, key: str) -> bool:
    try:
        await asyncio.to_thread(client.head_object, Bucket=bucket, Key=key)
    except Exception as e:
        if object_store.error_code(e) in object_store.MISSING:
            return False
        raise
    return True


async def delete(dest: Destination, path: str) -> None:
    """Delete every object of the backup at `path`, its `.backup` file first, so a backup
    whose deletion stops midway is never listed complete."""
    client = await _client(dest)
    prefix = dest.key(path) + "/"
    await asyncio.to_thread(client.delete_object, Bucket=dest.bucket, Key=prefix + MARKER)
    while True:
        page = await asyncio.to_thread(
            client.list_objects_v2,
            Bucket=dest.bucket,
            Prefix=prefix,
            MaxKeys=object_store.DELETE_BATCH,
        )
        keys = [o["Key"] for o in page.get("Contents", [])]
        if not keys:
            return
        answer = await asyncio.to_thread(
            client.delete_objects,
            Bucket=dest.bucket,
            Delete={"Objects": [{"Key": k} for k in keys], "Quiet": True},
        )
        if kept := answer.get("Errors"):
            raise RuntimeError(
                f"the backup store kept {len(kept)} object(s) of {path}: {kept[0].get('Code')}"
            )

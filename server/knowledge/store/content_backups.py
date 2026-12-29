"""The statements of a content shard's backups (`server.core.content_backups`): on the
shard's writer service, its clock, the backups of the shard running there and the
`BACKUP DATABASE` that starts one; at `content_backup_destination`, through the S3 API,
the listing of the shard's backups and the deletion of one.

The S3 calls block and run in a thread. A versioned bucket keeps a deleted backup's
objects as noncurrent versions until its lifecycle rule expires them
(docs/architecture/content-shards.md#backups)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

from clickhouse_connect.driver.binding import quote_identifier

from server.core import ch, object_store
from server.core.content_backups import Backup, Destination, parse
from server.core.datetimes import as_aware_utc

# The file ClickHouse writes last: a backup without it is running or failed.
MARKER = ".backup"
# Keys of one listing page, and of one DeleteObjects request.
_PAGE = 1000  # not a setting: the S3 API's limit
_MISSING = ("404", "NoSuchKey", "NotFound")

_NOW = "/* content:backup_now */ SELECT now64(3) AS now"
# The backups this server is taking now whose target names `under`, by target.
_RUNNING = (
    "/* content:backups_running */ SELECT name FROM system.backups "
    "WHERE status = 'CREATING_BACKUP' AND position(name, {under:String}) > 0"
)


async def now(c: ch.ContentShardClient) -> datetime:
    """The clock of the shard's service, which names each backup by its start."""
    row = await c.query_one(_NOW)
    if row is None:
        raise RuntimeError("a content shard did not answer its clock")
    at: datetime = row["now"]
    return as_aware_utc(at)


async def running(c: ch.ContentShardClient, under: str) -> set[str]:
    """The names of the backups whose target names them after `under` that the shard's
    service is taking now."""
    rows = await c.query_all(_RUNNING, {"under": under})
    return {str(r["name"]).partition(under)[2].split("/")[0] for r in rows}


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
    await c.execute(backup_sql(database, target, base, backup_id))


def _client(dest: Destination) -> Any:
    return object_store.client_at(dest.endpoint, dest.region)


async def listed(dest: Destination, path: str) -> list[Backup]:
    """The backups under the shard directory `path` at `dest`, each complete where its
    `.backup` file is there; a directory of another name is not a backup."""
    client = _client(dest)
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
        complete = await _exists(client, dest.bucket, f"{prefix}{name}/{MARKER}")
        backup = parse(name, complete=complete)
        if backup is not None:
            found.append(backup)
    return found


async def _exists(client: Any, bucket: str, key: str) -> bool:
    try:
        await asyncio.to_thread(client.head_object, Bucket=bucket, Key=key)
    except Exception as e:
        code = (getattr(e, "response", None) or {}).get("Error", {}).get("Code", "")
        if str(code) in _MISSING:
            return False
        raise
    return True


async def delete(dest: Destination, path: str) -> int:
    """Delete every object of the backup at `path`, its `.backup` file first, so a backup
    whose deletion stops midway is never listed complete. The objects deleted."""
    client = _client(dest)
    prefix = dest.key(path) + "/"
    await asyncio.to_thread(client.delete_object, Bucket=dest.bucket, Key=prefix + MARKER)
    deleted = 0
    while True:
        page = await asyncio.to_thread(
            client.list_objects_v2, Bucket=dest.bucket, Prefix=prefix, MaxKeys=_PAGE
        )
        keys = [o["Key"] for o in page.get("Contents", [])]
        if not keys:
            return deleted
        answer = await asyncio.to_thread(
            client.delete_objects,
            Bucket=dest.bucket,
            Delete={"Objects": [{"Key": k} for k in keys], "Quiet": True},
        )
        if kept := answer.get("Errors"):
            raise RuntimeError(
                f"the backup store kept {len(kept)} object(s) of {path}: {kept[0].get('Code')}"
            )
        deleted += len(keys)

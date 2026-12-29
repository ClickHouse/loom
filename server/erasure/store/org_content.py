"""An org deletion's statements on content shards and their warehouses' services
(docs/architecture/content-shards.md#deleting-an-org). Postgres mode only: ClickHouse-only
and Loom Lite never call this module."""

from __future__ import annotations

from typing import Final

from clickhouse_connect.driver.binding import quote_identifier

from server.core import ch
from server.core.ch_errors import error_code
from server.core.schema.preflight import CLUSTER_DOESNT_EXIST
from server.core.vectors.index import warm
from server.settings import settings

# Each replica's cached bytes, every replica of the service answering: a replica that does
# not answer fails the read (`skip_unavailable_shards` 0).
_CACHED_EACH: Final = (
    "SELECT hostName() AS replica, toUInt64(sum(size)) AS cached FROM system.filesystem_cache"
)
_CACHED: Final = (
    "/* content:org_delete_cache */ SELECT count() AS replicas, sum(cached) AS cached "
    "FROM {replicas}"
)
_EVERY_REPLICA: Final = {"skip_unavailable_shards": 0}


async def drop_database(c: ch.ContentShardClient, database: str) -> None:
    """Drop a dedicated shard's database whole, every table and part with it, returned once
    every replica dropped it. `database` is a registered shard's name, which registration
    holds to `[a-z][a-z0-9_]*`: a statement cannot bind an identifier."""
    await c.execute(f"/* content:org_delete_drop */ DROP DATABASE IF EXISTS {database} SYNC")


async def drop_cache(c: ch.ContentShardClient) -> None:
    """Drop the whole filesystem cache of the service behind `c`, on every replica of the
    deployment's cluster where it names one (`LOOM_CH_CLUSTER`)."""
    on = f" ON CLUSTER {quote_identifier(settings.ch_cluster)}" if settings.ch_cluster else ""
    try:
        await c.execute(f"/* content:org_delete_cache_drop */ SYSTEM DROP FILESYSTEM CACHE{on}")
    except Exception as e:
        if not on or error_code(e) != CLUSTER_DOESNT_EXIST:
            raise
        # A service that does not know the cluster drops its own cache; the read back
        # judges whether every replica's is empty.
        await c.execute("/* content:org_delete_cache_drop */ SYSTEM DROP FILESYSTEM CACHE")


async def cached_bytes(c: ch.ContentShardClient) -> tuple[int, int]:
    """(replicas that answered, bytes their filesystem caches hold) of the service behind
    `c`; a replica that does not answer fails the read."""
    rows = await warm.on_every_replica(c, _CACHED, _CACHED_EACH, {}, settings=_EVERY_REPLICA)
    row = rows[0] if rows else {}
    return int(row.get("replicas") or 0), int(row.get("cached") or 0)

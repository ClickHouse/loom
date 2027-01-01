"""An org deletion's statements on content shards and their warehouses' services
(docs/architecture/content-shards.md#deleting-an-org). Postgres mode only: ClickHouse-only
and Loom Lite never call this module."""

from __future__ import annotations

from typing import Final

from clickhouse_connect.driver.binding import quote_identifier

from server.core import ch
from server.core.vectors.index import warm
from server.settings import settings

# Each replica's cached bytes, every replica of the cluster answering: a replica that does
# not answer fails the read (`skip_unavailable_shards` 0).
_CACHED_EACH: Final = (
    "SELECT hostName() AS replica, toUInt64(sum(size)) AS cached FROM system.filesystem_cache"
)
_CACHED: Final = (
    "/* content:org_delete_cache */ SELECT count() AS replicas, sum(cached) AS cached "
    "FROM {replicas}"
)
_EVERY_REPLICA: Final = {"skip_unavailable_shards": 0}
# On each replica, the database's drop still running. `system.dropped_tables` tells nothing
# of it: it lists each table dropped from the database earlier, as a shard's migrations drop
# some, until the server's delay before removal passes (480 s by default), before the drop
# and after it.
_DROPPING_EACH: Final = (
    "SELECT count() AS running FROM system.processes WHERE query_id = {query_id:String}"
)
_DROPPING: Final = (
    "/* content:org_delete_dropping */ SELECT sum(running) AS running FROM {replicas}"
)


def drop_query_id(database: str) -> str:
    """The query id a dedicated shard's database drop runs under (`drop_database`): a
    server refuses a second statement under an id it still runs (216), and `dropping`
    finds the first by it."""
    return f"loom-org-delete-drop:{database}"


async def drop_database(c: ch.ContentShardClient, database: str) -> None:
    """Drop a dedicated shard's database whole, every table and part with it, returned once
    its tables are removed. It runs under `drop_query_id` with no time limit on the server:
    a limit ends only the statement, and ClickHouse goes on removing the tables where no
    system table shows it, while a second drop returns at once, since the database has
    left the catalog. The client still stops waiting at its DDL deadline, and the statement
    runs on (`dropping`). `database` is a registered shard's name, which registration holds
    to `[a-z][a-z0-9_]*`: a statement cannot bind an identifier."""
    await c.execute(
        f"/* content:org_delete_drop */ DROP DATABASE IF EXISTS {database} SYNC",
        settings={**ch.UNTIMED, "query_id": drop_query_id(database)},
    )


async def dropping(c: ch.ContentShardClient, database: str) -> bool:
    """Whether ClickHouse still runs the drop of `database` (`drop_query_id`) on the service
    behind `c`, on any replica of `ch_cluster` (`warm.every_replica`), or on the connected
    server alone with none set. A replica that does not answer, or a cluster the service
    does not know, fails the read."""
    source, params = warm.every_replica(_DROPPING_EACH)
    rows = await c.query_all(
        _DROPPING.replace("{replicas}", source),
        {**params, "query_id": drop_query_id(database)},
        settings=_EVERY_REPLICA,
    )
    return bool(rows and rows[0].get("running"))


async def drop_cache(c: ch.ContentShardClient, wait_s: float) -> None:
    """Drop the whole filesystem cache of the service behind `c`, on every replica of
    `ch_cluster`, or of the connected server alone with none set. A service that does not
    know the cluster fails: an erasure does not fall back to one replica. On a cluster the
    drop waits for every replica at most the shorter of `wait_s` and three seconds less than
    the client's own cut for a DDL statement (`ch.client_cut_s`), and at least a second: one
    that has not finished by then fails it, and the drop stays queued for that replica."""
    sql = "/* content:org_delete_cache_drop */ SYSTEM DROP FILESYSTEM CACHE"
    cluster = settings.ch_cluster
    if not cluster:
        await c.execute(sql)
        return
    # The client's own cut names no replica, so the DDL bound and its margin end before it;
    # under a cut below four seconds the margin outlasts it, so the client's cut can end the
    # call first, with an error that names no replica. That ends only the client's wait: the
    # drop stays queued, as on a timeout.
    seconds = max(1, int(min(wait_s, ch.client_cut_s("ddl") - 3)))
    await c.execute(
        f"{sql} ON CLUSTER {quote_identifier(cluster)}",
        settings={
            "distributed_ddl_task_timeout": seconds,
            # The DDL wait checks its bound between polls up to a second apart, and counts
            # it only from when Keeper queued the task, so three seconds past it lets the
            # error that names the replicas that did not finish fire first, not a bare
            # execution timeout.
            "max_execution_time": seconds + 3,
        },
    )


async def cached_bytes(c: ch.ContentShardClient) -> tuple[int, int]:
    """(replicas that answered, bytes their filesystem caches hold) of the service behind
    `c`, over every replica of `ch_cluster` (`warm.every_replica`), or the connected server
    alone with none set. A replica that does not answer, or a cluster the service does not
    know, fails the read."""
    source, params = warm.every_replica(_CACHED_EACH)
    rows = await c.query_all(_CACHED.replace("{replicas}", source), params, settings=_EVERY_REPLICA)
    row = rows[0] if rows else {}
    return int(row.get("replicas") or 0), int(row.get("cached") or 0)

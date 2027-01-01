"""Reads of ClickHouse system tables that must see every replica, and the cluster they go
through.

A self-hosted ReplicatedMergeTree replica's parts, mutations, part log, running queries
and backups are its own, so such a read asks each replica through `clusterAllReplicas`.
On a Replicated database that is the cluster named after the database, which lists each
of its replicas whatever `LOOM_CH_CLUSTER` names, and the one the deployment guide sets up
remote authentication for; else `LOOM_CH_CLUSTER` where system.clusters lists more than
one server for it, such as ClickHouse Cloud's `default`.

A statement names each system table it reads in braces (`{parts}`, `{mutations}`,
`{part_log}`, `{processes}`, `{backups}`) and the number of servers it asks `{servers}`,
which `read` fills in; its own parameters are in double braces. A read of one log on every
replica of `LOOM_CH_CLUSTER` names it `{source}` instead (`on_every_replica`).
"""

from __future__ import annotations

from typing import Any, Final

from clickhouse_connect.driver.external import ExternalData

from server.core.ch_errors import error_code
from server.core.ch_names import database
from server.core.repo_base import _CHClient
from server.core.schema.preflight import CLUSTER_DOESNT_EXIST
from server.settings import settings

# The most two ClickHouse replicas' clocks differ by: it widens the bounds a read matches
# one replica's part, part log or mutation times against. `past_time.CLOCK_MARGIN_S` is the
# wider tolerance between the clocks of any two servers that stamp a record time.
REPLICA_SKEW_S: Final = 5  # not a setting: a bound on clock skew between replicas, not a policy

# A submitted mutation can take this long to show in system.mutations.
FIRST_SEEN_S: Final = 15  # not a setting: how late ClickHouse lists a new mutation

# Whether the Loom database (bound as `db`) is Replicated, and how many servers
# system.clusters lists for LOOM_CH_CLUSTER (bound as `c`); the class run's query-log
# readings find their cluster with it too.
CLUSTER_SQL: Final = """
SELECT engine = 'Replicated' AS replicated,
       (SELECT count() FROM system.clusters WHERE cluster = {c:String}) AS n
FROM system.databases WHERE name = {db:String}
"""
_SYSTEM_TABLES: Final = ("parts", "mutations", "part_log", "processes", "backups")

# A query log row's ClickHouse CPU, in microseconds.
CPU_SQL: Final = "ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds']"


async def cluster(ch: Any) -> str:
    """The cluster whose servers the reads ask, '' for the connected server alone: the
    cluster a Replicated database is named after (the telemetry database is Replicated on
    the same servers), else `LOOM_CH_CLUSTER` where system.clusters lists more than one
    server for it. chDB: no statement."""
    if settings.storage == "chdb":
        return ""
    row = await ch.query_one(CLUSTER_SQL, {"db": database(), "c": settings.ch_cluster}) or {}
    if row.get("replicated"):
        return database()
    return settings.ch_cluster if int(row.get("n") or 0) > 1 else ""


def read(
    cluster: str, sql: str, params: dict[str, Any], *, skip_unavailable: bool = False
) -> tuple[str, dict[str, Any]]:
    """`sql` and its parameters, reading its system tables on the connected server, or on
    every server of `cluster`, counted in the statement itself, so a server that joins or
    leaves the cluster during a pass is counted at once. A server that does not answer
    fails the read, unless `skip_unavailable`: the read then answers for those that did."""
    if not cluster:
        return sql.format(servers="1", **{t: f"system.{t}" for t in _SYSTEM_TABLES}), params
    sql = sql.format(
        servers="(SELECT count() FROM system.clusters WHERE cluster = {c:String})",
        **{t: f"clusterAllReplicas({{c:String}}, system.{t})" for t in _SYSTEM_TABLES},
    )
    skip = int(skip_unavailable)
    return f"{sql} SETTINGS skip_unavailable_shards = {skip}", {**params, "c": cluster}


async def on_every_replica(
    ch: _CHClient,
    sql: str,
    table: str,
    params: dict[str, Any],
    *,
    external_data: ExternalData | None = None,
) -> list[dict[str, Any]]:
    """`sql` over `table`, its `{source}`, on every replica of LOOM_CH_CLUSTER
    (`clusterAllReplicas`), or on the connected server alone when no cluster is set or the
    server does not know it. A replica that does not answer fails the read: an hour read
    without it would be short. `external_data` goes with the read (`cost.scan_table`)."""
    cluster = settings.ch_cluster
    if cluster:
        source = f"clusterAllReplicas({{cluster:String}}, {table})"
        try:
            return await ch.query_all(
                sql.replace("{source}", source),
                {**params, "cluster": cluster},
                external_data=external_data,
            )
        except Exception as e:
            if error_code(e) != CLUSTER_DOESNT_EXIST:
                raise
    return await ch.query_all(sql.replace("{source}", table), params, external_data=external_data)

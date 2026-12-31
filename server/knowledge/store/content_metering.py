"""A content shard's `metering` rows (docs/architecture/content-shards.md#metering): one
builder for each writer of them (the content writer, the embedding drain, a change of
model, the recall check, the recount and the metering worker), the metering worker's reads
of part sizes, of the search service's query log and of the shard's written bytes and
search CPU, its hour markers and inserts, the writer's quota read of an org's usage, and the
operator status's read of each org's chunks. A usage row counts what happened in its hour,
or in its minute for the queue rows the drain settled, which a backlog read sums from a
given minute; a running count, such as a namespace's chunks without a vector or its live
documents, keeps every delta under one fixed hour, so the shard sums it into one row a
namespace and a read of it is a read by key, however long it has counted. ClickHouse-only
and Lite have no content shard.

Every statement goes through the shard's `ch.ContentShardClient`, which sends it with the
decision settings and under sequential consistency, and starts with its marker."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, NamedTuple

from server.core import ch, ch_names
from server.core.replicas import CPU_SQL, on_every_replica
from server.knowledge.domain.content_metering import (
    CHUNKS,
    DOCUMENTS,
    MARKER_PREFIX,
    SEARCH_CPU,
    STORED_BYTES,
    WRITTEN_BYTES,
    marker,
)

# The hour of every row of a running count.
COUNT_HOUR: Final = datetime(2000, 1, 1)


def hour_of(at: datetime) -> datetime:
    """The UTC hour `at` falls in, aware; a naive `at` is a UTC wall time, as the driver
    reads one."""
    at = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    return at.replace(minute=0, second=0, microsecond=0)


def this_hour() -> datetime:
    """The current hour, as a usage row holds it: naive UTC."""
    return hour_of(datetime.now(UTC)).replace(tzinfo=None)


def this_minute() -> datetime:
    """The current minute, as a row of the drain's settled queue rows holds it."""
    return datetime.now(UTC).replace(second=0, microsecond=0, tzinfo=None)


def row(
    org_id: int,
    ns_id: int,
    org: str,
    namespace: str,
    metric: str,
    value: int,
    *,
    hour: datetime | None = None,
) -> dict[str, Any]:
    """A `metering` row of the namespace: `value` of `metric` in `hour`, an hour or the
    minute of a settled row, by default the current hour; an aware `hour` is held as its
    naive UTC time."""
    if hour is not None and hour.tzinfo is not None:
        hour = hour.astimezone(UTC).replace(tzinfo=None)
    return {
        "org_id": org_id,
        "ns_id": ns_id,
        "org": org,
        "namespace": namespace,
        "hour": this_hour() if hour is None else hour,
        "metric": metric,
        "value": value,
    }


def count_row(
    org_id: int, ns_id: int, org: str, namespace: str, metric: str, delta: int
) -> dict[str, Any]:
    """A `delta` to the namespace's running count `metric`, under `COUNT_HOUR`."""
    return row(org_id, ns_id, org, namespace, metric, delta, hour=COUNT_HOUR)


# The shard's tables that hold namespaces' rows: every MergeTree table with `org_id` and
# `ns_id` columns that holds a row.
_TABLES = (
    "/* content:metering_tables */ SELECT name FROM system.tables "
    "WHERE database = currentDatabase() AND engine LIKE '%MergeTree' AND total_rows > 0 "
    "AND name IN (SELECT table FROM system.columns "
    "WHERE database = currentDatabase() AND name = 'org_id') "
    "AND name IN (SELECT table FROM system.columns "
    "WHERE database = currentDatabase() AND name = 'ns_id') "
    "ORDER BY name"
)


def _table_bytes_sql(table: str) -> str:
    """Each namespace's rows in `table` and its share of the table's bytes on disk: per
    active part, `bytes_on_disk` times the share of its rows that are the namespace's, so
    the namespaces of a part sum to its bytes. Rows a lightweight delete masked count in
    the part and in no namespace until it merges."""
    return (
        "/* content:metering_table_bytes */ SELECT c.org_id AS org_id, c.ns_id AS ns_id, "
        "toInt64(sum(c.n)) AS rows, toInt64(round(sum(c.n * p.bytes_on_disk / p.rows))) AS bytes "
        "FROM (SELECT _part AS part, org_id, ns_id, count() AS n "
        f"FROM {ch_names.quote(table)} GROUP BY part, org_id, ns_id) AS c "
        "INNER JOIN (SELECT name AS part, rows, bytes_on_disk FROM system.parts "
        "WHERE database = currentDatabase() AND table = {table:String} AND active "
        "AND rows > 0) AS p USING part GROUP BY org_id, ns_id"
    )


# The CPU of the search service's finished and failed selects of the hour that read the
# shard's database, on every replica, by the org of their quota key and the namespaces
# their tag names (`ch.namespaces_tag`, '' for none). A statement with no quota key is the
# service's own work, which no org is metered for.
_SEARCH_CPU = f"""
/* content:metering_search_cpu */ SELECT splitByChar(':', quota_key)[1] AS org,
       extract(log_comment, '(?:^| ){ch.NAMESPACES_STEP}([0-9,]+)') AS ns,
       toInt64(sum({CPU_SQL})) AS cpu_us
FROM {{source}}
WHERE event_date >= toDate(toDateTime({{lo:UInt32}}))
  AND event_date <= toDate(toDateTime({{hi:UInt32}}))
  AND event_time >= toDateTime({{lo:UInt32}}) AND event_time < toDateTime({{hi:UInt32}})
  AND type != 'QueryStart' AND query_kind = 'Select'
  AND has(databases, {{db:String}}) AND quota_key != ''
GROUP BY org, ns
"""

# The newest hour of each measure the worker metered on the shard.
_MARKERS = (
    "/* content:metering_markers */ SELECT metric, max(hour) AS hour FROM metering "
    "WHERE org_id = 0 AND ns_id = 0 AND startsWith(metric, {prefix:String}) GROUP BY metric"
)

# Every namespace's `placement` row on the shard, its org's and its own name with it.
_PLACEMENTS = (
    "/* content:metering_placements */ SELECT org_id, ns_id, toString(state) AS state, org, "
    "namespace FROM placement FINAL"
)

# The usage of an org's namespaces `ns_ids` on the shard, a row a namespace: its live
# documents, a running count; its stored bytes at the shard's newest metered hour of them, a
# level; and the bytes its writers wrote in the hour `written_hour`. Each measure is read at
# its one hour, so the key prunes every other hour of the namespaces' rows.
_USAGE = (
    "/* content:metering_usage */ WITH (SELECT max(hour) FROM metering "
    "WHERE org_id = 0 AND ns_id = 0 AND metric = {stored_marker:String}) AS stored_hour "
    "SELECT ns_id, sumIf(value, metric = {documents:String}) AS documents, "
    "sumIf(value, metric = {stored:String}) AS stored_bytes, "
    "sumIf(value, metric = {written:String}) AS written_bytes "
    "FROM metering WHERE org_id = {org_id:UInt64} AND ns_id IN {ns_ids:Array(UInt64)} "
    "AND ("
    "(hour = {count_hour:DateTime('UTC')} AND metric = {documents:String}) "
    "OR (hour = stored_hour AND metric = {stored:String}) "
    "OR (hour = {written_hour:DateTime('UTC')} AND metric = {written:String})) "
    "GROUP BY ns_id"
)


# What the shard's namespaces wrote in the hour `written_hour`, and the search CPU of the
# newest hour the worker metered: with its stored bytes, the shard's totals placement reads
# (`content_directory.record_load`). Each measure is read at its one hour.
_SHARD_USAGE = (
    "/* content:metering_shard_usage */ WITH (SELECT max(hour) FROM metering "
    "WHERE org_id = 0 AND ns_id = 0 AND metric = {cpu_marker:String}) AS cpu_hour "
    "SELECT toInt64(sumIf(value, metric = {written:String})) AS written_bytes, "
    "toInt64(sumIf(value, metric = {cpu:String})) AS search_cpu_us FROM metering "
    "WHERE org_id != 0 AND ((metric = {written:String} "
    "AND hour = {written_hour:DateTime('UTC')}) OR (metric = {cpu:String} AND hour = cpu_hour))"
)

# Each org's chunks on the shard at the newest hour the worker metered stored bytes, with
# its name.
_NAMESPACE_CHUNKS = (
    "/* content:metering_namespace_chunks */ WITH (SELECT max(hour) FROM metering "
    "WHERE org_id = 0 AND ns_id = 0 AND metric = {stored_marker:String}) AS stored_hour "
    "SELECT any(org) AS org, any(namespace) AS namespace, toInt64(sum(value)) AS chunks "
    "FROM metering WHERE org_id != 0 AND metric = {chunks:String} AND hour = stored_hour "
    "GROUP BY org_id, ns_id"
)


@dataclass(frozen=True)
class TableShare:
    """A namespace's rows in one table and its share of the table's bytes on disk."""

    org_id: int
    ns_id: int
    rows: int
    bytes: int


class Placed(NamedTuple):
    org_id: int
    ns_id: int
    state: str
    org: str
    namespace: str


class SearchCpu(NamedTuple):
    """The CPU of an hour's statements of one org that named the same namespaces: their ids
    as the tag lists them, '' for none."""

    org: str
    namespaces: str
    cpu_us: int


async def tables(c: ch.ContentShardClient) -> list[str]:
    return [str(r["name"]) for r in await c.query_all(_TABLES)]


async def table_shares(c: ch.ContentShardClient, table: str) -> list[TableShare]:
    rows = await c.query_all(_table_bytes_sql(table), {"table": table})
    return [
        TableShare(int(r["org_id"]), int(r["ns_id"]), int(r["rows"]), int(r["bytes"])) for r in rows
    ]


async def search_cpu(
    c: ch.ContentShardClient, database: str, lo: datetime, hi: datetime
) -> list[SearchCpu]:
    """`_SEARCH_CPU` from `lo` to `hi` on every replica of the service `c` reaches
    (`replicas.on_every_replica`)."""
    params: dict[str, Any] = {"lo": int(lo.timestamp()), "hi": int(hi.timestamp()), "db": database}
    rows = await on_every_replica(c, _SEARCH_CPU, "system.query_log", params)
    return [SearchCpu(str(r["org"]), str(r["ns"]), int(r["cpu_us"])) for r in rows]


async def markers(c: ch.ContentShardClient) -> dict[str, datetime]:
    """The newest hour of each measure metered on the shard, by measure."""
    rows = await c.query_all(_MARKERS, {"prefix": MARKER_PREFIX})
    return {str(r["metric"]).removeprefix(MARKER_PREFIX): r["hour"] for r in rows}


async def placements(c: ch.ContentShardClient) -> list[Placed]:
    rows = await c.query_all(_PLACEMENTS)
    return [
        Placed(
            int(r["org_id"]), int(r["ns_id"]), str(r["state"]), str(r["org"]), str(r["namespace"])
        )
        for r in rows
    ]


def marker_row(measure: str, hour: datetime) -> dict[str, Any]:
    return row(0, 0, "", "", marker(measure), 1, hour=hour)


async def insert(c: ch.ContentShardClient, rows: Sequence[dict[str, Any]], token: str) -> None:
    """`rows` in one insert under `token`: one block, so an hour's rows and its marker land
    together or not at all, and a retry within the table's deduplication window adds
    nothing."""
    await c.insert("metering", list(rows), settings={"insert_deduplication_token": token})


async def shard_usage(c: ch.ContentShardClient, written_hour: datetime) -> tuple[int, int]:
    """The text bytes the shard's namespaces wrote in `written_hour`, and the search CPU,
    in microseconds, of the newest hour metered."""
    [found] = await c.query_all(
        _SHARD_USAGE,
        {
            "cpu_marker": marker(SEARCH_CPU),
            "written": WRITTEN_BYTES,
            "cpu": SEARCH_CPU,
            "written_hour": hour_of(written_hour).replace(tzinfo=None),
        },
    )
    return int(found["written_bytes"]), int(found["search_cpu_us"])


async def namespace_chunks(c: ch.ContentShardClient) -> dict[tuple[str, str], int]:
    """Each namespace's chunks on the shard at the newest hour of stored bytes, by (org,
    namespace)."""
    params = {"stored_marker": marker(STORED_BYTES), "chunks": CHUNKS}
    found: dict[tuple[str, str], int] = {}
    for r in await c.query_all(_NAMESPACE_CHUNKS, params):
        key = (str(r["org"]), str(r["namespace"]))
        found[key] = found.get(key, 0) + int(r["chunks"])
    return found


async def usage(
    c: ch.ContentShardClient, org_id: int, ns_ids: Sequence[int], written_hour: datetime
) -> dict[int, tuple[int, int, int]]:
    """The usage of the org's namespaces `ns_ids` on the shard by namespace: (live
    documents, stored bytes at the shard's newest metered hour of them, bytes written in
    `written_hour`)."""
    rows = await c.query_all(
        _USAGE,
        {
            "org_id": org_id,
            "ns_ids": sorted(ns_ids),
            "count_hour": COUNT_HOUR,
            "documents": DOCUMENTS,
            "stored": STORED_BYTES,
            "stored_marker": marker(STORED_BYTES),
            "written": WRITTEN_BYTES,
            "written_hour": hour_of(written_hour).replace(tzinfo=None),
        },
    )
    return {
        int(r["ns_id"]): (int(r["documents"]), int(r["stored_bytes"]), int(r["written_bytes"]))
        for r in rows
    }

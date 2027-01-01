"""The statements on `loom.content_batch_logs`, the content writers' batch logs, on the
cell's own ClickHouse service, never on a content shard
(docs/architecture/content-writers.md#the-batch-log).

A writer writes a batch's row before the batch inserts anything on its shard, and waits for
it: a waited async insert acknowledged once the part holding it is written, on a replicated
service by a majority of its replicas (`ch_writes.quorum_async_insert_settings`), under a
deduplication token of its key, so a retry adds no second row. Concurrent writers' rows
share the buffer's part. A writer that ends an epoch writes its closing row, and a writer
that takes a lease reads the bucket's newest row below its own epoch (`newest_below`) to
write the closing row a holder before it left unwritten. A restore reads one (namespace,
writer bucket) since a time, a page at a time (`page`), and the content tier's cutover asks
whether a namespace has a row since a time (`written_since`). ClickHouse-only and Loom Lite
never call this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.core import ch
from server.core.ch_writes import quorum_async_insert_settings, read_acknowledged
from server.core.datetimes import as_aware_utc
from server.settings import settings

TABLE: Final = "loom.content_batch_logs"
BATCH: Final = "batch"
CLOSING: Final = "closing"

_COLUMNS = "org_id, ns_id, org, writer_bucket, head_version, kind, prev_landed, payload, written_at"
_KEY = "org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND writer_bucket = {bucket:UInt16}"


# The newest row below a head version: a batch row, or a closing row, which sorts after
# the batch row of the same head version.
_NEWEST_BELOW = (
    f"/* content:batch_log_newest */ SELECT {_COLUMNS} FROM {TABLE} WHERE {_KEY} "
    "AND head_version < {below:UInt64} ORDER BY head_version DESC, kind DESC LIMIT 1"
)

# Whether a namespace has a row since a time, in any writer bucket.
_SINCE = (
    f"/* content:batch_log_since */ SELECT 1 FROM {TABLE} WHERE org_id = {{org_id:UInt64}} "
    "AND ns_id = {ns_id:UInt64} AND written_at >= {since:DateTime64(3)} LIMIT 1"
)


# A restore's replay: a page of a (namespace, writer bucket)'s rows since a time, in head
# order, after the row a page before it ended on: up to `limit` rows, cut after the row
# whose payload reaches `max_bytes` with the rows before it, so a page holds one row at
# least. The cut is found from the payloads' lengths, which ClickHouse reads from their size
# subcolumn, so a read reads only the payloads of the granules holding the rows it returns.
# The kind compares as text, where the empty string of a first page sorts before both kinds
# and 'batch' before 'closing', as in the enum.
_AFTER = (
    f"{_KEY} AND written_at >= {{since:DateTime64(3)}} AND head_version >= {{after:UInt64}} "
    "AND (head_version > {after:UInt64} OR toString(kind) > {after_kind:String})"
)
_CUT = (
    "SELECT (head_version, toString(kind)) FROM ("
    "SELECT head_version, kind, sum(size) OVER (ORDER BY head_version, kind "
    "ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS bytes_before FROM ("
    f"SELECT head_version, kind, length(payload) AS size FROM {TABLE} WHERE {_AFTER} "
    "ORDER BY head_version, kind LIMIT {limit:UInt32})) "
    "WHERE bytes_before < {max_bytes:UInt64} ORDER BY head_version DESC, kind DESC LIMIT 1"
)
_PAGE = (
    f"/* content:batch_log_replay */ SELECT {_COLUMNS} FROM {TABLE} WHERE {_AFTER} "
    f"AND (head_version, toString(kind)) <= ({_CUT}) "
    "ORDER BY head_version, kind LIMIT {limit:UInt32}"
)
_ENGINE = (
    "SELECT t.engine AS engine, "
    "(SELECT max(active_replicas) FROM system.replicas "
    "WHERE database = {db:String} AND table = {table:String}) AS replicas "
    "FROM system.tables AS t WHERE t.database = {db:String} AND t.name = {table:String}"
)


@dataclass(frozen=True)
class Log:
    """One row of the table. `org` names the org, by which a move between cells finds its
    rows. `written_at` is UTC, aware in a row read back."""

    org_id: int
    ns_id: int
    org: str
    writer_bucket: int
    head_version: int
    kind: str
    prev_landed: bool
    payload: str
    written_at: datetime

    def row(self) -> dict[str, Any]:
        return {
            "org_id": self.org_id,
            "ns_id": self.ns_id,
            "org": self.org,
            "writer_bucket": self.writer_bucket,
            "head_version": self.head_version,
            "kind": self.kind,
            "prev_landed": int(self.prev_landed),
            "payload": self.payload,
            "written_at": self.written_at,
        }

    def token(self) -> str:
        """Its insert's deduplication token: a retry of the same row adds none."""
        return (
            f"content_batch_log:{self.org_id}:{self.ns_id}:{self.writer_bucket}:"
            f"{self.head_version}:{self.kind}"
        )


def _log(row: dict[str, Any]) -> Log:
    return Log(
        int(row["org_id"]),
        int(row["ns_id"]),
        str(row["org"]),
        int(row["writer_bucket"]),
        int(row["head_version"]),
        str(row["kind"]),
        bool(row["prev_landed"]),
        str(row["payload"]),
        as_aware_utc(row["written_at"]),
    )


def insert_settings(log: Log) -> dict[str, Any]:
    """A waited quorum async insert under the row's deduplication token."""
    return {
        **quorum_async_insert_settings(int(settings.ch_batched_insert_wait_max_ms)),
        "insert_deduplication_token": log.token(),
    }


async def write(client: ch.CHClient, log: Log) -> None:
    """Write `log` and return once it is durable. Raises what the insert raised: the batch
    then stops before any shard insert."""
    await client.insert(TABLE, [log.row()], settings=insert_settings(log))


class LogNotReplicated(RuntimeError):
    """The batch log's table is on a service that could lose an acknowledged row."""


async def engine(client: ch.CHClient) -> tuple[str, int]:
    """The table's engine and its active replicas (0 when not replicated)."""
    db, name = TABLE.split(".", 1)
    rows = await client.query_all(_ENGINE, {"db": db, "table": name})
    if not rows:
        raise LogNotReplicated(f"{TABLE} does not exist: run the migrations")
    return str(rows[0]["engine"]), int(rows[0]["replicas"] or 0)


async def check_replicated(client: ch.CHClient) -> str:
    """The table's engine, which a writer starts only on: SharedMergeTree, or
    ReplicatedMergeTree with two or more active replicas. LogNotReplicated otherwise."""
    found, replicas = await engine(client)
    if found.startswith("Shared") or (found.startswith("Replicated") and replicas >= 2):
        return found
    raise LogNotReplicated(
        f"{TABLE} is {found} with {replicas} active replica(s): a content writer needs it "
        "on SharedMergeTree or on two or more ClickHouse replicas, so an acknowledged batch "
        "log outlives a server"
    )


async def newest_below(
    client: ch.CHClient, org_id: int, ns_id: int, bucket: int, below: int
) -> Log | None:
    """The bucket's newest row below head version `below`, read so it sees every row a
    writer was acknowledged (`ch_writes.read_acknowledged`)."""
    extra = await read_acknowledged(client, TABLE)
    rows = await client.query_all(
        _NEWEST_BELOW,
        {"org_id": org_id, "ns_id": ns_id, "bucket": bucket, "below": below},
        settings=extra or None,
    )
    return _log(rows[0]) if rows else None


async def written_since(client: ch.CHClient, org_id: int, ns_id: int, at: datetime) -> bool:
    """Whether the namespace has a row written at or after `at`, read so it sees every row
    a writer was acknowledged (`ch_writes.read_acknowledged`)."""
    extra = await read_acknowledged(client, TABLE)
    params = {"org_id": org_id, "ns_id": ns_id, "since": at}
    return bool(await client.query_all(_SINCE, params, settings=extra or None))


async def page(
    client: ch.CHClient,
    org_id: int,
    ns_id: int,
    bucket: int,
    at: datetime,
    after: Log | None,
    limit: int,
    max_bytes: int,
) -> list[Log]:
    """A page of a restore's replay of a (namespace, writer bucket): up to `limit` of its
    rows written at or after `at`, in head order, after the row `after` (the last of the
    page before; None for the first), ending at the row whose payload brings the page to
    `max_bytes`. Empty once no row is left."""
    params = {
        "org_id": org_id,
        "ns_id": ns_id,
        "bucket": bucket,
        "since": at,
        "after": 0 if after is None else after.head_version,
        "after_kind": "" if after is None else after.kind,
        "limit": limit,
        "max_bytes": max_bytes,
    }
    return [_log(r) for r in await client.query_all(_PAGE, params)]

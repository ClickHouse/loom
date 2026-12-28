"""The statements on `loom.content_batch_logs`, the content writers' batch logs, on the
cell's own ClickHouse service, never on a content shard
(docs/architecture/content-writers.md#the-batch-log).

A writer writes a batch's row before the batch inserts anything on its shard, and waits for
it: a waited async insert acknowledged once the part holding it is written, on a replicated
service by a majority of its replicas (`ch_writes.quorum_async_insert_settings`), under a
deduplication token of its key, so a retry adds no second row. Concurrent writers' rows
share the buffer's part. A writer that ends an epoch writes its closing row, and a writer
that takes a lease from a holder it did not hear from reads that holder's last row
(`last_of_epoch`) to write it. A restore reads one (namespace, writer bucket) since a time
(`since`). ClickHouse-only and Loom Lite never call this module.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.core import ch
from server.core.ch_writes import quorum_async_insert_settings
from server.knowledge.domain.content_batch import LAST_BATCH, head_version
from server.settings import settings

TABLE: Final = "loom.content_batch_logs"
BATCH: Final = "batch"
CLOSING: Final = "closing"

_COLUMNS = "org_id, ns_id, writer_bucket, head_version, kind, prev_landed, payload, written_at"
_KEY = "org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND writer_bucket = {bucket:UInt16}"


# The last row of one epoch: its batch rows, or its closing row, which sorts after the
# batch row of the same head version.
def _last_of_epoch(table: str) -> str:
    return (
        f"/* content:batch_log_last */ SELECT {_COLUMNS} FROM {table} WHERE {_KEY} "
        "AND head_version BETWEEN {low:UInt64} AND {high:UInt64} "
        "ORDER BY head_version DESC, kind DESC LIMIT 1"
    )


# A restore's replay: a (namespace, writer bucket)'s rows since a time, in head order.
_SINCE = (
    f"/* content:batch_log_replay */ SELECT {_COLUMNS} FROM {TABLE} WHERE {_KEY} "
    "AND written_at >= {since:DateTime64(3)} ORDER BY head_version, kind"
)
_ENGINE = (
    "SELECT t.engine AS engine, "
    "(SELECT max(active_replicas) FROM system.replicas "
    "WHERE database = {db:String} AND table = {table:String}) AS replicas "
    "FROM system.tables AS t WHERE t.database = {db:String} AND t.name = {table:String}"
)


@dataclass(frozen=True)
class Log:
    """One row of the table."""

    org_id: int
    ns_id: int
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
        int(row["writer_bucket"]),
        int(row["head_version"]),
        str(row["kind"]),
        bool(row["prev_landed"]),
        str(row["payload"]),
        row["written_at"],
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


async def engine(client: ch.CHClient, table: str = TABLE) -> tuple[str, int]:
    """The table's engine and its active replicas (0 when not replicated)."""
    db, name = table.split(".", 1)
    rows = await client.query_all(_ENGINE, {"db": db, "table": name})
    if not rows:
        raise LogNotReplicated(f"{table} does not exist: run the migrations")
    return str(rows[0]["engine"]), int(rows[0]["replicas"] or 0)


async def check_replicated(client: ch.CHClient, table: str = TABLE) -> str:
    """The table's engine, which a writer starts only on: SharedMergeTree, or
    ReplicatedMergeTree with two or more active replicas. LogNotReplicated otherwise."""
    found, replicas = await engine(client, table)
    if found.startswith("Shared") or (found.startswith("Replicated") and replicas >= 2):
        return found
    raise LogNotReplicated(
        f"{table} is {found} with {replicas} active replica(s): a content writer needs it "
        "on SharedMergeTree or on two or more ClickHouse replicas, so an acknowledged batch "
        "log outlives a server"
    )


async def last_of_epoch(
    client: ch.CHClient, org_id: int, ns_id: int, bucket: int, epoch: int, *, table: str = TABLE
) -> Log | None:
    """The last row written in `epoch` of the bucket, read so it sees every row a writer was
    acknowledged: under sequential consistency on SharedMergeTree, after the replica read
    fetched every part on ReplicatedMergeTree, where quorum inserts made in parallel give no
    sequentially consistent read."""
    found, _ = await engine(client, table)
    extra: dict[str, Any] = {}
    if found.startswith("Replicated"):
        await client.execute(f"SYSTEM SYNC REPLICA {table} LIGHTWEIGHT")
    else:
        extra = {"select_sequential_consistency": 1}
    rows = await client.query_all(
        _last_of_epoch(table),
        {
            "org_id": org_id,
            "ns_id": ns_id,
            "bucket": bucket,
            "low": head_version(epoch, 0),
            "high": head_version(epoch, LAST_BATCH),
        },
        settings=extra or None,
    )
    return _log(rows[0]) if rows else None


async def since(
    client: ch.CHClient, org_id: int, ns_id: int, bucket: int, at: datetime
) -> list[Log]:
    """A restore's replay of a (namespace, writer bucket): its rows written at or after
    `at`, in head order, in one statement."""
    rows = await client.query_all(
        _SINCE, {"org_id": org_id, "ns_id": ns_id, "bucket": bucket, "since": at}
    )
    return [_log(r) for r in rows]


def newest(logs: Sequence[Log]) -> Log | None:
    return max(logs, key=lambda log: (log.head_version, log.kind == CLOSING), default=None)

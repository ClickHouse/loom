"""The ClickHouse layout that holds the read receipts, as `replica_shape` reads it: one
server, two self-hosted replicas (where a quorum is both), three or more, or shared
storage."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import replica_shape
from server.core.replica_shape import ReplicaShape, classify
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run


def _row(engine: str, replicas: int = 0, active: int = 0) -> dict[str, Any]:
    return {"engine": engine, "total_replicas": replicas, "active_replicas": active}


@pytest.mark.parametrize(
    ("rows", "shape"),
    [
        ([], ReplicaShape("unknown")),
        ([_row("MergeTree")], ReplicaShape("single_server")),
        ([_row("ReplicatedMergeTree", 1, 1)], ReplicaShape("single_server", 1, 1)),
        ([_row("ReplicatedMergeTree", 2, 1)], ReplicaShape("two_replica_self_hosted", 2, 1)),
        ([_row("ReplicatedMergeTree", 3, 3)], ReplicaShape("quorum_replicas", 3, 3)),
        ([_row("ReplicatedMergeTree", 5, 4)], ReplicaShape("quorum_replicas", 5, 4)),
        ([_row("SharedMergeTree", 2, 2)], ReplicaShape("shared_storage", 2, 2)),
        ([_row("SharedMergeTree")], ReplicaShape("shared_storage")),
    ],
)
def test_each_layout_reads_as_its_shape(rows: list[dict[str, Any]], shape: ReplicaShape) -> None:
    """Fails when two self-hosted replicas, the one layout where one replica's loss refuses
    every covered read, read as any other shape, or another layout reads as it."""
    assert classify(rows) == shape


@pytest.mark.asyncio
async def test_the_shape_is_read_from_the_deployments_database() -> None:
    sent: list[tuple[str, dict[str, Any]]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append((sql, params))
            return [_row("ReplicatedMergeTree", 2, 2)]

    from server.core.ch_names import database

    assert await replica_shape.read_shape(_CH()) == ReplicaShape("two_replica_self_hosted", 2, 2)
    [(sql, params)] = sent
    assert sql == replica_shape.SHAPE_SQL and params == {"db": database()}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_statement_reads_a_table_with_no_replicas_as_one_server() -> None:
    rows = run([ddl("read_receipts")], replica_shape.SHAPE_SQL, {"db": "loom"})
    assert classify(rows) == ReplicaShape("single_server")
    assert run([], replica_shape.SHAPE_SQL, {"db": "loom"}) == []


@pytest.mark.parametrize(
    ("rows", "inactive"),
    [
        ([], []),
        ([_row("MergeTree")], [(0.0, {})]),
        ([_row("SharedMergeTree", 3, 1)], [(0.0, {})]),
        ([_row("ReplicatedMergeTree", 2, 2)], [(0.0, {})]),
        ([_row("ReplicatedMergeTree", 2, 1)], [(1.0, {})]),
        ([_row("ReplicatedMergeTree", 3, 1)], [(2.0, {})]),
    ],
)
def test_the_replica_gauge_counts_inactive_replicas_and_reads_nothing_it_cannot_tell(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], inactive: list[Any]
) -> None:
    from types import SimpleNamespace

    from server.core.ch_names import database
    from server.observability import otel_probes

    sent: list[tuple[str, Any]] = []
    columns = ["engine", "total_replicas", "active_replicas"]
    result = SimpleNamespace(
        column_names=columns, result_rows=[[r[c] for c in columns] for r in rows]
    )

    def query(sql: str, parameters: Any = None) -> Any:
        sent.append((sql, parameters))
        return result

    monkeypatch.setattr(otel_probes, "_probe_client", lambda: SimpleNamespace(query=query))
    assert otel_probes._probe_replicas() == {"replicas_inactive": inactive}
    assert sent == [(replica_shape.SHAPE_SQL, {"db": database()})]

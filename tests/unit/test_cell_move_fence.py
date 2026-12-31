"""The source cell's fence statements of `loom cell move apply`
(server/cli/cell_move_fence.py) against a fake ClickHouse that records what it is sent.
Their effect on a real server is tests/integration/test_cell_move_fence_ch.py's."""

from __future__ import annotations

from typing import Any

import pytest

from server.cli import cell_move_fence as fence


class _Recorder:
    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> int:
        self.sent.append((sql, settings))
        return 0

    async def query_all(self, sql: str, params: Any = None, *, settings: Any = None) -> list[Any]:
        return []  # no insert runs


_TABLES = [fence.Fenced("db", "t", "ReplicatedMergeTree"), fence.Fenced("db", "u", "MergeTree")]


@pytest.mark.asyncio
async def test_a_sync_on_a_cluster_sends_no_status_rows() -> None:
    """Fails when the sync sends 'throw': its status rows go out before the error of a
    replica that did not finish, which then comes mid-body, and the client takes it for a
    dropped connection and sends the sync again, spending its time twice."""
    client = _Recorder()
    await fence.sync(fence.Side(client, "c", 2), _TABLES, 7.9)
    assert client.sent == [
        (
            "SYSTEM SYNC REPLICA ON CLUSTER c db.t LIGHTWEIGHT",
            {
                "max_execution_time": 7,
                "receive_timeout": 7,
                "distributed_ddl_output_mode": "none",
                "distributed_ddl_task_timeout": 7,
            },
        )
    ]
    # One server has no replica to sync.
    alone = _Recorder()
    await fence.sync(fence.Side(alone), _TABLES, 7.9)
    assert alone.sent == []


@pytest.mark.asyncio
async def test_a_settle_sends_its_flush_with_no_status_rows() -> None:
    """Fails when the flush takes the server's default 'throw': a replica whose DDL queue is
    held (an earlier sync still running there) answers no status while the others do, so
    the error comes mid-body and the client sends the flush again."""
    client = _Recorder()
    await fence.settle(fence.Side(client, "c", 2), 7.9)
    bounded = {"max_execution_time": 7, "distributed_ddl_output_mode": "none"}
    assert client.sent == [("SYSTEM FLUSH ASYNC INSERT QUEUE ON CLUSTER c", bounded)]
    alone = _Recorder()
    await fence.settle(fence.Side(alone), 7.9)
    assert alone.sent == [("SYSTEM FLUSH ASYNC INSERT QUEUE", bounded)]

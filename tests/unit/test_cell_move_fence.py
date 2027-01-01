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
async def test_a_sync_on_a_cluster_is_bounded_by_the_time_given() -> None:
    """Fails when the sync of a replicated table waits past the seconds it was given, on the
    server or for the DDL task (tests/integration/test_cell_move_fence_ch.py runs it with a
    replica down)."""
    client = _Recorder()
    await fence.sync(fence.Side(client, "c", 2), _TABLES, 7.9)
    assert client.sent == [
        (
            "SYSTEM SYNC REPLICA ON CLUSTER c db.t LIGHTWEIGHT",
            {
                "max_execution_time": 7,
                "receive_timeout": 7,
                "distributed_ddl_task_timeout": 7,
            },
        )
    ]
    # One server has no replica to sync.
    alone = _Recorder()
    await fence.sync(fence.Side(alone), _TABLES, 7.9)
    assert alone.sent == []


@pytest.mark.asyncio
async def test_a_settle_flushes_every_server_within_the_time_given() -> None:
    """Fails when the flush of the async insert queues reaches one server of a cluster only,
    or runs past the seconds it was given."""
    client = _Recorder()
    await fence.settle(fence.Side(client, "c", 2), 7.9)
    bounded = {"max_execution_time": 7}
    assert client.sent == [("SYSTEM FLUSH ASYNC INSERT QUEUE ON CLUSTER c", bounded)]
    alone = _Recorder()
    await fence.settle(fence.Side(alone), 7.9)
    assert alone.sent == [("SYSTEM FLUSH ASYNC INSERT QUEUE", bounded)]

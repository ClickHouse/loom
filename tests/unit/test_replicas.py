"""The reads that must see every replica (`server/core/replicas.py`): which cluster they go
through, how a statement names it, and that the patch part reads the fold worker and
`loom backup` share ask the cluster a Replicated database is named after, whatever
LOOM_CH_CLUSTER names, and flush the part log without waiting for a replica that is down."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.core import patch_parts, replicas
from server.settings import settings


class _Database:
    """system.databases says whether the Loom database is Replicated, and how many servers
    system.clusters lists for LOOM_CH_CLUSTER; every statement is recorded."""

    def __init__(self, *, replicated: bool, n: int) -> None:
        self.row = {"replicated": int(replicated), "n": n}
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.executed: list[tuple[str, dict[str, Any] | None]] = []

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        self.sent.append((" ".join(sql.split()), params))
        return self.row

    async def query_all(
        self, sql: str, params: dict[str, Any], settings: dict[str, Any] | None = None
    ) -> list[Any]:
        self.sent.append((" ".join(sql.split()), params))
        return []

    async def execute(self, sql: str, settings: dict[str, Any] | None = None) -> None:
        self.executed.append((sql, settings))


@pytest.mark.parametrize(
    ("storage", "replicated", "cluster", "n", "reads"),
    [
        # a Replicated database: the cluster it is named after lists each of its replicas
        ("clickhouse", True, "default", 1, "loom"),
        ("clickhouse", True, "", 0, "loom"),
        # ClickHouse Cloud, or a cluster LOOM_CH_CLUSTER lists
        ("clickhouse", False, "default", 3, "default"),
        # one server
        ("clickhouse", False, "default", 1, ""),
        ("clickhouse", False, "", 0, ""),
        ("chdb", False, "default", 3, ""),
    ],
)
def test_the_reads_ask_every_replica_of_a_replicated_database_else_of_the_cluster(
    monkeypatch: pytest.MonkeyPatch,
    storage: str,
    replicated: bool,
    cluster: str,
    n: int,
    reads: str,
) -> None:
    """A Replicated database's own cluster, whatever LOOM_CH_CLUSTER names, which a
    replicated deployment need not point at its replicas. chDB sends no statement."""
    monkeypatch.setattr(settings, "storage", storage)
    monkeypatch.setattr(settings, "ch_cluster", cluster)
    ch = _Database(replicated=replicated, n=n)
    assert asyncio.run(replicas.cluster(ch)) == reads
    if storage == "chdb":
        assert ch.sent == []
        return
    [(sql, params)] = ch.sent
    assert sql == (
        "SELECT engine = 'Replicated' AS replicated, (SELECT count() FROM system.clusters "
        "WHERE cluster = {c:String}) AS n FROM system.databases WHERE name = {db:String}"
    )
    assert params == {"db": "loom", "c": cluster}


def test_a_read_names_each_system_table_on_the_server_or_on_every_replica() -> None:
    sql = "SELECT count() AS n FROM {parts} WHERE table = {{t:String}} AND {servers} > 0"
    assert replicas.read("", sql, {"t": "memory"}) == (
        "SELECT count() AS n FROM system.parts WHERE table = {t:String} AND 1 > 0",
        {"t": "memory"},
    )
    on, params = replicas.read("loom", sql, {"t": "memory"}, skip_unavailable=True)
    assert on == (
        "SELECT count() AS n FROM clusterAllReplicas({c:String}, system.parts)"
        " WHERE table = {t:String}"
        " AND (SELECT count() FROM system.clusters WHERE cluster = {c:String}) > 0"
        " SETTINGS skip_unavailable_shards = 1"
    )
    assert params == {"t": "memory", "c": "loom"}
    assert replicas.read("loom", sql, {})[0].endswith(" SETTINGS skip_unavailable_shards = 0")


def test_the_patch_part_reads_ask_the_replicated_databases_own_cluster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a Replicated database set up as the deployment guide says, LOOM_CH_CLUSTER keeps
    its default: the reads of the fold worker and of `loom backup`, on the cluster resolved
    once, still reach every replica of the database, each with the clock margin between
    replicas. A replica down fails none of them: each read answers for the replicas that
    do, and the flush waits for no replica that is down and at most FLUSH_TIMEOUT_S for one
    that does not answer, where the default output mode would fail it after
    `distributed_ddl_task_timeout`. A fold reads finished only once every replica that
    lists it has finished it."""
    monkeypatch.setattr(settings, "storage", "clickhouse")
    monkeypatch.setattr(settings, "ch_cluster", "default")
    ch: Any = _Database(replicated=True, n=1)

    async def reads() -> None:
        on = await replicas.cluster(ch)
        await patch_parts.unfolded(cluster=on, ch=ch)
        await patch_parts.pending_mutations(["loom.memory"], cluster=on, ch=ch)
        await patch_parts.folds_done(
            ["loom.memory"], datetime(2026, 6, 1, 12, 0, 0, 500_000), cluster=on, ch=ch
        )
        await patch_parts.patches_written_since(
            ["loom.memory"],
            datetime(2026, 6, 1),
            until=datetime(2026, 6, 1, 0, 30, 0, 500_000),
            cluster=on,
            ch=ch,
        )
        await patch_parts.updates_running(["loom.memory"], cluster=on, ch=ch)
        await patch_parts.flush_part_log(cluster=on, ch=ch)

    asyncio.run(reads())
    (_, resolved), *statements = ch.sent
    assert resolved["c"] == "default"
    for table, (sql, params) in zip(
        ("parts", "mutations", "mutations", "part_log", "processes"), statements, strict=True
    ):
        assert f"FROM clusterAllReplicas({{c:String}}, system.{table})" in sql
        assert sql.endswith("SETTINGS skip_unavailable_shards = 1")
        assert params["c"] == "loom"
    unfolded, _, done, written, _ = (params for _, params in statements)
    assert unfolded["margin"] == written["margin"] == replicas.REPLICA_SKEW_S
    assert done["since"] == datetime(2026, 6, 1, 12, 0, 0)
    assert (written["since"], written["until"]) == (
        datetime(2026, 6, 1),
        datetime(2026, 6, 1, 0, 30, 0),
    )
    assert "event_time <= {until:DateTime} + toIntervalSecond({margin:UInt32})" in statements[3][0]
    assert "GROUP BY table, mutation_id HAVING min(is_done) = 1" in statements[2][0]
    assert ch.executed == [
        (
            "SYSTEM FLUSH LOGS ON CLUSTER 'loom' part_log",
            {
                "distributed_ddl_output_mode": "null_status_on_timeout_only_active",
                "distributed_ddl_task_timeout": patch_parts.FLUSH_TIMEOUT_S,
            },
        )
    ]


def test_one_server_flushes_its_own_part_log() -> None:
    ch: Any = _Database(replicated=False, n=1)
    asyncio.run(patch_parts.flush_part_log(cluster="", ch=ch))
    assert ch.executed == [("SYSTEM FLUSH LOGS part_log", None)]

"""The `run_reads_durability` doctor line and Health problem: how a run's record of the
namespaces it read is stored, and the two-replica shape that refuses writing bots' reads
while one replica is down."""

from __future__ import annotations

from typing import Any

import pytest

from server.cli import doctor
from server.core import pg
from server.observability.problems import HealthState, collect_problems
from server.settings import settings

TWO = (
    "two ClickHouse replicas: while one is down, reads of bots that can write are refused, "
    "and so is run.begin for persons and those bots (run_label_unavailable). Configure the "
    "Postgres authority, or add a third replica in a third zone."
)


def _answering(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]] | Exception) -> None:
    def query(settings: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert "run_reads" in sql and params["db"]
        if isinstance(rows, Exception):
            raise rows
        return rows

    monkeypatch.setattr(doctor, "_doctor_ch_query", query)
    monkeypatch.setattr(pg, "enabled", lambda: False)


def test_the_postgres_authority_holds_run_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert doctor._doctor_run_reads_durability_check(settings) == (
        "run_reads_durability",
        doctor.PASS,
        "the Postgres authority holds run reads",
    )


@pytest.mark.parametrize(
    ("rows", "line"),
    [
        (
            [{"engine": "SharedMergeTree", "replicas": 0}],
            (doctor.PASS, "a shared engine holds every acknowledged insert"),
        ),
        (
            [{"engine": "MergeTree", "replicas": 0}],
            (doctor.PASS, "one replica holds every acknowledged insert"),
        ),
        (
            [{"engine": "ReplicatedMergeTree", "replicas": 3}],
            (doctor.PASS, "3 replicas take a majority quorum"),
        ),
        ([{"engine": "ReplicatedMergeTree", "replicas": 2}], (doctor.WARN, TWO)),
    ],
    ids=["shared", "merge tree", "three replicas", "two replicas"],
)
def test_each_shape_has_its_line(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], line: tuple[str, str]
) -> None:
    _answering(monkeypatch, rows)
    assert doctor._doctor_run_reads_durability_check(settings) == ("run_reads_durability", *line)


def test_a_failed_read_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    _answering(monkeypatch, RuntimeError("connection refused"))
    assert doctor._doctor_run_reads_durability_check(settings) == (
        "run_reads_durability",
        doctor.WARN,
        "could not read system tables: connection refused",
    )


def test_two_replicas_is_a_health_problem_and_an_unread_shape_is_none() -> None:
    problems = {
        p.code: p for p in collect_problems(settings, HealthState(run_reads_shape="two_replicas"))
    }
    assert problems["run_reads_durability"].severity == "warn"
    assert problems["run_reads_durability"].message == TWO
    assert problems["run_reads_durability"].fix == (
        "LOOM_PG_DSN (the Postgres authority) or a third ClickHouse replica"
    )
    for shape in (None, "quorum"):
        codes = {p.code for p in collect_problems(settings, HealthState(run_reads_shape=shape))}
        assert "run_reads_durability" not in codes


async def test_a_failed_shape_read_is_kept_as_long_as_a_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Health reads the shape once an hour whether the read answered or failed: a server
    whose user cannot read `system.replicas` does not read it on every health call."""
    from server.memory.app import run_reads

    reads: list[int] = []

    async def failing() -> str:
        reads.append(1)
        raise RuntimeError("not enough privileges")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(run_reads.store, "replica_shape", failing)
    monkeypatch.setattr(run_reads, "_shape", None)
    assert await run_reads.durability_shape() is None
    assert await run_reads.durability_shape() is None
    assert reads == [1]


def test_the_shape_reads_the_replicas_of_its_own_table_only() -> None:
    from server.memory.store import run_reads as store

    assert "JOIN" not in store.REPLICA_SHAPE_SQL
    assert "FROM system.replicas WHERE database = {db:String} AND table = 'run_reads'" in (
        store.REPLICA_SHAPE_SQL
    )

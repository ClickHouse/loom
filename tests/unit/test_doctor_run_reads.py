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
    "two ClickHouse replicas: while one is down, reads of bots that can write are refused "
    "(run_label_unavailable). Configure the Postgres authority, or add a third replica in a "
    "third zone."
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

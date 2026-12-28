"""The fault gate's steps (scripts/gates/testsupport/fault_gate/faults.py): `stop_times`
counts each fault's refusals and resumption within its own window, the late-send check
reads each replica off the loop the workload sends on, and a replica that has not copied
the only entry of a table's log has not caught up."""

from __future__ import annotations

import itertools
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from scripts.gates.testsupport.fault_gate import faults, hosted
from scripts.gates.testsupport.fault_gate.deployment import (
    _OWED,
    ClickHouseDeployment,
    GateError,
    PostgresDeployment,
    ReplicatedDeployment,
    behind,
)
from scripts.gates.testsupport.fault_gate.faults import Runner, stop_times
from scripts.gates.testsupport.fault_gate.oracle import Erasure, Write
from scripts.gates.testsupport.fault_gate.workload import TIMEOUT_S, Workload
from server.erasure.store import org_deletions


def _write(n: int, sent: float, status: int) -> Write:
    return Write(
        n, "memory.set", "fg-a", "ns-1", "k-1", sent=sent, answered=sent + 0.5, status=status
    )


def test_stop_times_count_each_fault_within_its_own_window() -> None:
    """A refusal counts for the fault that held when it was sent, a resumption for the
    heal before the next fault opened."""
    marks = [("F1", "open", 10.0), ("F1", "heal", 20.0), ("F2", "open", 30.0), ("F2", "heal", 40.0)]
    writes = [_write(1, 21.0, 200), _write(2, 32.0, 0), _write(3, 41.0, 200)]
    out = stop_times(marks, writes)
    assert out["F1"]["stop_s"] == 0.0 and out["F2"]["stop_s"] == 9.0
    out = stop_times(marks, [_write(1, 12.0, 503), _write(2, 41.0, 200)])
    assert out["F1"] == {"stop_s": 0.0, "5xx": {"503": 1}}


class _Replicas(ReplicatedDeployment):
    """Two replicas that answer from memory and record the thread each call ran on."""

    def __init__(self, late: dict[int, int]) -> None:  # no container, no log folder
        self.late = late
        self.calls: list[tuple[str, int, int]] = []

    def ch_command(self, replica: int, sql: str) -> None:
        self.calls.append(("command", replica, threading.get_ident()))

    def ch_query(self, replica: int, sql: str, **params: Any) -> list[tuple[Any, ...]]:
        self.calls.append(("query", replica, threading.get_ident()))
        return [(self.late[replica],)]


async def test_the_late_send_check_reads_each_replica_off_the_loop() -> None:
    """The flush and the count of each replica run in a thread, so the workload's loop
    keeps sending meanwhile; a replica with a late insert is a violation."""
    replicas = _Replicas({1: 0, 2: 3})
    runner = Runner(replicas, cast(Workload, None), 0)  # the step asks nothing of the workload
    runner.phase = "F2"
    await runner.check_late_sends()
    assert [call[:2] for call in replicas.calls] == [
        ("command", 1),
        ("query", 1),
        ("command", 2),
        ("query", 2),
    ]
    assert threading.get_ident() not in {thread for _, _, thread in replicas.calls}
    assert runner.report["faults"]["F2"] == {"late_sends_replica_1": 0, "late_sends_replica_2": 3}
    assert [(v.invariant, v.ref) for v in runner.violations] == [("F2", "replica 2")]


def _logs(pointers: tuple[int, int], newest: int = 0) -> dict[int, list[tuple[Any, ...]]]:
    """loom.memory's row of system.replicas on replicas 1 and 2, at `pointers`."""
    return {
        r: [("memory", 0, pointer, newest)] for r, pointer in zip((1, 2), pointers, strict=True)
    }


def test_a_replica_short_of_the_only_entry_of_a_log_is_behind() -> None:
    """A log numbers its entries from 0, so log_max_index 0 is an empty log, or one entry
    once another replica's pointer passed 0."""
    assert behind(_logs((0, 1)), 1) == 1
    assert behind(_logs((0, 0)), 1) == 0
    assert behind(_logs((1, 1)), 1) == 0
    assert behind(_logs((7, 8), newest=7), 1) == 1
    assert behind(_logs((8, 8), newest=7), 1) == 0
    busy = {1: [("memory", 1, 8, 7)], 2: [("memory", 0, 8, 7)]}
    assert behind(busy, 1) == 1 and behind(busy, 2) == 0


class _Logs(ClickHouseDeployment):
    """Two replicas whose system.replicas rows are `logs`; a replica missing from it does
    not answer."""

    def __init__(self, logs: dict[int, list[tuple[Any, ...]]]) -> None:  # no container
        self.rows = logs

    def ch_query(self, replica: int, sql: str, **params: Any) -> list[tuple[Any, ...]]:
        if replica not in self.rows:
            raise ConnectionRefusedError(f"replica {replica} does not answer")
        return self.rows[replica]


def test_caught_up_and_owed_read_both_replicas_logs() -> None:
    replicas = _Logs(_logs((0, 1)))
    assert not replicas.caught_up(1) and replicas.caught_up(2)
    assert replicas.owed(()) == 1
    replicas.rows = _logs((0, 0))
    assert replicas.caught_up(1) and replicas.owed(()) == 0


@pytest.mark.parametrize("stopped", [None, 1000.0])
def test_a_quiesce_leaves_out_the_deliveries_the_workers_published_since(
    stopped: float | None,
) -> None:
    """The workers rewrite memories for as long as they run, so a settled delivery of theirs
    is always there; one still to be published counts whoever wrote it."""
    asked: list[str] = []

    def psql(_container: str, sql: str) -> str:
        asked.append(sql)
        return "3"

    d = object.__new__(PostgresDeployment)
    d.primary, d.psql = "pg", psql  # type: ignore[method-assign]
    assert d.owed(("fg-a", "fg-b"), stopped) == 3
    (sql,) = asked
    assert sql.count("org IN ('fg-a', 'fg-b')") == len(_OWED)
    since = "(NOT settled OR committed_at <= to_timestamp(1000.0))"
    memory = f"FROM loom.memory_deliveries WHERE org IN ('fg-a', 'fg-b') AND {since})"
    assert (memory in sql) == (stopped is not None) == (sql.count("settled") == 1)


async def test_a_quiesce_asks_what_is_owed_as_of_the_writers_stop(tmp_path: Path) -> None:
    load = Workload(7, {"A": "http://a"}, tmp_path)
    asked: list[float] = []

    def owed(_orgs: tuple[str, ...], stopped: float) -> int:
        asked.append(stopped)
        return 0

    runner = Runner(cast(Any, SimpleNamespace(owed=owed)), load, 7)
    before = time.time()
    await runner.quiesce()
    await load.client.close()
    assert len(asked) == 1 and before + TIMEOUT_S <= asked[0] <= time.time() + TIMEOUT_S
    assert runner.violations == []


def test_a_replica_is_judged_on_its_own_rows_while_the_other_does_not_answer() -> None:
    """The other replica's pointers only add context, so its wait, not this replica's,
    fails while it does not answer."""
    replicas = _Logs({1: [("memory", 0, 8, 7)]})
    assert replicas.caught_up(1) and not replicas.caught_up(2)
    replicas.rows = {1: [("memory", 1, 8, 7)]}
    assert not replicas.caught_up(1)


class _Deleted(ReplicatedDeployment):
    """An org deletion at `step`, with nothing else owed."""

    profile = "postgres"

    def __init__(self, step: str) -> None:  # no container, no log folder
        self.step = step

    def org_deletion_step(self, org: str) -> str:
        return self.step

    def deletion_record(self, org: str) -> str:
        return ""

    def retirements_owed(self) -> int:
        return 0

    def ch_query(self, replica: int, sql: str, **params: Any) -> list[tuple[Any, ...]]:
        return [(1,)]


def _wait(monkeypatch: pytest.MonkeyPatch, step: str, *states: str) -> Runner:
    """A runner past the wait's end with one erasure in each of `states`."""
    erasures = [Erasure(n, "user_id", "fg-a", f"u-{n}", 1.0, state=s) for n, s in enumerate(states)]
    ledger = SimpleNamespace(erasures=erasures)
    runner = Runner(_Deleted(step), cast(Workload, SimpleNamespace(ledger=ledger)), 0)
    clock = itertools.count(0, 4000)
    monkeypatch.setattr(faults, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    return runner


async def test_the_f4_wait_leaves_failed_erasures_to_the_oracle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past its end the wait passes with failed erasures alone, which the oracle reports. One
    still running, or an org deletion short of done, fails it with every open one counted."""
    await _wait(monkeypatch, org_deletions.DONE, "failed", "failed").wait_f4_done()
    with pytest.raises(GateError, match="2 erasures open"):
        await _wait(monkeypatch, org_deletions.DONE, "failed", "in_progress").wait_f4_done()
    with pytest.raises(GateError, match="2 erasures open, org D at purging"):
        await _wait(monkeypatch, "purging", "failed", "failed").wait_f4_done()


async def test_the_hosted_f4_wait_leaves_failed_erasures_to_the_oracle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def runner(*states: str) -> Any:
        waiting = _wait(monkeypatch, "", *states)
        monkeypatch.setattr(hosted, "time", faults.time)
        return waiting

    await hosted.HostedRunner.wait_f4_done(runner("failed", "failed"))
    with pytest.raises(GateError, match="2 erasures open"):
        await hosted.HostedRunner.wait_f4_done(runner("failed", "in_progress"))

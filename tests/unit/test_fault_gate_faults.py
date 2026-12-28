"""The fault gate's steps (scripts/gates/testsupport/fault_gate/faults.py): `stop_times`
counts each fault's refusals and resumption within its own window, the late-send check
reads each replica off the loop the workload sends on, F1b's reconcile may miss its recovery
target only for the journal in the Postgres that failed over, a command passes on the exit
codes its caller names, and a replica that has not copied the only entry of a table's log has
not caught up."""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from scripts.gates.testsupport.fault_gate.deployment import (
    ClickHouseDeployment,
    GateError,
    ReplicatedDeployment,
    behind,
)
from scripts.gates.testsupport.fault_gate.faults import Runner, stop_times
from scripts.gates.testsupport.fault_gate.oracle import Write
from scripts.gates.testsupport.fault_gate.workload import Workload
from server.cli.journal_replay import PG_JOURNAL_RESTORED, REISSUE
from server.cli.restore_report import text_path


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


async def _reconcile(
    out: Path, dry_run: list[str], apply: list[str], ran: list[tuple[str, ...]]
) -> None:
    """F1b's reconcile over a `loom` whose two reports give these reasons."""

    def loom(*args: str, timeout: float, passes: tuple[int, ...]) -> str:
        assert passes == (0, 3)
        ran.append(args)
        report = Path(args[args.index("--report") + 1])
        # The command refuses to write over either file.
        assert not report.exists() and not text_path(report).exists()
        reasons = apply if "--apply" in args else dry_run
        report.write_text(json.dumps({"recovery_target_reasons": reasons}))
        return ""

    runner = Runner(cast(Any, SimpleNamespace(out=out, loom=loom)), cast(Workload, None), 0)
    runner.phase, runner.point = "F1b", "2026-01-01T00:00:00Z"
    await runner.reconcile()


@pytest.mark.parametrize("reasons", [[], [PG_JOURNAL_RESTORED]])
async def test_the_reconcile_may_miss_its_target_for_the_journal_in_postgres(
    reasons: list[str], tmp_path: Path
) -> None:
    """`loom reconcile` exits 3 for a journal the failover may have cut."""
    earlier = tmp_path / "reconcile-dry-run.json"
    for old in (earlier, text_path(earlier)):
        old.write_text("an earlier run's")
    ran: list[tuple[str, ...]] = []
    await _reconcile(tmp_path, reasons, reasons, ran)
    assert ["--apply" in args for args in ran] == [False, True]
    point = ("reconcile", "--restored", "postgres", "--point", "2026-01-01T00:00:00Z")
    assert [args[:5] for args in ran] == [point, point]


@pytest.mark.parametrize(
    ("dry_run", "apply", "missed", "applied"),
    [
        ([REISSUE], [], "dry-run", [False]),
        ([PG_JOURNAL_RESTORED], [REISSUE], "apply", [False, True]),
    ],
)
async def test_a_reconcile_that_missed_its_target_for_another_reason_fails(
    dry_run: list[str], apply: list[str], missed: str, applied: list[bool], tmp_path: Path
) -> None:
    """It exits 3 for a change left to the operator too. Nothing is applied after a dry run
    that failed."""
    ran: list[tuple[str, ...]] = []
    with pytest.raises(GateError, match=f"{missed} missed the recovery target"):
        await _reconcile(tmp_path, dry_run, apply, ran)
    assert ["--apply" in args for args in ran] == applied


def test_a_command_passes_on_the_exit_codes_its_caller_names(tmp_path: Path) -> None:
    deployment = ReplicatedDeployment.__new__(ReplicatedDeployment)
    deployment.logs = tmp_path
    argv = [sys.executable, "-c", "raise SystemExit(3)"]
    assert deployment.run(argv, passes=(0, 3)).returncode == 3
    with pytest.raises(GateError, match="exited 3"):
        deployment.run(argv)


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


def test_a_replica_is_judged_on_its_own_rows_while_the_other_does_not_answer() -> None:
    """The other replica's pointers only add context, so its wait, not this replica's,
    fails while it does not answer."""
    replicas = _Logs({1: [("memory", 0, 8, 7)]})
    assert replicas.caught_up(1) and not replicas.caught_up(2)
    replicas.rows = {1: [("memory", 1, 8, 7)]}
    assert not replicas.caught_up(1)

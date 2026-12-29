"""The fault gate's steps (scripts/gates/testsupport/fault_gate/faults.py): `stop_times`
counts each fault's refusals and resumption within its own window, the late-send check
reads each replica off the loop the workload sends on, and a replica that has not copied
the only entry of a table's log has not caught up. The restarts around the leakage file
publish the embedder while no server runs, and the file runs in the seed's order."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from scripts.gates.testsupport.fault_gate import faults, schedule
from scripts.gates.testsupport.fault_gate.deployment import (
    ClickHouseDeployment,
    PostgresDeployment,
    ReplicatedDeployment,
    behind,
)
from scripts.gates.testsupport.fault_gate.faults import Runner, stop_times
from scripts.gates.testsupport.fault_gate.oracle import Write
from scripts.gates.testsupport.fault_gate.workload import Workload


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


def test_a_replica_is_judged_on_its_own_rows_while_the_other_does_not_answer() -> None:
    """The other replica's pointers only add context, so its wait, not this replica's,
    fails while it does not answer."""
    replicas = _Logs({1: [("memory", 0, 8, 7)]})
    assert replicas.caught_up(1) and not replicas.caught_up(2)
    replicas.rows = {1: [("memory", 1, 8, 7)]}
    assert not replicas.caught_up(1)


class _Servers(ReplicatedDeployment):
    """Three servers and the CLI that record what they are asked, under the embedder then."""

    def __init__(self) -> None:  # no container, no process
        modes = {"A": "off", "B": "auto", "C": "auto"}
        self.servers = cast(Any, {n: SimpleNamespace(workers=m) for n, m in modes.items()})
        self.plan_env = {}
        self.calls: list[tuple[str, ...]] = []

    def _embedder(self) -> str:
        return self.plan_env.get("LOOM_EMBEDDING_PROVIDER", "stub")

    def start_mirror_sender(self) -> Any:
        return SimpleNamespace(stop=lambda: self.calls.append(("sender stopped",)))

    def stop_server(self, name: str) -> None:
        self.calls.append(("stop", name))

    def start_server(self, name: str, *, workers: str) -> None:
        self.servers[name].workers = workers
        self.calls.append(("start", name, workers, self._embedder()))

    def loom(self, *args: str, **_: Any) -> Any:
        self.calls.append((*args, self._embedder()))


async def test_the_leakage_restarts_publish_the_embedder_while_no_server_runs() -> None:
    """A server whose embedder is not the published one refuses every request, so each
    restart stops all three, publishes, then starts them; the second brings the stub back."""
    servers = _Servers()
    runner = Runner(servers, cast(Workload, None), 0)
    stops = [("stop", n) for n in "ABC"]
    await runner.restart_for_leakage()
    publish = ("deployment", "publish", "--yes")
    assert servers.calls == [
        *stops,
        (*publish, "fake"),
        *(("start", n, "off", "fake") for n in "ABC"),
    ]
    servers.calls.clear()
    await runner.restart_after_leakage()
    assert servers.plan_env == {}
    assert servers.calls == [
        *stops,
        (*publish, "stub"),
        ("start", "A", "off", "stub"),
        *(("start", n, "auto", "stub") for n in "BC"),
        ("sender stopped",),
    ]


@pytest.mark.parametrize("profile", [ClickHouseDeployment, PostgresDeployment])
async def test_the_leakage_file_runs_in_the_seeds_order_with_no_case_left_out_unnamed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, profile: type[ReplicatedDeployment]
) -> None:
    """The profiles on Postgres deselect the cases that need ClickHouse's own authority, by
    name; a file that fails is a violation."""

    class _Deployment(profile):  # type: ignore[misc, valid-type]
        def __init__(self) -> None:  # no container, no process
            self.logs = tmp_path
            self.extras = []

        def leakage_env(self) -> dict[str, str]:
            return {}

    ran: list[tuple[list[str], float]] = []
    ends: list[int | None] = [1, None]
    stopped: list[str] = []

    class _Proc:
        def __init__(self, name: str, argv: list[str], *_: Any) -> None:
            self.name, self.argv, self.popen = name, argv, self

        def start(self) -> None: ...

        def stop(self) -> None:
            stopped.append(self.name)

        def wait(self, timeout: float) -> int:
            ran.append((self.argv, timeout))
            end = ends.pop(0)
            if end is None:
                raise subprocess.TimeoutExpired(self.argv, timeout)
            return end

    monkeypatch.setattr(faults, "Proc", _Proc)
    runner = Runner(_Deployment(), cast(Workload, None), 31)
    await runner.leakage()
    ((argv, timeout),) = ran
    assert timeout == 60 * schedule.LEAKAGE_KILL_MIN[profile.profile]
    assert "--randomly-seed=31" in argv and argv[argv.index("randomly") - 1] == "-p"
    left_out = [a.split("::")[1] for a in argv if a.startswith("--deselect=")]
    alone = profile is PostgresDeployment
    assert left_out == (list(schedule.LEAKAGE_CLICKHOUSE_ALONE) if alone else [])
    assert [v.invariant for v in runner.violations] == ["I3"]
    # Killed at the limit with its process group, it is a violation too, and the phases after
    # it still run.
    await runner.leakage()
    assert "killed after" in runner.violations[-1].detail
    assert stopped == ["leakage", "leakage"]

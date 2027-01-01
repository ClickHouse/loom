"""The fault gate's steps (scripts/gates/testsupport/fault_gate/faults.py): `stop_times`
counts each fault's refusals and resumption within its own window, the report names a failed
erasure request, the late-send check reads each replica off the loop the workload sends on,
F1b's reconcile may miss its recovery target only for the journal in the Postgres that failed
over, a command passes on the exit codes its caller names, a replica that has not copied the
only entry of a table's log has not caught up, and a heal's wait ends under load. The
restarts around the leakage file publish the embedder while no server runs, and the file runs
in the seed's order."""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from scripts.gates.testsupport.fault_gate import faults, hosted, schedule
from scripts.gates.testsupport.fault_gate.deployment import (
    _OWED,
    CatchUp,
    ClickHouseDeployment,
    GateError,
    PostgresDeployment,
    ReplicatedDeployment,
    behind,
)
from scripts.gates.testsupport.fault_gate.faults import Runner, stop_times, unproven, write_artifact
from scripts.gates.testsupport.fault_gate.oracle import Erasure, Write
from scripts.gates.testsupport.fault_gate.schedule import Phase, Step
from scripts.gates.testsupport.fault_gate.workload import TIMEOUT_S, Workload
from server.cli.journal_replay import PG_JOURNAL_RESTORED, REISSUE
from server.cli.restore_report import text_path
from server.erasure.store import org_deletions


def _write(n: int, sent: float, status: int, **kw: Any) -> Write:
    """One sent at `sent`; status 0 is an answer that never came unless `lost` says the
    request was not sent."""
    at = {"sent": sent, "answered": sent + 0.5, "lost": status == 0}
    return Write(n, "memory.set", "fg-a", "ns-1", "k-1", status=status, **(at | kw))


def test_stop_times_count_each_fault_within_its_own_window() -> None:
    """A refusal counts for the fault that held when it was sent, a resumption for the
    heal before the next fault opened."""
    marks = [("F1", "open", 10.0), ("F1", "heal", 20.0), ("F2", "open", 30.0), ("F2", "heal", 40.0)]
    writes = [_write(1, 21.0, 200), _write(2, 32.0, 0), _write(3, 41.0, 200)]
    out = stop_times(marks, writes, [], [])
    assert out["F1"]["stop_s"] == 0.0 and out["F2"]["stop_s"] == 9.0
    out = stop_times(marks, [_write(1, 12.0, 503), _write(2, 41.0, 200)], [], [])
    assert out["F1"]["stop_s"] == 0.0 and out["F1"]["5xx"] == {"503": 1}


def test_stop_times_count_what_a_fault_met() -> None:
    """The writes open at some moment of the fault, one sent before it included, and the
    erasures sent for it that a server took only once it had healed, or never. Each erasure
    counts for one fault: the first to heal after it was sent."""
    marks = [("F2.outage", "open", 1.0), ("F2.outage", "heal", 5.0)]
    marks += [("F2.late", "open", 10.0), ("F2.late", "heal", 20.0)]
    writes = [_write(1, 9.8, 0), _write(2, 12.0, 200), _write(3, 9.0, 200), _write(4, 21.0, 200)]
    writes += [_write(5, 13.0, 429), _write(6, 14.0, 403)]
    erasures = [
        Erasure(5, "user_id", "fg-a", "u", 12.0, asked=12.0, accepted=12.5),
        Erasure(6, "session", "fg-a", "s", 25.0, asked=8.0, accepted=25.0),
        Erasure(7, "namespace", "fg-a", "n", 19.0, asked=12.0),
        Erasure(8, "user_id", "fg-a", "v", 30.0, asked=30.0, accepted=30.5),
    ]
    out = stop_times(marks, writes, erasures, [9.9, 12.0, 12.1, 19.9, 20.4, 21.0])
    met = out["F2.late"]
    assert (met["acknowledged"], met["unknown_outcome"], met["refused"]) == (1, 1, 2)
    assert met["key_reads_judged"] == 3
    assert met["erasures_taken_after_heal"] == ["session"]
    assert met["erasures_never_taken"] == ["namespace"]
    assert out["F2.outage"]["erasures_taken_after_heal"] == []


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


def test_a_run_fails_on_a_fault_no_write_met_and_on_no_judged_read() -> None:
    marks = [("F1a", "open", 10.0), ("F1a", "heal", 20.0), ("F3", "open", 30.0)]
    marks += [("F3", "heal", 40.0), ("F2.drop", "open", 50.0), ("F2.drop", "heal", 50.1)]
    # An answer that never came is a write the fault met; a refusal is none, nor is a request
    # no server received.
    writes = [_write(1, 12.0, 0), _write(2, 32.0, 429), _write(4, 33.0, 503)]
    writes.append(_write(5, 34.0, 0, lost=False))
    met = stop_times(marks, writes, [], [])["F3"]
    assert (met["unknown_outcome"], met["refused"]) == (0, 3)
    unmet = "F3: no write sent before its outage ended was acknowledged or lost"
    unread = "no read of a key owed an acknowledged version"
    assert unproven(marks, {}, writes, [1.0]) == [unmet]
    assert unproven(marks, {}, writes, []) == [unmet, unread]
    served = [*writes, _write(3, 38.0, 200)]
    assert unproven(marks, {}, served, [1.0]) == []
    # One acknowledged after the outage, while the fault's heal waits for the recovery.
    assert unproven(marks, {"F3": 35.0}, served, [1.0]) == [unmet]
    # One the fault cut: open as it began, then failed.
    cut = _write(6, 29.8, 503)
    assert unproven(marks, {"F3": 35.0}, [*writes, cut], [1.0]) == []
    # A server refuses for capacity without a fault too.
    for code in ("OVERLOADED", "PROJECTION_BEHIND"):
        busy = dataclasses.replace(cut, code=code)
        assert unproven(marks, {"F3": 35.0}, [*writes, busy], [1.0]) == [unmet], code


async def test_a_write_after_the_step_that_ends_an_outage_does_not_prove_the_fault() -> None:
    ledger = SimpleNamespace(writes=[], erasures=[])
    workload = SimpleNamespace(phase="", churn=False, ledger=ledger, judged=[1.0])

    class _Runner(Runner):
        async def kill(self) -> None: ...

        async def restore(self) -> None:
            now = time.time()
            ledger.writes.append(_write(1, now, 200, answered=now))

        async def recover(self) -> None: ...

    for restores, found in (("F8b", 1), ("", 0)):
        ledger.writes.clear()
        runner = _Runner(cast(Any, None), cast(Any, workload), 1)
        steps = (
            Step("kill", opens="F8b"),
            Step("restore", restores=restores),
            Step("recover", closes="F8b"),
        )
        await runner.run_phase(Phase("F8", 1, steps))
        runner.judge_faults()
        assert len(runner.report["unproven"]) == found


@pytest.mark.parametrize(
    ("report", "code"),
    [
        ({}, 0),
        ({"overruns": ["F3"]}, 1),
        ({"oracles": [{"violations": ["I1"]}]}, 1),
        ({"unproven": ["F3"]}, 1),
    ],
)
def test_the_exit_code_is_read_from_the_report(report: dict[str, Any], code: int) -> None:
    runner = Runner(cast(Any, None), cast(Any, None), 1)
    runner.report |= report
    assert runner.exit_code() == code


async def test_a_drop_that_met_no_insert_is_unproven(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_sleep(_: float) -> None:
        return None

    healed: list[int] = []
    proxy = SimpleNamespace(drops=3)

    class _Runner(Runner):
        def _ch_proxies(self) -> Any:
            return [proxy]

        async def ch_pass(self) -> None:
            healed.append(proxy.drops)

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    runner = _Runner(cast(Any, None), cast(Any, None), 1)
    runner.drops = 3
    await runner.wait_dropped()
    missed = runner.report["unproven"][:]
    proxy.drops = 4
    await runner.wait_dropped()
    # The run goes on either way, so the proxies pass again.
    assert healed == [3, 4] and len(missed) == 1
    assert runner.report["unproven"] == missed


def test_the_report_names_an_erasure_request_the_server_failed(tmp_path: Path) -> None:
    """It is sent again, since its saga may exist, so nothing else would show the 500."""
    requests = [{"op": "erasure.request", "id": 1, "failed": True}, {"id": 2, "failed": False}]
    ledger = SimpleNamespace(other=[*requests, {"op": "memory.delete"}], writes=[], erasures=[])
    wl = SimpleNamespace(ledger=ledger, judged=[])
    runner = SimpleNamespace(report={"seed": 7}, marks=[], wl=wl)
    write_artifact(tmp_path / "report.json", cast(Runner, runner))
    report = json.loads((tmp_path / "report.json").read_text())
    assert report == {"seed": 7, "stop_times": {}, "erasure_requests_failed": requests[:1]}


class _Logs(ClickHouseDeployment):
    """Two replicas whose system.replicas rows are `logs`."""

    def __init__(self, logs: dict[int, list[tuple[Any, ...]]]) -> None:  # no container
        self.rows = logs

    def ch_query(self, replica: int, sql: str, **params: Any) -> list[tuple[Any, ...]]:
        return self.rows[replica]


def test_owed_counts_the_tables_behind_on_both_replicas() -> None:
    replicas = _Logs(_logs((0, 1)))
    assert replicas.owed(()) == 1
    replicas.rows = _logs((0, 0))
    assert replicas.owed(()) == 0


def _waiting(
    pointer: int, newest: int, now: int, *entries: tuple[int, str, str], unread: int = 0
) -> Callable[[str], list[tuple[Any, ...]]]:
    """A replica whose one table, loom.memory, reads so to `CatchUp`."""

    def query(sql: str) -> list[tuple[Any, ...]]:
        if "replication_queue" in sql:
            return [("memory", *e) for e in entries]
        return [("memory", unread, pointer, newest)] if "system.replicas" in sql else [(now,)]

    return query


def test_a_catch_up_waits_for_what_the_log_held_when_it_began() -> None:
    """The workload logs an entry a moment, so the queue is never empty: the wait ends once
    the entries logged by its first reading are done, whatever was logged since."""
    waiting = CatchUp()
    fetch, late = (99, "GET_PART", ""), (101, "GET_PART", "")
    assert waiting.left(_waiting(5, 7, 100), {"memory": 0}) == [
        "memory (next log entry 5, waits for 7, queued {})"
    ]
    assert waiting.left(_waiting(8, 7, 101, fetch, late), {"memory": 0}) == [
        "memory (next log entry 8, waits for 7, queued {'GET_PART': 1})"
    ]
    assert waiting.left(_waiting(9, 12, 102, late), {"memory": 0}) == []


def test_a_catch_up_sees_an_entry_copied_from_the_log_while_it_reads() -> None:
    """Read the queue first, and an entry copied in between is in neither."""
    entry = (99, "GET_PART", "")
    copied = iter([False, True, True])

    def query(sql: str) -> list[tuple[Any, ...]]:
        replica = _waiting(8, 7, 100, entry) if next(copied) else _waiting(7, 7, 100)
        return replica(sql)

    assert CatchUp().left(query, {"memory": 0}) != []


def test_a_catch_up_reads_the_clock_after_the_log() -> None:
    """Read the clock first, and an entry logged in between is in the mark but dated after
    it, so it would no longer count once copied."""
    clock = itertools.count(100)
    logged: list[int] = []

    def query(sql: str) -> list[tuple[Any, ...]]:
        now = next(clock)
        if "system.replicas" in sql:
            logged.append(now)
        return _waiting(8, 7, now, (logged[0] if logged else 0, "GET_PART", ""))(sql)

    assert CatchUp().left(query, {"memory": 0}) != []


def test_a_catch_up_names_the_error_a_table_is_stuck_on() -> None:
    stuck = (90, "MUTATE_PART", "Code: 236")
    assert CatchUp().left(_waiting(8, 7, 100, stuck), {"memory": 0}) == [
        "memory (next log entry 8, waits for 7, queued {'MUTATE_PART': 1}, Code: 236)"
    ]


def test_a_catch_up_marks_a_table_once_its_log_can_be_read() -> None:
    """With no Keeper session a table's log reads as empty, which is no mark to hold it to."""
    waiting = CatchUp()
    unread = ["memory (its log cannot be read)"]
    assert waiting.left(_waiting(0, 0, 100, unread=1), {"memory": 8}) == unread
    assert waiting.left(_waiting(5, 7, 110), {"memory": 0}) != []
    assert waiting.left(_waiting(8, 8, 111), {"memory": 0}) == []


def test_a_catch_up_marks_a_table_again_once_another_takes_its_name() -> None:
    """A refreshable view exchanges its target for a new table, whose log starts again."""
    waiting = CatchUp()
    assert waiting.left(_waiting(5, 7, 100), {"memory": 0}) != []
    assert waiting.left(_waiting(1, 1, 110), {"memory": 0}) != []
    assert waiting.left(_waiting(2, 3, 111), {"memory": 0}) == []


def test_a_catch_up_waits_for_the_tables_a_starting_replica_does_not_list() -> None:
    waiting = CatchUp()
    assert waiting.left(lambda sql: [(1,)] if "now()" in sql else [], {}) == [
        "neither replica lists a table"
    ]
    assert waiting.left(_waiting(8, 7, 100), {"memory": 8, "tasks": 3}) == ["tasks (not listed)"]
    # Its pointers show the only entry of a log, so the other replica must list the table too.
    unlisted = ["memory (the other replica does not list it)"]
    assert waiting.left(_waiting(8, 7, 100), {}) == unlisted


def test_a_catch_up_waits_for_the_only_entry_of_a_log() -> None:
    assert CatchUp().left(_waiting(0, 0, 100), {"memory": 0}) == []
    assert CatchUp().left(_waiting(0, 0, 100), {"memory": 1}) != []
    assert CatchUp().left(_waiting(1, 0, 100), {"memory": 1}) == []


class _Waited(ClickHouseDeployment):
    """Each replica reads as its `query`; one with none does not answer."""

    def __init__(self, *queries: Callable[[str], list[tuple[Any, ...]]]) -> None:  # no container
        self.queries = queries

    def ch_query(self, replica: int, sql: str, **params: Any) -> list[tuple[Any, ...]]:
        if replica > len(self.queries):
            raise ConnectionRefusedError
        return self.queries[replica - 1](sql)


def test_a_wait_that_ends_short_says_what_is_left() -> None:
    """The error names the tables, or the replica that does not answer. A wait
    does not pass without the other replica, whose pointers show what this one lacks."""
    done, short = _waiting(8, 7, 100), _waiting(5, 7, 100)
    _Waited(done, done).catch_up(1, 0)
    for replica in (1, 2):
        with pytest.raises(GateError, match=f"{replica} catching up.*1 left: replica 2 does not"):
            _Waited(done).catch_up(replica, 0)
    with pytest.raises(GateError, match="1 left: memory .the other replica does not list it"):
        _Waited(done, lambda sql: []).catch_up(1, 0)
    # An unread log reads as empty, which would hide the only entry replica 1 lacks.
    empty, unread = _waiting(0, 0, 100), _waiting(0, 0, 100, unread=1)
    with pytest.raises(GateError, match="1 left: replica 2 cannot read the logs of .'memory'"):
        _Waited(empty, unread).catch_up(1, 0)
    with pytest.raises(GateError, match="replica 1 catching up.*1 left: memory .next log entry 5"):
        _Waited(short, done).catch_up(1, 0)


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
    memory = "FROM loom.memory_deliveries WHERE org IN ('fg-a', 'fg-b')"
    if stopped is None:
        assert f"{memory})" in sql and "settled" not in sql
    else:
        since = "(NOT settled OR committed_at <= to_timestamp(1000.0))"
        assert f"{memory} AND {since})" in sql and sql.count("settled") == 1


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


async def test_f4_names_the_step_org_d_is_at_once_its_stop_wait_is_past_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _wait(monkeypatch, "purging").until_org_d_left_wait()
    with pytest.raises(GateError, match="still at no row after 40 min"):
        await _wait(monkeypatch, "").until_org_d_left_wait()
    with pytest.raises(GateError, match="still at wait after 40 min"):
        await _wait(monkeypatch, org_deletions.WAIT).until_org_d_left_wait()


@pytest.mark.parametrize("immediate", [True, False])
async def test_f4_deletes_org_d_at_once_where_its_step_says_so(immediate: bool) -> None:
    sent: dict[str, dict[str, Any]] = {}

    async def call(url: str, op: str, body: dict[str, Any], **_: Any) -> Any:
        sent[op] = body
        return SimpleNamespace(status=200, body={"version": 3})

    deployment = _Deleted("")
    deployment.servers = cast(Any, {"A": SimpleNamespace(url="http://a")})
    workload = SimpleNamespace(client=SimpleNamespace(call=call), stopped_orgs=set())
    await Runner(deployment, cast(Workload, workload), 0).suspend_and_delete_d(immediate)
    org = {"name": schedule.ORGS[3]}
    at_once = {"immediate": True, "reason": "fault gate"} if immediate else {}
    assert sent["org.delete"] == {**org, **at_once}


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


async def test_the_wait_for_the_sagas_asks_again_after_a_refused_list() -> None:
    erasure = Erasure(1, "user_id", "fg-a", "u-1", 1.0)
    answers = [None, "", "in_progress"]

    async def saga_status(e: Erasure) -> str | None:
        return answers.pop(0)

    # One no server took has no row to wait for.
    refused = Erasure(2, "namespace", "fg-a", "n", 1.0, state="refused")
    ledger = SimpleNamespace(erasures=[erasure, refused])
    workload = SimpleNamespace(ledger=ledger, saga_status=saga_status)
    runner = Runner(_Replicas({}), cast(Workload, workload), 0)
    runner.phase = "F5"
    await runner.until_sagas_registered()
    assert runner.report["faults"]["F5"]["sagas_before_kill"] == {"user_id": "in_progress"}


async def test_the_wait_for_a_judged_read_ends_at_the_first_one_or_after_a_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run with none goes on: `unproven` reports it."""
    judged: list[str] = []
    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)
        if len(slept) == 3 and not capped:
            judged.append("F5")

    monkeypatch.setattr(asyncio, "sleep", sleep)
    runner = Runner(
        cast(Any, None), cast(Any, SimpleNamespace(judged_beside=judged.__contains__)), 1
    )
    capped = False
    await runner.wait_judged("F5")
    assert len(slept) == 3
    capped = True
    judged.clear()
    slept.clear()
    await runner.wait_judged("F5")
    assert sum(slept) == pytest.approx(60)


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
    # Killed at the limit with its process group, it is a violation too, and does not end the
    # run.
    await runner.leakage()
    assert "killed after" in runner.violations[-1].detail
    assert stopped == ["leakage", "leakage"]

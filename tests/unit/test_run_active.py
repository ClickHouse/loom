"""`run.active`: the runs it lists and in what order, the filters it binds, the window
of closed runs, the idle window of one call, what it marks truncated, the runs it leaves
out (erased, closed by their run row, of a namespace the caller does not read) and the
statements it sends."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.core.errors import ValidationError
from server.settings import settings
from server.tasks.api.models_run import RunActiveInput, RunActiveOutput
from server.tasks.app import repo_ref, run_active
from server.tasks.domain.repo_ref import NO_REPO, RepoRef
from server.tasks.store import run_state as state_store
from tests.unit.ch_fake import RecordingCH

ANA, BEN = "human:ana@x.io", "human:ben@x.io"
NOW = datetime(2030, 1, 1, 12, 0, 0)
REPO_ID = "0123456789"


@pytest.fixture(autouse=True)
def _caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ana calls at NOW, reads every namespace but `secret`, stuck after 10 idle minutes
    or 3 failures in a row."""

    async def spellings(org: str) -> list[str]:
        return [ANA, "human:ana"]

    async def readable(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace, *(n for n in names if n != "secret")]

    monkeypatch.setattr(run_active, "naive_utc_now_ms", lambda: NOW)
    monkeypatch.setattr(run_active, "own_actor_spellings", spellings)
    monkeypatch.setattr(run_active, "readable_subset", readable)
    monkeypatch.setattr(settings, "run_stuck_idle_seconds", 600)
    monkeypatch.setattr(settings, "run_stuck_fail_streak", 3)


def _state(run_id: str, *, ago_min: float = 1, **over: Any) -> dict[str, Any]:
    """A live-state row with an open turn, last active `ago_min` minutes ago."""
    at = NOW - timedelta(minutes=ago_min)
    return {
        "org": "o",
        "namespace": "n",
        "agent": "claude",
        "user_id": "-",
        "session_id": "s1",
        "run_id": run_id,
        "actor": ANA,
        "source_class": "observed",
        "client": "claude-code",
        "repo_id": REPO_ID,
        "repo_name": "acme/api",
        "branch": "main",
        "head_sha": "",
        "task_id": "",
        "task_inbox": "",
        "status": "active",
        "presence": "on",
        "turn_open": True,
        "turn_changed_at": NOW - timedelta(hours=1),
        "waiting": "",
        "waiting_since": None,
        "signal_seq": 1,
        "live_signal_at": at,
        "last_activity_at": at,
        "doing": "editing",
        "last_action": "",
        "started_at": NOW - timedelta(hours=2),
        "closed_at": None,
        "version": 10,
        **over,
    }


def _head(row: dict[str, Any], status: str = "active", **over: Any) -> dict[str, Any]:
    """The run row `agent_runs` holds for the live-state row `row`."""
    return {
        "namespace": row["namespace"],
        "run_id": row["run_id"],
        "agent": row["agent"],
        "status": status,
        "goal_head": f"goal of {row['run_id']}",
        "started_at": NOW - timedelta(hours=2),
        "completed_at": None,
        "environment": "claude-code",
        "cwd": "/work/api",
        "requirements": [],
        "summary": "",
        "version": 1,
        **over,
    }


def _summary(row: dict[str, Any], name: str, failing: int) -> dict[str, Any]:
    """The summaries read's row of a check name with `failing` failures in a row."""
    since_ms = int((NOW - timedelta(minutes=20) - datetime(1970, 1, 1)).total_seconds() * 1000)
    return {
        "namespace": row["namespace"],
        "run_id": row["run_id"],
        "name": name,
        "last_ran_at": NOW - timedelta(minutes=5),
        "failures": failing,
        "last_fail": NOW - timedelta(minutes=5) if failing else datetime(1970, 1, 1),
        "reqs": [],
        "req_pass": ([], []),
        "latest_result": "fail" if failing else "pass",
        "streak_n": max(failing, 1),
        "failing_n": failing,
        "failing_since_ms": since_ms if failing else 0,
    }


def _by_pair(rows: list[dict[str, Any]]) -> Any:
    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        wanted = {tuple(p) for p in params["pairs"]}
        return [r for r in rows if (r["namespace"], r["run_id"]) in wanted]

    return answer


def _install(
    monkeypatch: pytest.MonkeyPatch,
    states: list[dict[str, Any]],
    *,
    heads: list[dict[str, Any]] | None = None,
    checks: Sequence[dict[str, Any]] = (),
) -> RecordingCH:
    """The fleet read answers `states`; the run rows are `heads` (by default one active
    run row for each state row) and the check summaries `checks`."""
    ch = RecordingCH()
    ch.on("FROM loom.run_state FINAL", states)
    held = heads if heads is not None else [_head(row) for row in states]
    ch.on("FROM loom.agent_runs FINAL", _by_pair(held))
    ch.on("FROM loom.run_checks FINAL", _by_pair(list(checks)))
    return ch.install(monkeypatch, "server.tasks.app.run_active")


async def _active(**fields: Any) -> RunActiveOutput:
    return await run_active.handle_run_active(RunActiveInput(org="o", namespace="n", **fields))


@pytest.mark.asyncio
async def test_own_runs_come_first_then_each_state_by_newest_activity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ana's runs first, each group in order waiting, stuck, working, unknown, and each
    group newest activity first; only her runs say `own` true and show their directory."""
    rows = [
        _state("ben-working", actor=BEN, ago_min=1),
        _state("ben-waiting", actor=BEN, ago_min=8, turn_open=False),
        _state("ana-unknown", live_signal_at=None, turn_open=None, ago_min=0.5),
        _state("ana-working-old", ago_min=6),
        _state("ana-stuck", ago_min=40),
        _state("ana-working-new", ago_min=2),
        _state("ben-unknown", actor=BEN, live_signal_at=None, turn_open=None, ago_min=3),
    ]
    ch = _install(monkeypatch, rows)
    out = await _active()
    assert [(r.run_id, r.state) for r in out.runs] == [
        ("ana-stuck", "stuck"),
        ("ana-working-new", "working"),
        ("ana-working-old", "working"),
        ("ana-unknown", "unknown"),
        ("ben-waiting", "waiting_on_person"),
        ("ben-working", "working"),
        ("ben-unknown", "unknown"),
    ]
    assert [r.own for r in out.runs] == [True] * 4 + [False] * 3
    assert {r.cwd for r in out.runs if r.own} == {"/work/api"}
    assert all("cwd" not in r.model_dump() for r in out.runs if not r.own)
    stuck = out.runs[0]
    assert (stuck.reason, stuck.state_since) == ("idle", "2030-01-01T11:30:00.000Z")
    assert (stuck.goal, stuck.repo, stuck.branch) == ("goal of ana-stuck", "acme/api", "main")
    assert (out.truncated, out.namespaces_read, out.generated_at) == (
        False,
        ["n"],
        "2030-01-01T12:00:00.000Z",
    )
    assert not ch.statements("agent_events"), "the fleet read never reads the request ledger"


@pytest.mark.asyncio
async def test_the_read_is_bound_by_the_namespaces_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A named namespace the caller may not read is left out of the read and the answer,
    never refused."""
    ch = _install(monkeypatch, [])
    out = await _active(namespaces=["team", "secret"])
    assert out.namespaces_read == ["n", "team"] and out.runs == []
    (read,) = ch.statements("FROM loom.run_state FINAL")
    assert read.params["nss"] == ["n", "team"] and read.params["org"] == "o"
    assert ch.unused_routes() == ["FROM loom.agent_runs FINAL", "FROM loom.run_checks FINAL"]


@pytest.mark.asyncio
async def test_mine_binds_the_callers_spellings(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _install(monkeypatch, [])
    await _active(mine=True, actors=["HUMAN:Ana@X.io", BEN])
    (read,) = ch.statements("FROM loom.run_state FINAL")
    assert read.params["actors"] == [ANA], "mine keeps only the caller's spellings"
    assert "AND actor IN {actors:Array(String)}" in read.sql


@pytest.mark.asyncio
async def test_mine_with_no_spelling_lists_nothing_and_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no auth the caller has no spelling, so `mine` matches no run."""

    async def none(org: str) -> list[str]:
        return []

    monkeypatch.setattr(run_active, "own_actor_spellings", none)
    ch = _install(monkeypatch, [_state("r1")])
    out = await _active(mine=True)
    assert out.runs == [] and not out.truncated
    assert ch.calls == []


@pytest.mark.asyncio
async def test_filters_bind_only_what_the_call_sends(monkeypatch: pytest.MonkeyPatch) -> None:
    """Actors are compared folded; repositories bind the ids they resolve to."""

    async def resolve(org: str, ref: str) -> RepoRef:
        return RepoRef(REPO_ID, "acme/api") if ref == "acme/api" else NO_REPO

    monkeypatch.setattr(repo_ref, "resolve", resolve)
    ch = _install(monkeypatch, [])
    await _active(actors=["Human:Ben@X.io"], clients=["codex"], repos=["acme/api", "nope/x"])
    (read,) = ch.statements("FROM loom.run_state FINAL")
    assert (read.params["actors"], read.params["clients"], read.params["repo_ids"]) == (
        [BEN],
        ["codex"],
        [REPO_ID],
    )
    assert "task_id" not in read.params and "AND task_id" not in read.sql
    await _active()
    bare = ch.statements("FROM loom.run_state FINAL")[1]
    assert set(bare.params) == {"org", "nss", "closed_within"}


@pytest.mark.asyncio
async def test_repositories_that_name_no_id_match_no_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def resolve(org: str, ref: str) -> RepoRef:
        return NO_REPO

    monkeypatch.setattr(repo_ref, "resolve", resolve)
    ch = _install(monkeypatch, [_state("r1")])
    out = await _active(repos=["unknown/repo"])
    assert out.runs == [] and ch.calls == []


@pytest.mark.asyncio
async def test_the_states_filter_keeps_the_states_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_state("w"), _state("s", ago_min=40), _state("u", live_signal_at=None)]
    _install(monkeypatch, rows)
    out = await _active(states=["stuck", "unknown"])
    assert [r.run_id for r in out.runs] == ["s", "u"]


@pytest.mark.asyncio
async def test_a_run_closed_by_its_run_row_lists_only_inside_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build that predates live state closes the run row alone: the live-state row
    still says active, and the run row's status and close time decide."""
    row = _state("r1")
    closed = _head(row, "completed", completed_at=NOW - timedelta(minutes=10))
    ch = _install(monkeypatch, [row], heads=[closed])
    assert (await _active()).runs == []
    (run,) = (await _active(closed_within_seconds=3600)).runs
    assert (run.state, run.reason, run.closed_at) == (
        "completed",
        "completed",
        "2030-01-01T11:50:00.000Z",
    )
    assert (await _active(closed_within_seconds=300)).runs == []
    assert [s.params["closed_within"] for s in ch.statements("FROM loom.run_state")] == [
        0,
        3600,
        300,
    ]


@pytest.mark.asyncio
async def test_closed_runs_older_than_a_day_need_a_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _install(monkeypatch, [])
    with pytest.raises(ValidationError, match="needs task_id"):
        await _active(closed_within_seconds=86_401)
    assert ch.calls == []
    task = "6f1c2a7e-0d4b-4f4e-9c55-6a0a3b0d1e2f"
    await _active(closed_within_seconds=30 * 86_400, task_id=task)
    (read,) = ch.statements("FROM loom.run_state FINAL")
    assert read.params["task_id"] == task and "AND task_id = {task_id:String}" in read.sql


@pytest.mark.asyncio
async def test_one_call_sets_its_own_idle_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Thirty idle minutes read stuck under the 10-minute setting and working under an
    hour asked for one call."""
    _install(monkeypatch, [_state("r1", ago_min=30)])
    assert [r.state for r in (await _active()).runs] == ["stuck"]
    assert [r.state for r in (await _active(stuck_idle_seconds=3600)).runs] == ["working"]


@pytest.mark.asyncio
async def test_checks_are_read_for_runs_with_live_state_or_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that reported no live state reads unknown whatever its checks, so the read
    leaves it out; a failing streak at the setting reads stuck."""
    failing = _state("failing")
    unknown = _state("quiet", live_signal_at=None)
    ended = _state("ended", status="completed", closed_at=NOW - timedelta(minutes=1))
    rows = [failing, unknown, ended]
    heads = [_head(failing), _head(unknown), _head(ended, "completed")]
    ch = _install(
        monkeypatch,
        rows,
        heads=heads,
        checks=[_summary(failing, "pytest", 3), _summary(unknown, "ruff", 3)],
    )
    out = await _active(closed_within_seconds=600)
    (read,) = ch.statements("FROM loom.run_checks FINAL")
    assert sorted(tuple(p) for p in read.params["pairs"]) == [("n", "ended"), ("n", "failing")]
    by_id = {r.run_id: r for r in out.runs}
    assert (by_id["failing"].state, by_id["failing"].reason) == ("stuck", "repeated_failure")
    assert [(c.name, c.latest, c.streak) for c in by_id["failing"].checks] == [
        ("pytest", "fail", 3)
    ]
    assert by_id["quiet"].checks == [] and by_id["quiet"].state == "unknown"


@pytest.mark.asyncio
async def test_an_erased_run_is_not_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Erasure removes the run row; a live-state row read in the same moment lists
    nothing."""
    kept, erased = _state("kept"), _state("erased")
    _install(monkeypatch, [kept, erased], heads=[_head(kept)])
    assert [r.run_id for r in (await _active()).runs] == ["kept"]


@pytest.mark.asyncio
async def test_more_rows_than_one_read_holds_answer_truncated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(state_store, "FLEET_ROWS", 3)
    rows = [_state(f"r{i}", ago_min=i + 1) for i in range(4)]
    ch = _install(monkeypatch, rows)
    out = await _active()
    assert out.truncated and [r.run_id for r in out.runs] == ["r0", "r1", "r2"]
    (read,) = ch.statements("FROM loom.run_state FINAL")
    assert "LIMIT 4" in read.sql
    (heads,) = ch.statements("FROM loom.agent_runs FINAL")
    assert len(heads.params["pairs"]) == 3, "the row past the bound is not read further"
    assert "requirements" not in heads.sql and "summary" not in heads.sql


@pytest.mark.asyncio
async def test_the_limit_cuts_the_sorted_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the runs the cut keeps are built into answers."""
    rows = [_state("ben", actor=BEN, ago_min=1), _state("ana", ago_min=5)]
    _install(monkeypatch, rows)
    built: list[str] = []
    view = run_active._view

    def counted(run: Any) -> dict[str, Any]:
        built.append(run.stored["run_id"])
        return view(run)

    monkeypatch.setattr(run_active, "_view", counted)
    out = await _active(limit=1)
    assert out.truncated and [r.run_id for r in out.runs] == ["ana"] and built == ["ana"]
    assert not (await _active(limit=2)).truncated


def test_at_most_twenty_named_namespaces() -> None:
    RunActiveInput(org="o", namespace="n", namespaces=[f"n{i}" for i in range(20)])
    with pytest.raises(PydanticValidationError):
        RunActiveInput(org="o", namespace="n", namespaces=[f"n{i}" for i in range(21)])

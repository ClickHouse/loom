"""Which run a call acts on: the run its run_id names, read with sequential consistency;
a run the caller cannot reach answers as missing, with one message."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.core.errors import NotFoundError
from server.tasks.app import run_resolve
from tests.unit.ch_fake import RecordingCH

SESSION_RUN = "mcp-" + "0" * 40
CURATOR_RUN = "cur-0123456789"

# Whether each run read was sequentially consistent, in order.
CONSISTENT: list[bool] = []


def _runs(monkeypatch: pytest.MonkeyPatch, rows: dict[str, dict[str, Any]]) -> RecordingCH:
    CONSISTENT.clear()

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        CONSISTENT.append(sequential_reads_active())
        row = rows.get(params["rid"])
        return [row] if row else []

    ch = RecordingCH().on("FROM loom.agent_runs FINAL", answer)
    monkeypatch.setattr(run_resolve, "get_client", lambda: ch)
    return ch


def _run(run_id: str, status: str = "active", user_id: str = "-") -> dict[str, Any]:
    return {"org": "o", "namespace": "n", "run_id": run_id, "status": status, "user_id": user_id}


@pytest.mark.asyncio
async def test_a_named_run_resolves_with_sequential_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _runs(monkeypatch, {"r1": _run("r1")})
    assert (await run_resolve.resolve_run("o", "n", "r1"))["run_id"] == "r1"
    assert CONSISTENT == [True]


@pytest.mark.asyncio
async def test_an_absent_run_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    _runs(monkeypatch, {})
    with pytest.raises(NotFoundError, match="No run you can read has this id"):
        await run_resolve.resolve_run("o", "n", "r1")


@pytest.mark.asyncio
async def test_a_closed_run_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    _runs(monkeypatch, {"r1": _run("r1", "completed")})
    assert (await run_resolve.resolve_run("o", "n", "r1"))["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("run_id", [SESSION_RUN, CURATOR_RUN])
async def test_the_servers_own_runs_are_not_found(
    monkeypatch: pytest.MonkeyPatch, run_id: str
) -> None:
    ch = _runs(monkeypatch, {run_id: _run(run_id)})
    with pytest.raises(NotFoundError, match="No run you can read has this id"):
        await run_resolve.resolve_run("o", "n", run_id)
    assert ch.statements() == [], "no read for an id the server reserves"


@pytest.mark.asyncio
async def test_a_run_outside_a_narrowed_scope_is_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _runs(monkeypatch, {"r1": _run("r1", user_id="someone-else")})
    monkeypatch.setattr(run_resolve, "_run_in_scope", lambda row: row["user_id"] == "me")
    with pytest.raises(NotFoundError, match="No run you can read has this id"):
        await run_resolve.resolve_run("o", "n", "r1")


def _states(monkeypatch: pytest.MonkeyPatch, actors: dict[str, str]) -> RecordingCH:
    """The live-state rows of `actors` (run id: actor), each read recording whether it
    was sequentially consistent."""
    CONSISTENT.clear()

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        CONSISTENT.append(sequential_reads_active())
        actor = actors.get(params["rid"])
        return [] if actor is None else [{"run_id": params["rid"], "actor": actor}]

    ch = RecordingCH().on("FROM loom.run_state FINAL", answer)
    monkeypatch.setattr(run_resolve, "get_client", lambda: ch)
    return ch


@pytest.mark.asyncio
async def test_a_runs_person_is_the_actor_of_its_live_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _states(monkeypatch, {"r1": "human:maya@example.com", "r2": ""})
    assert await run_resolve.run_person("o", "n", "r1") == "human:maya@example.com"
    assert await run_resolve.run_person("o", "n", "r2") == ""
    assert CONSISTENT == [True, True]


@pytest.mark.asyncio
async def test_a_run_without_live_state_vouches_for_no_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _states(monkeypatch, {})
    assert await run_resolve.run_person("o", "n", "r1") == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("run_id", [SESSION_RUN, CURATOR_RUN])
async def test_the_servers_own_runs_have_no_person(
    monkeypatch: pytest.MonkeyPatch, run_id: str
) -> None:
    ch = _states(monkeypatch, {run_id: "human:maya@example.com"})
    assert await run_resolve.run_person("o", "n", run_id) == ""
    assert ch.statements() == [], "no read for an id the server reserves"

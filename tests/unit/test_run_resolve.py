"""Which run a call acts on: a named run is an address that answers as missing when the
caller cannot reach it; the X-Loom-Run-Id claim holds only for a run active in the
caller's namespace, and answers RUN_REQUIRED otherwise."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.core.errors import NotFoundError, RunRequiredError
from server.observability.run_context import claimed_run_var, set_claimed_run
from server.tasks.app import run_resolve
from tests.unit.ch_fake import RecordingCH

SESSION_RUN = "mcp-" + "0" * 40
CURATOR_RUN = "cur-0123456789"


@pytest.fixture(autouse=True)
def _no_claim() -> Iterator[None]:
    token = claimed_run_var.set("")
    yield
    claimed_run_var.reset(token)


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
    resolved = await run_resolve.resolve_run("o", "n", "r1")
    assert (resolved.run_id, resolved.claimed, resolved.namespace) == ("r1", False, "n")
    assert CONSISTENT == [True]


@pytest.mark.asyncio
async def test_an_absent_named_run_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    _runs(monkeypatch, {})
    with pytest.raises(NotFoundError, match="No run you can read has this id"):
        await run_resolve.resolve_run("o", "n", "r1")


@pytest.mark.asyncio
async def test_a_named_closed_run_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    _runs(monkeypatch, {"r1": _run("r1", "completed")})
    assert (await run_resolve.resolve_run("o", "n", "r1")).row["status"] == "completed"


@pytest.mark.asyncio
async def test_the_claim_names_the_run_when_none_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    _runs(monkeypatch, {"r1": _run("r1")})
    set_claimed_run("r1")
    resolved = await run_resolve.resolve_run("o", "n", "")
    assert (resolved.run_id, resolved.claimed) == ("r1", True)
    assert run_resolve.requested_run_id("") == "r1"
    assert run_resolve.requested_run_id("r2") == "r2", "a sent run_id wins over the claim"


@pytest.mark.asyncio
async def test_no_run_and_no_claim_is_run_required(monkeypatch: pytest.MonkeyPatch) -> None:
    _runs(monkeypatch, {})
    with pytest.raises(RunRequiredError):
        await run_resolve.resolve_run("o", "n", "-")


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [None, "completed"], ids=["absent", "closed"])
async def test_a_claim_of_an_absent_or_closed_run_is_run_required(
    monkeypatch: pytest.MonkeyPatch, stored: str | None
) -> None:
    _runs(monkeypatch, {"r1": _run("r1", stored)} if stored else {})
    set_claimed_run("r1")
    with pytest.raises(RunRequiredError, match="pass run_id"):
        await run_resolve.resolve_run("o", "n", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("run_id", [SESSION_RUN, CURATOR_RUN])
async def test_the_servers_own_runs_are_not_found(
    monkeypatch: pytest.MonkeyPatch, run_id: str
) -> None:
    ch = _runs(monkeypatch, {run_id: _run(run_id)})
    with pytest.raises(NotFoundError):
        await run_resolve.resolve_run("o", "n", run_id)
    set_claimed_run(run_id)
    with pytest.raises(RunRequiredError):
        await run_resolve.resolve_run("o", "n", "")
    assert ch.statements() == [], "no read for an id the server reserves"


@pytest.mark.asyncio
async def test_a_run_outside_a_narrowed_scope_is_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _runs(monkeypatch, {"r1": _run("r1", user_id="someone-else")})
    monkeypatch.setattr(run_resolve, "_run_in_scope", lambda row: row["user_id"] == "me")
    with pytest.raises(NotFoundError):
        await run_resolve.resolve_run("o", "n", "r1")
    set_claimed_run("r1")
    with pytest.raises(RunRequiredError):
        await run_resolve.resolve_run("o", "n", "")

"""A run op whose `run_id` names the run it reads or acts on refuses a value that names
none: `-`, which `Agent.call` stamps on a call that names no run, or a blank one. No run
holds such an id, since `run.begin` makes one in its place. Read as an id, it would hide
the missing field behind an answer about a run: `run.complete` would say to call
`run.begin`, `run.get` and `run.reliance` would say `found: false`, and a
`run.reliance` that names a request would be refused for naming two labels."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from loom import Agent
from pydantic import ValidationError

from server.operations.registry import OPERATIONS_BY_NAME
from server.tasks.api.models_run import RunRelianceInput
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_run_progress_transports import _http, _mcp
from tests.unit.test_sdk_agent_call import _FakeTransport

AUTH = {"Authorization": "Bearer t"}
NO_RUN = ["-", " - ", "  "]
# The ops that need a run, each with the least it takes beside one.
NEEDS_A_RUN: dict[str, dict[str, Any]] = {
    "run.complete": {"status": "completed"},
    "run.get": {},
    "run.progress": {"doing": "x"},
}


def _stamped(op: str, **fields: Any) -> dict[str, Any]:
    """The body `Agent.call` posts for `op` with `fields`, which `loom call` and the
    generated client send too."""
    agent = Agent("o", "n", "a", base_url="http://x", api_key="k", auto_run=False)
    agent.transport = sent = _FakeTransport()  # type: ignore[assignment]
    asyncio.run(agent.call(op, fields))
    [(_, body, _)] = sent.calls
    return body


def _ledger(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    """A ClickHouse that holds no run and records what is read of it."""
    return RecordingCH(strict=False).install(monkeypatch, "server.tasks.app.run")


# ------------------------------------------------------------------ the wire models


@pytest.mark.parametrize("op", sorted(NEEDS_A_RUN))
@pytest.mark.parametrize("run_id", NO_RUN)
def test_an_op_that_needs_a_run_refuses_an_id_that_names_none(op: str, run_id: str) -> None:
    """Fails when the value is taken as a run's id: the handler then reads the ledger for
    a run that no `run.begin` opens, and its answer hides that `run_id` is missing."""
    model = OPERATIONS_BY_NAME[op].input_model

    with pytest.raises(ValidationError) as refused:
        model(org="o", namespace="n", run_id=run_id, **NEEDS_A_RUN[op])

    [error] = refused.value.errors()
    assert error["loc"] == ("run_id",)
    assert "run_id names no run" in error["msg"]


@pytest.mark.parametrize("op", sorted(NEEDS_A_RUN))
@pytest.mark.parametrize("run_id", ["r1", " r1 ", "-r", "--", "x" * 128])
def test_an_id_that_names_a_run_reaches_the_handler_as_sent(op: str, run_id: str) -> None:
    """The check refuses and rewrites nothing: an id is its caller's own string."""
    model = OPERATIONS_BY_NAME[op].input_model

    assert model(org="o", namespace="n", run_id=run_id, **NEEDS_A_RUN[op]).run_id == run_id


@pytest.mark.parametrize("run_id", NO_RUN)
def test_reliance_reads_an_id_that_names_no_run_as_none(run_id: str) -> None:
    """Fails when `-` counts as the run: a call that names neither label is answered
    `found: false`, and one that names a request is refused for naming both."""
    with pytest.raises(ValidationError, match="send exactly one of run_id and request_id"):
        RunRelianceInput(org="o", namespace="n", run_id=run_id)

    by_request = RunRelianceInput(org="o", namespace="n", run_id=run_id, request_id="q1")
    assert (by_request.run_id, by_request.request_id) == ("", "q1")


def test_reliance_keeps_an_id_that_names_a_run_as_sent() -> None:
    assert RunRelianceInput(org="o", namespace="n", run_id=" r1 ").run_id == " r1 "


# --------------------------------------------------------------------- over HTTP


@pytest.mark.parametrize("op", sorted(NEEDS_A_RUN))
def test_a_stamped_call_that_names_no_run_is_refused_for_its_run_id_over_http(
    monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when the server answers about a run named `-`: a 404 that says to call
    `run.begin` for `run.complete`, a 200 with `found: false` for `run.get`."""
    ch = _ledger(monkeypatch)
    body = _stamped(op, **NEEDS_A_RUN[op])
    assert body["run_id"] == "-"

    sent = _http(monkeypatch, op).post(f"/v1/{op}", json=body, headers=AUTH)

    assert sent.status_code == 422, sent.text
    [error] = sent.json()["detail"]["errors"]
    assert error["loc"] == ["run_id"]
    assert "run_id names no run" in error["msg"]
    assert ch.statements("loom.agent_runs") == []


def test_a_stamped_reliance_call_names_a_run_or_a_request_over_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the stamped `-` counts as a run: the call that names neither is
    answered for the run `-`, and the one that names a request is refused."""
    ch = _ledger(monkeypatch)
    client = _http(monkeypatch, "run.reliance")

    neither = client.post("/v1/run.reliance", json=_stamped("run.reliance"), headers=AUTH)
    assert neither.status_code == 422, neither.text
    assert "send exactly one of run_id and request_id" in neither.text
    assert ch.statements("loom.agent_runs") == []

    asked = _stamped("run.reliance", request_id="q1")
    assert (asked["run_id"], asked["request_id"]) == ("-", "q1")
    by_request = client.post("/v1/run.reliance", json=asked, headers=AUTH)
    # The request holds no receipt in this store: it is read, and answers as missing.
    assert by_request.status_code == 200, by_request.text
    assert by_request.json()["found"] is False


# ---------------------------------------------------------------------- over MCP


@pytest.mark.parametrize(
    ("op", "arguments", "refusal"),
    [
        ("run.complete", {"status": "completed"}, "run_id names no run"),
        ("run.get", {}, "run_id names no run"),
        ("run.reliance", {}, "send exactly one of run_id and request_id"),
    ],
)
def test_a_call_that_sends_the_sentinel_is_refused_over_mcp(
    monkeypatch: pytest.MonkeyPatch, op: str, arguments: dict[str, Any], refusal: str
) -> None:
    """The connection claims no run, so nothing names one for `run.complete`. Fails when
    the handler is given `-` as the run."""
    ch = _ledger(monkeypatch)
    sent = {"op": op, "arguments": {"run_id": "-", **arguments}}
    call = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": sent},
    }

    result = _mcp(monkeypatch).post("/mcp", json=call).json()["result"]

    assert result.get("isError"), result
    assert refusal in str(result)
    assert ch.statements("loom.agent_runs") == []

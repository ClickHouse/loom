"""Both transports bind `X-Loom-Run-Id` as the caller's claim on its run, so a call that
names no run resolves the active run the header names; on the assistant MCP toolset the
header is an answer's id, and claims no run. `run.progress` never reads the claim: its
`run_id` must name the run, and `-` names none."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.auth.bearer as bearer_mod
from server.auth.jwt import AuthInfo
from server.core.errors import RunRequiredError
from server.observability.run_context import claimed_run, claimed_run_var
from server.operations.base import Operation, Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.tasks.api.models_run import RunProgressInput, RunProgressOutput
from server.tasks.app.run_resolve import resolve_run
from tests.unit.ch_fake import RecordingCH

ACTIVE = {"org": "o", "namespace": "n", "run_id": "r1", "status": "active", "user_id": "-"}
CLAIM = {"X-Loom-Run-Id": "r1"}


@pytest.fixture(autouse=True)
def _no_claim() -> Iterator[None]:
    token = claimed_run_var.set("")
    yield
    claimed_run_var.reset(token)


def _runs(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    """ClickHouse holds the active run `r1` of o/n and no live state for it."""
    ch = RecordingCH(strict=False)
    ch.on(
        "FROM loom.agent_runs FINAL",
        lambda sql, params: [ACTIVE] if params.get("rid") == "r1" else [],
    )
    ch.on("FROM loom.run_state FINAL", [])
    return ch.install(monkeypatch, "server.tasks.app.run_resolve", "server.tasks.app.run_progress")


def _http(monkeypatch: pytest.MonkeyPatch, op: Operation) -> TestClient:
    from server.transport import http as http_mod

    token = AuthInfo(
        subject="sa:alice",
        org="o",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=True,
    )

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr("server.transport.gates.admitted", _noop)
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", _noop)
    monkeypatch.setattr("server.knowledge.app.session_admission.require", _noop)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "identity_provider", "", raising=False)
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(return_value=token))
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    return TestClient(app, raise_server_exceptions=False)


async def _by_claim(input: RunProgressInput) -> RunProgressOutput:
    """A handler that resolves its run as an op whose run_id may be left out does."""
    return RunProgressOutput(run_id=(await resolve_run(input.org, input.namespace, "")).run_id)


def test_http_binds_the_header_as_the_claimed_run(monkeypatch: pytest.MonkeyPatch) -> None:
    _runs(monkeypatch)
    client = _http(
        monkeypatch, dataclasses.replace(OPERATIONS_BY_NAME["run.progress"], handler=_by_claim)
    )
    body = {"org": "o", "namespace": "n", "run_id": "r9"}
    auth = {"Authorization": "Bearer t"}
    claimed = client.post("/v1/run.progress", json=body, headers={**auth, **CLAIM})
    assert claimed.status_code == 200, claimed.text
    assert claimed.json()["run_id"] == "r1"
    unclaimed = client.post("/v1/run.progress", json=body, headers=auth)
    assert unclaimed.status_code == 422, unclaimed.text
    assert "RUN_REQUIRED" in unclaimed.text


def test_a_report_over_http_names_its_run_whatever_the_header_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _runs(monkeypatch)
    client = _http(monkeypatch, OPERATIONS_BY_NAME["run.progress"])
    body = {"org": "o", "namespace": "n", "run_id": "-", "doing": "x"}
    sent = client.post(
        "/v1/run.progress", json=body, headers={"Authorization": "Bearer t", **CLAIM}
    )
    assert sent.status_code == 422, sent.text
    assert "run_id names no run" in sent.text
    assert ch.inserted("run_state") == []


def _mcp(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    import server.transport.mcp as mcp
    import server.transport.mcp_call as mcp_call

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return {"org": "o", "namespace": "n", "agent": "claude-code"}

    monkeypatch.setattr(settings, "identity_provider", "single-user")
    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    app = FastAPI()
    mcp.attach(app)
    return TestClient(app)


def test_a_report_over_mcp_names_its_run_whatever_the_header_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _runs(monkeypatch)
    report = {"op": "run.progress", "arguments": {"run_id": "-", "doing": "x"}}
    call = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": report},
    }
    result = _mcp(monkeypatch).post("/mcp", json=call, headers=CLAIM).json()["result"]
    assert result.get("isError"), result
    assert "run_id names no run" in str(result)
    assert ch.inserted("run_state") == []


@pytest.mark.parametrize(("query", "claim"), [("", "r1"), ("?toolset=assistant", "")])
def test_the_assistant_toolsets_header_claims_no_run(
    monkeypatch: pytest.MonkeyPatch, query: str, claim: str
) -> None:
    """What a request of the POST sees as its claim: the header's run, or nothing on the
    assistant toolset, where an op that resolves its run from the claim answers
    RUN_REQUIRED."""
    import server.transport.mcp as mcp

    _runs(monkeypatch)
    seen: list[str] = []

    def route(req: dict[str, Any], **_kw: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        seen.append(claimed_run())
        return req, {"jsonrpc": "2.0", "id": req.get("id"), "result": {}}

    monkeypatch.setattr(mcp, "route_loom_op", route)
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    _mcp(monkeypatch).post(f"/mcp{query}", json=listing, headers=CLAIM)
    assert seen == [claim]

    async def resolved() -> str:
        claimed_run_var.set(seen[0])
        try:
            return (await resolve_run("o", "n", "-")).run_id
        except RunRequiredError as e:
            return e.code

    assert asyncio.run(resolved()) == (claim or "RUN_REQUIRED")

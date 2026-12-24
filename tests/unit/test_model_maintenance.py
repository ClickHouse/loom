"""Maintenance rejects new API/MCP work while keeping operator recovery reachable."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from server.core import deployment_config
from server.core.model_work_gate import ModelWorkGate
from server.transport.model_maintenance import ModelMaintenanceMiddleware

# A drift entry as `deployment_config.check` stores it.
_MODEL_DRIFT = deployment_config.Drift(
    "embedding_model", "fake-ngram-3072", "text-embedding-3-large"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/v1/memory.set"),
        ("POST", "/v1/code.search"),
        ("POST", "/mcp"),
        ("POST", "/v1/knowledge.add"),
        ("GET", "/v1/task/watch"),
        ("GET", "/v1/knowledge.download"),
        ("GET", "/mcp"),
    ],
)
async def test_closed_gate_rejects_data_plane_without_running_handler(method, path):
    gate = ModelWorkGate()
    gate.close("change")
    app, send = AsyncMock(), AsyncMock()
    middleware = ModelMaintenanceMiddleware(app, gate)
    await middleware({"type": "http", "method": method, "path": path}, AsyncMock(), send)
    app.assert_not_awaited()
    response = send.await_args_list[0].args[0]
    assert response["status"] == 503
    assert (b"retry-after", b"3") in response["headers"]
    assert b"MODEL_CHANGE_IN_PROGRESS" in send.await_args_list[1].args[0]["body"]
    assert gate.active == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/"),
        ("GET", "/memories"),
        ("GET", "/admin/review_queue"),
        ("GET", "/assets/app.js"),
        ("GET", "/favicon.svg"),
        ("GET", "/v1/health"),
        ("GET", "/v1/whoami"),
        ("POST", "/v1/auth/login"),
        ("GET", "/v1/admin/models"),
        ("POST", "/v1/admin/models/reset"),
    ],
)
async def test_operator_can_inspect_and_recover_during_maintenance(method, path):
    gate = ModelWorkGate()
    gate.close("change")
    app = AsyncMock()
    await ModelMaintenanceMiddleware(app, gate)(
        {"type": "http", "method": method, "path": path}, AsyncMock(), AsyncMock()
    )
    app.assert_awaited_once()
    assert gate.active == 0


@pytest.mark.asyncio
async def test_streaming_response_is_not_drained_when_only_headers_have_been_sent():
    gate = ModelWorkGate()
    headers_sent, finish = asyncio.Event(), asyncio.Event()

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        headers_sent.set()
        await finish.wait()
        await send({"type": "http.response.body", "body": b"done"})

    task = asyncio.create_task(
        ModelMaintenanceMiddleware(app, gate)(
            {"type": "http", "method": "POST", "path": "/mcp"}, AsyncMock(), AsyncMock()
        )
    )
    await headers_sent.wait()
    gate.close("change")
    assert not await gate.wait_drained("change", timeout_s=0)
    finish.set()
    await task
    assert await gate.wait_drained("change", timeout_s=0)


@pytest.mark.asyncio
async def test_closed_websocket_is_retryable_without_entering_handler():
    gate = ModelWorkGate()
    gate.close("change")
    app, send = AsyncMock(), AsyncMock()
    await ModelMaintenanceMiddleware(app, gate)(
        {"type": "websocket", "path": "/mcp"}, AsyncMock(), send
    )
    app.assert_not_awaited()
    send.assert_awaited_once_with({"type": "websocket.close", "code": 1013})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/v1/memory.set"),
        ("POST", "/mcp"),
        ("POST", "/v1/auth/login"),
        ("POST", "/oauth/token"),
        ("GET", "/v1/admin/models"),
    ],
)
async def test_drifted_process_refuses_and_closes_without_running_handler(
    monkeypatch, method, path
):
    monkeypatch.setitem(deployment_config.STATE, "drift", [_MODEL_DRIFT])
    app, send = AsyncMock(), AsyncMock()
    await ModelMaintenanceMiddleware(app, ModelWorkGate())(
        {"type": "http", "method": method, "path": path}, AsyncMock(), send
    )
    app.assert_not_awaited()
    response = send.await_args_list[0].args[0]
    assert response["status"] == 503
    assert (b"connection", b"close") in response["headers"]
    assert b"CONFIG_DRIFT" in send.await_args_list[1].args[0]["body"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path",
    [("GET", "/v1/health"), ("GET", "/v1/health/ready"), ("GET", "/"), ("GET", "/assets/a.js")],
)
async def test_drifted_process_still_answers_probes_and_pages(monkeypatch, method, path):
    monkeypatch.setitem(deployment_config.STATE, "drift", [_MODEL_DRIFT])
    app = AsyncMock()
    await ModelMaintenanceMiddleware(app, ModelWorkGate())(
        {"type": "http", "method": method, "path": path}, AsyncMock(), AsyncMock()
    )
    app.assert_awaited_once()


@pytest.mark.asyncio
async def test_drift_the_real_check_finds_refuses_traffic(monkeypatch):
    """The drift `deployment_config.check` stores, an embedding endpoint the drift lines
    word without its host, still turns the process's traffic away."""
    import json

    from server.settings import settings

    class _Published:
        async def query_one(self, *a, **k):
            snapshot = deployment_config.snapshot(settings)
            published = {**snapshot, "embedding_base_url": "https://embed.example/v1"}
            return {"value": json.dumps(published), "published_by": "", "published_at": ""}

    monkeypatch.setattr(settings, "deployment", True)
    for key in ("drift", "checked", "published_by", "published_at", "error"):
        monkeypatch.setitem(deployment_config.STATE, key, deployment_config.STATE[key])
    await deployment_config.check(_Published())
    assert deployment_config.drifted() and "embed.example" not in str(deployment_config.drift())
    app, send = AsyncMock(), AsyncMock()
    await ModelMaintenanceMiddleware(app, ModelWorkGate())(
        {"type": "http", "method": "POST", "path": "/v1/memory.set"}, AsyncMock(), send
    )
    app.assert_not_awaited()
    assert send.await_args_list[0].args[0]["status"] == 503
    assert b"CONFIG_DRIFT" in send.await_args_list[1].args[0]["body"]


@pytest.mark.asyncio
async def test_agreeing_process_is_not_refused(monkeypatch):
    monkeypatch.setitem(deployment_config.STATE, "drift", [])
    app = AsyncMock()
    await ModelMaintenanceMiddleware(app, ModelWorkGate())(
        {"type": "http", "method": "POST", "path": "/v1/memory.set"}, AsyncMock(), AsyncMock()
    )
    app.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_gate_held_for_a_refused_configuration_answers_a_code_not_retried():
    # Nothing is rebuilding and only an operator ends it: no Retry-After, and
    # GATEWAY_REQUIRED, which neither SDK retries (test_sdk_retry_logging,
    # sdk/typescript/src/transport.test.ts).
    gate = ModelWorkGate()
    gate.close(
        "refused", refusal="LOOM_INFERENCE_GATEWAY_REQUIRED refuses the saved Gemini embedder"
    )
    app, send = AsyncMock(), AsyncMock()
    middleware = ModelMaintenanceMiddleware(app, gate)
    await middleware(
        {"type": "http", "method": "POST", "path": "/v1/memory.search"}, AsyncMock(), send
    )
    app.assert_not_awaited()
    response = send.await_args_list[0].args[0]
    assert response["status"] == 503
    assert not [name for name, _ in response["headers"] if name == b"retry-after"]
    body = send.await_args_list[1].args[0]["body"]
    assert b"GATEWAY_REQUIRED" in body and b"model_configuration_refused" in body
    assert b"Gemini" not in body  # the reason is the operator's, in /v1/health


def test_resuming_a_gate_clears_its_refusal() -> None:
    gate = ModelWorkGate()
    gate.close("refused", refusal="refused")
    gate.resume("refused")
    assert not gate.closed and gate.refusal == ""


def test_a_gate_held_for_a_refused_configuration_is_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import model_work_gate

    gate = ModelWorkGate()
    monkeypatch.setattr(model_work_gate, "_gate", gate)
    gate.close("refused", refusal="refused")
    check = model_work_gate.readiness_check()
    assert not check.ok and "model configuration refused" in str(check)
    gate.transfer("refused", "rebuild")  # a replacement takes the hold
    assert "model change in progress" in str(model_work_gate.readiness_check())

"""A handler's 5xx refusal (OVERLOADED, BACKEND_UNAVAILABLE and the like) writes one
WARNING line on both transports, naming the op, namespace, request id, code, status and
time, and, for a refusal a busy lease caused, the lease and its holder. The reply is
unchanged and never carries the holder. A 4xx refusal is the caller's to fix and writes
no line."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import HTTPException
from pydantic import BaseModel

import server.transport.http as http
import server.transport.mcp_outcome as mcp_outcome
from server.core import leases
from server.core.errors import LoomServerError, NotFoundError, OverloadedError
from server.knowledge.store import conversations
from server.operations.base import Operation, Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport._common import log_server_refusal
from server.transport.mcp_refusals import classify_tool_errors

HOLDER = "web-7:42:0a1b2c3d"


class _In(BaseModel):
    org: str = "acme"


class _Out(BaseModel):
    ok: bool = True


def _refusals(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith("op.refused ")]


def _http_refusal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: LoomServerError
) -> HTTPException:
    monkeypatch.setattr(http, "_emit_event", lambda *a, **k: None)

    async def _refuse(inp: Any) -> _Out:
        raise error

    op = Operation(
        name="test.refuse",
        input_model=_In,
        output_model=_Out,
        handler=_refuse,
        idempotent=True,
        required_role=Role.VIEWER,
    )
    call = http._HttpCall(request_id="rid-http", identity={"namespace": "team"})
    with caplog.at_level(logging.INFO), pytest.raises(HTTPException) as exc:
        asyncio.run(http._run_handler(op, _In(), call))
    return exc.value


def _mcp_refusal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: LoomServerError
) -> dict[str, Any]:
    monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", lambda *a, **k: None)
    op = OPERATIONS_BY_NAME["conversation.append"]
    with caplog.at_level(logging.INFO):
        return mcp_outcome._handler_failed(
            error,
            3,
            op.mcp_tool_name,
            op,
            {},
            None,
            None,
            "rid-mcp",
            "",
            rl_ns="team",
            elapsed_ms=30012,
        )


def test_http_logs_a_5xx_refusal_once_and_answers_it_unchanged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    error = OverloadedError("too busy; retry", reason="source_busy", retry_after_s=2)
    answered = _http_refusal(monkeypatch, caplog, error)

    assert answered.status_code == 503
    assert answered.detail["code"] == "OVERLOADED"
    assert answered.detail["reason"] == "source_busy"
    assert answered.headers == {"Retry-After": "2"}
    [record] = _refusals(caplog)
    assert record.levelno == logging.WARNING
    line = record.getMessage()
    assert line.startswith("op.refused test.refuse ns=team request_id=rid-http ")
    assert "code=OVERLOADED status=503 elapsed_ms=" in line
    assert "reason=source_busy" in line
    assert line.endswith(": too busy; retry")


def test_http_writes_no_line_for_a_4xx_refusal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    answered = _http_refusal(monkeypatch, caplog, NotFoundError("no such thread"))

    assert answered.status_code == 404
    assert _refusals(caplog) == []


def test_mcp_logs_a_5xx_refusal_once_and_answers_it_unchanged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    out = _mcp_refusal(monkeypatch, caplog, OverloadedError("too busy; retry", retry_after_s=2))

    error = classify_tool_errors(out)["error"]
    assert error["data"]["code"] == "OVERLOADED" and error["data"]["status"] == 503
    [record] = _refusals(caplog)
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        "op.refused conversation.append ns=team request_id=rid-mcp "
        "code=OVERLOADED status=503 elapsed_ms=30012: too busy; retry"
    )
    # The line above replaces the transport's bare one for this refusal.
    assert "mcp.failed" not in caplog.text


def test_mcp_writes_no_line_for_a_4xx_refusal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    out = _mcp_refusal(monkeypatch, caplog, NotFoundError("no such thread"))

    assert out["result"]["isError"] is True
    assert _refusals(caplog) == []


def test_a_busy_thread_lock_names_its_holder_in_the_log_and_not_the_reply(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    @asynccontextmanager
    async def _held(name: str, **_: Any) -> AsyncIterator[None]:
        raise leases.LeaseBusy(name, HOLDER)
        yield

    monkeypatch.setattr(leases, "cluster_lease", _held)

    async def _append() -> None:
        async with conversations.saved_message_write_lock("acme", "team", "thread-1"):
            pass

    with pytest.raises(OverloadedError) as exc:
        asyncio.run(_append())
    refusal = exc.value
    assert HOLDER not in str(refusal.to_detail())

    with caplog.at_level(logging.WARNING):
        log_server_refusal("conversation.append", "team", "rid-1", refusal, 30012)
    [record] = _refusals(caplog)
    line = record.getMessage()
    assert f"holder={HOLDER}" in line
    assert " lease=conversation-saved:" in line
    # The name is cut short: its hash prefix is enough to find the lease row.
    lease = line.split(" lease=")[1].split()[0]
    assert len(lease) < len("conversation-saved:") + 64


def test_a_refusal_raised_from_none_still_names_the_busy_lease(
    caplog: pytest.LogCaptureFixture,
) -> None:
    try:
        try:
            raise leases.LeaseBusy("key-write:abc", HOLDER)
        except leases.LeaseBusy:
            raise OverloadedError("the key is busy; retry") from None
    except OverloadedError as e:
        refusal = e

    with caplog.at_level(logging.WARNING):
        log_server_refusal("memory.set", None, "rid-2", refusal, 5)
    [record] = _refusals(caplog)
    assert record.getMessage() == (
        "op.refused memory.set ns=- request_id=rid-2 code=OVERLOADED status=503 elapsed_ms=5 "
        f"lease=key-write:abc holder={HOLDER}: the key is busy; retry"
    )

"""A typed 5xx refusal (OVERLOADED, BACKEND_UNAVAILABLE and the like) of an op's handler,
the idempotency store or the read receipts writes a WARNING line on the transport's own
logger, naming the op, namespace, request id, code, status and time, and, for a refusal
a busy lease caused, the lease and its holder. One op and code write at most one line
per interval, counting the refusals since the last, and a busy lease's refusals are
counted apart. The reply is unchanged and never carries the holder. A 4xx refusal is the
caller's to fix and writes no line."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException, Response
from pydantic import BaseModel

import server.transport.http as http
import server.transport.mcp_outcome as mcp_outcome
from server.core import lease_writes, leases, log_every
from server.core.errors import (
    BackendUnavailableError,
    LoomServerError,
    NotFoundError,
    OverloadedError,
)
from server.knowledge.store import conversations
from server.memory.app import read_receipts
from server.memory.app.receipt_commit import ReceiptsUnavailable
from server.operations.base import Operation, Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import _common, gates
from server.transport._common import log_server_refusal
from server.transport.mcp_refusals import classify_tool_errors
from tests.unit.claims_fake import FakeLockTable
from tests.unit.clock_fake import ManualClock

HOLDER = "web-7:42:0a1b2c3d"
LOG = logging.getLogger("server.transport.http")


@pytest.fixture(autouse=True)
def _no_earlier_refusals() -> Iterator[None]:
    """Each case starts with no refusal counted, so its first line is due at once."""
    _common._REFUSALS.clear()
    yield
    _common._REFUSALS.clear()


class _In(BaseModel):
    org: str = "acme"


class _Out(BaseModel):
    ok: bool = True


def _refusals(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.getMessage().startswith("op.refused ")]


def _op(handler: Any = None) -> Operation:
    return Operation(
        name="test.refuse",
        input_model=_In,
        output_model=_Out,
        handler=handler,
        idempotent=True,
        required_role=Role.VIEWER,
    )


def _http_call() -> http._HttpCall:
    return http._HttpCall(request_id="rid-http", identity={"org": "acme", "namespace": "team"})


def _http_refusal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: LoomServerError
) -> HTTPException:
    async def _refuse(inp: Any) -> _Out:
        raise error

    return _http_refused(monkeypatch, caplog, _refuse)


def _http_refused(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, handler: Any
) -> HTTPException:
    """The answer of `test.refuse` over HTTP, whose `handler` refuses."""
    monkeypatch.setattr(http, "_emit_event", lambda *a, **k: None)
    with caplog.at_level(logging.INFO), pytest.raises(HTTPException) as exc:
        asyncio.run(http._run_handler(_op(handler), _In(), _http_call()))
    return exc.value


def _mcp_refusal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: LoomServerError
) -> dict[str, Any]:
    monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", lambda *a, **k: None)
    op = OPERATIONS_BY_NAME["conversation.append"]
    with caplog.at_level(logging.INFO):
        return mcp_outcome._handler_failed(
            error,
            req_id=3,
            name=op.mcp_tool_name,
            op=op,
            arguments={},
            input_obj=None,
            auth=None,
            request_id="rid-mcp",
            mcp_session_id="",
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
    assert record.name == "server.transport.http"
    line = record.getMessage()
    assert line.startswith("op.refused test.refuse ns=team request_id=rid-http ")
    assert "code=OVERLOADED status=503 elapsed_ms=" in line
    assert " since=1 reason=source_busy: too busy; retry" in line


def test_http_writes_no_line_for_a_4xx_refusal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    answered = _http_refusal(monkeypatch, caplog, NotFoundError("no such thread"))

    assert answered.status_code == 404
    assert _refusals(caplog) == []


def test_http_logs_an_idempotency_store_that_did_not_answer(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """MCP answers this refusal through the handler's path and logs it: so does HTTP."""
    monkeypatch.setattr(http, "_emit_event", lambda *a, **k: None)

    async def _unanswered(*a: Any, **k: Any) -> None:
        raise BackendUnavailableError("the idempotency store did not answer")

    monkeypatch.setattr(gates, "idempotency_check", _unanswered)
    request: Any = SimpleNamespace(headers={"Idempotency-Key": "k1"})
    target: Any = None  # read only by the store, which is not asked
    gate = http._idempotency_gate(_op(), request, Response(), _http_call(), target, _In())
    with caplog.at_level(logging.INFO), pytest.raises(BackendUnavailableError):
        asyncio.run(gate)

    [record] = _refusals(caplog)
    assert record.name == "server.transport.http"
    assert record.getMessage().startswith(
        "op.refused test.refuse ns=team request_id=rid-http code=BACKEND_UNAVAILABLE status=503 "
    )


def test_http_logs_receipts_that_could_not_be_committed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """MCP answers this refusal through the handler's path and logs it: so does HTTP."""

    async def _no_rows(*a: Any, **k: Any) -> None:
        return None

    async def _uncommitted(*a: Any, **k: Any) -> None:
        raise ReceiptsUnavailable("the quorum was not reached")

    monkeypatch.setattr(http, "_emit_event", lambda *a, **k: None)
    monkeypatch.setattr(http, "post_handler_rows", _no_rows)
    monkeypatch.setattr(read_receipts, "flush_deferred", _uncommitted)
    finish = http._finish_success(_op(), _http_call(), _In(), _Out(), 7, (None, None))
    with caplog.at_level(logging.INFO), pytest.raises(HTTPException) as exc:
        asyncio.run(finish)

    assert exc.value.status_code == 503
    [record] = _refusals(caplog)
    assert record.name == "server.transport.http"
    line = record.getMessage()
    assert line.startswith(
        "op.refused test.refuse ns=team request_id=rid-http code=BACKEND_UNAVAILABLE status=503 "
        "elapsed_ms=7 since=1 reason=read_receipts_unavailable: "
    )


def test_mcp_logs_a_5xx_refusal_once_and_answers_it_unchanged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    out = _mcp_refusal(monkeypatch, caplog, OverloadedError("too busy; retry", retry_after_s=2))

    error = classify_tool_errors(out)["error"]
    assert error["data"]["code"] == "OVERLOADED" and error["data"]["status"] == 503
    [record] = _refusals(caplog)
    assert record.levelno == logging.WARNING
    assert record.name == "server.transport.mcp"
    assert record.getMessage() == (
        "op.refused conversation.append ns=team request_id=rid-mcp "
        "code=OVERLOADED status=503 elapsed_ms=30012 since=1: too busy; retry"
    )
    # The line above replaces the transport's bare one for this refusal.
    assert "mcp.failed" not in caplog.text


def test_mcp_writes_no_line_for_a_4xx_refusal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    out = _mcp_refusal(monkeypatch, caplog, NotFoundError("no such thread"))

    assert out["result"]["isError"] is True
    assert _refusals(caplog) == []


def _busy(name: str, holder: str | None = HOLDER) -> OverloadedError:
    """An OVERLOADED raised while handling the LeaseBusy of `name`."""
    try:
        try:
            raise leases.LeaseBusy(name, holder)
        except leases.LeaseBusy:
            raise OverloadedError("the key is busy; retry") from None
    except OverloadedError as e:
        return e


def test_a_burst_of_one_op_and_code_writes_one_line_per_interval(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = ManualClock(t=100.0)
    monkeypatch.setattr(log_every, "time", SimpleNamespace(monotonic=clock.monotonic))

    def refuse(error: LoomServerError, request_id: str, op_name: str = "memory.set") -> None:
        log_server_refusal(LOG, op_name, "team", request_id, error, 5)

    with caplog.at_level(logging.WARNING):
        refuse(OverloadedError("pool full"), "r1")
        clock.advance(2.0)
        refuse(OverloadedError("pool full"), "r2")
        refuse(OverloadedError("pool full"), "r3")
        # Another code, another op, or a busy lease's refusal is counted apart.
        refuse(BackendUnavailableError("ClickHouse did not answer"), "r4")
        refuse(OverloadedError("pool full"), "r5", op_name="memory.get")
        refuse(_busy("key-write:abc"), "r6")
        clock.advance(3.5)
        refuse(OverloadedError("pool full"), "r7")

    lines = [r.getMessage() for r in _refusals(caplog)]
    assert [line.split(" request_id=")[1].split()[0] for line in lines] == [
        "r1",
        "r4",
        "r5",
        "r6",
        "r7",
    ]
    assert " since=1:" in lines[0]
    assert " since=3:" in lines[-1]  # r2, r3 and r7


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
        log_server_refusal(LOG, "conversation.append", "team", "rid-1", refusal, 30012)
    [record] = _refusals(caplog)
    line = record.getMessage()
    assert f"holder={HOLDER}" in line
    lease = line.split(" lease=")[1].split()[0]
    assert lease.startswith("conversation-saved:")
    assert len(lease) == len("conversation-saved:") + 64  # the whole name


def test_a_refusal_raised_from_none_still_names_the_busy_lease(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        log_server_refusal(LOG, "memory.set", None, "rid-2", _busy("key-write:abc"), 5)
    [record] = _refusals(caplog)
    assert record.getMessage() == (
        "op.refused memory.set ns=- request_id=rid-2 code=OVERLOADED status=503 elapsed_ms=5 "
        f"since=1 lease=key-write:abc holder={HOLDER}: the key is busy; retry"
    )


def test_a_lease_read_that_named_no_holder_logs_a_dash(caplog: pytest.LogCaptureFixture) -> None:
    """The fences of memory.set and memory.delete raise LeaseBusy without the holder."""
    with caplog.at_level(logging.WARNING):
        log_server_refusal(LOG, "memory.set", "team", "rid-3", _busy("key-write:abc", None), 5)
    [record] = _refusals(caplog)
    assert " lease=key-write:abc holder=-: " in record.getMessage()


def test_a_busy_one_key_fence_names_its_lease_in_the_line_and_counts_apart(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    name = "live_sources.writer/acme"  # a single-key fence, as live.source.add takes
    keeper = FakeLockTable()
    keeper.seed(name, HOLDER)

    async def _write(inp: Any = None) -> _Out:
        async with lease_writes.fenced(name, ch=keeper):
            pytest.fail("a busy key was admitted")
        return _Out()

    answered = _http_refused(monkeypatch, caplog, _write)
    # A plain refusal of the same op and code right after is counted apart.
    _http_refusal(monkeypatch, caplog, BackendUnavailableError("ClickHouse did not answer"))

    assert answered.status_code == 503
    assert answered.detail["code"] == "BACKEND_UNAVAILABLE"
    assert HOLDER not in str(answered.detail)
    busy, plain = (r.getMessage() for r in _refusals(caplog))
    assert busy.endswith(
        f" since=1 lease={name} holder={HOLDER}: a previous leased write is still settling"
    )
    assert plain.endswith(" since=1: ClickHouse did not answer")

    with pytest.raises(lease_writes.FenceUnavailableError) as refused:
        asyncio.run(_write())
    caplog.clear()
    out = _mcp_refusal(monkeypatch, caplog, refused.value)
    [record] = _refusals(caplog)
    assert f" lease={name} holder={HOLDER}: " in record.getMessage()
    assert HOLDER not in str(out)

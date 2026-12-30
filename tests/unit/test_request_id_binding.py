"""A request's id reaches its log lines and its ClickHouse queries on both
transports: the ledger row, the query_log row and a log line join on one id. Its
statements carry a call tag the server mints after the id, and its ledger row records the
same tag, which `cost.summary` joins the row's compute by."""

from __future__ import annotations

import asyncio
import contextvars
import re
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import Request
from starlette.responses import Response

from server.core.ch import current_query_tag
from server.core.logging_config import request_id_var
from server.core.request_ids import bind_request
from server.observability import ledger
from server.observability.events import AgentEvent
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import http as http_transport
from server.transport._common import begin_call


# `<op> <request id> <call tag>`: the call tag is 32 hex digits.
def _tagged(tag: str, op: str, request_id: str) -> bool:
    return re.fullmatch(rf"{re.escape(op)} {re.escape(request_id)} [0-9a-f]{{32}}", tag) is not None


def test_bind_request_sets_the_log_id_and_the_query_tag() -> None:
    async def _run() -> tuple[str | None, str]:
        bind_request("memory.get", "rid-1")
        return request_id_var.get(), current_query_tag()

    logged, tag = asyncio.run(_run())
    assert logged == "rid-1" and _tagged(tag, "memory.get", "rid-1")


def test_an_mcp_tool_call_binds_its_request_id_for_log_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.transport import mcp_call

    async def _no_defaults(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(mcp_call, "_caller_defaults", _no_defaults)
    op = OPERATIONS_BY_NAME["memory.get"]

    async def _run() -> tuple[str, str | None, str]:
        request_id, _ = await mcp_call._bind_caller_identity(op, {}, None, None)
        return request_id, request_id_var.get(), current_query_tag()

    request_id, logged, tag = asyncio.run(_run())
    assert logged == request_id
    assert _tagged(tag, "memory.get", request_id)


def test_an_op_call_binds_the_replacement_id_to_its_query_tag() -> None:
    def begin() -> tuple[str, str, str]:
        scope = {"type": "http", "headers": [(b"x-request-id", b"x:y")], "path": "/v1/memory.get"}
        response = Response()
        rid = http_transport._begin_request(
            OPERATIONS_BY_NAME["memory.get"], Request(scope), response
        )
        return rid, response.headers["X-Request-Id"], current_query_tag()

    rid, echoed, tag = contextvars.copy_context().run(begin)
    assert rid == echoed and str(uuid.UUID(rid)) == rid
    assert _tagged(tag, "memory.get", rid)


def test_two_calls_under_one_caller_id_tag_their_statements_apart() -> None:
    """The caller chooses its request id, so two calls under one id must not share the tag
    their statements carry: `cost.summary` joins a call's ledger row to its statements by
    a tag the server mints for the call alone, the third word of `log_comment`. A tag of
    the operation and the request id alone lets a caller send a call whose statements join
    another call's row."""

    def call() -> str:
        bind_request("memory.search", "dbg-0001")
        return current_query_tag()

    first = contextvars.copy_context().run(call)
    second = contextvars.copy_context().run(call)
    assert first != second
    for tag in (first, second):
        op, rid, minted = tag.split(" ")
        assert (op, rid) == ("memory.search", "dbg-0001")
        assert re.fullmatch("[0-9a-f]{32}", minted)


_IDENTITY = {"org": "acme", "namespace": "team-a", "agent": "a", "user_id": "-", "session_id": "-"}


def _row(rows: list[AgentEvent], request_id: str) -> AgentEvent:
    ledger.emit_agent_event(
        op_name="memory.search",
        identity=_IDENTITY,
        request_id=request_id,
        latency_ms=1,
        success=True,
        error_code="",
    )
    return rows.pop()


def test_a_ledger_row_records_the_call_tag_its_statements_carry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row of a call records the tag its statements carry. A row filed for another
    request id than the one bound, or once an MCP batch's next entry began
    (`begin_call`), records none, so it joins no statement of this call."""
    rows: list[AgentEvent] = []
    monkeypatch.setattr(ledger, "get_emitter", lambda: SimpleNamespace(emit=rows.append))

    def call() -> tuple[str, AgentEvent, AgentEvent, AgentEvent]:
        bind_request("memory.search", "dbg-0001")
        tag = current_query_tag()
        own, other = _row(rows, "dbg-0001"), _row(rows, "dbg-0002")
        begin_call()
        return tag, own, other, _row(rows, "dbg-0001")

    tag, own, other, next_entry = contextvars.copy_context().run(call)
    assert tag == f"memory.search dbg-0001 {own.call_tag}"
    assert own.to_row()["call_tag"] == own.call_tag
    assert (other.call_tag, next_entry.call_tag) == ("", "")

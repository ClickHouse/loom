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
from pydantic import BaseModel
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
from tests.unit.nesting_transports import IDENT, probe, wire
from tests.unit.test_assistant_authorization import client as client  # the fixture
from tests.unit.test_assistant_authorization import native_model as native_model  # the fixture
from tests.unit.test_assistant_authorization import world as world  # the fixture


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


class _Scope(BaseModel):
    org: str
    namespace: str
    agent: str = "-"


class _Done(BaseModel):
    ok: bool = True


def test_an_op_rows_call_tag_is_the_one_its_handler_statements_carry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Over HTTP and over MCP, the row an op call files records the tag its handler's
    statements carry, the third word of their `log_comment`, and two calls record two
    tags. A row that reads no tag, or another call's, joins none of the call's
    statements to it."""
    rows: list[AgentEvent] = []
    tags: list[str] = []

    async def handler(_inp: Any) -> _Done:
        tags.append(current_query_tag())
        return _Done()

    op = probe("test.call_tag", _Scope, _Done, handler, writes=False)
    wired = wire(monkeypatch, [op], rows)
    assert wired.post(op, IDENT).status_code == 200
    assert wired.call(op, IDENT)["isError"] is False
    filed = [r for r in rows if r.operation == op.name]
    assert len(filed) == len(tags) == 2
    for row, tag in zip(filed, tags, strict=True):
        assert tag == f"{op.name} {row.request_id} {row.call_tag}"
        assert re.fullmatch("[0-9a-f]{32}", row.call_tag)
    assert filed[0].call_tag != filed[1].call_tag


def test_a_token_refusal_after_the_defaults_read_carries_the_calls_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tool call's defaults read runs under the call's tag before the gate. When it
    fails, the refusal row, filed in a context of its own once `begin_call` cleared the
    call's state, records that tag, so the statements the call ran join its row. A row
    that reads the tag after the clearing records none."""
    from server.core.errors import BackendUnavailableError
    from server.transport import mcp_call

    rows: list[AgentEvent] = []
    tags: list[str] = []
    monkeypatch.setattr(ledger, "get_emitter", lambda: SimpleNamespace(emit=rows.append))

    async def failing(*_a: Any, **_k: Any) -> None:
        tags.append(current_query_tag())
        raise BackendUnavailableError("the grants are past their stale window")

    monkeypatch.setattr(mcp_call, "_caller_defaults", failing)
    op = OPERATIONS_BY_NAME["memory.get"]

    async def call() -> None:
        with pytest.raises(BackendUnavailableError):
            await mcp_call._bind_caller_identity(op, {}, None, None)

    asyncio.run(call())
    [tag] = tags
    [row] = [r for r in rows if r.operation == "memory.get"]
    assert row.success is False and re.fullmatch("[0-9a-f]{32}", row.call_tag)
    assert tag == f"memory.get {row.request_id} {row.call_tag}"


def test_the_mirror_admission_read_alone_carries_its_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    """The assistant's mirror admission tags its own read, and the answer's later
    statements keep the request's tag, so they join the answer's row. A tag set for the
    read and left in place names every later statement of the answer after it."""
    from server.assistant.app import runtime
    from server.settings import settings

    read_under: list[str] = []

    async def no_sources(*_a: Any) -> bool:
        read_under.append(current_query_tag())
        return False

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(runtime.source_access, "has_active_per_item_sources", no_sources)

    async def answer() -> tuple[str, str, bool]:
        bind_request("assistant.ask", "rid-9")
        bound = current_query_tag()
        mirrored = await runtime._mirror_admission("acme", ["team-a"])
        return bound, current_query_tag(), mirrored

    bound, after, mirrored = asyncio.run(answer())
    assert read_under == ["assistant.mirror.admission"] and mirrored is False
    assert after == bound and _tagged(bound, "assistant.ask", "rid-9")


def _filed_rows(monkeypatch: pytest.MonkeyPatch) -> list[AgentEvent]:
    """The rows the assistant route files through the ledger's own `emit_agent_event`,
    which reads the call tag bound to the row's request id when the route names none."""
    from server.assistant.app import routes

    rows: list[AgentEvent] = []
    monkeypatch.setattr(ledger, "_dispatch_event", rows.append)
    monkeypatch.setattr(routes, "emit_agent_event", ledger.emit_agent_event)
    return rows


def test_the_assistant_routes_row_carries_the_tag_its_statements_carry(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chat route binds the answer's request id and call tag before the credential is
    read, and the answer's one row records that tag, which its statements carry: here the
    acted-for check's, before it refuses."""
    from server.assistant.app import routes
    from server.auth.authz import ActedForRefused
    from tests.unit.test_assistant_authorization import HEADERS, QUESTION, ROUTE

    tags: list[str] = []

    async def refused(*_a: Any) -> None:
        tags.append(current_query_tag())
        raise ActedForRefused("the acted-for subject is deactivated")

    http, _ = client
    rows = _filed_rows(monkeypatch)
    monkeypatch.setattr(routes, "check_acted_for", refused)
    answer = http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION})
    assert answer.status_code == 403
    [tag] = tags
    (row,) = rows
    assert row.request_id == answer.headers["X-Request-Id"]
    assert re.fullmatch("[0-9a-f]{32}", row.call_tag)
    assert tag == f"assistant.ask {row.request_id} {row.call_tag}"


def test_a_streamed_answers_row_carries_its_tag_after_a_tool_call(
    client: Any, world: Any, native_model: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A streamed answer files its row once the route has returned, from the response's
    body task, after its tool calls ran, and the row records the call tag the route's
    statements carry, read where the row is filed. Each tool call is a request of its own
    that binds its own id and tag in a task of its own, which leaves the answer's binding
    in place. A row filed in a context without the route's binding records no tag."""
    from server.assistant.app import routes, tools
    from tests.unit._assistant_script import unlabelled
    from tests.unit.test_assistant_authorization import HEADERS, QUESTION, ROUTE

    tags: dict[str, str] = {}

    async def tool(self: Any, name: str, args: Any) -> dict[str, Any]:
        bind_request("memory.search", "tool-call")  # as the in-process MCP call does
        tags["tool"] = current_query_tag()
        return {"results": []}

    async def classified(*_a: Any) -> tuple[str, str]:
        tags["route"] = current_query_tag()
        return "interactive", "namespace"

    http, _ = client
    rows = _filed_rows(monkeypatch)
    monkeypatch.setattr(tools.Tools, "_request", unlabelled(tool))
    monkeypatch.setattr(routes, "classify", classified)
    answer = http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION, "stream": True})
    assert answer.status_code == 200 and b"data: [DONE]" in answer.content
    assert _tagged(tags["tool"], "memory.search", "tool-call")  # it ran before the row
    (row,) = rows
    assert row.success is True and re.fullmatch("[0-9a-f]{32}", row.call_tag)
    assert tags["route"] == f"assistant.ask {row.request_id} {row.call_tag}"


def test_the_answers_own_statements_carry_the_requests_call_tag(
    client: Any, world: Any, native_model: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The final text's check inside the native answer loop runs under the loop's step
    after the request's op, id and call tag, and the checks after the loop under the
    request's tag alone, so statements sent at either point join the answer's row in
    `cost.summary`. A step tag set for the loop alone, and left in place, names neither
    the request nor its call."""
    from server.assistant.app import runtime
    from tests.unit.test_assistant_authorization import HEADERS, QUESTION, ROUTE

    tags: dict[str, str] = {}
    names, verify = runtime.citations.unknown_names, runtime._verify

    async def unknown_names(*a: Any, **k: Any) -> Any:
        tags["loop"] = current_query_tag()  # the final text's check, inside the loop
        return await names(*a, **k)

    async def verified(*a: Any, **k: Any) -> None:
        tags["after"] = current_query_tag()
        await verify(*a, **k)

    http, _ = client
    rows = _filed_rows(monkeypatch)
    monkeypatch.setattr(runtime.citations, "unknown_names", unknown_names)
    monkeypatch.setattr(runtime, "_verify", verified)
    for streamed in (False, True):
        answer = http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION, "stream": streamed})
        assert answer.status_code == 200
        row = rows.pop()
        bound = f"assistant.ask {row.request_id} {row.call_tag}"
        assert re.fullmatch("[0-9a-f]{32}", row.call_tag)
        assert tags == {"loop": f"{bound} assistant.native", "after": bound}
        tags.clear()


def test_a_corpus_answers_mode_reads_and_host_plan_carry_its_step(
    client: Any, world: Any, native_model: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A corpus answer's guide and facet reads, made as it chooses its mode, carry the
    answer's step after the request's op, id and call tag and then their own, and its host
    plan's calls are sent under the step, so their statements join the answer's row in
    `cost.summary`. A mode read or a host plan made outside the step names no step, and a
    read that replaces the tag names neither the request nor its call."""
    from server.assistant.app import agent, catalogue, tools
    from tests.unit._assistant_script import unlabelled
    from tests.unit.test_assistant_authorization import HEADERS, QUESTION, ROUTE

    tags: dict[str, str] = {}

    async def guides(*_a: Any) -> dict[str, str]:
        tags["guide"] = current_query_tag()
        return {}

    async def declared(*_a: Any) -> list[str]:
        tags["facets"] = current_query_tag()
        return []

    async def tool(self: Any, name: str, args: Any) -> dict[str, Any]:
        tags.setdefault("host", current_query_tag())  # the host plan's first call
        return {"results": []}

    http, _ = client
    rows = _filed_rows(monkeypatch)
    monkeypatch.setattr(agent.catalogue, "corpus_of", lambda _read: True)
    monkeypatch.setattr(catalogue.namespace_guide, "current_guides", guides)
    monkeypatch.setattr(catalogue.facet_reads, "declared", declared)
    monkeypatch.setattr(tools.Tools, "_request", unlabelled(tool))
    answer = http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION})
    assert answer.status_code == 200
    (row,) = rows
    step = f"assistant.ask {row.request_id} {row.call_tag} assistant.native"
    assert tags == {
        "guide": f"{step} assistant.guide.read",
        "facets": f"{step} assistant.facets.read",
        "host": step,
    }

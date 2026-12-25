"""An answer runs the approved live operations of its set through `live.query`: each call
counts as one tool call, a request is checked before it is sent (named operations of the
set only, within the tool budget and the answer's time), a whole request refused for load
is shown to the model and the answer goes on, a refusal is no step and no read, and the
calls that answered are cited by their receipt digests. `live: false` offers no live
operation."""

from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.responses import JSONResponse

from server.assistant.api.models import AssistantAskInput
from server.assistant.app import ask, runtime, tools
from server.assistant.domain.answer_set import AnswerSet
from server.core.errors import (
    AssistantUpstreamError,
    BackendUnavailableError,
    LoomServerError,
    OverloadedError,
    RateLimitedError,
)
from server.settings import settings
from tests.unit._assistant_script import ScriptedModel, Turn, run_answer
from tests.unit.clock_fake import ManualClock, idle_time
from tests.unit.test_assistant_authorization import HEADERS, NS, QUESTION, ROUTE
from tests.unit.test_assistant_authorization import auth_off as auth_off  # the fixture
from tests.unit.test_assistant_authorization import client as client  # the fixture
from tests.unit.test_assistant_authorization import native_model as native_model  # the fixture
from tests.unit.test_assistant_authorization import world as world  # the fixture
from tests.unit.test_native_assistant import offline as offline  # the fixture

HOME, PUBLIC, RESTRICTED = "acme-handbook", "docs-public", "docs-restricted"
STATUS = f"{HOME}/tickets/status"
LIVE = "loom_query"
DIGEST = hashlib.sha256(b"acme-handbook/tickets/status T-1").hexdigest()


def _ok(op: str = STATUS, digest: str = DIGEST, status: str = "ok") -> dict[str, Any]:
    return {
        "id": "c1",
        "op": op,
        "source": {"namespace": op.split("/")[0], "name": "tickets"},
        "status": status,
        "rows": [{"ticket": "T-1", "state": "open"}],
        "row_count": 1,
        "as_of": "2026-03-02T09:30:00Z",
        "operation_digest": "9f2c",
        "receipt": {"digest": digest},
    }


def _sent(tool: tools.Tools, arguments: dict[str, Any]) -> tools.Receipt:
    return asyncio.run(tool.call(LIVE, arguments, origin="model_tool"))


def _calls(n: int, op: str = STATUS) -> dict[str, Any]:
    return {"calls": [{"op": op, "params": {"ticket": f"T-{i}"}} for i in range(n)]}


def test_each_call_counts_as_one_tool_call_and_the_budget_holds_across_requests(
    offline: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "assistant_max_tool_calls", 10)
    tool = tools.Tools("acme", HOME, "t", "r")
    _sent(tool, _calls(5))
    assert tool.calls_used == 5 and len(offline) == 1
    refused = _sent(tool, _calls(6))
    assert refused.result == {
        "error": {"code": "TOOL_BUDGET", "message": "the answer has 5 tool calls left"}
    }
    # Refused unsent, counted as one call.
    assert len(offline) == 1 and tool.calls_used == 6
    _sent(tool, _calls(4))
    assert tool.calls_used == 10
    with pytest.raises(AssistantUpstreamError, match="tool budget"):
        _sent(tool, _calls(1, op=f"{HOME}/tickets/open"))


def test_a_request_waits_no_longer_than_the_setting_or_the_answer_s_own_end(
    offline: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_query_deadline_s", 30.0)
    _sent(tools.Tools("acme", HOME, "t", "r"), _calls(1))
    assert offline[-1][1]["deadline_ms"] == 30_000

    async def left(seconds: float) -> tools.Receipt:
        loop = asyncio.get_running_loop()
        with idle_time(loop, ManualClock(t=100.0)):
            tool = tools.Tools("acme", HOME, "t", "r", ends_at=loop.time() + seconds)
            return await tool.call(LIVE, _calls(1, op=f"{HOME}/q{seconds}"), origin="model_tool")

    asyncio.run(left(4.0))
    assert offline[-1][1]["deadline_ms"] == 4000
    refused = asyncio.run(left(0.5))
    assert refused.result["error"] == {
        "code": "NO_TIME_LEFT",
        "message": "no time is left for a live operation",
    }
    assert refused.refused and len(offline) == 2


def test_a_setting_under_a_second_is_the_wait_and_never_refuses_for_time(
    offline: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_query_deadline_s", 0.5)

    async def sent() -> tools.Receipt:
        loop = asyncio.get_running_loop()
        with idle_time(loop, ManualClock(t=100.0)):
            tool = tools.Tools("acme", HOME, "t", "r", ends_at=loop.time() + 60.0)
            return await tool.call(LIVE, _calls(1), origin="model_tool")

    assert not asyncio.run(sent()).refused
    assert offline[-1][1]["deadline_ms"] == 500


def test_a_repeated_live_request_ends_the_answer_however_long_it_may_wait(
    offline: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_query_deadline_s", 30.0)

    async def twice() -> None:
        loop = asyncio.get_running_loop()
        clock = ManualClock(t=100.0)
        with idle_time(loop, clock):
            tool = tools.Tools("acme", HOME, "t", "r", ends_at=loop.time() + 10.0)
            await tool.call(LIVE, _calls(1), origin="model_tool")
            clock.t += 2.0
            await tool.call(LIVE, _calls(1), origin="model_tool")

    with pytest.raises(AssistantUpstreamError, match="repeated"):
        asyncio.run(twice())
    assert [args["deadline_ms"] for _, args in offline] == [10_000]


def test_a_call_with_a_statement_of_its_own_is_refused_as_named_operations_only(
    offline: list,
) -> None:
    tool = tools.Tools("acme", HOME, "t", "r")
    for own in ({"sql": "SELECT 1"}, {"source": "tickets"}, {"promql": "up"}):
        refused = _sent(tool, {"calls": [{"op": STATUS, **own}]})
        assert refused.result["error"]["code"] == "NAMED_OPERATIONS_ONLY"
        assert refused.result["error"]["message"] == "this answer runs named operations only"
    assert offline == [] and tool.calls_used == 3


def test_a_call_of_a_namespace_outside_the_set_ends_the_answer_naming_only_the_set(
    offline: list,
) -> None:
    tool = tools.Tools("acme", HOME, "t", "r", (HOME, PUBLIC))
    _sent(tool, _calls(1, op=f"{PUBLIC}/tickets/status"))
    with pytest.raises(AssistantUpstreamError) as refused:
        _sent(tool, {"calls": [{"op": STATUS}, {"op": f"{RESTRICTED}/tickets/status"}]})
    assert refused.value.extra["reason"] == "namespace_not_in_set"
    assert str(refused.value).endswith(f"{HOME}, {PUBLIC}")
    assert RESTRICTED not in str(refused.value)
    assert [args["calls"][0]["op"] for _, args in offline] == [f"{PUBLIC}/tickets/status"]


@pytest.mark.parametrize("call", [{"op": STATUS, "bogus": 1}, {"params": {}}, {"op": 7}])
def test_a_call_outside_the_operation_s_schema_ends_the_answer(
    offline: list, call: dict[str, Any]
) -> None:
    with pytest.raises(AssistantUpstreamError, match="bounded schema"):
        _sent(tools.Tools("acme", HOME, "t", "r"), {"calls": [call]})
    assert offline == []


def test_the_calls_that_answered_rows_carry_their_cite_marker_in_the_receipt(
    monkeypatch: pytest.MonkeyPatch, offline: list
) -> None:
    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"request_id": "r", "calls": [_ok(), {**_ok(), "status": "rate_limited"}]}

    monkeypatch.setattr(tools.Tools, "_request", request)
    receipt = _sent(tools.Tools("acme", HOME, "t", "r"), _calls(2))
    assert [c.get("cite") for c in receipt.result["calls"]] == [f"[live:{DIGEST[:12]}]", None]


def _answered(name: str, _args: dict[str, Any]) -> dict[str, Any]:
    return {"request_id": "r", "calls": [_ok()]} if name == LIVE else {"results": []}


def test_an_answer_cites_a_live_call_it_ran(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    def tools_answer(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == LIVE:
            sent.append(args)
        return _answered(name, args)

    played: list[ScriptedModel] = []
    answer, events = run_answer(
        monkeypatch,
        "Which tickets are open?",
        turns=[
            Turn(calls=[(LIVE, {"calls": [{"op": STATUS, "params": {"state": "open"}}]})]),
            Turn(f"T-1 is open [live:{DIGEST[:12]}]."),
        ],
        tools_answer=tools_answer,
        offers_live=True,
        scripted=played,
        live_query_deadline_s=30.0,
    )
    assert LIVE in played[0].offered[0]
    assert 0 < sent[0]["deadline_ms"] <= 30_000
    done = next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations")
    (cited,) = done["citations"]
    assert (cited["kind"], cited["verified"], cited["operation"]) == ("live", True, STATUS)
    assert (cited["row_count"], cited["source"], cited["complete"]) == (1, "tickets", True)
    assert answer.support == "supported"
    assert {"op": "live.query", "text": "Ran a live operation", "ok": True} in done["steps"]


def test_live_false_offers_no_live_operation_and_echoes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    played: list[ScriptedModel] = []
    _, events = run_answer(
        monkeypatch,
        "Which tickets are open?",
        turns=["Nothing stored in Loom answers this."],
        live=False,
        scripted=played,
        answer_set=AnswerSet(HOME, (HOME,), unread_count=0),
    )
    assert LIVE not in played[0].offered[0]
    done = next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations")
    assert done["live"] is False
    # A model that calls it anyway asks for a tool outside its context.
    _, events = run_answer(
        monkeypatch,
        "Which tickets are open?",
        turns=[Turn(calls=[(LIVE, _calls(1))])],
        live=False,
    )
    assert events[-1]["error"]["reason"] == "model_failed"


def _refused(code: str, retry_after_s: float | None = None) -> JSONResponse:
    """A refusal as the MCP transport answers a 4xx: an `isError` result with its body."""
    body: dict[str, Any] = {"code": code, "message": "refused upstream", "status": 429}
    if retry_after_s is not None:
        body["retry_after_s"] = retry_after_s
    result = {"content": [{"type": "text", "text": "refused"}], "isError": True}
    return JSONResponse(
        {"jsonrpc": "2.0", "id": 1, "result": {**result, "structuredContent": body}}
    )


def _through_mcp(monkeypatch: pytest.MonkeyPatch, raised: LoomServerError) -> tools.Tools:
    """An answer's tools whose `live.query` handler raises `raised`, each call answered
    by the MCP transport's own tool call on the assistant toolset."""
    from server.transport import gates, mcp_call
    from tests.unit.test_loom_search_mcp_render import ORG, _make_harness, _principal

    _make_harness(monkeypatch)

    async def handled(*_args: Any, **_kwargs: Any) -> Any:
        raise raised

    def client(**kw: Any) -> httpx.AsyncClient:
        async def answer(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            out = await mcp_call._call_tool(
                body["id"], body["params"], _principal(), "loom-assistant", "", "assistant"
            )
            return httpx.Response(200, json=out)

        return httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url=kw["base_url"])

    monkeypatch.setattr(gates, "handled", handled)
    monkeypatch.setattr(tools, "new_client", client)
    return tools.Tools(ORG, "team", "token", "run")


@pytest.mark.parametrize(
    ("raised", "shown"),
    [
        # A 429 is an `isError` result; a 503 a JSON-RPC error.
        (RateLimitedError("busy", retry_after_s=20), 20),
        (OverloadedError("busy", retry_after_s=2), 2),
        (BackendUnavailableError("down", retry_after_s=5), 5),
    ],
)
def test_a_whole_live_request_refused_for_load_is_shown_to_the_model(
    monkeypatch: pytest.MonkeyPatch, raised: LoomServerError, shown: int
) -> None:
    tool = _through_mcp(monkeypatch, raised)
    receipt = asyncio.run(
        tool.call(LIVE, {"calls": [{"op": "team/tickets/status"}]}, origin="model_tool")
    )
    assert receipt.refused
    assert receipt.result == {
        "error": {
            "code": raised.code,
            "message": tools._LIVE_REFUSALS[raised.code],
            "retry_after_s": shown,
        }
    }


@pytest.mark.parametrize(
    ("envelope", "shown"),
    [
        # No hint, a fractional one rounded up, and one that is no number.
        ({"error": {"code": -32000, "data": {"code": "OVERLOADED"}}}, None),
        ({"error": {"data": {"code": "BACKEND_UNAVAILABLE", "retry_after_s": 2.5}}}, 3),
        (
            {
                "result": {
                    "isError": True,
                    "structuredContent": {"code": "RATE_LIMITED", "retry_after_s": True},
                }
            },
            None,
        ),
    ],
)
def test_a_refusal_s_retry_hint_is_shown_only_as_whole_seconds(
    envelope: dict[str, Any], shown: int | None
) -> None:
    refused = tools._live_refused(envelope)
    assert refused is not None and refused["error"].get("retry_after_s") == shown
    assert set(refused["error"]) == {"code", "message"} | ({"retry_after_s"} if shown else set())


@pytest.mark.parametrize(
    "envelope",
    [
        {"error": {"data": {"code": "VALIDATION_FAILED"}}},
        {"error": {"code": -32000, "message": "internal"}},
        {"result": {"isError": True, "structuredContent": {"code": "NOT_FOUND"}}},
        {"result": {"structuredContent": {"code": "RATE_LIMITED"}}},
    ],
)
def test_any_other_answer_is_no_live_refusal(envelope: dict[str, Any]) -> None:
    assert tools._live_refused(envelope) is None


def test_a_503_on_another_tool_still_ends_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _through_mcp(monkeypatch, OverloadedError("busy", retry_after_s=2))
    with pytest.raises(AssistantUpstreamError) as failed:
        asyncio.run(tool.call("loom_knowledge_search", {"query": "tickets"}, origin="model"))
    assert failed.value.extra["reason"] == "tool_failed"


@pytest.mark.parametrize(
    ("turn", "code"),
    [
        # Refused before it is sent: more calls than the budget holds.
        (Turn(calls=[(LIVE, _calls(11))]), "TOOL_BUDGET"),
        # Sent and refused whole for load.
        (Turn(calls=[(LIVE, _calls(1))]), "RATE_LIMITED"),
    ],
)
def test_a_refused_live_request_is_no_step_and_no_read_and_the_answer_goes_on(
    monkeypatch: pytest.MonkeyPatch, turn: Turn, code: str
) -> None:
    def tools_answer(name: str, _args: dict[str, Any]) -> Any:
        return _refused("RATE_LIMITED", 20) if name == LIVE else {"results": []}

    # A count question: the host's read is the SQL catalog, which holds no namespace data,
    # so the support rests on the live request alone.
    answer, events = run_answer(
        monkeypatch,
        "How many tickets are open?",
        turns=[turn, "The live source is busy; ask again shortly."],
        tools_answer=tools_answer,
        offers_live=True,
        assistant_max_tool_calls=10,
    )
    assert not any(isinstance(e, dict) and "error" in e for e in events)
    (receipt,) = [r for r in answer.state.receipts if r.op == "live.query"]
    assert receipt.refused and receipt.result["error"]["code"] == code
    done = next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations")
    assert "live.query" not in {step["op"] for step in done["steps"]}
    assert answer.support == done["support"] == "none"


def test_a_rate_limit_on_another_tool_still_ends_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def tools_answer(_name: str, args: dict[str, Any]) -> Any:
        # The model's search alone: the host context's reads are answered.
        return _refused("RATE_LIMITED", 20) if args.get("query") == "tickets" else {"results": []}

    _, events = run_answer(
        monkeypatch,
        "Which tickets are open?",
        turns=[Turn(calls=[("loom_knowledge_search", {"query": "tickets"})]), "unreached"],
        tools_answer=tools_answer,
        offers_live=True,
    )
    assert events[-1]["error"]["reason"] == "tool_failed"


def test_an_answer_offers_live_operations_only_where_its_set_holds_an_approved_spec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows: list[Any] = []

    async def registered(_org: str, _namespaces: Any) -> list[Any]:
        return rows

    monkeypatch.setattr(runtime.registrations, "rows", registered)

    def holds(*found: Any) -> bool:
        rows[:] = found
        return asyncio.run(runtime._holds_live_operations("acme", (HOME,)))

    assert holds(SimpleNamespace(deleted=False, active_spec="d1"))
    assert not holds(SimpleNamespace(deleted=True, active_spec="d1"))
    assert not holds(SimpleNamespace(deleted=False, active_spec=""))
    assert not holds()

    async def unreadable(*_: Any) -> list[Any]:
        raise ConnectionError("registrations unreadable")

    monkeypatch.setattr(runtime.registrations, "rows", unreadable)
    assert not asyncio.run(runtime._holds_live_operations("acme", (HOME,)))


def test_the_chat_route_reads_the_live_option_and_echoes_it(
    client: Any, world: Any, native_model: list[str]
) -> None:
    world.live_sources = [SimpleNamespace(deleted=False, active_spec="d1")]
    http, _rows = client
    r = http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION, "loom": {"live": False}})
    assert r.status_code == 200, r.text
    assert r.json()["live"] is False and world.live_reads == []
    plain = http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION})
    assert plain.status_code == 200 and "live" not in plain.json()
    assert world.live_reads == [[NS]]


@pytest.mark.parametrize("streamed", [False, True])
def test_a_chat_answer_sends_its_live_citation_as_json(
    client: Any,
    world: Any,
    native_model: list[str],
    monkeypatch: pytest.MonkeyPatch,
    streamed: bool,
) -> None:
    from server.llm import agent as models

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"request_id": "r", "calls": [_ok()]} if name == LIVE else {"results": []}

    played = ScriptedModel([Turn(calls=[(LIVE, _calls(1))]), f"T-1 [live:{DIGEST[:12]}]."])
    monkeypatch.setattr(tools.Tools, "_request", request)
    monkeypatch.setattr(models, "model_for", lambda *_: played)
    world.live_sources = [SimpleNamespace(deleted=False, active_spec="d1")]
    http, _rows = client
    r = http.post(ROUTE, headers=HEADERS, json={"messages": QUESTION, "stream": streamed})
    assert r.status_code == 200, r.text
    if streamed:
        done = next(
            json.loads(line.removeprefix("data: "))
            for line in r.text.splitlines()
            if line.startswith("data: {") and '"loom.citations"' in line
        )
    else:
        done = r.json()
    (cited,) = done["citations"]
    assert (cited["verified"], cited["fetched_at"]) == (True, "2026-03-02T09:30:00Z")


def test_assistant_ask_applies_and_echoes_the_live_option(auth_off: Any, world: Any) -> None:
    async def run(live: bool | None) -> Any:
        inp = AssistantAskInput(org="acme", namespace=NS, question="Which?", live=live)
        return await ask.handle_assistant_ask(inp)

    assert asyncio.run(run(False)).live is False and world.live_reads == []
    assert asyncio.run(run(None)).live is None and world.live_reads == [[NS]]


def test_the_model_reads_the_same_marked_result_the_receipt_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    played: list[ScriptedModel] = []
    answer, _ = run_answer(
        monkeypatch,
        "Which tickets are open?",
        turns=[Turn(calls=[(LIVE, _calls(1))]), "T-1."],
        tools_answer=_answered,
        offers_live=True,
        scripted=played,
    )
    (receipt,) = [r for r in answer.state.receipts if r.op == "live.query"]
    shown = [m for m in played[0].requests[-1] if m["role"] == "tool"][-1]["content"]
    assert json.loads(shown) == receipt.result
    assert receipt.result["calls"][0]["cite"] == f"[live:{DIGEST[:12]}]"

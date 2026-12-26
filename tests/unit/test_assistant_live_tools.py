"""An answer runs the approved live operations of its set through `live.query`, which
lists those of its serving sources that every reader may run, the home namespace's
first: each call counts as one tool call, and a cut result's next page read as one, a
request is checked before it is sent (named operations of the set only, calls or a page
read and never both, within the tool budget and the time before the closing turn), a
whole request refused for load is shown to the model, may be sent again, and the answer
goes on, as it does when a page read meets an expired handle; a refusal is a failed step
and no read, and the calls that answered are cited by their receipt digests, a page's rows
by the marker of the call that stored them. `live: false` offers no live operation."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from starlette.responses import JSONResponse

from server.assistant.api.models import AskOptions, AssistantAskInput
from server.assistant.app import ask, runtime, tools
from server.assistant.domain import context
from server.assistant.domain.answer_set import AnswerSet
from server.core.admission import REQUESTS, ServerBusyError
from server.core.errors import (
    AssistantUpstreamError,
    BackendUnavailableError,
    LoomServerError,
    OverloadedError,
    RateLimitedError,
)
from server.live.api.models import LiveQueryInput
from server.live.domain.model import Operation, Param, SourceRow, Spec
from server.settings import settings
from tests.unit._assistant_script import ScriptedModel, Turn, run_answer, tool_call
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
# The time a live request leaves for the answer's closing turn, in seconds.
RESERVE_S = tools.LIVE_CLOSING_RESERVE_MS / 1000
STATUS_OP = Operation(
    id="status",
    kind="query",
    title="Ticket\nstatus",
    description="The state of one ticket.",
    params=(Param("ticket", "string", required=True), Param("since", "datetime")),
)
# The line `live.query`'s description lists for it.
LISTED = f"- {STATUS}: Ticket status (ticket string required, since datetime)"
# The operations an answer over the home namespace offers, by address.
OFFERED = {STATUS: STATUS_OP}


def _source(
    *,
    namespace: str = HOME,
    name: str = "tickets",
    state: str = "ready",
    checked: timedelta = timedelta(0),
    active_spec: str = "d1",
    deleted: bool = False,
) -> SourceRow:
    """A stored registration of `name` in `namespace`, its last check passed `checked`
    ago."""
    passed = datetime.now(UTC).replace(tzinfo=None) - checked
    columns = {f: "" for f in SourceRow.__dataclass_fields__} | {
        "org": "acme",
        "namespace": namespace,
        "source_name": name,
        "version": 1,
        "deleted": deleted,
        "port": 8443,
        "secure": True,
        "generation": 1,
        "replica_hosts": [],
        "objects": [],
        "attested_objects": [],
        "value_columns": [],
        "ad_hoc_sql": 0,
        "cluster_reads": False,
        "engine": "clickhouse",
        "credential_mode": "service",
        "active_spec": active_spec,
        "check_state": state,
        "checked_at": passed,
        "check_ok_at": passed,
        "created_at": passed,
        "updated_at": passed,
    }
    return SourceRow.of(columns)


def _spec() -> Spec:
    """The approved spec of `tickets`: one operation every reader may run, and one for
    admins only."""
    admins = Operation(
        id="reopen_log", kind="query", title="Reopened", description="d", audience=("role:admin",)
    )
    return Spec("d1", HOME, "tickets", {"status": STATUS_OP, "reopen_log": admins})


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


def _sent(tool: tools.Tools, arguments: dict[str, Any]) -> tools.CallRecord:
    return asyncio.run(tool_call(tool, LIVE, arguments, origin="model_tool"))


def _refused_unsent(record: tools.CallRecord) -> bool:
    """Whether `record` was refused as the model can correct, with nothing read."""
    return record.outcome == "recoverable" and record.receipt is None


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
    # Refused unsent, counted as one call, which the calls left it names leave out.
    assert refused.result == {
        "error": {"code": "TOOL_BUDGET", "message": "the answer has 4 tool calls left"}
    }
    assert len(offline) == 1 and tool.calls_used == 6
    _sent(tool, _calls(2))
    assert _sent(tool, _calls(3)).result["error"]["message"] == "the answer has 1 tool call left"
    _sent(tool, _calls(1))
    assert tool.calls_used == 10
    with pytest.raises(AssistantUpstreamError, match="tool budget"):
        _sent(tool, _calls(1, op=f"{HOME}/tickets/open"))


def test_a_request_past_the_live_plane_s_own_limit_is_refused_unsent(
    offline: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_query_max_calls", 3)
    tool = tools.Tools("acme", HOME, "t", "r")
    refused = _sent(tool, _calls(4))
    assert _refused_unsent(refused) and refused.result == {
        "error": {"code": "TOO_MANY_CALLS", "message": "a live request holds at most 3 calls"}
    }
    assert offline == [] and tool.calls_used == 1
    assert _sent(tool, _calls(3)).outcome == "ok" and tool.calls_used == 4


def test_a_request_waits_no_longer_than_the_setting_or_the_answer_s_own_end(
    offline: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_query_deadline_s", 30.0)
    _sent(tools.Tools("acme", HOME, "t", "r"), _calls(1))
    assert offline[-1][1]["deadline_ms"] == 30_000

    async def left(seconds: float) -> tools.CallRecord:
        loop = asyncio.get_running_loop()
        with idle_time(loop, ManualClock(t=100.0)):
            tool = tools.Tools("acme", HOME, "t", "r", ends=loop.time() + seconds)
            return await tool_call(tool, LIVE, _calls(1, op=f"{HOME}/q{seconds}"), origin="m")

    # The closing turn's reserve is never waited into.
    asyncio.run(left(RESERVE_S + 4.0))
    assert offline[-1][1]["deadline_ms"] == 4000
    refused = asyncio.run(left(RESERVE_S + 0.5))
    assert refused.result["error"] == {
        "code": "NO_TIME_LEFT",
        "message": "no time is left for a live operation",
    }
    assert _refused_unsent(refused) and len(offline) == 2


def test_a_setting_under_a_second_is_the_wait_and_never_refuses_for_time(
    offline: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_query_deadline_s", 0.5)

    async def sent() -> tools.CallRecord:
        loop = asyncio.get_running_loop()
        with idle_time(loop, ManualClock(t=100.0)):
            tool = tools.Tools("acme", HOME, "t", "r", ends=loop.time() + 60.0)
            return await tool_call(tool, LIVE, _calls(1), origin="model_tool")

    assert asyncio.run(sent()).outcome == "ok"
    assert offline[-1][1]["deadline_ms"] == 500


def test_a_repeated_live_request_is_a_repeat_however_long_it_may_wait(
    offline: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_query_deadline_s", 30.0)

    async def twice() -> tuple[tools.CallRecord, tools.CallRecord, int]:
        loop = asyncio.get_running_loop()
        clock = ManualClock(t=100.0)
        with idle_time(loop, clock):
            tool = tools.Tools("acme", HOME, "t", "r", ends=loop.time() + RESERVE_S + 10.0)
            first = await tool_call(tool, LIVE, _calls(1), origin="model_tool")
            clock.t += 2.0
            return (
                first,
                await tool_call(tool, LIVE, _calls(1), origin="model_tool"),
                tool.calls_used,
            )

    first, again, used = asyncio.run(twice())
    assert (again.outcome, again.result, used) == ("repeat", {"repeat_of": first.call_id}, 1)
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


def test_a_request_refused_unsent_is_a_repeat_when_sent_again_and_counts_once(
    offline: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "assistant_max_tool_calls", 2)
    tool = tools.Tools("acme", HOME, "t", "r")
    request = {"calls": [{"op": STATUS, "sql": "SELECT 1"}]}
    refused = _sent(tool, request)
    # The same request would be refused the same way: it is answered as a repeat.
    again = _sent(tool, request)
    assert _refused_unsent(refused) and again.result == {"repeat_of": refused.call_id}
    assert offline == [] and tool.calls_used == 1
    assert _refused_unsent(_sent(tool, {"calls": [{"op": STATUS, "promql": "up"}]}))
    with pytest.raises(AssistantUpstreamError) as ended:
        _sent(tool, {"calls": [{"op": STATUS, "source": "tickets"}]})
    assert ended.value.extra["reason"] == "tool_budget"


def test_an_address_that_does_not_parse_is_sent_for_the_live_plane_to_answer(
    offline: list,
) -> None:
    # No namespace part: the live plane answers it not_found, with what it may have meant.
    record = _sent(tools.Tools("acme", HOME, "t", "r"), _calls(1, op="tickets/status"))
    assert record.outcome == "ok"
    assert [args["calls"][0]["op"] for _, args in offline] == ["tickets/status"]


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


@pytest.mark.parametrize("other", [{"sql": "SELECT 1"}, {"query": "tickets"}, {"top_k": 5}])
def test_an_input_of_another_op_ends_a_live_request_s_answer(
    offline: list, other: dict[str, Any]
) -> None:
    # `live.query` takes its own inputs alone: a statement of its own is no input of it.
    with pytest.raises(AssistantUpstreamError, match="bounded schema"):
        _sent(tools.Tools("acme", HOME, "t", "r"), {**_calls(1), **other})
    assert offline == []


HANDLE = "lh_abc_" + "0" * 32


@pytest.mark.parametrize(
    "request_",
    [
        # Calls with a page input beside them, a default value's included.
        {**_calls(1), "limit": 5},
        {**_calls(1), "format": "table"},
        {**_calls(1), "offset": 0},
        {**_calls(1), "handle": HANDLE},
        # Neither calls nor a handle.
        {},
        {"limit": 5},
        {"calls": []},
        {"calls": [], "handle": HANDLE},
    ],
)
def test_a_request_that_mixes_calls_and_a_page_read_or_holds_neither_is_refused_unsent(
    offline: list, request_: dict[str, Any]
) -> None:
    tool = tools.Tools("acme", HOME, "t", "r")
    refused = _sent(tool, request_)
    assert _refused_unsent(refused) and refused.result == {
        "error": {
            "code": "CALLS_OR_PAGE",
            "message": "send calls, or a cut result's next arguments as they came",
        }
    }
    assert offline == [] and tool.calls_used == 1


def test_a_null_page_input_beside_calls_is_left_out_and_the_request_has_its_deadline(
    offline: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_query_deadline_s", 30.0)
    record = _sent(tools.Tools("acme", HOME, "t", "r"), {**_calls(1), "handle": None})
    assert record.outcome == "ok"
    ((_, sent),) = offline
    assert "handle" not in sent and sent["deadline_ms"] == 30_000


def test_live_query_offers_its_calls_and_never_the_page_read_a_cut_s_next_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Paged(LiveQueryInput):
        """`live.query`'s input with the page read of a cut result's `next`."""

        handle: str | None = None
        offset: int = 0
        limit: int = 1000
        format: str = "objects"

    tool = tools.Tools("acme", HOME, "t", "r", live_operations=OFFERED)
    op = tool.operations[LIVE]
    monkeypatch.setitem(tool.operations, LIVE, dataclasses.replace(op, input_model=Paged))
    (offered,) = tool.descriptors({"live.query"})
    assert set(offered["function"]["parameters"]["properties"]) == {"calls"}


def _cut(page: dict[str, Any], handle: str = HANDLE) -> dict[str, Any]:
    """A call cut to the reply budget, the rest of its rows stored under `handle`."""
    cut = {"reason": "budget", "next": {"tool": LIVE, "arguments": page}}
    return {**_ok(), "truncated": True, "cut": cut, "handle": {"id": handle}}


# A page read's call: it carries the stored rows and no receipt of its own.
_PAGE = {"id": "handle", "op": STATUS, "status": "ok", "rows": [{"ticket": "T-2"}], "row_count": 1}


def test_a_cut_live_result_s_next_page_is_read_as_one_call_without_a_deadline(
    monkeypatch: pytest.MonkeyPatch, offline: list
) -> None:
    page = {"handle": HANDLE, "offset": 1000, "limit": 1000, "format": "table"}
    sent: list[dict[str, Any]] = []

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        sent.append(args)
        if "handle" in args:
            return {"request_id": "r", "calls": [_PAGE]}
        return {"request_id": "r", "calls": [_cut(page), _ok(digest="0" * 64)]}

    monkeypatch.setattr(tools.Tools, "_request", request)
    tool = tools.Tools("acme", HOME, "t", "r")
    first = _sent(tool, _calls(2))
    # The model sends the cut's next back as it came.
    read = _sent(tool, first.result["calls"][0]["cut"]["next"]["arguments"])
    assert read.outcome == "ok" and tool.calls_used == 3
    assert {k: sent[1][k] for k in page} == page and "calls" not in sent[1]
    # The page's rows are cited by the marker of the call that stored them, whose receipt
    # digest covers every row it read.
    assert [c["cite"] for c in read.result["calls"]] == [f"[live:{DIGEST[:12]}]"]
    # A handle no result of this answer named gives its page no marker.
    other = _sent(tool, {**page, "handle": "lh_abc_" + "1" * 32})
    assert "cite" not in other.result["calls"][0]
    # A page read runs nothing upstream: only a request that runs calls has a deadline.
    assert "deadline_ms" in sent[0] and "deadline_ms" not in sent[1]
    # The page inputs are `live.query`'s alone.
    with pytest.raises(AssistantUpstreamError, match="bounded schema"):
        asyncio.run(tool_call(tool, "loom_help_get", {"path": "a", "offset": 1}, origin="m"))


def test_a_page_read_of_an_expired_handle_is_shown_and_the_call_may_run_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = {"calls": [{"op": STATUS, "params": {"ticket": "T-1"}}]}
    page = {"handle": HANDLE, "offset": 1}
    # As the MCP transport answers the live plane's refusal: the call that makes the
    # result again, rendered as this connection calls it.
    again = {"tool": LIVE, "arguments": run}
    text = f"VALIDATION_FAILED: This result handle expired. Next: call {LIVE} with {run}"
    expired = {
        "content": [{"type": "text", "text": text}],
        "isError": True,
        "structuredContent": {
            "code": "VALIDATION_FAILED",
            "message": "This result handle expired.",
            "reason": "handle_expired",
            "next": again,
            "status": 422,
        },
    }
    sent: list[dict[str, Any]] = []

    def tools_answer(name: str, args: dict[str, Any]) -> Any:
        if name != LIVE:
            return {"results": []}
        sent.append(args)
        if "handle" in args:
            return JSONResponse({"jsonrpc": "2.0", "id": 1, "result": expired})
        return {"request_id": "r", "calls": [_cut(page)]}

    answer, events = run_answer(
        monkeypatch,
        "Which tickets are open?",
        turns=[
            Turn(calls=[(LIVE, run)]),
            Turn(calls=[(LIVE, page)]),
            # The call that made the result, sent again: the same request as the first.
            Turn(calls=[(LIVE, run)]),
            Turn(f"T-1 is open [live:{DIGEST[:12]}]."),
        ],
        tools_answer=tools_answer,
        live_operations=OFFERED,
    )
    assert not any(isinstance(e, dict) and "error" in e for e in events)
    assert ["handle" in args for args in sent] == [False, True, False]
    ran, paged, ran_again = [c for c in answer.state.calls if c.op == "live.query"]
    assert (paged.outcome, paged.receipt) == ("recoverable", None)
    assert paged.result == {
        "error": {"code": "VALIDATION_FAILED", "message": "This result handle expired."}
    }
    assert ran.outcome == ran_again.outcome == "ok"
    assert answer.support == "supported"


def test_the_calls_that_answered_rows_carry_their_cite_marker_in_the_receipt(
    monkeypatch: pytest.MonkeyPatch, offline: list
) -> None:
    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"request_id": "r", "calls": [_ok(), {**_ok(), "status": "rate_limited"}]}

    monkeypatch.setattr(tools.Tools, "_request", request)
    receipt = _sent(tools.Tools("acme", HOME, "t", "r"), _calls(2)).receipt
    assert receipt is not None
    assert [c.get("cite") for c in receipt.result["calls"]] == [f"[live:{DIGEST[:12]}]", None]


def _answered(name: str, _args: dict[str, Any]) -> dict[str, Any]:
    return {"request_id": "r", "calls": [_ok()]} if name == LIVE else {"results": []}


def test_an_answer_cites_a_live_call_it_ran(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    def tools_answer(name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == LIVE:
            sent.append(args)
        return _answered(name, args)

    played = ScriptedModel(
        [
            Turn(calls=[(LIVE, {"calls": [{"op": STATUS, "params": {"state": "open"}}]})]),
            Turn(f"T-1 is open [live:{DIGEST[:12]}]."),
        ]
    )
    answer, events = run_answer(
        monkeypatch,
        "Which tickets are open?",
        agent_model=played,
        tools_answer=tools_answer,
        live_operations=OFFERED,
        live_query_deadline_s=30.0,
    )
    assert LIVE in played.offered[0]
    assert 0 < sent[0]["deadline_ms"] <= 30_000
    done = next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations")
    (cited,) = done["citations"]
    assert (cited["kind"], cited["verified"], cited["operation"]) == ("live", True, STATUS)
    assert cited["operation_title"] == "Ticket status"
    assert (cited["row_count"], cited["source"], cited["complete"]) == (1, "tickets", True)
    assert answer.support == "supported"
    ((step_ok, label),) = [(s["ok"], s["label"]) for s in done["steps"] if s["op"] == "live.query"]
    assert (step_ok, label) == (True, "Running a live operation")


def test_live_false_offers_no_live_operation_and_echoes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    played = ScriptedModel(["Nothing stored in Loom answers this."])
    _, events = run_answer(
        monkeypatch,
        "Which tickets are open?",
        agent_model=played,
        options=AskOptions(live=False),
        answer_set=AnswerSet(HOME, (HOME,), unread_count=0),
    )
    assert LIVE not in played.offered[0]
    done = next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations")
    assert done["live"] is False
    # A model that calls it anyway asks for a tool outside its plan.
    _, events = run_answer(
        monkeypatch,
        "Which tickets are open?",
        turns=[Turn(calls=[(LIVE, _calls(1))])],
        options=AskOptions(live=False),
    )
    assert events[-1]["error"]["reason"] == "tool_outside_plan"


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
    "raised",
    [
        # A 429 is an `isError` result; a 503 a JSON-RPC error.
        RateLimitedError("busy", retry_after_s=20),
        # The server's own admission, with a hint of 1 to 3 seconds.
        ServerBusyError(REQUESTS),
        OverloadedError("busy", retry_after_s=2),
        BackendUnavailableError("down", retry_after_s=5),
    ],
)
def test_a_whole_live_request_refused_for_load_is_shown_to_the_model(
    monkeypatch: pytest.MonkeyPatch, raised: LoomServerError
) -> None:
    tool = _through_mcp(monkeypatch, raised)
    record = asyncio.run(
        tool_call(tool, LIVE, {"calls": [{"op": "team/tickets/status"}]}, origin="model_tool")
    )
    assert _refused_unsent(record) and record.code == raised.code
    assert record.result == {
        "error": {
            "code": raised.code,
            "message": tools._LIVE_REFUSALS[raised.code],
            "retry_after_s": raised.extra["retry_after_s"],
        }
    }


@pytest.mark.parametrize(
    ("body", "shown"),
    [
        # No hint, a fractional one rounded up, and one that is no number.
        ({"code": "OVERLOADED"}, None),
        ({"code": "BACKEND_UNAVAILABLE", "retry_after_s": 2.5}, 3),
        ({"code": "RATE_LIMITED", "retry_after_s": True}, None),
    ],
)
def test_a_refusal_s_retry_hint_is_shown_only_as_whole_seconds(
    body: dict[str, Any], shown: int | None
) -> None:
    refused = tools._load_refusal(body)
    assert refused is not None
    error = refused.result()["error"]
    assert error.get("retry_after_s") == shown
    assert set(error) == {"code", "message"} | ({"retry_after_s"} if shown else set())


@pytest.mark.parametrize(
    "body",
    [{"code": "VALIDATION_FAILED"}, {"message": "internal"}, {"code": "NOT_FOUND"}, None],
)
def test_any_other_refusal_is_no_live_refusal(body: dict[str, Any] | None) -> None:
    assert tools._load_refusal(body) is None


def test_a_503_on_another_tool_still_ends_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _through_mcp(monkeypatch, OverloadedError("busy", retry_after_s=2))
    with pytest.raises(AssistantUpstreamError) as failed:
        asyncio.run(tool_call(tool, "loom_knowledge_search", {"query": "tickets"}, origin="m"))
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
def test_a_refused_live_request_is_a_failed_step_and_no_read_and_the_answer_goes_on(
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
        live_operations=OFFERED,
        assistant_max_tool_calls=10,
    )
    assert not any(isinstance(e, dict) and "error" in e for e in events)
    (record,) = [c for c in answer.state.calls if c.op == "live.query"]
    assert _refused_unsent(record) and record.result["error"]["code"] == code
    assert not [r for r in answer.state.receipts if r.op == "live.query"]
    done = next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations")
    steps = [(s["ok"], s["label"]) for s in done["steps"] if s["op"] == "live.query"]
    assert steps == [(False, "A live query failed")]
    assert answer.support == done["support"] == "none"


def test_a_live_request_refused_for_load_may_be_sent_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers: list[tools.Reply] = [
        tools.Refusal({"code": "RATE_LIMITED", "message": "m", "retry_after_s": 1}, "refused"),
        {"request_id": "r", "calls": [_ok(), _ok(digest="0" * 64)]},
    ]
    sent: list[dict[str, Any]] = []

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> tools.Reply:
        sent.append(args)
        return answers[len(sent) - 1]

    monkeypatch.setattr(tools.Tools, "_request", request)
    tool = tools.Tools("acme", HOME, "t", "r")
    refused, again = _sent(tool, _calls(2)), _sent(tool, _calls(2))
    # Sent and counted again: a refusal for load is no completed request.
    assert (refused.outcome, again.outcome) == ("recoverable", "ok")
    assert len(sent) == 2 and tool.calls_used == 4
    # Once it answered, the same request is a repeat.
    assert _sent(tool, _calls(2)).result == {"repeat_of": again.call_id}
    assert len(sent) == 2 and tool.calls_used == 4


def _empty(status: str = "ok") -> dict[str, Any]:
    """A call that answered `status` with no rows."""
    return {**_ok(status=status), "rows": [], "row_count": 0}


# An `estimate_only` call: it answers ok with what it would read, reads no rows and
# carries no receipt.
_ESTIMATE = {
    "id": "c2",
    "op": STATUS,
    "status": "ok",
    "row_count": 0,
    "estimate": {"rows": 40, "ceiling": 1000, "estimable": True},
}


@pytest.mark.parametrize(
    ("answered", "support"),
    [
        # Every call refused: no read, so the uncited answer rests on nothing it read.
        ([_empty("rate_limited"), _empty("not_found")], "none"),
        # No citation may name an estimate: no read either.
        ([_empty("rate_limited"), _ESTIMATE], "none"),
        # One call answered, with no rows: a read that found nothing backs no claim.
        ([_empty("rate_limited"), _empty()], "unsupported"),
    ],
)
def test_a_live_request_no_call_of_which_a_citation_may_name_is_no_read(
    monkeypatch: pytest.MonkeyPatch, answered: list[dict[str, Any]], support: str
) -> None:
    def tools_answer(name: str, _args: dict[str, Any]) -> dict[str, Any]:
        return {"request_id": "r", "calls": answered} if name == LIVE else {"results": []}

    # A count question: the host's read is the SQL catalog, which holds no namespace data.
    answer, events = run_answer(
        monkeypatch,
        "How many tickets are open?",
        turns=[Turn(calls=[(LIVE, _calls(2))]), "The live source is rate limited."],
        tools_answer=tools_answer,
        live_operations=OFFERED,
    )
    done = next(e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations")
    # It ran: a step that succeeded, never a refusal.
    assert [s["ok"] for s in done["steps"] if s["op"] == "live.query"] == [True]
    assert answer.support == done["support"] == support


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
        live_operations=OFFERED,
    )
    assert events[-1]["error"]["code"] == "RATE_LIMITED"


def test_an_answer_offers_only_the_operations_every_reader_may_run_of_a_serving_source(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rows: list[SourceRow] = []
    reads: list[list[str]] = []

    async def registered(_org: str, _namespaces: Any) -> list[SourceRow]:
        return rows

    async def approved(_org: str, found: Any) -> dict[tuple[str, str], tuple[Operation, ...]]:
        reads.append([r.source_name for r in found])
        return {(r.namespace, r.source_name): tuple(_spec().operations.values()) for r in found}

    monkeypatch.setattr(runtime.registrations, "rows", registered)
    monkeypatch.setattr(runtime.registrations, "active_operations", approved)

    def offered(*found: SourceRow) -> dict[str, Operation]:
        rows[:] = found
        return asyncio.run(runtime._live_operations("acme", (HOME,)))

    # The admins' operation is not offered.
    assert offered(_source()) == OFFERED
    # Every serving source's operations are read at once, by source name.
    both = offered(_source(), _source(name="incidents"))
    assert list(both) == [f"{HOME}/incidents/status", STATUS]
    assert both == {**OFFERED, f"{HOME}/incidents/status": STATUS_OP}
    assert reads == [["tickets"], ["incidents", "tickets"]]
    # A source that does not serve now, a removed one or one with no approved spec offers
    # nothing, and its operations are never read.
    reads.clear()
    stale = timedelta(seconds=settings.live_registration_check_max_age_s + 60)
    for found in (
        _source(state="pending"),
        _source(state="refused"),
        _source(checked=stale),
        _source(deleted=True),
        _source(active_spec=""),
    ):
        assert offered(found) == {}
    assert offered() == {}
    assert all(read == [] for read in reads)

    async def unreadable(*_: Any) -> dict[tuple[str, str], tuple[Operation, ...]]:
        raise ConnectionError("specs unreadable")

    monkeypatch.setattr(runtime.registrations, "active_operations", unreadable)
    with caplog.at_level("WARNING", logger=runtime.log.name):
        assert offered(_source()) == {}
    assert "specs unreadable" in caplog.text


def test_live_query_s_description_lists_the_operations_within_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert context.live_operation(STATUS, STATUS_OP) == LISTED
    tool = tools.Tools("acme", HOME, "t", "r", live_operations=OFFERED)
    (offered,) = tool.descriptors({"live.query"})
    assert offered["function"]["description"].endswith("Approved operations:\n" + LISTED)
    # Titles of two bytes a character, and a quote JSON escapes.
    titled = [
        Operation(id=f"op{i}", kind="query", title='"' + "é" * 90, description="d")
        for i in range(200)
    ]
    many = {f"{HOME}/tickets/{op.id}": op for op in titled}
    for context_bytes, room in ((1_000_000, context.LIVE_LISTED_BYTES), (4096, 327)):
        described = context.live_description(many, context_bytes=context_bytes)
        shown = [line for line in described.splitlines() if line.startswith(f"- {HOME}/")]
        weight = sum(len(json.dumps(line, ensure_ascii=False).encode()) for line in shown)
        assert 0 < len(shown) < 200 and weight <= room
        assert described.endswith(f"- and {200 - len(shown)} more, not listed")

    # The home namespace's operations are listed first, though its name sorts after the
    # set's other namespace, so the bound counts the other's.
    archive = "acme-archive"

    async def registered(_org: str, _namespaces: Any) -> list[SourceRow]:
        # In key order, as the cached registrations come.
        return [_source(namespace=archive), _source()]

    async def approved(_org: str, found: Any) -> dict[tuple[str, str], tuple[Operation, ...]]:
        return {(archive, "tickets"): tuple(titled), (HOME, "tickets"): (STATUS_OP,)}

    monkeypatch.setattr(runtime.registrations, "rows", registered)
    monkeypatch.setattr(runtime.registrations, "active_operations", approved)
    both = asyncio.run(runtime._live_operations("acme", (HOME, archive)))
    assert list(both)[0] == STATUS and len(both) == 201
    described = context.live_description(both, context_bytes=4096)
    assert described.splitlines()[1] == LISTED
    assert described.endswith(" more, not listed")


def test_the_chat_route_reads_the_live_option_and_echoes_it(
    client: Any, world: Any, native_model: list[str]
) -> None:
    world.live_sources, world.live_spec = [_source()], _spec()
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
    # Room for the closing turn, which the price model reserves whole before it is sent.
    monkeypatch.setattr(settings, "assistant_answer_ceiling_usd", 1.0)
    world.live_sources, world.live_spec = [_source()], _spec()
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
    assert cited["operation_title"] == "Ticket status"


def test_assistant_ask_applies_and_echoes_the_live_option(auth_off: Any, world: Any) -> None:
    async def run(live: bool | None) -> Any:
        inp = AssistantAskInput(org="acme", namespace=NS, question="Which?", live=live)
        return await ask.handle_assistant_ask(inp)

    assert asyncio.run(run(False)).live is False and world.live_reads == []
    assert asyncio.run(run(None)).live is None and world.live_reads == [[NS]]


def test_the_model_reads_the_same_marked_result_the_receipt_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    played = ScriptedModel([Turn(calls=[(LIVE, _calls(1))]), "T-1."])
    answer, _ = run_answer(
        monkeypatch,
        "Which tickets are open?",
        agent_model=played,
        tools_answer=_answered,
        live_operations=OFFERED,
    )
    (receipt,) = [r for r in answer.state.receipts if r.op == "live.query"]
    shown = [m for m in played.requests[-1] if m["role"] == "tool"][-1]["content"]
    assert json.loads(shown) == receipt.result
    assert receipt.result["calls"][0]["cite"] == f"[live:{DIGEST[:12]}]"

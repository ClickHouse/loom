"""The read-surface ablation arms: each arm's switch on the calls it forwards, the fan-out
arm's listing and guard, the whole records the snippet arm reads, and the proofs that
read every forwarded call's ledger row for the arm's lever.

The bench server is a fake `tools/call` that keeps each call's params and answers from a
function of them; its ledger rows are what the server's own projections make of those
arguments and answers (`project_args`, `project_result`, `PRIVATE_MEASURES`).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, cast, get_args

import httpx
import pytest
from pydantic import BaseModel

from bench import read_surface as rs
from bench.ablation_proofs import NO_DECISION_FIELDS, NO_VECTOR_LEGS, prove_lever
from bench.agent_arms import (
    ABLATIONS,
    DECISION_PEOPLE_FIELDS,
    DECISION_ROWS,
    SNIPPET_PAGES_MAX,
    McpDispatcher,
    McpSession,
    definition_sha256,
    fanout_off_listing,
    strip_decision_people,
)
from bench.agent_loop import LoopLimits, LoopResult, ToolCall, ToolOutcome, run_loop
from bench.goal_records import (
    RUN_FILES,
    A5Record,
    CallTrace,
    CohortPlan,
    LedgerRow,
    TrialRecord,
    load_plan,
    load_proofs,
    read_jsonl,
    write_jsonl,
)
from server.memory.api.models_trust import DecisionTrustOut
from server.observability.event_args import project_args, project_result
from server.observability.ledger import PRIVATE_MEASURES
from server.operations.registry import OPERATIONS_BY_NAME, retains_no_payload
from server.transport.mcp_op import op_of
from server.transport.reply_shaping import tabulate_items
from tests.unit.test_bench_read_surface_run import (
    LISTING,
    MODEL,
    Ledger,
    World,
    _plan,
    _run,
    env,  # noqa: F401 — the fixture the paid run reads its keys from
)

CORPUS = "bench-read-surface"
PROMPT = "rs-run:item-1:b_rank:1"
DOC = "https://docs.example.com/runbooks/export"
BODY = "".join(chr(ord("a") + n % 26) for n in range(2500))
PAGE = 1000
Answer = Callable[[str, dict[str, Any]], dict[str, Any]]


def _page(source_uri: str, offset: int, body: str = BODY, *, step: int = PAGE) -> dict[str, Any]:
    """One page of a document read, as the MCP transport serves it: its span, the whole
    length, and a `next` that reads on until the last page."""
    end = min(offset + step, len(body))
    page: dict[str, Any] = {
        "found": True,
        "source_uri": source_uri,
        "content": body[offset:end],
        "body_total": len(body),
        "range": {"char_start": offset, "char_end": end},
        "complete": end == len(body),
    }
    if end < len(body):
        page["cut"] = {
            "reason": "reply_budget",
            "next": {"tool": "loom_fetch", "arguments": {"source_uri": source_uri, "at": end}},
        }
    return page


def _answer(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """The bench server's answers: one document hit for a search, a page of it for a read,
    one table call for a live query."""
    if tool == "loom_fetch":
        return _page(args["source_uri"], int(args.get("at") or 0))
    if tool == "loom_query":
        return {"calls": [{"id": "c0", "status": "ok", "row_count": 1, "rows": [["open"]]}]}
    hit = {"source_uri": DOC, "content": BODY[:200], "snippet_truncated": True}
    return {"knowledge": {"results": [hit]}, "coverage": {"complete": True, "legs": []}}


def _row(params: dict[str, Any], answered: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """The op of one `tools/call` and the args the server's ledger row of it holds: a
    payload-free op's measurements of its answer (`PRIVATE_MEASURES`; these answers carry
    no closed status), any other op's arguments and answer as the server projects them."""
    op, target = op_of({"params": params})
    assert op is not None
    if retains_no_payload(op.name):
        measure = PRIVATE_MEASURES.get(op.name)
        return op.name, measure(answered) if measure else {}
    return op.name, {
        **project_args(target, op.input_model),
        **project_result(answered, op_name=op.name),
    }


class Server:
    """The bench server's `tools/call`: keeps each call's params and what it answered."""

    def __init__(self, answer: Answer = _answer) -> None:
        self.answer = answer
        self.calls: list[tuple[dict[str, Any], dict[str, Any]]] = []

    async def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert method == "tools/call"
        op, target = op_of({"params": params})
        answered = self.answer(params["name"], target or {})
        self.calls.append((params, answered))
        return {"content": [], "structuredContent": answered}

    def sent(self, n: int = -1) -> dict[str, Any]:
        """The arguments of call `n` as the op reads them (inside `loom_op`'s)."""
        return cast(dict[str, Any], op_of({"params": self.calls[n][0]})[1])

    def ledger(self) -> dict[str, list[LedgerRow]]:
        """One row per call, by prompt id, as the server's ledger projects it."""
        rows: dict[str, list[LedgerRow]] = {}
        for n, (params, answered) in enumerate(self.calls):
            operation, args = _row(params, answered)
            meta = params["_meta"]["loom"]
            rows.setdefault(meta["prompt_id"], []).append(
                LedgerRow(
                    ts=f"2026-12-18T10:00:{n:02d}.000Z",
                    request_id=f"req-{n}",
                    prompt_id=meta["prompt_id"],
                    tool_call_id=meta["tool_call_id"],
                    operation=operation,
                    namespace=CORPUS,
                    success=True,
                    error_code="",
                    upstream_cost_usd=0.0,
                    args=args,
                )
            )
        return rows


def _dispatcher(arm: str | None, server: Server, prompt_id: str = PROMPT) -> McpDispatcher:
    return McpDispatcher(
        cast(McpSession, server),
        namespace=CORPUS,
        meta={"prompt_id": prompt_id},
        ablation=None if arm is None else ABLATIONS.get(arm),
    )


def _call(
    dispatcher: McpDispatcher, tool: str, args: dict[str, Any], call_id: str = "toolu_1"
) -> ToolOutcome:
    return asyncio.run(dispatcher.call(tool, args, call_id=call_id))


# ---------------------------------------------------------------- the switches


@pytest.mark.parametrize(
    "op",
    ["knowledge.search", "conversation.search", "conversation.search_saved_messages", "memory.ask"],
)
def test_the_rank_switch_reaches_every_op_that_ranks_by_search_mode(op: str) -> None:
    server = Server()
    dispatcher = _dispatcher("b_rank", server)
    _call(dispatcher, "loom_search", {"query": "export owner"})
    assert server.sent()["search_mode"] == "lexical"
    # An op the model names through `loom_op` takes it too, over the mode the model sent.
    arguments = {"query": "export", "search_mode": "hybrid"}
    outcome = _call(dispatcher, "loom_op", {"op": op, "arguments": arguments})
    assert server.calls[-1][0]["arguments"]["arguments"]["search_mode"] == "lexical"
    assert outcome.trace["switch_overrode"] == ["search_mode"]
    _call(dispatcher, "loom_fetch", {"source_uri": DOC})
    assert "search_mode" not in server.sent()


def test_a_field_of_the_same_name_on_another_op_is_not_switched() -> None:
    server = Server()
    sent = {"op": "working_memory.render", "arguments": {"format": "markdown"}}
    outcome = _call(_dispatcher("b_table", server), "loom_op", sent)
    # A render's `format` picks its markup, no table form: the call goes as the model sent it.
    assert server.sent() == {"format": "markdown", "namespace": CORPUS}
    assert "switch_overrode" not in outcome.trace


def test_the_table_switch_sets_each_live_call_and_the_page_of_a_handle() -> None:
    server = Server()
    dispatcher = _dispatcher("b_table", server)
    _call(dispatcher, "loom_search", {"query": "export owner"})
    assert server.sent()["format"] == "table"
    calls = [{"op": "acme/tickets/open", "params": {}}, {"op": "acme/tickets/closed"}]
    _call(dispatcher, "loom_query", {"calls": calls})
    sent = server.sent()
    # A run of calls takes `format` on each call only: at the top it goes with a handle.
    assert [c["format"] for c in sent["calls"]] == ["table", "table"] and "format" not in sent
    _call(dispatcher, "loom_query", {"handle": "lh_1_" + "0" * 32})
    assert server.sent()["format"] == "table"


def test_the_evidence_switch_keeps_the_minimal_fields_each_op_serves() -> None:
    server = Server()
    dispatcher = _dispatcher("b_evidence", server)
    _call(dispatcher, "loom_search", {"query": "export owner"})
    assert server.sent()["fields"] == ["title", "content"]
    _call(dispatcher, "loom_fetch", {"source_uri": DOC})
    assert server.sent()["fields"] == ["title", "content"]
    # A live call's `fields` names its operation's columns: the switch leaves it alone.
    _call(dispatcher, "loom_query", {"calls": [{"op": "acme/tickets/open"}]})
    assert "fields" not in server.sent()["calls"][0]


def test_a_value_the_model_sent_is_replaced_and_named_in_the_trace() -> None:
    server = Server()
    outcome = _call(
        _dispatcher("b_table", server), "loom_search", {"query": "q", "format": "objects"}
    )
    assert server.sent()["format"] == "table"
    assert outcome.trace["switch_overrode"] == ["format"]
    outcome = _call(_dispatcher("b_table", server), "loom_search", {"query": "q"})
    assert "switch_overrode" not in outcome.trace


class Refusing(Server):
    """A bench server that refuses every call, naming the field at `loc`."""

    def __init__(self, loc: list[Any]) -> None:
        super().__init__(lambda tool, args: {"errors": [{"loc": loc, "msg": "not served"}]})

    async def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {**await super().rpc(method, params), "isError": True}


def test_a_refusal_naming_a_switched_field_is_the_runners() -> None:
    server = Refusing(["body", "search_mode"])
    outcome = _call(_dispatcher("b_rank", server), "loom_search", {"query": "q"})
    assert outcome.is_error and outcome.trace["forced_field_refused"] is True


@pytest.mark.parametrize(("field", "runners"), [("format", True), ("op", False)])
def test_a_refusal_of_a_field_switched_on_each_item_is_the_runners(
    field: str, runners: bool
) -> None:
    server = Refusing(["calls", 0, field])
    outcome = _call(_dispatcher("b_table", server), *LIVE)
    assert outcome.trace["refused_fields"] == ["calls"]
    # The switch set `format` on each call; the call's `op` is the model's.
    assert outcome.trace["forced_field_refused"] is runners


def test_each_call_declares_the_trial_and_its_tool_use_id() -> None:
    server = Server()
    _call(_dispatcher("b_rank", server), "loom_search", {"query": "q"}, call_id="toolu_9")
    assert server.calls[0][0]["_meta"] == {"loom": {"prompt_id": PROMPT, "tool_call_id": "toolu_9"}}
    with pytest.raises(ValueError, match="ledger would not record"):
        _call(_dispatcher("b_rank", server), "loom_search", {"query": "q"}, call_id="t" * 129)


# ---------------------------------------------------------------- the fan-out arm


def test_the_fanout_listing_drops_live_legs_and_caps_live_calls_at_one() -> None:
    listing = json.loads(json.dumps(LISTING["tools"]))
    search = next(t for t in listing if t["name"] == "loom_search")
    search["inputSchema"]["properties"]["live_deadline_ms"] = {"type": "integer"}
    search["inputSchema"]["required"] = ["query", "live", "live_deadline_ms"]
    off = fanout_off_listing(listing)
    by_name = {t["name"]: t["inputSchema"] for t in off}
    assert not {"live", "live_deadline_ms"} & set(by_name["loom_search"]["properties"])
    assert by_name["loom_search"]["required"] == ["query"]
    assert by_name["loom_query"]["properties"]["calls"]["maxItems"] == 1
    # The listing it was built from is unchanged, and the arm's hashes apart from B's.
    assert "live" in search["inputSchema"]["properties"]
    assert definition_sha256(off) != definition_sha256(listing)
    assert definition_sha256(fanout_off_listing(listing)) == definition_sha256(off)


def test_a_listing_without_live_queries_cannot_build_the_fanout_arm() -> None:
    listing = [t for t in LISTING["tools"] if t["name"] != "loom_query"]
    with pytest.raises(ValueError, match="no loom_query that takes calls"):
        fanout_off_listing(listing)


@pytest.mark.parametrize(
    ("tool", "args", "names"),
    [
        ("loom_search", {"query": "q", "live": True}, "call loom_query once per source"),
        ("loom_query", {"calls": [{"op": "a/t/x"}, {"op": "a/t/y"}]}, "a single item"),
        (
            "loom_op",
            {
                "op": "knowledge.search",
                "arguments": {"query": "q", "live_sources": [{"namespace": "acme", "name": "t"}]},
            },
            "call loom_query once per source instead of setting live_sources",
        ),
    ],
)
def test_the_guard_answers_a_fanning_call_without_sending_it(
    tool: str, args: dict[str, Any], names: str
) -> None:
    server = Server()
    outcome = _call(_dispatcher("b_fanout", server), tool, args)
    assert outcome.is_error and names in str(outcome.text)
    assert outcome.trace["guard_refused"] is True and server.calls == []
    # The same call in another arm goes as the model sent it.
    assert not _call(_dispatcher("b_rank", server), tool, args).trace.get("guard_refused")


def test_the_guard_forwards_a_call_that_does_not_fan_out() -> None:
    server = Server()
    dispatcher = _dispatcher("b_fanout", server)
    _call(dispatcher, "loom_query", {"calls": [{"op": "acme/tickets/open"}]})
    _call(dispatcher, "loom_search", {"query": "q", "live": False})
    _call(dispatcher, *KSEARCH)
    assert len(server.calls) == 3


def test_a_fanout_plan_refuses_a_listing_that_has_no_fan_out_to_drop(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_live(inputs: Path) -> None:
        for name in ("listing_context.json", "cutover_context.json"):
            data = json.loads((inputs / name).read_text())
            for tool in data["tools"]:
                tool["inputSchema"]["properties"].pop("live", None)
            (inputs / name).write_text(json.dumps(data))

    with pytest.raises(AssertionError):
        _plan(tmp_path, "--arms", "b,b_fanout", edit=no_live)
    assert "b_fanout cannot run: the listing has no loom_search that takes live" in (
        capsys.readouterr().err
    )


# ---------------------------------------------------------------- whole records


def _snippet_call(server: Server, call_id: str = "toolu_s") -> ToolCall:
    """One search in the snippet arm, as the loop keeps it."""
    outcome = _call(_dispatcher("b_snippet", server), "loom_search", {"query": "q"}, call_id)
    return ToolCall(
        tool="loom_search",
        op=outcome.op,
        args_sha256="",
        result_chars=len(str(outcome.text)),
        truncated=False,
        latency_ms=900,
        is_error=outcome.is_error,
        text=str(outcome.text),
        trace=outcome.trace,
        call_id=call_id,
        turn=0,
        ended_ms=1000,
    )


def test_a_hit_is_read_whole_page_by_page_under_the_calls_own_ids() -> None:
    server = Server()
    call = _snippet_call(server)
    hit = json.loads(call.text)["knowledge"]["results"][0]
    assert hit["content"] == BODY and "snippet_truncated" not in hit
    ids = [f"toolu_s.x1.p{n}" for n in (1, 2, 3)]
    assert [p["_meta"]["loom"]["tool_call_id"] for p, _ in server.calls[1:]] == ids
    assert [server.sent(n)["namespace"] for n in (1, 2, 3)] == [CORPUS] * 3
    assert call.trace["expanded"] == [
        {
            "k": 1,
            "source_uri": DOC,
            "hits": [1],
            "call_ids": ids,
            "chars": 2500,
            "body_total": 2500,
            "pages": 3,
        }
    ]
    traces = rs.call_traces(PROMPT, call, True)
    assert [(t.tool_call_id, t.caller, t.op) for t in traces] == [
        ("toolu_s", "direct", "search.query"),
        *((i, "runner", "knowledge.get") for i in ids),
    ]
    # The pages ended within the call's latency, and count in none of the model's figures.
    assert all(100 <= t.ended_ms <= 1000 and t.forwarded for t in traces)
    assert rs.tool_figures(traces) == (1, 1, 900)


def _paged(pages: int, *, next_missing: bool = False) -> Answer:
    def answer(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool != "loom_fetch":
            return _answer(tool, args)
        page = _page(args["source_uri"], int(args.get("at") or 0), "x" * pages, step=1)
        if next_missing:
            page.pop("cut", None)
        return page

    return answer


@pytest.mark.parametrize(
    ("answer", "reason", "reads"),
    [
        (_paged(SNIPPET_PAGES_MAX + 1), "expansion bound", SNIPPET_PAGES_MAX),
        (_paged(3, next_missing=True), "no next before complete", 1),
    ],
)
def test_a_record_that_cannot_be_read_whole_breaks_the_trial(
    answer: Answer, reason: str, reads: int
) -> None:
    server = Server(answer)
    call = _snippet_call(server)
    assert call.trace["expansion_broken"] == reason and "expanded" not in call.trace
    assert len(server.calls) == 1 + reads
    result = LoopResult("", [], [call], 1, False, 0, [])
    assert rs.broken_reason(result) == reason
    # The model reads the answer as served, never a record cut short.
    hit = json.loads(call.text)["knowledge"]["results"][0]
    assert hit["content"] == BODY[:200]


def test_a_record_of_exactly_the_page_bound_is_read_whole() -> None:
    call = _snippet_call(Server(_paged(SNIPPET_PAGES_MAX)))
    assert "expansion_broken" not in call.trace
    assert call.trace["expanded"][0]["pages"] == SNIPPET_PAGES_MAX


DOC_2 = "https://docs.example.com/runbooks/import"


def _tabled(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """The bench server's answers, with two document hits sent as the server tabulates
    them when a search asks for `format: "table"`."""
    if tool != "loom_search" or args.get("format") != "table":
        return _answer(tool, args)
    hits = [
        {"source_uri": uri, "content": BODY[:200], "snippet_truncated": True}
        for uri in (DOC, DOC_2)
    ]
    knowledge = tabulate_items({"results": hits}, ["results"])
    return {"knowledge": knowledge, "coverage": {"complete": True, "legs": []}}


def test_a_table_of_hits_is_read_whole_row_by_row() -> None:
    table_search = ("loom_search", {"query": "export owner", "format": "table"})
    trial, ledger = _run_calls("b_snippet", [table_search], _tabled)
    first = trial.calls[0]
    assert [(e["k"], e["source_uri"], e["chars"]) for e in first.expanded] == [
        (1, DOC, 2500),
        (2, DOC_2, 2500),
    ]
    assert [t.caller for t in trial.calls].count("runner") == 6
    proved, failures, _ = _prove("b_snippet", trial, ledger)
    assert (proved, failures) == (True, [])
    # The model reads each row's whole record, without the cut that pointed at the rest.
    server = Server(_tabled)
    text = str(_call(_dispatcher("b_snippet", server), *table_search).text)
    table = json.loads(text)["knowledge"]
    columns, constants = table["columns"], table["constants"]
    hits = [{**constants, **dict(zip(columns, row, strict=True))} for row in table["rows"]]
    assert "results" not in table and not any("snippet_truncated" in h for h in hits)
    assert [(h["source_uri"], h["content"]) for h in hits] == [(DOC, BODY), (DOC_2, BODY)]


def _repeated(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """The bench server's answers, with a search whose first and third hits are two
    sections of one document."""
    if tool != "loom_search":
        return _answer(tool, args)
    hits = [{"source_uri": uri, "content": BODY[:200]} for uri in (DOC, DOC_2, DOC)]
    return {"knowledge": {"results": hits}, "coverage": {"complete": True, "legs": []}}


def test_a_record_several_hits_name_is_read_once_for_all_of_them() -> None:
    server = Server(_repeated)
    call = _snippet_call(server, "toolu_1")
    hits = json.loads(call.text)["knowledge"]["results"]
    assert [(h["source_uri"], h["content"]) for h in hits] == [
        (DOC, BODY),
        (DOC_2, BODY),
        (DOC, BODY),
    ]
    reads = [server.sent(n)["source_uri"] for n in range(1, len(server.calls))]
    assert reads == [DOC, DOC, DOC, DOC_2, DOC_2, DOC_2]
    assert [(e["k"], e["source_uri"], e["hits"]) for e in call.trace["expanded"]] == [
        (1, DOC, [1, 3]),
        (2, DOC_2, [2]),
    ]
    trial, ledger = _run_calls("b_snippet", [SEARCH], _repeated)
    assert _prove("b_snippet", trial, ledger)[:2] == (True, [])


class Yielding(Server):
    """A bench server that lets other calls in before it answers each one."""

    async def rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(0)
        return await super().rpc(method, params)


def test_the_records_of_one_answer_are_read_together_and_traced_record_by_record() -> None:
    server = Yielding(_tabled)
    table_search = {"query": "export owner", "format": "table"}
    outcome = _call(_dispatcher("b_snippet", server), "loom_search", table_search)
    ids = [f"toolu_1.x{k}.p{n}" for k in (1, 2) for n in (1, 2, 3)]
    sent = [p["_meta"]["loom"]["tool_call_id"] for p, _ in server.calls[1:]]
    # Each record's next page waits on its own last one alone.
    assert sent[:2] == ["toolu_1.x1.p1", "toolu_1.x2.p1"] and sorted(sent) == ids
    assert [page["tool_call_id"] for page in outcome.trace["sub_calls"]] == ids


@pytest.mark.parametrize(("result_chars", "broken"), [(2_000, rs.EXPANSION_CUT), (12_000, "")])
def test_whole_records_the_loop_cuts_to_its_result_cap_break_the_trial(
    result_chars: int, broken: str
) -> None:
    use = {"type": "tool_use", "id": "toolu_s", "name": "loom_search", "input": {"query": "q"}}
    answer = {"type": "text", "text": "The data platform team."}
    replies = [{"content": [use], "stop_reason": "tool_use"}, {"content": [answer]}]

    def api(request: httpx.Request) -> httpx.Response:
        usage = {"input_tokens": 100, "output_tokens": 10}
        return httpx.Response(
            200, json={"stop_reason": "end_turn", **replies.pop(0), "usage": usage}
        )

    async def go() -> LoopResult:
        async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as client:
            return await run_loop(
                client,
                model=MODEL,
                system="Answer from Loom.",
                tools=[],
                first_user=[{"type": "text", "text": "Who owns the export job?"}],
                dispatcher=_dispatcher("b_snippet", Server()),
                limits=LoopLimits(result_chars=result_chars),
                model_sem=asyncio.Semaphore(1),
            )

    result = asyncio.run(go())
    (call,) = result.calls
    assert call.trace["expanded"][0]["chars"] == len(BODY)
    assert call.truncated is bool(broken)
    assert rs.call_traces(PROMPT, call, True)[0].truncated is bool(broken)
    # The model read the records cut short: the trial is a broken run, never scored.
    assert rs.broken_reason(result) == broken


# ---------------------------------------------------------------- decision fields

QUOTE = {
    "source_title": "Release planning",
    "speaker": "Alex Doe",
    "said_at": "2026-12-01T10:00:00Z",
}
PEOPLE = {
    "decision_maker": "Alex Doe",
    "decision_maker_basis": "stated",
    "decision_maker_address": "entity:person/alex",
    "owner": "Release team",
    "owner_basis": "field",
    "owner_address": "entity:team/release",
    "due": "2026-12-20",
    "due_basis": "stated",
}
DECISION = {
    "memory_key": "decision:release-freeze",
    "memory_type": "decision",
    "content_excerpt": "Freeze releases during the migration.",
    "origin": "meeting",
    "quote": QUOTE,
    **PEOPLE,
}
NOTE = {"memory_key": "note:freeze", "memory_type": "semantic", "content_excerpt": "Freeze."}
# A catalogue card has an owner of its own: it is no decision.
CARD = {"name": "release-notes", "kind": "source", "owner": "namespace"}


# A decision row as a decision read serves it: no `memory_type`.
ROW = {k: v for k, v in DECISION.items() if k != "memory_type"}


def _decisions(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """A search answer with a decision hit beside other hits, a chain walk from a decision
    seed (the call that sends `seed`) and a precedent read, each read anew as a session
    parses it."""
    answer: dict[str, Any]
    if tool != "loom_op":
        answer = {
            "memory": {"results": [DECISION, NOTE]},
            "catalog": {"results": [CARD]},
            "coverage": {"complete": True, "legs": []},
        }
    elif "seed" in args:
        node = {"key": ROW["memory_key"], "hop": 0, "kind": "decision"}
        answer = {"seed": args["seed"], "seed_decision": ROW, "nodes": [node], "edges": []}
    else:
        answer = {"precedents": [ROW], "embedding_model": "model-e"}
    return cast(dict[str, Any], json.loads(json.dumps(answer)))


PRECEDENTS: tuple[str, dict[str, Any]] = (
    "loom_op",
    {"op": "decision.precedents", "arguments": {"query": "release freeze"}},
)
CHAIN: tuple[str, dict[str, Any]] = (
    "loom_op",
    {"op": "memory.chain", "arguments": {"seed": ROW["memory_key"]}},
)


def test_the_decision_fields_arm_removes_each_decision_hits_people_fields() -> None:
    dispatcher = _dispatcher("b_decision_fields", Server(_decisions))
    outcome = _call(dispatcher, "loom_search", {"query": "release freeze"})
    read = json.loads(str(outcome.text))
    assert read["memory"]["results"] == [
        {k: v for k, v in DECISION.items() if k not in PEOPLE},
        NOTE,
    ]
    # Said by stays as the quote's speaker, and the origin with it.
    assert read["memory"]["results"][0]["quote"] == QUOTE
    assert read["catalog"]["results"] == [CARD]
    assert outcome.trace["fields_removed"] == len(DECISION_PEOPLE_FIELDS) == len(PEOPLE)
    outcome = _call(dispatcher, *PRECEDENTS, call_id="toolu_2")
    assert outcome.op == "decision.precedents" and outcome.trace["fields_removed"] == len(PEOPLE)
    assert not PEOPLE.keys() & json.loads(str(outcome.text))["precedents"][0].keys()
    outcome = _call(dispatcher, *CHAIN, call_id="toolu_3")
    assert outcome.op == "memory.chain" and outcome.trace["fields_removed"] == len(PEOPLE)
    seed = json.loads(str(outcome.text))["seed_decision"]
    assert seed == {k: v for k, v in ROW.items() if k not in PEOPLE}


@pytest.mark.parametrize(
    ("op", "reply", "removed"),
    [
        ("decision.review_queue", {"rows": [ROW, ROW], "total": 2}, 2),
        ("run.get", {"found": True, "decisions": [ROW]}, 1),
        ("code.why", {"prs": [], "runs": [{"decisions": [ROW]}, {"presence_only": True}]}, 1),
        ("code.catch_up", {"groups": [{"prs": [{"runs": [{"decisions": [ROW]}]}]}]}, 1),
        # A list under the same name in another op's reply holds no decision row.
        ("source.list", {"rows": [ROW]}, 0),
    ],
    ids=["review-queue", "run-get", "code-why", "catch-up", "other-op"],
)
def test_the_arm_finds_the_decision_rows_each_decision_read_serves(
    op: str, reply: dict[str, Any], removed: int
) -> None:
    reply = json.loads(json.dumps(reply))
    assert strip_decision_people(op, reply) == removed * len(PEOPLE)
    served = json.dumps(reply)
    assert [f for f in PEOPLE if f'"{f}"' in served] == ([] if removed else list(PEOPLE))
    assert served.count('"speaker": "Alex Doe"') == served.count('"memory_key"')


def _models(annotation: Any) -> Iterator[type[BaseModel]]:
    """The models a field's annotation names, outermost first."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield annotation
    for arg in get_args(annotation):
        yield from _models(arg)


@pytest.mark.parametrize("op", sorted(DECISION_ROWS))
def test_each_decision_row_path_ends_at_the_ops_decision_rows(op: str) -> None:
    for path in DECISION_ROWS[op]:
        model = OPERATIONS_BY_NAME[op].output_model
        for step in path.split("."):
            model = next(_models(model.model_fields[step].annotation))
        assert issubclass(model, DecisionTrustOut), (op, path, model)


@pytest.mark.parametrize("arm", [None, *(a for a in ABLATIONS if a != "b_decision_fields")])
def test_no_other_arm_removes_a_decision_field(arm: str | None) -> None:
    dispatcher = _dispatcher(arm, Server(_decisions))
    for n, (tool, args) in enumerate(
        [("loom_search", {"query": "release freeze"}), PRECEDENTS, CHAIN]
    ):
        outcome = _call(dispatcher, tool, args, f"toolu_{n}")
        assert "fields_removed" not in outcome.trace
        assert str(outcome.text).count('"owner_address"') == 1


# ---------------------------------------------------------------- the proofs

COHORT = CohortPlan(
    cohort="coding_agent",
    unit="question",
    guarded=True,
    can_split_traffic=False,
    units=1,
    listing="context",
    listing_sha256="",
    a5=A5Record(None, (), None, None, {}),
    corpus_namespace=CORPUS,
    tool_prefix="",
    per_system={},
    b_tools=("loom_search", "loom_fetch", "loom_query"),
    b_offered=("loom_search", "loom_fetch", "loom_query"),
    b_tools_sha256="tools-b",
    systems={"b": "system-b"},
    fanout_listing_sha256="fanout-lst",
    fanout_tools_sha256="fanout-tls",
)


def _trial(arm: str, calls: Sequence[CallTrace], prompt_id: str = PROMPT, **kw: Any) -> TrialRecord:
    fields: dict[str, Any] = {
        "case_id": prompt_id.split(":")[1],
        "cohort": COHORT.cohort,
        "arm": arm,
        "trial": 1,
        "prompt_id": prompt_id,
        "answer_sha256": "",
        "error": "",
        "broken": "",
        "heads": (),
        "calls": tuple(calls),
        "tool_search_calls": 0,
        "requests": (),
        "model_cost_usd": 0.0,
        "answer_ms": 1,
        "listing_sha256": "fanout-lst" if arm == "b_fanout" else "listing-b",
        "tools_sha256": "fanout-tls" if arm == "b_fanout" else "tools-b",
    }
    return TrialRecord(**{**fields, **kw})


def _run_calls(
    arm: str, calls: Sequence[tuple[str, dict[str, Any]]], answer: Answer = _answer
) -> tuple[TrialRecord, dict[str, list[LedgerRow]]]:
    """One trial of `arm` making `calls` through the dispatcher, and its ledger rows;
    `b` sets no switch."""
    server = Server(answer)
    dispatcher = _dispatcher(arm, server)
    traces: list[CallTrace] = []
    for n, (tool, args) in enumerate(calls, 1):
        outcome = _call(dispatcher, tool, args, f"toolu_{n}")
        call = ToolCall(
            tool=tool,
            op=outcome.op,
            args_sha256="",
            result_chars=0,
            truncated=False,
            latency_ms=10,
            is_error=outcome.is_error,
            text=str(outcome.text),
            trace=outcome.trace,
            call_id=f"toolu_{n}",
            turn=n - 1,
            ended_ms=10 * n,
        )
        traces += rs.call_traces(PROMPT, call, True)
    return _trial(arm, traces), server.ledger()


def _prove(
    arm: str, trial: TrialRecord, ledger: Mapping[str, Sequence[LedgerRow]]
) -> tuple[bool, list[str], Any]:
    proof = rs.prove_arm(COHORT, arm, [trial], ledger)
    return proof.proved, list(proof.failures), proof


SEARCH = ("loom_search", {"query": "export owner"})
KSEARCH = ("loom_op", {"op": "knowledge.search", "arguments": {"query": "export owner"}})
CSEARCH = ("loom_op", {"op": "conversation.search", "arguments": {"query": "export owner"}})
LIVE = ("loom_query", {"calls": [{"op": "acme/tickets/open"}]})
FETCH = ("loom_fetch", {"source_uri": DOC})


@pytest.mark.parametrize(
    ("arm", "calls"),
    [
        ("b_rank", [SEARCH, CSEARCH]),
        ("b_table", [SEARCH, LIVE]),
        ("b_evidence", [SEARCH, FETCH]),
        ("b_snippet", [SEARCH]),
        ("b_fanout", [SEARCH, KSEARCH, LIVE]),
    ],
)
def test_each_arm_is_proved_from_the_rows_its_calls_wrote(
    arm: str, calls: list[tuple[str, dict[str, Any]]]
) -> None:
    trial, ledger = _run_calls(arm, calls)
    proved, failures, proof = _prove(arm, trial, ledger)
    assert (proved, failures) == (True, [])
    # B's check matched every call, the snippet arm's page reads included.
    assert proof.calls == sum(len(rows) for rows in ledger.values())
    assert proof.notes == ((NO_VECTOR_LEGS,) if arm == "b_rank" else ())
    assert proof.guard_refused_share == (0.0 if arm == "b_fanout" else None)


def _edit_row(
    ledger: dict[str, list[LedgerRow]], n: int, drop: str = "", **args: str
) -> dict[str, list[LedgerRow]]:
    rows = list(ledger[PROMPT])
    kept = {k: v for k, v in rows[n].args.items() if k != drop}
    rows[n] = dataclasses.replace(rows[n], args={**kept, **args})
    return {PROMPT: rows}


def _failing(arm: str, calls: list[tuple[str, dict[str, Any]]], edit: Any) -> list[str]:
    trial, ledger = _run_calls(arm, calls)
    trial, ledger = edit(trial, ledger)
    proved, failures, _ = _prove(arm, trial, ledger)
    assert not proved
    return [f.split(": ", 1)[1] for f in failures]


LACKS = "written by a build that does not record it"


@pytest.mark.parametrize(
    ("arm", "calls", "edit", "reason"),
    [
        ("b_rank", [SEARCH], lambda t, ledger: (t, {}), "no ledger row"),
        ("b_decision_fields", [SEARCH], lambda t, ledger: (t, {}), "no ledger row"),
        (
            "b_rank",
            [SEARCH],
            lambda t, ledger: (t, _edit_row(ledger, 0, drop="search_mode")),
            f"row lacks search_mode: {LACKS}",
        ),
        (
            "b_rank",
            [SEARCH, CSEARCH],
            lambda t, ledger: (t, _edit_row(ledger, 1, search_mode="hybrid")),
            "search_mode hybrid, not lexical",
        ),
        (
            "b_table",
            [SEARCH],
            lambda t, ledger: (
                dataclasses.replace(
                    t, calls=(dataclasses.replace(t.calls[0], ignored_args=("format",)),)
                ),
                ledger,
            ),
            "ignored_args names format",
        ),
        (
            "b_rank",
            [SEARCH],
            lambda t, ledger: (
                t,
                _edit_row(ledger, 0, out_vector_legs=json.dumps(["n|doc|this|exact|-|-|rank"])),
            ),
            "a vector leg not skipped: n|doc|this|exact|-|-|rank",
        ),
        (
            "b_rank",
            [SEARCH, SEARCH],
            lambda t, ledger: (
                t,
                _edit_row(
                    _edit_row(ledger, 0, out_coverage_legs="knowledge=searched"),
                    1,
                    out_coverage_legs="knowledge=searched",
                    out_vector_legs=json.dumps(["n|doc|this|hnsw|lexical_only|-|rank"]),
                ),
            ),
            f"row lacks out_vector_legs: {LACKS}",
        ),
        (
            "b_table",
            [LIVE],
            lambda t, ledger: (t, _edit_row(ledger, 0, out_format="objects")),
            "out_format objects, not table",
        ),
        (
            "b_evidence",
            [SEARCH],
            lambda t, ledger: (t, _edit_row(ledger, 0, fields="title,content,source_uri")),
            "fields title,content,source_uri, not title,content",
        ),
        (
            "b_snippet",
            [SEARCH],
            lambda t, ledger: (t, _edit_row(ledger, 2, out_char_start="1001")),
            "record 1: page toolu_1.x1.p2 starts at 1001, not 1000",
        ),
        (
            "b_snippet",
            [SEARCH],
            lambda t, ledger: (t, _edit_row(ledger, 2, drop="out_char_start")),
            f"record 1: page toolu_1.x1.p2: row lacks out_char_start and out_char_end: {LACKS}",
        ),
        (
            "b_snippet",
            [SEARCH],
            lambda t, ledger: (t, _edit_row(ledger, 3, drop="out_body_total")),
            f"record 1: row lacks out_body_total: {LACKS}",
        ),
        (
            "b_snippet",
            [SEARCH],
            lambda t, ledger: (
                dataclasses.replace(
                    t,
                    calls=(
                        dataclasses.replace(
                            t.calls[0], expanded=({**t.calls[0].expanded[0], "chars": 2499},)
                        ),
                        *t.calls[1:],
                    ),
                ),
                ledger,
            ),
            "record 1: read 2499 characters of 2500",
        ),
        (
            "b_fanout",
            [SEARCH],
            lambda t, ledger: (
                t,
                _edit_row(ledger, 0, out_coverage_legs="memory=searched,live=searched"),
            ),
            "a live leg ran: live=searched",
        ),
        (
            "b_fanout",
            [SEARCH],
            lambda t, ledger: (t, _edit_row(ledger, 0, out_coverage_legs="memory=searched,+2")),
            "coverage legs cut: cannot show no live leg ran",
        ),
        (
            "b_fanout",
            [KSEARCH],
            lambda t, ledger: (t, _edit_row(ledger, 0, live_sources="2")),
            "2 live sources asked",
        ),
        (
            "b_fanout",
            [LIVE],
            lambda t, ledger: (t, _edit_row(ledger, 0, out_calls="2")),
            "2 calls in one",
        ),
        (
            "b_fanout",
            [SEARCH],
            lambda t, ledger: (dataclasses.replace(t, listing_sha256="listing-b"), ledger),
            "its listing hashes listing-b, not the plan's fan-out listing fanout-lst",
        ),
    ],
)
def test_a_row_that_does_not_show_the_lever_off_fails_the_arm(
    arm: str, calls: list[tuple[str, dict[str, Any]]], edit: Any, reason: str
) -> None:
    assert reason in _failing(arm, calls, edit)


def test_a_row_of_another_op_than_its_call_fails() -> None:
    def other_op(t: TrialRecord, ledger: dict[str, list[LedgerRow]]) -> Any:
        rows = [dataclasses.replace(ledger[PROMPT][0], operation="knowledge.search")]
        return t, {PROMPT: rows}

    assert "its ledger row is of knowledge.search, not search.query" in _failing(
        "b_rank", [SEARCH], other_op
    )


def test_a_skipped_live_leg_shows_the_fanout_off() -> None:
    trial, ledger = _run_calls("b_fanout", [SEARCH])
    skipped = _edit_row(ledger, 0, out_coverage_legs="memory=searched,live=skipped:not_asked")
    assert _prove("b_fanout", trial, skipped)[:2] == (True, [])


def test_an_arm_with_no_call_that_reached_the_server_is_not_proved() -> None:
    proved, failures, _ = _prove("b_rank", _trial("b_rank", []), {})
    assert (proved, failures) == (False, ["no Loom call reached the server"])


def test_an_arm_whose_every_trial_broke_is_not_proved() -> None:
    trial, ledger = _run_calls("b_snippet", [SEARCH])
    proved, failures, proof = _prove("b_snippet", dataclasses.replace(trial, broken="x"), ledger)
    assert (proved, failures, proof.calls) == (False, ["no Loom call reached the server"], 0)
    assert proof.broken == {"item-1": "x"}


@pytest.mark.parametrize("arm", ["b", "b_table"])
def test_a_live_query_row_without_its_upstream_calls_fails_the_arm(arm: str) -> None:
    """The trial's upstream calls count what each live query's row says it sent: a row
    that does not say would count as none."""
    trial, ledger = _run_calls(arm, [LIVE])
    assert _prove(arm, trial, ledger)[:2] == (True, [])
    unrecorded = _edit_row(ledger, 0, drop="out_upstream_calls")
    assert _prove(arm, trial, unrecorded)[1] == [
        f"{PROMPT}/toolu_1: row lacks out_upstream_calls: {LACKS}"
    ]
    # A refused live query sent nothing upstream, and its row records no answer.
    refused = {PROMPT: [dataclasses.replace(unrecorded[PROMPT][0], success=False)]}
    assert _prove(arm, trial, refused)[:2] == (True, [])


@pytest.mark.parametrize(("refused", "trials", "interpretable"), [(1, 20, True), (2, 39, False)])
def test_a_guard_that_refused_over_five_percent_of_trials_is_not_interpretable(
    refused: int, trials: int, interpretable: bool
) -> None:
    sent = CallTrace(
        PROMPT, "toolu_1", "loom_search", "search.query", "direct", 0, 1, 1, False, True
    )
    held = dataclasses.replace(sent, forwarded=False, is_error=True, guard_refused=True)
    records = [
        _trial("b_fanout", [held if n < refused else sent], prompt_id=f"rs:i{n}:b_fanout:1")
        for n in range(trials)
    ]
    rows = {
        t.prompt_id: [
            LedgerRow("", "r", t.prompt_id, "toolu_1", "search.query", CORPUS, True, "", 0.0, {})
        ]
        for t in records[refused:]
    }
    lever = prove_lever("b_fanout", cohort=COHORT, trials=records, ledger=rows)
    assert lever.guard_refused_share == refused / trials
    assert lever.interpretable is interpretable and lever.failures == ()
    proof = rs.prove_arm(COHORT, "b_fanout", records, rows)
    assert proof.proved and proof.interpretable is interpretable
    # A call the guard answered is no refused write.
    assert proof.counted_apart["writes_refused"] == 0


def test_the_decision_fields_arm_is_proved_where_a_decision_hit_lost_its_fields() -> None:
    trial, ledger = _run_calls("b_decision_fields", [SEARCH, PRECEDENTS], _decisions)
    proved, failures, proof = _prove("b_decision_fields", trial, ledger)
    assert (proved, failures, proof.interpretable, proof.notes) == (True, [], True, ())
    assert [c.fields_removed for c in trial.calls] == [len(PEOPLE), len(PEOPLE)]


def test_the_decision_fields_arm_with_no_field_to_remove_is_not_measured() -> None:
    trial, ledger = _run_calls("b_decision_fields", [SEARCH])
    lever = prove_lever("b_decision_fields", cohort=COHORT, trials=[trial], ledger=ledger)
    assert lever.failures == () and not lever.interpretable
    assert lever.notes == (NO_DECISION_FIELDS,)


def test_a_trial_the_judge_failed_on_is_still_proved() -> None:
    trial, ledger = _run_calls("b_rank", [SEARCH])
    judged = dataclasses.replace(trial, broken="judge_failure")
    proof = rs.prove_arm(COHORT, "b_rank", [judged], _edit_row(ledger, 0, drop="search_mode"))
    assert not proof.proved and proof.broken == {"item-1": "judge_failure"}


def test_a_rows_upstream_calls_count_what_each_live_query_sent_upstream() -> None:
    trial, ledger = _run_calls("b_rank", [LIVE, SEARCH])
    rows = _edit_row(ledger, 0, out_calls="3", out_upstream_calls="2")[PROMPT]
    item = rs.Item("item-1", COHORT.cohort, "single_fact", "Who owns the export job?")
    loop = LoopResult("", [], [], 1, False, 0, [])
    row = rs.build_row(
        rs.Trial(item, trial, loop, rs.ArmSetup("", [], [], "", "", "")),
        COHORT,
        rows,
        parts={},
        exact_definitions=False,
        label="",
    )
    assert row.upstream_calls == 2


# ---------------------------------------------------------------- a paid run


class Served(World):
    """The fake world whose bench server answers as `_answer` does: a search with one
    document hit, that document page by page, a live query with one table call."""

    def served(self, params: dict[str, Any]) -> dict[str, Any]:
        return _answer(str(params["name"]), op_of({"params": params})[1] or {})


def _projected(world: World) -> Callable[[list[dict[str, Any]]], list[dict[str, Any]]]:
    """The fake ledger's rows with the op and the args the server's row of the call
    holds (`_row`)."""

    def edit(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for row in rows:
            params = world.mcp_calls[int(row["request_id"].removeprefix("req-"))]
            row["operation"], row["args"] = _row(params, world.served(params))
        return rows

    return edit


ARMS = "b,b_rank,b_table,b_evidence,b_snippet,b_fanout"


@pytest.mark.usefixtures("env")
def test_a_paid_run_proves_each_ablation_arm_and_prove_finds_the_same(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    inputs = _plan(tmp_path, "--arms", ARMS)
    plan = load_plan(inputs / "plan.json")
    assert all(c.fanout_listing_sha256 and c.fanout_tools_sha256 for c in plan.cohorts)
    world = Served()
    ledger = Ledger(world)
    ledger.edit = _projected(world)
    capsys.readouterr()
    out = tmp_path / "run"
    assert _run(inputs, out, world, ledger, "--paid") == 0
    printed = capsys.readouterr().out
    for arm in ARMS.split(","):
        assert f"proof coding_agent/{arm}: passed" in printed
    assert f"coding_agent/b_rank: {NO_VECTOR_LEGS}" in printed
    assert "coding_agent/b_fanout: the guard refused 0.0% of trials" in printed
    # Every Loom call of an arm carried its switch.
    sent = [op_of({"params": p})[1] for p in world.mcp_calls]
    assert sum(a.get("search_mode") == "lexical" for a in sent) == sum(
        c.units for c in plan.cohorts
    )
    # The snippet arm read the search's document hit whole, as page reads of its own.
    snippet = [
        t for t in read_jsonl(out / RUN_FILES["trials"], TrialRecord) if t.arm == "b_snippet"
    ]
    assert snippet and all(
        any(c.expanded for c in t.calls) and any(c.caller == "runner" for c in t.calls)
        for t in snippet
    )
    proofs = (out / RUN_FILES["proofs"]).read_bytes()
    assert rs.main(["prove", "--run", str(out)]) == 0
    assert (out / RUN_FILES["proofs"]).read_bytes() == proofs


def test_prove_refuses_a_folder_it_cannot_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert rs.main(["prove", "--run", str(tmp_path)]) == 2
    assert capsys.readouterr().err.startswith(f"prove: {tmp_path}: plan.json:")


def test_prove_refuses_a_folder_whose_trials_name_a_cohort_the_plan_lacks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    inputs = _plan(tmp_path, "--arms", "b,b_rank")
    out = tmp_path / "run"
    out.mkdir()
    (out / RUN_FILES["plan"]).write_bytes((inputs / "plan.json").read_bytes())
    write_jsonl(out / RUN_FILES["trials"], [_trial("b_rank", [], cohort="elsewhere")])
    write_jsonl(out / RUN_FILES["ledger"], [])
    capsys.readouterr()
    assert rs.main(["prove", "--run", str(out)]) == 2
    assert capsys.readouterr().err == f"prove: {out}: plan.json has no cohort elsewhere\n"


@pytest.mark.parametrize(("tool_calls", "capped"), [(10, False), (0, True)])
def test_prove_bounds_the_ledger_read_by_the_limits_its_plan_records(
    tmp_path: Path, tool_calls: int, capped: bool
) -> None:
    inputs = _plan(tmp_path, "--arms", "b,b_rank")
    plan = json.loads((inputs / "plan.json").read_text())
    plan["limits"]["tool_calls"] = tool_calls
    out = tmp_path / "run"
    out.mkdir()
    (out / RUN_FILES["plan"]).write_text(json.dumps(plan))
    trial, ledger = _run_calls("b_rank", [SEARCH])
    write_jsonl(out / RUN_FILES["trials"], [trial])
    write_jsonl(out / RUN_FILES["ledger"], ledger[PROMPT])
    rs.main(["prove", "--run", str(out)])
    proof = load_proofs(out / RUN_FILES["proofs"])[COHORT.cohort, "b_rank"]
    assert ("more ledger rows than calls" in proof.failures) is capped

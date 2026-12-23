"""A read's ledger row counts the items its reply carried (`out_served_n`): the transports
fit the reply to its budget (`reply_budget.fit_answer`), which notes the lists it held
less of, and the ledger counts those of the handler's answer the reply held. A cut reply
counts what it kept, each page that continues it counts its own slice, an MCP
`code.search` reply counts the places it lists, which the transport cuts before the fit,
and an MCP `search.query` reply counts the hits of every section it carries."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.domain.units import estimate_json_tokens
from server.core import request_work
from server.core.read_envelope import ReplyBudget, bind_budget
from server.memory.api.models_crud import MemoryListInput
from server.observability import ledger
from server.observability.event_args import SEARCH_QUERY_SERVED_LISTS
from server.observability.events import AgentEvent
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates, mcp_call, mcp_outcome, post_rows
from server.transport.code_lean import lean_code
from server.transport.reply_budget import HTTP_MEASURE, Fitted, fit_answer

IDENTITY = {"org": "acme", "namespace": "team", "agent": "a", "user_id": "-", "session_id": "-"}
ENTRIES = 200
CHARS = 6_000


class _Emitter:
    def __init__(self) -> None:
        self.events: list[AgentEvent] = []

    def emit(self, event: AgentEvent) -> None:
        self.events.append(event)


@pytest.fixture
def emitter(monkeypatch: pytest.MonkeyPatch) -> _Emitter:
    em = _Emitter()
    monkeypatch.setattr(ledger, "get_emitter", lambda: em)
    return em


def _answer() -> dict[str, Any]:
    entries = [{"memory_key": f"k{i:03d}", "value": "v" * 80} for i in range(ENTRIES)]
    return {"entries": entries, "truncated": False, "total": ENTRIES}


async def _call(
    emitter: _Emitter, arguments: dict[str, Any], answer: dict[str, Any] | None = None
) -> tuple[Fitted, AgentEvent]:
    """One `memory.list` call as a transport serves it: its reply fitted under `CHARS`, then
    its ledger row, in the call's own work bag."""
    op = OPERATIONS_BY_NAME["memory.list"]
    asked = MemoryListInput(**arguments)
    answer = answer if answer is not None else _answer()
    with request_work.bind(request_work.RequestWork()), bind_budget(ReplyBudget(CHARS, "call")):
        fitted = await fit_answer(
            op, answer, dict(answer), input_obj=asked, auth=None, measure=HTTP_MEASURE
        )
        ledger.emit_agent_event(
            op_name=op.name,
            identity=IDENTITY,
            request_id=f"r{len(emitter.events)}",
            latency_ms=3,
            success=True,
            error_code="",
            raw_args=arguments,
            result=answer,
        )
    return fitted, emitter.events[-1]


async def test_a_cut_reply_counts_the_items_it_kept_and_each_page_its_slice(
    emitter: _Emitter,
) -> None:
    first, row = await _call(emitter, {"org": "acme", "namespace": "team", "agent": "a"})
    kept = len(first.payload["entries"])
    assert 0 < kept < ENTRIES and first.kept == {"entries": (0, kept, ENTRIES)}
    assert row.args["out_served_n"] == str(kept)
    # `out_hits` still counts the handler's answer, as the assistant's label reads it.
    assert row.args["out_hits"] == str(ENTRIES)
    served, pages = kept, 1
    arguments = first.payload["cut"]["next"]["arguments"]
    while True:
        page, row = await _call(emitter, arguments)
        start, end, held = page.kept["entries"]
        assert (start, held) == (served, ENTRIES)
        assert [e["memory_key"] for e in page.payload["entries"]] == [
            f"k{i:03d}" for i in range(start, end)
        ]
        assert row.args["out_served_n"] == str(end - start)
        served, pages = end, pages + 1
        if "cut" not in page.payload:
            break
        arguments = page.payload["cut"]["next"]["arguments"]
    # Every item counted once across the pages.
    assert served == ENTRIES and pages > 2
    counts = [int(event.args["out_served_n"]) for event in emitter.events]
    assert sum(counts) == ENTRIES


async def test_a_reply_that_holds_the_whole_answer_counts_all_of_it(emitter: _Emitter) -> None:
    op = OPERATIONS_BY_NAME["memory.list"]
    arguments = {"org": "acme", "namespace": "team", "agent": "a"}
    answer = {"entries": [{"memory_key": "a"}, {"memory_key": "b"}], "truncated": False}
    with request_work.bind(request_work.RequestWork()), bind_budget(ReplyBudget(CHARS, "call")):
        fitted = await fit_answer(
            op,
            answer,
            dict(answer),
            input_obj=MemoryListInput(**arguments),
            auth=None,
            measure=HTTP_MEASURE,
        )
        # A row of another op in the same request reads no kept list of this one.
        assert request_work.reply_kept("memory.search") == {}
        ledger.emit_agent_event(
            op_name=op.name,
            identity=IDENTITY,
            request_id="whole",
            latency_ms=3,
            success=True,
            error_code="",
            raw_args=arguments,
            result=answer,
        )
    assert fitted.kept == {}
    assert emitter.events[-1].args["out_served_n"] == "2"


async def test_every_page_of_a_clipped_item_counts_the_part_it_carries(
    emitter: _Emitter,
) -> None:
    # An entry too long for one page is clipped across pages: each page counts every entry
    # it carries any of, so a page that holds only the rest of it (`reply_item_offset`)
    # counts 1, never 0, though the receipts' `kept` leaves that entry out.
    entries = [
        {"memory_key": "big", "value": "b" * 15_000},
        {"memory_key": "k1", "value": "v" * 80},
        {"memory_key": "k2", "value": "v" * 80},
    ]
    answer = {"entries": entries, "truncated": False, "total": 3}
    arguments: dict[str, Any] = {"org": "acme", "namespace": "team", "agent": "a"}
    rests = 0
    for _ in range(20):
        page, row = await _call(emitter, arguments, answer)
        assert row.args["out_served_n"] == str(len(page.payload["entries"])) != "0"
        if arguments.get("reply_item_offset"):
            rests += 1
            # A page that carries the whole list holds no span of it in `carried`.
            first, end, held = page.kept["entries"]
            part, part_end, _ = page.carried.get("entries", (0, held, held))
            assert (part, part_end, held) == (first - 1, end, 3)
        if "cut" not in page.payload:
            break
        arguments = page.payload["cut"]["next"]["arguments"]
    assert rests >= 2


def _code_unit(i: int) -> dict[str, Any]:
    return {
        "unit_id": f"id-{i}",
        "path": f"dir/{'x' * 400}/m{i}.py",
        "start_line": 1,
        "end_line": 2,
        "symbol": f"pkg.m{i}::f",
        "kind": "function",
        "body": "def f():\n    return 1\n",
        "elided": False,
        "tier": "treesitter",
        "score": 0.03,
        "namespace": "code-acme",
    }


async def _mcp_code_search(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch, chars: int | None
) -> tuple[dict[str, Any], AgentEvent]:
    """An MCP `code.search` whose handler returned ten hits, answered by the transport's
    success path within a places budget of four, then its success row, in the call's
    own work bag; under a reply budget of `chars` when given."""

    async def no_rows(op: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(post_rows, "post_handler_rows", no_rows)
    answer = {
        "results": [_code_unit(i) for i in range(10)],
        "route": "hybrid",
        "has_more": False,
        "abstain": False,
    }
    unlimited = {"query": "zebra quokka", "top_k": 10, "token_budget": 0}
    places = lean_code("code.search", answer, unlimited)["results"]
    arguments = {**unlimited, "token_budget": estimate_json_tokens(places[:4])}
    op = OPERATIONS_BY_NAME["code.search"]
    target = gates.authz_target(op, org="acme", namespace="code-acme", auth=None)
    call = mcp_call._AdmittedCall(
        1,
        op,
        op.input_model(**arguments),
        arguments,
        None,
        "req-1",
        "",
        "code-acme",
        "acme",
        target,
    )
    budget = ReplyBudget(chars, "call") if chars is not None else ReplyBudget()
    with request_work.bind(request_work.RequestWork()), bind_budget(budget):
        reply = await mcp_outcome._success_response(call, answer, 0, (None, None), None)
        mcp_outcome._emit_success(op, arguments, 0, "req-1", answer)
    return reply["result"]["structuredContent"], emitter.events[-1]


async def test_an_mcp_code_search_counts_the_places_its_reply_lists(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent, row = await _mcp_code_search(emitter, monkeypatch, None)
    assert len(sent["results"]) == 4 and sent["has_more"] is True
    assert row.args["out_served_n"] == "4"
    assert row.args["out_hits"] == "10"


async def test_the_fit_narrows_the_places_an_mcp_code_search_cut_first(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent, row = await _mcp_code_search(emitter, monkeypatch, 2_000)
    assert "cut" in sent and 0 < len(sent["results"]) < 4
    assert row.args["out_served_n"] == str(len(sent["results"]))
    # A fit that holds every place keeps the places cut.
    sent, row = await _mcp_code_search(emitter, monkeypatch, 20_000)
    assert "cut" not in sent and len(sent["results"]) == 4
    assert row.args["out_served_n"] == "4"


def test_a_span_the_fit_gives_of_a_list_cut_first_counts_within_that_cut() -> None:
    with request_work.bind(request_work.RequestWork()):
        request_work.note_reply_kept("code.search", {"results": (0, 4, 10)})
        request_work.narrow_reply_kept("code.search", {"results": (1, 3, 4), "other": (0, 1, 2)})
        assert request_work.reply_kept("code.search") == {
            "results": (1, 3, 10),
            "other": (0, 1, 2),
        }
        # A fit that held all of it leaves the first cut as it was.
        request_work.note_reply_kept("code.search", {"results": (0, 4, 10)})
        request_work.narrow_reply_kept("code.search", {})
        assert request_work.reply_kept("code.search") == {"results": (0, 4, 10)}


async def _mcp_search_query(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch, chars: int | None
) -> tuple[dict[str, Any], AgentEvent]:
    """An MCP `search.query` of three memory hits and two knowledge hits whose section
    abstained, answered by the transport's search path under a reply budget of `chars`
    when given, then its success row, in the call's own work bag."""

    async def no_rows(op: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(post_rows, "post_handler_rows", no_rows)
    memory = [{"memory_key": f"m{i}", "namespace": "team", "value": "v" * 600} for i in range(3)]
    docs = [
        {
            "ref": f"doc:{i}",
            "source_uri": f"handbook/{i}.md",
            "namespace": "team",
            "content": "p" * 600,
        }
        for i in range(2)
    ]
    answer = {
        "memory": {"results": memory, "abstain": False},
        "knowledge": {"results": docs, "abstain": True},
        "profile": {},
        "conversations": {},
    }
    arguments = {"org": "acme", "namespace": "team", "query": "q"}
    op = OPERATIONS_BY_NAME["search.query"]
    target = gates.authz_target(op, org="acme", namespace="team", auth=None)
    call = mcp_call._AdmittedCall(
        1,
        op,
        op.input_model(**arguments),
        dict(arguments),
        None,
        "req-1",
        "",
        "team",
        "acme",
        target,
    )
    budget = ReplyBudget(chars, "call") if chars is not None else ReplyBudget()
    with request_work.bind(request_work.RequestWork()), bind_budget(budget):
        dumped = SimpleNamespace(model_dump=lambda: copy.deepcopy(answer))
        reply = await mcp_outcome._search_answer(call, dumped)  # type: ignore[arg-type]
        mcp_outcome._emit_success(op, arguments, 0, "req-1", answer)
    return reply["structuredContent"], emitter.events[-1]


async def test_an_mcp_search_query_counts_the_hits_its_reply_carries(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent, row = await _mcp_search_query(emitter, monkeypatch, None)
    assert [len(sent[name]["results"]) for name in ("memory", "knowledge")] == [3, 2]
    # The abstaining section's hits are served; `out_section_hits` leaves them out.
    assert (row.args["out_served_n"], row.args["out_section_hits"]) == ("5", "3")
    sent, row = await _mcp_search_query(emitter, monkeypatch, 3_000)
    carried = [len(sent[name].get("results") or []) for name in ("memory", "knowledge")]
    assert "cut" in sent and sum(carried) < 5
    assert row.args["out_served_n"] == str(sum(carried))


def test_a_search_query_counts_every_list_its_reply_shape_cuts() -> None:
    shape = OPERATIONS_BY_NAME["search.query"].reply_shape
    assert shape is not None
    assert set(shape.paths) <= set(SEARCH_QUERY_SERVED_LISTS)

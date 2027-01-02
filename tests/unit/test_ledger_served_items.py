"""A read's ledger row counts the items its reply carried (`out_served_n`): the transports
fit the reply to its budget (`reply_budget.fit_answer`), which notes the lists it held
less of, and the ledger counts those of the handler's answer the reply held. A cut reply
counts what it kept, and each page that continues it counts its own slice. An MCP
`code.search` reply counts the places it lists and an assistant connection's
`namespace.worklist` reply the rows it keeps; the transport cuts both before the fit.
An MCP `search.query` reply counts the hits of every section it carries, an HTTP
`knowledge.search` reply counts its live sources' hits and an HTTP `memory.search` reply
the hits of the namespaces its caller took up. Every list of a counted op's answer is
counted or left out with a reason (`SERVED_LISTS`, `UNSERVED_LISTS`)."""

from __future__ import annotations

import copy
from types import SimpleNamespace, UnionType
from typing import Annotated, Any, Union, get_args, get_origin, get_type_hints

import pytest
from pydantic import BaseModel
from typing_extensions import is_typeddict

from server.code.domain.units import estimate_json_tokens
from server.core import request_work
from server.core.read_envelope import ReplyBudget, bind_budget
from server.memory.api.models_crud import MemoryListInput
from server.memory.api.models_loom_search import SearchOutput
from server.observability import ledger
from server.observability.event_args import SERVED_LISTS, UNSERVED_LISTS
from server.observability.events import AgentEvent
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates, http, mcp_call, mcp_outcome, post_rows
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


async def test_a_cut_worklist_counts_the_rows_its_reply_carried(emitter: _Emitter) -> None:
    from server.identity.api.models_worklist import NamespaceWorklistInput

    op = OPERATIONS_BY_NAME["namespace.worklist"]
    arguments = {"org": "acme", "namespace": "team", "kinds": ["stale"]}
    items = [{"memory_key": f"k{i:02d}", "kind": "stale", "value": "v" * 120} for i in range(30)]
    entries = [{"kind": "upstream_changed", "upstream_key": "u"}]
    kinds = [{"kind": "stale", "total": 30}, {"kind": "upstream_changed", "total": 1}]
    answer = {"kinds": kinds, "items": items, "entries": entries, "served_recorded": False}
    with request_work.bind(request_work.RequestWork()), bind_budget(ReplyBudget(2_000, "call")):
        fitted = await fit_answer(
            op,
            answer,
            copy.deepcopy(answer),
            input_obj=NamespaceWorklistInput(**arguments),
            auth=None,
            measure=HTTP_MEASURE,
        )
        ledger.emit_agent_event(
            op_name=op.name,
            identity=IDENTITY,
            request_id="worklist",
            latency_ms=3,
            success=True,
            error_code="",
            raw_args=arguments,
            result=answer,
        )
    carried = len(fitted.payload["items"])
    assert "cut" in fitted.payload and 0 < carried < 30
    # The rows the reply carried, its one other entry among them; the kinds count none.
    row = emitter.events[-1]
    assert row.args["out_served_n"] == str(carried + len(fitted.payload["entries"]))
    assert row.args["out_hits"] == "2"


async def _mcp_assistant_worklist(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch, chars: int | None
) -> tuple[dict[str, Any], AgentEvent]:
    """A `namespace.worklist` of 40 rows on an assistant connection, answered by the
    transport's success path, which cuts the rows to the tool result bound
    (`lean_results.fit_worklist`) before the fit, then its success row, in the call's own
    work bag; under a reply budget of `chars` when given."""
    from server.observability.assistant_call import set_assistant_call
    from server.settings import settings

    async def no_rows(op: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(post_rows, "post_handler_rows", no_rows)
    monkeypatch.setattr(settings, "assistant_max_tool_result_chars", 6_000)
    items = [{"memory_key": f"k{i:02d}", "kind": "stale", "value": "v" * 200} for i in range(40)]
    answer = {
        "org": "acme",
        "namespace": "team",
        "kinds": [{"kind": "stale", "total": 40}],
        "items": items,
        "entries": [],
        "served_recorded": False,
    }
    arguments = {"org": "acme", "namespace": "team", "kinds": ["stale"]}
    op = OPERATIONS_BY_NAME["namespace.worklist"]
    target = gates.authz_target(op, org="acme", namespace="team", auth=None)
    call = mcp_call._AdmittedCall(
        1, op, op.input_model(**arguments), arguments, None, "req-1", "", "team", "acme", target
    )
    budget = ReplyBudget(chars, "call") if chars is not None else ReplyBudget()
    set_assistant_call(True)
    try:
        with request_work.bind(request_work.RequestWork()), bind_budget(budget):
            reply = await mcp_outcome._success_response(call, answer, 0, (None, None), None)
            mcp_outcome._emit_success(op, arguments, 0, "req-1", answer)
    finally:
        set_assistant_call(False)
    return reply["result"]["structuredContent"], emitter.events[-1]


async def test_an_assistant_worklist_counts_the_rows_its_reply_carries(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent, row = await _mcp_assistant_worklist(emitter, monkeypatch, None)
    carried = len(sent["items"])
    # The tool result bound dropped rows from the end; the row counts those sent.
    assert 0 < carried < 40 and sent["kinds"][0]["truncated"] is True
    assert row.args["out_served_n"] == str(carried)
    # A reply budget under the bound cuts further, and the fit narrows what was noted.
    sent, row = await _mcp_assistant_worklist(emitter, monkeypatch, 2_500)
    assert "cut" in sent and 0 < len(sent["items"]) < carried
    assert row.args["out_served_n"] == str(len(sent["items"]))


async def test_an_assistant_worklists_receipts_follow_the_rows_its_reply_carries(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read receipts are handed the rows of the answer's 40 the reply carries: those the
    tool result bound left, narrowed by a reply budget's cut. Fails when the transport
    reads what the lean shape shortened before the assistant fit notes its cut."""
    handed: list[dict[str, tuple[int, int, int]] | None] = []

    async def flush_deferred(_payload: Any, *, dropped: Any = (), kept: Any = None) -> None:
        handed.append(kept)

    monkeypatch.setattr(mcp_outcome.read_receipts, "flush_deferred", flush_deferred)
    sent, _ = await _mcp_assistant_worklist(emitter, monkeypatch, None)
    carried = len(sent["items"])
    assert 0 < carried < 40 and handed == [{"items": (0, carried, 40)}]
    sent, _ = await _mcp_assistant_worklist(emitter, monkeypatch, 2_500)
    assert 0 < len(sent["items"]) < carried
    assert handed[-1] == {"items": (0, len(sent["items"]), 40)}


async def test_the_items_a_cut_reply_carried_are_read_by_its_own_op_alone() -> None:
    op = OPERATIONS_BY_NAME["memory.list"]
    arguments = {"org": "acme", "namespace": "team", "agent": "a"}
    answer = _answer()
    with request_work.bind(request_work.RequestWork()), bind_budget(ReplyBudget(CHARS, "call")):
        fitted = await fit_answer(
            op,
            answer,
            dict(answer),
            input_obj=MemoryListInput(**arguments),
            auth=None,
            measure=HTTP_MEASURE,
        )
        kept = len(fitted.payload["entries"])
        assert 0 < kept < ENTRIES
        # The fit noted the span of `entries` the reply carried (`Fitted.carried`) for the
        # row of `memory.list`; a row of another op in the same request reads none of it.
        assert request_work.reply_carried("memory.list") == {"entries": (0, kept, ENTRIES)}
        assert request_work.reply_carried("memory.search") == {}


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
        request_work.note_reply_carried("code.search", {"results": (0, 4, 10)})
        request_work.narrow_reply_carried("code.search", {"results": (1, 3, 4), "other": (0, 1, 2)})
        assert request_work.reply_carried("code.search") == {
            "results": (1, 3, 10),
            "other": (0, 1, 2),
        }
        # A fit that held all of it leaves the first cut as it was.
        request_work.note_reply_carried("code.search", {"results": (0, 4, 10)})
        request_work.narrow_reply_carried("code.search", {})
        assert request_work.reply_carried("code.search") == {"results": (0, 4, 10)}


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


async def _http_finish(
    emitter: _Emitter,
    monkeypatch: pytest.MonkeyPatch,
    op_name: str,
    arguments: dict[str, Any],
    answer: dict[str, Any],
    chars: int | None,
) -> tuple[dict[str, Any], AgentEvent]:
    """An HTTP call of `op_name` whose handler answered `answer`, finished by the transport
    (`_finish_success`) under a reply budget of `chars` when given, in the call's own work
    bag."""
    from server.observability import metrics

    async def no_rows(op: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(http, "post_handler_rows", no_rows)
    monkeypatch.setattr(metrics, "record_search_quality", lambda *a, **kw: None)
    op = OPERATIONS_BY_NAME[op_name]
    call = http._HttpCall(
        request_id="r", raw_body=dict(arguments), identity={"org": "acme", "namespace": "team"}
    )
    budget = ReplyBudget(chars, "call") if chars is not None else ReplyBudget()
    with request_work.bind(request_work.RequestWork()), bind_budget(budget):
        body = await http._finish_success(
            op, call, op.input_model(**arguments), answer, 0, (None, None)
        )
    return body, emitter.events[-1]


async def _http_knowledge_search(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch, chars: int | None
) -> tuple[dict[str, Any], AgentEvent]:
    """An HTTP `knowledge.search` over an empty index whose asker's live sources answered
    eight hits."""
    live = [
        {
            "id": f"l{i}",
            "title": f"Page {i}",
            "url": f"https://example.com/{i}",
            "content": "c" * 150,
            "source": {"namespace": "team", "name": "drive"},
        }
        for i in range(8)
    ]
    answer = {"results": [], "embedding_model": "m", "live": {"results": live}}
    arguments = {"org": "acme", "namespace": "team", "query": "plan"}
    return await _http_finish(emitter, monkeypatch, "knowledge.search", arguments, answer, chars)


async def test_an_http_knowledge_search_counts_its_live_sources_hits(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch
) -> None:
    body, row = await _http_knowledge_search(emitter, monkeypatch, None)
    assert len(body["live"]["results"]) == 8
    # No index hit: `out_hits` reads 0, and the reply carried the eight live hits.
    assert (row.args["out_hits"], row.args["out_served_n"]) == ("0", "8")
    body, row = await _http_knowledge_search(emitter, monkeypatch, 1_500)
    carried = len(body["live"]["results"])
    assert "cut" in body and 0 < carried < 8
    assert row.args["out_served_n"] == str(carried)


async def test_an_http_memory_search_counts_the_hits_of_the_namespaces_taken_up(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch
) -> None:
    hits = [
        {"memory_key": f"k{i}", "value": "v", "namespace": "other", "author": "b"} for i in range(3)
    ]
    answer = {"results": [], "taken_up_results": hits, "embedding_model": "m"}
    arguments = {
        "org": "acme",
        "namespace": "team",
        "query": "plan",
        "namespace_scope": "taken_up",
    }
    body, row = await _http_finish(emitter, monkeypatch, "memory.search", arguments, answer, None)
    # The home namespace answered nothing; the reply carried the taken-up hits.
    assert (body["results"], len(body["taken_up_results"])) == ([], 3)
    assert row.args["out_served_n"] == "3"


def test_a_chain_counts_each_node_once_with_links_and_suggestions(emitter: _Emitter) -> None:
    ledger.emit_agent_event(
        op_name="memory.chain",
        identity=IDENTITY,
        request_id="chain",
        latency_ms=3,
        success=True,
        error_code="",
        raw_args={"org": "acme", "namespace": "team", "agent": "a", "memory_key": "first"},
        result={
            "nodes": [{"memory_key": "first"}, {"memory_key": "second"}],
            "edges": [{"from_key": "first", "to_key": "second"}],
            "suggested": [{"sentence": "Review the link."}],
        },
    )
    (event,) = emitter.events
    assert event.args["out_served_n"] == "2"


def test_a_decision_history_counts_the_versions_it_carried_beside_its_rows(
    emitter: _Emitter,
) -> None:
    """A `memory.history` row counts a decision's versions with its rows, and of a reply
    cut to its budget the versions and rows it kept."""
    rows = [{"version_text": str(100 - i), "value": "v"} for i in range(3)]
    answer = {"rows": rows, "decision_versions": [{"version_id": "a"}, {"version_id": "b"}]}
    arguments = {"org": "acme", "namespace": "team", "agent": "a", "memory_key": "decision:k"}

    def emit() -> str:
        ledger.emit_agent_event(
            op_name="memory.history",
            identity=IDENTITY,
            request_id=f"r{len(emitter.events)}",
            latency_ms=3,
            success=True,
            error_code="",
            raw_args=arguments,
            result=answer,
        )
        return emitter.events[-1].args["out_served_n"]

    with request_work.bind(request_work.RequestWork()):
        assert emit() == "5"
    with request_work.bind(request_work.RequestWork()):
        kept = {"decision_versions": (0, 1, 2), "rows": (0, 0, 3)}
        request_work.note_reply_carried("memory.history", kept)
        assert emit() == "1"


def _unwrapped(hint: Any) -> list[Any]:
    """The types `hint` allows, without `Annotated` and `None`."""
    while get_origin(hint) is Annotated:
        hint = get_args(hint)[0]
    if get_origin(hint) in (Union, UnionType):
        return [t for arg in get_args(hint) if arg is not type(None) for t in _unwrapped(arg)]
    return [hint]


def _fields(model: Any) -> dict[str, Any]:
    """The fields of `model`, a pydantic model or a typed dict, with their types."""
    if isinstance(model, type) and issubclass(model, BaseModel):
        return {name: f.annotation for name, f in model.model_fields.items()}
    return get_type_hints(model, include_extras=True)


def _list_fields(model: Any) -> set[str]:
    """The fields of `model` that hold a list."""
    return {
        name
        for name, hint in _fields(model).items()
        if any(get_origin(t) is list for t in _unwrapped(hint))
    }


def _section_lists(model: Any, section: str) -> set[str]:
    """The lists of the `section` field of `model`, as the types declare them: its model or
    typed dict; for a search answer's memory and knowledge sections, which dump the plane's
    answer, that answer's model too; for its profile and tracker sections, which its model
    types as bare objects, the typed dicts their builders return; and for its conversations,
    the conversation search's answer `_conversations_section` dumps with its hits under
    `results`."""
    from server.knowledge.api.models_conversations import ConversationSearchOutput
    from server.knowledge.api.models_knowledge import KnowledgeSearchOutput
    from server.memory.api.models_search import MemorySearchOutput
    from server.memory.app.loom_search.fanout import ProfileSection
    from server.memory.app.loom_search.tracker_leg import TrackerSection

    if model is SearchOutput and section == "conversations":
        return (_list_fields(ConversationSearchOutput) - {"hits", "coverage"}) | {"results"}
    if model is SearchOutput and section in ("profile", "tracker"):
        return _list_fields(ProfileSection if section == "profile" else TrackerSection)
    (typed,) = [
        t
        for t in _unwrapped(_fields(model)[section])
        if is_typeddict(t) or (isinstance(t, type) and issubclass(t, BaseModel))
    ]
    dumped = {"memory": MemorySearchOutput, "knowledge": KnowledgeSearchOutput}
    plane = dumped.get(section) if model is SearchOutput else None
    return _list_fields(typed) | (_list_fields(plane) if plane is not None else set())


def _answer_lists(op_name: str) -> set[str]:
    """Every list an answer of `op_name` holds: the lists of its output model, and those of
    each section a list `SERVED_LISTS` counts for it is in."""
    model = OPERATIONS_BY_NAME[op_name].output_model
    sections = {path.split(".")[0] for path in SERVED_LISTS[op_name] if "." in path}
    return _list_fields(model) | {
        f"{section}.{key}" for section in sections for key in _section_lists(model, section)
    }


def test_every_list_a_reply_holds_is_counted_or_left_out_with_a_reason() -> None:
    assert set(UNSERVED_LISTS) <= set(SERVED_LISTS)
    for op_name, served in SERVED_LISTS.items():
        reasons = UNSERVED_LISTS.get(op_name, {})
        assert all(reasons.values()), op_name
        named = set(served) | set(reasons)
        held = _answer_lists(op_name)
        assert held - named == set(), op_name
        # Nothing is counted or left out that the answer does not hold, and none both.
        assert named - held == set(), op_name
        assert set(served) & set(reasons) == set(), op_name
        # The lists a reply budget cuts are lists of the answer.
        shape = OPERATIONS_BY_NAME[op_name].reply_shape
        cut = set(shape.paths) if shape is not None and shape.kind != "self" else set()
        assert cut <= held, op_name

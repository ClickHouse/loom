"""A read's ledger row counts the items its reply carried (`out_served_n`): the transports
fit the reply to its budget (`reply_budget.fit_answer`), which notes the lists it held
less of, and the ledger counts those of the handler's answer the reply held. A cut reply
counts what it kept, each page that continues it counts its own slice, an MCP
`code.search` reply counts the places it lists, which the transport cuts before the fit,
an MCP `search.query` reply counts the hits of every section it carries, and an HTTP
`knowledge.search` reply counts its live sources' hits."""

from __future__ import annotations

import copy
from types import SimpleNamespace, UnionType
from typing import Annotated, Any, Union, get_args, get_origin, get_type_hints

import pytest

from server.code.domain.units import estimate_json_tokens
from server.core import request_work
from server.core.read_envelope import ReplyBudget, bind_budget
from server.memory.api.models_crud import MemoryListInput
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
        assert request_work.reply_carried("memory.search") == {}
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


async def _http_knowledge_search(
    emitter: _Emitter, monkeypatch: pytest.MonkeyPatch, chars: int | None
) -> tuple[dict[str, Any], AgentEvent]:
    """An HTTP `knowledge.search` over an empty index whose asker's live sources answered
    eight hits, finished by the transport (`_finish_success`) under a reply budget of
    `chars` when given, in the call's own work bag."""
    from server.observability import metrics

    async def no_rows(op: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(http, "post_handler_rows", no_rows)
    monkeypatch.setattr(metrics, "record_search_quality", lambda *a, **kw: None)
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
    op = OPERATIONS_BY_NAME["knowledge.search"]
    call = http._HttpCall(
        request_id="r", raw_body=dict(arguments), identity={"org": "acme", "namespace": "team"}
    )
    budget = ReplyBudget(chars, "call") if chars is not None else ReplyBudget()
    with request_work.bind(request_work.RequestWork()), bind_budget(budget):
        body = await http._finish_success(
            op, call, op.input_model(**arguments), answer, 0, (None, None)
        )
    return body, emitter.events[-1]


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


def _list_fields(model: Any) -> set[str]:
    """The fields of `model`, a pydantic model or a typed dict, that hold a list."""
    from pydantic import BaseModel

    def is_list(hint: Any) -> bool:
        while get_origin(hint) is Annotated:
            hint = get_args(hint)[0]
        if get_origin(hint) in (Union, UnionType):
            return any(is_list(arg) for arg in get_args(hint) if arg is not type(None))
        return get_origin(hint) is list

    if isinstance(model, type) and issubclass(model, BaseModel):
        return {name for name, f in model.model_fields.items() if is_list(f.annotation)}
    return {
        name for name, hint in get_type_hints(model, include_extras=True).items() if is_list(hint)
    }


def _section_lists() -> dict[str, set[str]]:
    """Every list of the sections of `search.query`'s and `knowledge.search`'s answers, as
    their models declare them, or as their builders write an untyped section."""
    from server.knowledge.api.models_live_search import KnowledgeLiveResults
    from server.memory.api.models_loom_search import (
        CatalogSearchSection,
        LiveSearchResults,
        SearchSection,
    )
    from server.memory.app.loom_search.tracker_leg import lean_tracker_section

    record = {"title": "t", "id": "1"}
    tracker = lean_tracker_section(
        {"items": [record], "closest": [record], "nearest": [record], "namespaces": ["ns"]},
        {"signals": ["s"]},
    )
    conversations = OPERATIONS_BY_NAME["conversation.search"].output_model
    sections = {
        "memory": _list_fields(SearchSection),
        "knowledge": _list_fields(SearchSection),
        "catalog": _list_fields(CatalogSearchSection),
        "live": _list_fields(LiveSearchResults),
        # The conversation search's dump with its hits under `results` alone.
        "conversations": (_list_fields(conversations) - {"hits"}) | {"results"},
        # The profile section holds its matching sections under `results` alone.
        "profile": {"results"},
        "tracker": {key for key, value in tracker.items() if isinstance(value, list)},
    }
    return {
        "search.query": {f"{name}.{key}" for name, keys in sections.items() for key in keys},
        "knowledge.search": {f"live.{key}" for key in _list_fields(KnowledgeLiveResults)},
    }


def test_every_list_a_reply_holds_is_counted_or_left_out_with_a_reason() -> None:
    reasons = {op: dict(paths) for op, paths in UNSERVED_LISTS.items()}
    assert all(reason for paths in reasons.values() for reason in paths.values())
    for op_name, served in SERVED_LISTS.items():
        shape = OPERATIONS_BY_NAME[op_name].reply_shape
        cut = set(shape.paths) if shape is not None and shape.kind != "self" else set()
        assert cut - set(served) - set(reasons.get(op_name, {})) == set(), op_name
    for op_name, lists in _section_lists().items():
        named = set(SERVED_LISTS[op_name]) | set(reasons.get(op_name, {}))
        assert lists - named == set(), op_name
    # Nothing is counted that no section of a sectioned search holds.
    assert set(SERVED_LISTS["search.query"]) <= _section_lists()["search.query"]

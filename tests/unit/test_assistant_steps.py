"""An answer's steps: a phase and a one-line label per tool call and per host step, built
from catalogue source names, document titles and fixed words, never from the model's text
or a result's body; a SQL query's step also carries the statement it ran, never its rows."""

from __future__ import annotations

import json
from typing import Any, get_args

import pytest
from starlette.responses import JSONResponse, Response

from server.assistant.domain.steps import (
    _CORPUS_WORDS,
    FAILED_LABEL,
    HOST_LABEL,
    LABEL_BY_OP,
    LABEL_MAX,
    PHASE_BY_OP,
    Step,
    declaration_step,
    host_step,
    step_of,
)
from server.insights.domain.doc_sets import statement_of
from server.memory.api.models_loom_search import SectionName
from server.observability import metrics
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import MCP_ASSISTANT_OPS
from server.settings import settings
from tests.unit._assistant_script import Turn, run_answer


def _label(op: str, arguments: dict[str, Any], result: dict[str, Any] | None = None) -> str:
    return step_of(op, arguments, result, ok=True, origin="model_tool", duration_ms=3).label


def test_every_assistant_op_has_a_phase_and_fixed_words() -> None:
    # An op added to the toolset fails here until it gets both.
    assert PHASE_BY_OP.keys() == MCP_ASSISTANT_OPS
    assert LABEL_BY_OP.keys() == MCP_ASSISTANT_OPS
    assert set(FAILED_LABEL) >= set(PHASE_BY_OP.values())


def test_every_fixed_label_fits_one_line() -> None:
    labels = [*LABEL_BY_OP.values(), *FAILED_LABEL.values(), *HOST_LABEL.values()]
    assert all(0 < len(label) <= LABEL_MAX for label in labels)


def test_a_search_of_named_sources_names_them() -> None:
    step = step_of(
        "knowledge.search",
        {"query": "x", "sources": ["Issues", "Wiki"]},
        {"results": []},
        ok=True,
        origin="model_tool",
        duration_ms=12,
    )
    assert step == Step(
        "knowledge.search", True, "model_tool", 12, "searching", "Searching Issues, Wiki"
    )


def test_a_search_of_no_source_and_a_page_of_hits_say_their_fixed_words() -> None:
    assert _label("knowledge.search", {"query": "x", "sources": []}) == "Searching documents"
    assert _label("knowledge.search", {"query": "x"}) == "Searching documents"
    # A page runs no search and resolves no source: what it carries is no catalogue name.
    paged = {"page": "p-1", "sources": ["anything the model wrote"]}
    assert _label("knowledge.search", paged) == "Searching documents"
    # Only a search's served `sources` name anything.
    assert _label("memory.search", {"query": "x", "sources": ["Wiki"]}) == "Searching memories"


def test_a_search_of_memory_and_documents_names_its_sources_as_a_document_search() -> None:
    step = step_of(
        "search.query",
        {"query": "x", "sources": ["Wiki"]},
        {"memory": {"results": []}, "knowledge": {"results": []}},
        ok=True,
        origin="host_context",
        duration_ms=7,
    )
    assert (step.phase, step.label) == ("searching", "Searching Wiki")
    assert _label("search.query", {"query": "x"}) == "Searching documents"
    assert _label("search.query", {"page": "p-1", "sources": ["Wiki"]}) == "Searching documents"


def test_a_search_that_leaves_the_documents_out_names_the_corpora_it_searched() -> None:
    """It reads no source, so it names none, and is never labelled a document search."""
    memory = {"query": "deploy freeze", "sections": ["memory"], "sources": ["Wiki"]}
    assert _label("search.query", memory) == "Searching memories"
    sections = ["tracker", "memory", "tracker", 7]
    assert _label("search.query", {"query": "x", "sections": sections}) == (
        "Searching trackers, memories"
    )
    both = {"query": "x", "sections": ["memory", "knowledge"], "sources": ["Wiki"]}
    assert _label("search.query", both) == "Searching Wiki"
    # A page serves the search that named it, whatever its sections say.
    page = {"page": "p-1", "sections": ["memory"]}
    assert _label("search.query", page) == "Searching documents"
    # Every corpus but the documents has its words.
    assert set(_CORPUS_WORDS) == set(get_args(SectionName)) - {"knowledge"}


def test_repeated_names_show_once_in_order() -> None:
    sources = ["Wiki", "Issues", "Wiki", "", 7, "  Issues "]
    assert _label("knowledge.search", {"sources": sources}) == "Searching Wiki, Issues"


def test_names_past_one_line_are_counted() -> None:
    sources = [f"Engineering handbook {i:02}" for i in range(10)]
    label = _label("knowledge.search", {"sources": sources})
    assert label == "Searching Engineering handbook 00, Engineering handbook 01 and 8 more"
    assert len(label) <= LABEL_MAX


def test_the_last_name_shows_where_it_fits_in_place_of_its_count() -> None:
    first, last = "A" * 60, "B" * 8
    # "and 1 more" is longer than the last name it stands for.
    assert _label("knowledge.search", {"sources": [first, last]}) == f"Searching {first}, {last}"


def test_a_first_name_too_long_to_fit_alone_is_cut() -> None:
    label = _label("knowledge.search", {"sources": ["N" * 200, "Wiki"]})
    assert label == "Searching " + "N" * (LABEL_MAX - 22) + "… and 1 more"
    assert len(label) == LABEL_MAX
    alone = _label("knowledge.search", {"sources": ["N" * 200]})
    assert alone == "Searching " + "N" * (LABEL_MAX - 11) + "…"
    # A cut that ends on a space leaves it out.
    spaced = _label("knowledge.search", {"sources": ["ab " * 100]})
    assert spaced == "Searching " + "ab " * 22 + "ab…"


def test_a_read_names_the_title_it_returned() -> None:
    read = {"found": True, "title": "Release checklist", "content": "body"}
    assert _label("knowledge.get", {"source_uri": "doc://1"}, read) == "Reading Release checklist"
    long = _label("knowledge.get", {}, {"title": "T" * 200})
    assert long == "Reading " + "T" * (LABEL_MAX - 9) + "…"
    for unnamed in ({"found": False}, {"title": " \n"}, {"title": 7}, None):
        assert _label("knowledge.get", {"source_uri": "doc://1"}, unnamed) == "Reading a document"


def test_a_title_is_cleaned_to_one_line_of_printable_text() -> None:
    read = {"title": "Release\nchecklist\t\x00v2\u200b\x1b  final\r\n"}
    assert _label("knowledge.get", {}, read) == "Reading Release checklist v2 final"


def test_a_live_request_names_the_operations_its_calls_ran() -> None:
    def ran(*titles: object) -> dict[str, Any]:
        return {
            "calls": [
                {"op": f"acme-handbook/tickets/{i}", "title": t} for i, t in enumerate(titles)
            ]
        }

    assert _label("live.query", {}, ran("Ticket status")) == "Running Ticket status"
    assert _label("live.query", {}, ran("Ticket status", "Open incidents", "Ticket status")) == (
        "Running Ticket status, Open incidents"
    )
    # A call that carries no title, or none that reads, names none of them.
    for untitled in (ran("Ticket status", None), ran(" \n"), ran(), {"calls": "x"}):
        assert _label("live.query", {}, untitled) == "Running a live operation"
    failed = step_of("live.query", {}, ran("Ticket status"), ok=False, origin="o", duration_ms=0)
    assert failed.label == "A live query failed"


def test_a_failed_call_says_its_phase_and_nothing_it_asked_for() -> None:
    step = step_of(
        "knowledge.search",
        {"sources": ["Issues"]},
        None,
        ok=False,
        origin="host_context",
        duration_ms=5,
    )
    assert step == Step(
        "knowledge.search", False, "host_context", 5, "searching", "A search failed"
    )
    failed = step_of("knowledge.get", {}, {"title": "Runbook"}, ok=False, origin="o", duration_ms=0)
    assert failed.label == "A read failed"
    assert step_of("insights.query", {}, None, ok=False, origin="o", duration_ms=0).label == (
        "A count failed"
    )


def test_the_host_and_a_declaration_take_fixed_steps() -> None:
    assert host_step("answering") == Step("", True, "host", 0, "answering", "Writing the answer")
    assert host_step("wrapping_up").label == "Wrapping up"
    assert declaration_step("loom_chart", ok=True, duration_ms=3) == Step(
        "loom_chart", True, "model_tool", 3, "charting", "Drawing a chart"
    )
    assert declaration_step("loom_chart", ok=False, duration_ms=3).label == "A chart was dropped"


def test_an_op_outside_the_toolset_has_no_step() -> None:
    with pytest.raises(KeyError):
        step_of("memory.set", {}, {}, ok=True, origin="model_tool", duration_ms=0)


COUNT = "SELECT (SELECT count() FROM docs_x), (SELECT count() FROM docs_y)"
SETS = {"x": {"contains": "out of memory"}, "y": {"tags": ["incident"], "query": "slow"}}
STATEMENT = statement_of(COUNT, SETS)


def test_a_sql_query_step_carries_the_statement_its_result_returned() -> None:
    result = {"statement": STATEMENT, "rows": [[4]], "sql_digest": "sha256:aa/9"}
    step = step_of(
        "insights.query",
        {"sql": COUNT, "doc_sets": SETS},
        result,
        ok=True,
        origin="model_tool",
        duration_ms=7,
    )
    assert step == Step(
        "insights.query", True, "model_tool", 7, "counting", "Running a SQL query", STATEMENT
    )
    # One comment line per set, in name order, then the SQL.
    lines = step.statement.split("\n") if step.statement else []
    assert [line.split(":")[0] for line in lines[:2]] == ["-- doc_set x", "-- doc_set y"]
    assert lines[2:] == [COUNT]


def test_a_sql_query_with_no_set_shows_the_sql_it_sent() -> None:
    # The op returns no statement for a call with no set: the statement is the SQL.
    sql = "SELECT count() FROM memory"
    step = step_of(
        "insights.query", {"sql": sql}, {"rows": [[4]]}, ok=True, origin="o", duration_ms=0
    )
    assert step.statement == sql


def test_a_facet_query_step_carries_the_statement_its_plan_ran() -> None:
    plan = {
        "datasets": [{"alias": "d", "kind": "facets", "fields": ["priority"]}],
        "aggregates": [{"fn": "count", "name": "n"}],
    }
    ran = "SELECT count() AS n FROM facets_d"
    result = {"rows": [[6]], "receipt": {"sql": ran, "plan": plan, "params": {}}}
    step = step_of("knowledge.query", plan, result, ok=True, origin="model_tool", duration_ms=4)
    assert step == Step(
        "knowledge.query", True, "model_tool", 4, "counting", "Counting documents", ran
    )
    # A result without a readable statement steps without one, and a failed plan with
    # its phase's words.
    assert step_of("knowledge.query", plan, {"rows": []}, ok=True, origin="o", duration_ms=0) == (
        Step("knowledge.query", True, "o", 0, "counting", "Counting documents")
    )
    failed = step_of("knowledge.query", plan, None, ok=False, origin="o", duration_ms=0)
    assert (failed.label, failed.statement) == ("A count failed", None)


def test_no_other_step_and_no_failed_or_refused_query_carries_a_statement() -> None:
    assert (
        step_of(
            "knowledge.search",
            {"query": "x"},
            {"statement": "x"},
            ok=True,
            origin="o",
            duration_ms=0,
        ).statement
        is None
    )
    # A failed call, and one refused for a reply past its budget, which the answer loop
    # steps as failed: neither ran a statement.
    refused = {"error": {"code": "VALIDATION_FAILED", "message": "too long"}}
    for result in (None, refused):
        step = step_of(
            "insights.query",
            {"sql": COUNT, "doc_sets": SETS},
            result,
            ok=False,
            origin="o",
            duration_ms=0,
        )
        assert step.statement is None
    assert host_step("answering").statement is None


SENTINEL = "SENTINEL-7f3a"


def test_no_label_names_what_a_call_asked_for() -> None:
    # The model's own words, including `contains` and `pattern`, which no op of the
    # assistant's roster takes yet: no op's label reads any of them.
    asked = {
        "query": SENTINEL,
        "contains": SENTINEL,
        "pattern": SENTINEL,
        "tags": [SENTINEL],
        "uri_prefix": [SENTINEL],
    }
    assert not [op for op in PHASE_BY_OP if SENTINEL in _label(op, asked)]


def _sentinel_reads(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
    """Results whose every body field holds the sentinel, beside a title."""
    if name == "loom_fetch":
        return {
            "found": True,
            "source_uri": "doc://checklist",
            "title": "Release checklist",
            "content": SENTINEL,
            "excerpt": SENTINEL,
            "body": SENTINEL,
        }
    hit = {"source_uri": "doc://checklist", "content": SENTINEL, "snippet": SENTINEL}
    return {"results": [hit]}


def _steps_of(events: list[Any]) -> list[list[dict[str, Any]]]:
    return [
        e["steps"]
        for e in events
        if isinstance(e, dict) and e.get("object") in ("loom.step", "loom.citations")
    ]


def test_no_step_holds_model_or_result_text(monkeypatch: pytest.MonkeyPatch) -> None:
    search = {
        "query": SENTINEL,
        "sources": ["Issues", "Wiki"],
        "tags": [SENTINEL],
        "uri_prefix": [f"{SENTINEL}/"],
    }
    turns = [
        Turn(
            calls=[
                ("loom_knowledge_search", search),
                ("loom_fetch", {"source_uri": f"doc://{SENTINEL}"}),
            ]
        ),
        f"The checklist says {SENTINEL}.",
    ]
    answer, events = run_answer(
        monkeypatch,
        f"What does {SENTINEL} say?",
        turns=turns,
        tools_answer=_sentinel_reads,
        progress=True,
    )
    assert SENTINEL in "".join(answer.text)
    sent = _steps_of(events)
    assert sent, events
    serialised = json.dumps(sent)
    assert SENTINEL not in serialised
    labels = [s["label"] for s in sent[-1]]
    assert "Searching Issues, Wiki" in labels
    assert "Reading Release checklist" in labels


def _refused_read(name: str, _arguments: dict[str, Any]) -> dict[str, Any] | Response:
    """A read refused as past its reply budget, which the model can correct, as the MCP
    transport classes it; any other call finds nothing."""
    if name != "loom_fetch":
        return {"results": []}
    result = {
        "content": [{"type": "text", "text": "Retry with a larger reply_chars."}],
        "isError": True,
        "structuredContent": {
            "code": "VALIDATION_FAILED",
            "reason": "reply_budget_too_small",
            "category": "input",
        },
    }
    return JSONResponse({"jsonrpc": "2.0", "id": 1, "result": result})


def test_a_refusal_the_model_acts_on_is_a_failed_step(monkeypatch: pytest.MonkeyPatch) -> None:
    turns = [Turn(calls=[("loom_fetch", {"source_uri": "doc://checklist"})]), "It was too long."]
    answer, _ = run_answer(
        monkeypatch, "What does the checklist say?", turns=turns, tools_answer=_refused_read
    )
    assert answer.state is not None
    [read] = [s for s in answer.state.steps if s.op == "knowledge.get"]
    assert (read.ok, read.phase, read.label) == (False, "reading", "A read failed")
    assert all(s.ok for s in answer.state.steps if s.op != "knowledge.get")


def _text_of(event: Any) -> str:
    if not isinstance(event, dict):
        return ""
    return "".join((c.get("delta") or {}).get("content") or "" for c in event.get("choices", []))


def test_blank_text_before_tool_calls_leaves_the_answering_step_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A turn that goes on to call tools may stream blank text first: the answering step
    waits for the first text that is not blank, after every call's step."""
    calls = [("loom_knowledge_search", {"query": "freeze", "sources": ["Wiki"]})]
    turns = [Turn(text="\n", calls=calls), "On Fridays."]
    answer, events = run_answer(monkeypatch, "When do deploys freeze?", turns=turns, progress=True)
    assert "".join(answer.text) == "\nOn Fridays."
    first = next(i for i, e in enumerate(events) if _text_of(e).strip())
    assert events[first - 1]["object"] == "loom.step"
    labels = [s["label"] for s in events[first - 1]["steps"]]
    assert labels[-2:] == ["Searching Wiki", "Writing the answer"]
    assert labels.count("Writing the answer") == 1


def test_a_sql_query_step_shows_its_statement_and_none_of_its_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(type(settings), "ch_users_per_statement", lambda _: True)
    query = OPERATIONS_BY_NAME["insights.query"].mcp_tool_name

    def reads(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
        if name != query:
            return {"results": []}
        return {
            "columns": [{"name": "label", "type": "String"}],
            "rows": [[SENTINEL]],
            "row_count": 1,
            "sql_digest": "sha256:aa/9",
            "statement": STATEMENT,
            "doc_sets": [{"name": "x", "documents": 4}, {"name": "y", "documents": 2}],
        }

    _, events = run_answer(
        monkeypatch,
        "How many incidents mention out of memory?",
        turns=[Turn(calls=[(query, {"sql": COUNT, "doc_sets": SETS})]), "Four."],
        tools_answer=reads,
        progress=True,
    )
    sent = _steps_of(events)
    assert sent and SENTINEL not in json.dumps(sent)
    (ran,) = [s for s in sent[-1] if s["op"] == "insights.query"]
    assert ran["statement"] == STATEMENT
    # Only the query's step carries the field.
    assert all("statement" not in s for s in sent[-1] if s["op"] != "insights.query")


class _Recorder:
    def __init__(self) -> None:
        self.values: list[float] = []

    def record(self, value: float, attributes: dict[str, Any] | None = None) -> None:
        assert attributes is None
        self.values.append(value)


@pytest.mark.parametrize("progress", [True, False])
def test_the_first_step_of_a_streamed_answer_is_timed_once(
    monkeypatch: pytest.MonkeyPatch, progress: bool
) -> None:
    recorder = _Recorder()
    monkeypatch.setattr(metrics, "_assistant_first_step", recorder)
    run_answer(monkeypatch, "When do deploys freeze?", turns=["On Fridays."], progress=progress)
    # A whole answer sends no step to wait for.
    assert len(recorder.values) == (1 if progress else 0)
    assert all(value >= 0 for value in recorder.values)


def test_the_first_step_metric_never_fails_its_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metrics, "_assistant_first_step", None)
    metrics.record_assistant_first_step(5)

    class Broken:
        def record(self, *_: Any, **__: Any) -> None:
            raise RuntimeError("exporter down")

    monkeypatch.setattr(metrics, "_assistant_first_step", Broken())
    metrics.record_assistant_first_step(5)

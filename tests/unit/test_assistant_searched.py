"""Every answer, an abstention included, reports what its searches covered: `searched`,
the distinct filters of its searches with "all sources" for one that names no source,
and `coverage`, the union of its reads' coverage blocks. Both ride the stream's
`loom.citations`, the whole chat response and `assistant.ask`, and the answer's ledger
row, the op's and the chat route's alike, carries their counts and leg states, never a
source's name. A document search offers the model its filters, and a search repeats
another only with the same query and filters."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from starlette.responses import JSONResponse, Response

from server.assistant.api.models import AssistantAskInput
from server.assistant.app import ask, ledger_facts, routes, runtime, tools
from server.assistant.domain.searched import (
    ALL_SOURCES,
    coverage_union,
    search_filters,
    searched,
)
from server.code.domain.index.repo_documents import ADDRESS_ROOT
from server.core import request_work
from server.core.errors import AssistantUpstreamError, unknown_source
from server.core.read_envelope import (
    Coverage,
    CoverageNotes,
    LegCoverage,
    SourceCoverage,
    SourceNote,
    present_coverage,
)
from server.knowledge.domain.card_tags import REPO_PREFIX
from server.knowledge.domain.source_fields import REPO_FILE_KIND
from server.llm import agent as model
from server.observability.event_args import coverage_columns, request_work_columns
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import ASSISTANT_OP_INPUTS
from tests.unit._assistant_script import (
    ScriptedModel,
    Turn,
    run_answer,
    tool_call,
    unlabelled,
    whole_response,
)
from tests.unit.nesting_transports import wire
from tests.unit.test_assistant_authorization import HEADERS, NS, ORG, ROUTE, _caller
from tests.unit.test_assistant_authorization import client as client  # the fixture
from tests.unit.test_assistant_authorization import world as world  # the fixture

SEARCH = "loom_knowledge_search"
ABSTAIN = "Nothing stored in Loom answers this."


class _Receipt:
    def __init__(self, op: str, result: dict[str, Any] | None = None, **arguments: Any) -> None:
        self.op, self.result = op, result or {}
        self.arguments = {"query": "q", **arguments}


def _block(*legs: LegCoverage, **parts: Any) -> dict[str, Any]:
    empty = not any(leg.hits for leg in legs)
    cov = present_coverage(legs, empty=empty, view="summary", **parts)
    return cov.model_dump(mode="json")


def _search(coverage: dict[str, Any], op: str = "knowledge.search") -> _Receipt:
    return _Receipt(op, {"results": [], "coverage": coverage})


def _tools_answer(*, refuse: str = "") -> Any:
    """Each document search answers with a coverage block whose documents leg is searched,
    and a search naming `refuse` as a source is refused as an unknown source is."""

    def answer(name: str, arguments: dict[str, Any]) -> dict[str, Any] | Response:
        if refuse and refuse in (arguments.get("sources") or []):
            body = {
                "code": "VALIDATION_FAILED",
                "category": "input",
                "reason": "unknown_source",
                "message": unknown_source("sources", 0, ["team-wiki"]).message,
            }
            result = {"isError": True, "content": [], "structuredContent": body}
            return JSONResponse({"jsonrpc": "2.0", "id": 1, "result": result})
        leg = LegCoverage(leg="knowledge" if name == SEARCH else "memory", state="searched", hits=0)
        return {"results": [], "coverage": _block(leg)}

    return answer


def _citations(events: list[Any]) -> dict[str, Any]:
    (event,) = [e for e in events if isinstance(e, dict) and e.get("object") == "loom.citations"]
    return event


# ---- searched


def test_a_search_of_one_source_and_one_of_every_source_name_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An answer whose searches used source `a` and no source reports `a` and "all
    sources", on the stream, the whole chat response and `assistant.ask`."""
    turns = [
        Turn(calls=[(SEARCH, {"query": "q", "sources": ["a"]}), (SEARCH, {"query": "q"})]),
        ABSTAIN,
    ]
    _, events = run_answer(
        monkeypatch, "hi", turns=turns, progress=True, tools_answer=_tools_answer()
    )
    assert _citations(events)["searched"] == ["a", ALL_SOURCES]
    answer, _ = run_answer(monkeypatch, "hi", turns=turns, tools_answer=_tools_answer())
    assert json.loads(whole_response(answer).body)["searched"] == ["a", ALL_SOURCES]

    async def answered(*_: Any, **__: Any) -> runtime.Answer:
        return answer

    monkeypatch.setattr(runtime, "ask", answered)
    monkeypatch.setattr(ask.runtime, "caller", lambda *_: _caller())
    out = asyncio.run(
        ask.handle_assistant_ask(AssistantAskInput(org=ORG, namespace=NS, question="hi"))
    )
    assert out.searched == ["a", ALL_SOURCES]
    assert out.coverage == answer.coverage and out.coverage is not None


def test_an_abstention_reports_what_it_searched_and_its_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def partly(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
        leg = LegCoverage(leg="knowledge", state="partial", reason="fanout_limit", hits=0)
        return {"results": [], "coverage": _block(leg)}

    answer, events = run_answer(
        monkeypatch, "When do deploys freeze?", turns=[ABSTAIN], progress=True, tools_answer=partly
    )
    event = _citations(events)
    assert (event["support"], event["citations"]) == ("none", [])
    assert event["searched"] == [ALL_SOURCES]
    assert event["coverage"]["complete"] is False
    assert event["coverage"]["legs"] == [
        {"leg": "knowledge", "state": "partial", "reason": "fanout_limit", "hits": 0}
    ]
    assert answer.coverage is not None and not answer.coverage.complete


def test_each_filter_is_named_in_a_fixed_order() -> None:
    receipt = _Receipt(
        "knowledge.search",
        kinds=["wiki"],
        tags=["x"],
        uri_prefix=["docs/"],
        since="2026-01-01T00:00:00Z",
        date="created",
    )
    assert searched([receipt]) == [
        "all sources (kind wiki; tag x; under docs/; created since 2026-01-01)"
    ]


@pytest.mark.parametrize(
    ("window", "words"),
    [
        (
            {"since": "2026-01-01T00:00:00Z", "until": "2026-02-01T00:00:00Z"},
            "modified 2026-01-01 to 2026-02-01",
        ),
        ({"until": "2026-02-01T00:00:00Z"}, "modified until 2026-02-01"),
        # An instant is named by its UTC date.
        ({"since": "2026-01-01T02:00:00+05:00", "date": "modified"}, "modified since 2025-12-31"),
    ],
)
def test_a_window_is_named_by_its_dates_and_the_date_it_compares(
    window: dict[str, str], words: str
) -> None:
    receipt = _Receipt("knowledge.search", sources=["team-wiki", "handbook"], **window)
    assert searched([receipt]) == [f"handbook, team-wiki ({words})"]


def test_a_repeated_entry_is_named_once_and_only_searches_are_named() -> None:
    receipts = [
        _Receipt("knowledge.search", sources=["a"]),
        _Receipt("memory.search"),
        _Receipt("knowledge.get", source_uri="docs/a.md"),
        _Receipt("knowledge.search", sources=["a"], top_k=10),
        _Receipt("knowledge.grep", uri_prefix=["docs/"]),
        _Receipt("knowledge.search"),
    ]
    assert searched(receipts) == ["a", "all sources (under docs/)", ALL_SOURCES]
    assert searched([]) == []


def test_a_list_filter_is_named_by_its_distinct_values_in_order() -> None:
    receipts = [
        _Receipt("knowledge.search", sources=["b", "a", "a"], tags=["y", "x"]),
        _Receipt("knowledge.search", sources=["a", "b"], tags=["x", "y", ""]),
    ]
    assert searched(receipts) == ["a, b (tag x; tag y)"]


def test_a_path_prefix_is_named_as_the_search_strips_it() -> None:
    receipts = [
        _Receipt("knowledge.search", uri_prefix=[" docs/", "docs/ "]),
        _Receipt("knowledge.search", uri_prefix=["docs/"]),
    ]
    assert searched(receipts) == ["all sources (under docs/)"]
    assert search_filters("knowledge.search", {"uri_prefix": [" docs/"]}) == {
        "uri_prefix": ["docs/"]
    }


def test_a_search_is_named_by_the_filters_its_op_takes() -> None:
    receipt = _Receipt(
        "knowledge.grep", uri_prefix=["docs/"], kinds=["wiki"], since="2026-01-01T00:00:00Z"
    )
    assert searched([receipt]) == ["all sources (under docs/)"]


def test_a_window_bound_is_held_as_its_instant_in_utc() -> None:
    """Spellings of one instant select the same documents, so they hold one filter; a
    bound that reads as no instant is kept as sent, and the search refuses it."""
    spellings = ("2026-01-01T00:00:00Z", "2026-01-01T00:00:00+00:00", "2026-01-01T05:00:00+05:00")
    held = {search_filters("knowledge.search", {"since": s})["since"] for s in spellings}
    assert held == {"2026-01-01T00:00:00+00:00"}
    assert search_filters("knowledge.search", {"until": "soon"}) == {"until": "soon"}


def test_the_date_a_window_compares_is_a_filter_only_beside_a_window() -> None:
    """`date` selects nothing without `since` or `until`, and `modified` is the default."""
    since = "2026-01-01T00:00:00+00:00"
    assert search_filters("knowledge.search", {"since": since, "date": "created"}) == {
        "since": since,
        "date": "created",
    }
    for date in ("modified", "created"):
        assert search_filters("knowledge.search", {"date": date}) == {}
    assert search_filters("knowledge.search", {"since": since, "date": "modified"}) == {
        "since": since
    }
    assert searched([_Receipt("knowledge.search", date="created")]) == [ALL_SOURCES]


def test_a_search_that_leaves_the_documents_out_names_nothing() -> None:
    """A `search.query` whose `sections` leave `knowledge` out reads no source, so it is
    never reported as a search of every source; one that reads the documents is."""
    receipts = [
        _Receipt("search.query", sections=["memory"]),
        _Receipt("search.query", sections=["memory", "tracker"], sources=["a"]),
        _Receipt("search.query", sections=["knowledge", "memory"], sources=["a"]),
        _Receipt("search.query"),
    ]
    assert searched(receipts) == ["a", ALL_SOURCES]
    assert searched(receipts[:2]) == []


PAGE = "page/0123456789abcdef0123@5"


def test_a_page_of_a_search_names_nothing() -> None:
    """A page call runs no search and resolves no source: neither its own entry nor a
    filter it carries, which nothing checked, is named."""
    receipts = [
        _Receipt("knowledge.search", sources=["team-wiki"]),
        _Receipt("knowledge.search", page=PAGE),
        _Receipt("knowledge.search", page=PAGE, sources=["other-team-notes"], kinds=["chat"]),
        # A blank page runs the search its other arguments name.
        _Receipt("knowledge.search", page=" ", sources=["handbook"]),
    ]
    assert searched(receipts) == ["team-wiki", "handbook"]


def test_an_answer_that_reads_a_page_of_its_search_names_the_search_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page call the cut reply names, sent with a source of its own, adds no entry."""
    follow = {"page": PAGE, "query": "freeze"}
    leg = LegCoverage(leg="knowledge", state="searched", hits=1)
    cut = {
        "cut": {"reason": "reply_budget", "next": {"op": "knowledge.search", "arguments": follow}}
    }

    def cut_once(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"results": [], "coverage": _block(leg), **({} if "page" in arguments else cut)}

    turns = [
        Turn(calls=[(SEARCH, {"query": "freeze", "sources": ["team-wiki"]})]),
        Turn(calls=[(SEARCH, {**follow, "sources": ["other-team-notes"]})]),
        ABSTAIN,
    ]
    answer, events = run_answer(
        monkeypatch, "hi", turns=turns, progress=True, tools_answer=cut_once
    )
    event = _citations(events)
    assert event["searched"] == answer.searched == ["team-wiki"]
    assert "other-team-notes" not in json.dumps(event)


def test_a_source_the_search_refuses_is_never_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source the caller cannot read, another namespace's included, is refused by the
    search itself, as an unknown one is: the model reads the refusal, which names only
    readable sources, and neither the answer nor its ledger facts name or count that
    search."""
    turns = [Turn(calls=[(SEARCH, {"query": "q", "sources": ["other-team-notes"]})]), ABSTAIN]
    work = request_work.RequestWork()
    original = runtime.Ticket

    def ticket(*args: Any, **kwargs: Any) -> runtime.Ticket:
        return original(*args, **{**kwargs, "work": work})

    monkeypatch.setattr(runtime, "Ticket", ticket)
    answer, events = run_answer(
        monkeypatch,
        "When do deploys freeze?",
        turns=turns,
        progress=True,
        tools_answer=_tools_answer(refuse="other-team-notes"),
    )
    tool = [e for e in events if isinstance(e, dict) and e.get("object") == "loom.tool"]
    assert [e["outcome"] for e in tool] == ["recoverable"]
    assert events[-1] == "[DONE]"
    assert answer.searched == [ALL_SOURCES]
    assert "other-team-notes" not in json.dumps(events)
    assert work.answer_facts["searched_count"] == "1"


# ---- coverage


def test_a_leg_takes_the_entry_that_falls_furthest_short_of_a_whole_read() -> None:
    searched_leg = LegCoverage(leg="knowledge", state="searched", hits=2, ms=10)
    partial = LegCoverage(
        leg="knowledge", state="partial", reason="fanout_limit", hits=1, ms=30, namespaces=["b"]
    )
    union = coverage_union([_search(_block(searched_leg)), _search(_block(partial))])
    assert union is not None and not union.complete
    (leg,) = union.legs
    assert (leg.state, leg.reason, leg.hits, leg.ms, leg.namespaces) == (
        "partial",
        "fanout_limit",
        3,
        30,
        ["b"],
    )
    assert "Partly searched: documents (too many namespaces)." in union.summary


def _unread(reason: str, *names: str, more: int | None = None) -> LegCoverage:
    return LegCoverage(
        leg="knowledge",
        state="partial",
        reason=reason,
        hits=1,
        namespaces=[*names],
        namespaces_more=more,
    )


def test_a_legs_namespaces_are_those_its_reason_concerns() -> None:
    """A leg's namespaces name what its reason concerns: an entry of another state or
    reason keeps its names to itself, and entries of one state and reason join theirs,
    with the largest count of names a summary view cut."""
    timeout = LegCoverage(leg="knowledge", state="unavailable", reason="timeout")
    fanout = _search(_block(_unread("fanout_limit", "acme-archive", more=2)))
    for receipts in ([fanout, _search(_block(timeout))], [_search(_block(timeout)), fanout]):
        union = coverage_union(receipts)
        assert union is not None
        assert [(g.state, g.reason, g.namespaces, g.namespaces_more) for g in union.legs] == [
            ("unavailable", "timeout", None, None)
        ]
    ceiling = _search(_block(_unread("scope_ceiling", "acme-notes")))
    union = coverage_union([fanout, ceiling])
    assert union is not None
    assert [(g.reason, g.namespaces, g.namespaces_more) for g in union.legs] == [
        ("fanout_limit", ["acme-archive"], 2)
    ]
    more = _search(_block(_unread("fanout_limit", "acme-notes", more=3)))
    union = coverage_union([fanout, ceiling, more])
    assert union is not None
    assert [(g.reason, g.namespaces, g.namespaces_more) for g in union.legs] == [
        ("fanout_limit", ["acme-archive", "acme-notes"], 3)
    ]


def test_a_narrowed_skip_falls_short_of_nothing() -> None:
    skipped = LegCoverage(leg="conversations", state="skipped", reason="filtered_out")
    found = LegCoverage(leg="conversations", state="searched", hits=4)
    union = coverage_union([_search(_block(skipped)), _search(_block(found))])
    assert union is not None and union.complete
    assert [(leg.state, leg.reason, leg.hits) for leg in union.legs] == [("searched", None, 4)]


def test_a_leg_the_audience_kept_part_of_the_askers_reach_from_reads_so() -> None:
    """A leg the answer's audience cut a part of (`audience_legs`) reads partly searched
    for the audience where it was searched, skipped for it where no block holds it, and
    as it was where it fell further short; an answer for an audience names neither in
    its summary. Fails when the leg reads whole, or one cut alone yields no coverage."""
    live = LegCoverage(leg="live", state="searched", hits=2)
    union = coverage_union([_search(_block(live))], audience_legs=("live",), narrowed=True)
    assert union is not None and not union.complete
    assert [(g.leg, g.state, g.reason, g.hits) for g in union.legs] == [
        ("live", "partial", "audience", 2)
    ]
    assert "audience" not in union.summary
    alone = coverage_union([], audience_legs=("live",), narrowed=True)
    assert alone is not None
    assert [(g.leg, g.state, g.reason) for g in alone.legs] == [("live", "skipped", "audience")]
    failed = LegCoverage(leg="live", state="unavailable", reason="timeout")
    union = coverage_union([_search(_block(failed))], audience_legs=("live",))
    assert union is not None
    assert [(g.state, g.reason) for g in union.legs] == [("unavailable", "timeout")]
    assert coverage_union([]) is None


def test_a_source_behind_in_one_block_leaves_the_union_incomplete() -> None:
    leg = LegCoverage(leg="knowledge", state="searched", hits=1)
    current = SourceCoverage(name="team-wiki", kind="wiki", state="current", lag_bound_s=60)
    behind = SourceCoverage(name="team-wiki", kind="wiki", state="behind", lag_bound_s=600)
    blocks = [_block(leg, sources=[current]), _block(leg, sources=[behind])]
    union = coverage_union([_search(b) for b in blocks])
    assert union is not None and not union.complete
    assert [(s.name, s.state, s.lag_bound_s) for s in union.sources] == [
        ("team-wiki", "behind", 600)
    ]
    # The first block counted the source current without naming it, so the count stays.
    assert union.sources_current == 1


def test_sources_of_one_name_in_several_namespaces_stay_apart() -> None:
    """A source name is unique only in its namespace: one block's two `wiki` sources stay
    two entries, worst first, and another block's one `wiki` joins the worst of them."""
    leg = LegCoverage(leg="knowledge", state="searched", hits=1)
    behind = SourceCoverage(name="wiki", kind="wiki", state="behind", lag_bound_s=600)
    paused = SourceCoverage(name="wiki", kind="wiki", state="paused", lag_bound_s=60)
    both = _search(_block(leg, sources=[behind, paused]))
    union = coverage_union([both])
    assert union is not None and [s.state for s in union.sources] == ["paused", "behind"]
    later = SourceCoverage(name="wiki", kind="wiki", state="behind", lag_bound_s=900)
    union = coverage_union([both, _search(_block(leg, sources=[later]))])
    assert union is not None
    assert [(s.state, s.lag_bound_s) for s in union.sources] == [
        ("paused", 900),
        ("behind", 600),
    ]


def test_withheld_counts_take_the_largest_never_the_sum() -> None:
    leg = LegCoverage(leg="knowledge", state="searched", hits=1)
    blocks = [_block(leg, withheld={"stale_copy": 2}), _block(leg, withheld={"stale_copy": 3})]
    union = coverage_union([_search(b) for b in blocks])
    assert union is not None and union.withheld == {"stale_copy": 3}


def test_a_source_to_connect_is_noted_once() -> None:
    note = SourceNote(
        name="team-drive", namespace="acme-handbook", link="https://example.com/connect"
    )
    notes = CoverageNotes(sources=[("connect_to_read", note)])
    leg = LegCoverage(leg="knowledge", state="searched", hits=1)
    blocks = [_block(leg, notes=notes), _block(leg, notes=notes)]
    union = coverage_union([_search(b) for b in blocks])
    assert union is not None and union.connect_to_read == [note] and not union.complete


def test_the_counts_a_summary_view_keeps_for_names_carry_into_the_union() -> None:
    """Two searches that read one current source each count it in `sources_current`,
    which the union keeps; a count of names a block cut stays, and `delegation` stays
    only while every block holds the same one."""
    leg = LegCoverage(leg="knowledge", state="searched", hits=1)
    wiki = SourceCoverage(name="team-wiki", kind="wiki", state="current")
    current = Coverage.model_validate(_block(leg, sources=[wiki]))
    assert (current.sources, current.sources_current) == ([], 1)
    cut = current.model_copy(update={"sources_more": 4, "source_notes_more": 2})
    blocks = [current, cut.model_copy(update={"delegation": "acme-gateway"})]
    union = coverage_union([_search(b.model_dump(mode="json")) for b in blocks])
    assert union is not None
    assert (union.sources_current, union.sources_more, union.source_notes_more) == (1, 4, 2)
    assert union.delegation is None
    agreed = [b.model_copy(update={"delegation": "acme-gateway"}) for b in blocks]
    union = coverage_union([_search(b.model_dump(mode="json")) for b in agreed])
    assert union is not None and union.delegation == "acme-gateway"


def test_only_shared_coverage_blocks_of_the_present_are_joined() -> None:
    leg = LegCoverage(leg="memory", state="searched", hits=1)
    invalid = {"complete": "maybe", "legs": "none"}
    # knowledge.get's own `coverage` reports the document's extraction.
    extraction = {"complete": True, "pages": 3, "summary": "All 3 pages extracted."}
    past = Coverage(complete=True, summary="", clock="record").model_dump(mode="json")
    union = coverage_union(
        [
            _search(_block(leg), op="memory.search"),
            _search(invalid),
            _Receipt("knowledge.get", {"coverage": extraction}),
            _search(past),
        ]
    )
    assert union is not None and [leg.leg for leg in union.legs] == ["memory"]
    assert (
        coverage_union([_search(invalid), _Receipt("knowledge.get", {"coverage": extraction})])
        is None
    )
    assert coverage_union([]) is None


# ---- ledger


def test_a_work_bag_flattens_its_answer_facts_onto_the_row() -> None:
    work = request_work.RequestWork()
    assert not [k for k in request_work_columns(work) if k.startswith("out_searched")]
    work.answer_facts.update({"searched_count": "2"})
    work.answer_facts["not an identifier"] = "3"
    work.answer_facts["nested"] = {"a": 1}  # type: ignore[assignment]
    columns = request_work_columns(work)
    assert columns["out_searched_count"] == "2"
    assert "out_nested" not in columns and not [k for k in columns if " " in k]


def test_a_request_that_reports_nothing_records_no_fact() -> None:
    work = request_work.RequestWork()
    ledger_facts.record(work, None)
    assert work.answer_facts == {} and ledger_facts.facts(None) == {}
    ledger_facts.record(None, None, searched=[ALL_SOURCES])


def _legs(n: int, last: LegCoverage) -> Coverage:
    legs = [
        LegCoverage(leg=f"leg_{i:02d}_of_the_answer", state="searched", hits=1) for i in range(n)
    ]
    return Coverage(complete=False, legs=[*legs, last], summary="")


def test_the_coverage_legs_fact_keeps_the_search_rows_form() -> None:
    """The answer's `coverage_legs` is `coverage_columns`' own value, past the identifier
    bound: a block of a dozen legs keeps its last one, a longer block the search row's
    400-character cut with its `,+N` tail, and any longer fact is cut at 400."""
    live = LegCoverage(leg="live", state="rate_limited", reason="rate_limited")
    for coverage in (_legs(11, live), _legs(30, live)):
        expected = coverage_columns({"coverage": coverage.model_dump(mode="json")})
        work = request_work.RequestWork()
        ledger_facts.record(work, None, searched=["all sources"], coverage=coverage)
        columns = request_work_columns(work)
        assert columns["out_coverage_legs"] == expected["out_coverage_legs"]
        assert columns["out_coverage_complete"] == "false"
        assert len(columns["out_coverage_legs"]) > 200
    assert columns["out_coverage_legs"].rsplit(",", 1)[-1].startswith("+")
    assert len(columns["out_coverage_legs"]) <= 400
    work = request_work.RequestWork()
    work.answer_facts["long"] = "x" * 450
    long = request_work_columns(work)["out_long"]
    assert len(long) == 400 and long.endswith("…")


def test_the_twelve_leg_block_keeps_its_live_leg() -> None:
    live = LegCoverage(leg="live", state="rate_limited", reason="rate_limited")
    work = request_work.RequestWork()
    ledger_facts.record(work, None, searched=[], coverage=_legs(11, live))
    legs = request_work_columns(work)["out_coverage_legs"]
    assert legs.endswith("live=rate_limited:rate_limited") and len(legs) > 200


def _answering_model(monkeypatch: pytest.MonkeyPatch, turns: list[Turn | str]) -> None:
    scripted = ScriptedModel(turns)
    monkeypatch.setattr(model, "model_for", lambda *_: scripted)

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        answer = _tools_answer()(name, args)
        assert isinstance(answer, dict)
        return answer

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))


TWO_SEARCHES = [
    Turn(calls=[(SEARCH, {"query": "freeze", "sources": ["team-wiki"]})]),
    "Deploys freeze on Fridays.",
]


def test_the_op_row_carries_the_answer_facts(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """`POST /v1/assistant.ask` through the real router: the row the transport writes
    joins the work bag's facts to its projection of the answer, among them what it read,
    and neither part holds the source the answer's `searched` names."""
    _answering_model(monkeypatch, TWO_SEARCHES)
    op = OPERATIONS_BY_NAME["assistant.ask"]
    rows: list[Any] = []
    question = {"org": "o", "namespace": "n", "question": "When do deploys freeze?"}
    r = wire(monkeypatch, [op], rows).post(op, question)
    assert r.status_code == 200 and r.json()["searched"] == [ALL_SOURCES, "team-wiki"]
    (row,) = rows
    assert row.args["out_searched_count"] == "2"
    assert (
        row.args["out_namespaces_read"],
        row.args["out_namespaces_skipped"],
        row.args["out_audience"],
    ) == ("1", "0", "self")
    assert row.args["out_coverage_complete"] == "true"
    assert row.args["out_coverage_legs"] == "memory=searched,knowledge=searched"
    assert "out_coverage" not in row.args and "out_searched" not in row.args
    assert "team-wiki" not in json.dumps(row.args)


@pytest.mark.parametrize("stream", [True, False])
def test_the_chat_routes_row_carries_the_answer_facts(
    client: Any, monkeypatch: pytest.MonkeyPatch, stream: bool
) -> None:
    _answering_model(monkeypatch, TWO_SEARCHES)
    rows: list[dict[str, str]] = []
    monkeypatch.setattr(
        routes,
        "emit_agent_event",
        lambda **_: rows.append(request_work_columns(request_work.current())),
    )
    http, _ = client
    question = [{"role": "user", "content": "When do deploys freeze?"}]
    r = http.post(ROUTE, headers=HEADERS, json={"messages": question, "stream": stream})
    assert r.status_code == 200
    (columns,) = rows
    assert columns["out_searched_count"] == "2"
    assert (
        columns["out_namespaces_read"],
        columns["out_namespaces_skipped"],
        columns["out_audience"],
    ) == ("1", "0", "self")
    assert columns["out_coverage_complete"] == "true"
    assert columns["out_coverage_legs"] == "memory=searched,knowledge=searched"
    assert "team-wiki" not in json.dumps(columns)
    if not stream:
        assert r.json()["searched"] == [ALL_SOURCES, "team-wiki"]


def test_an_answer_that_ends_on_its_step_budget_still_counts_its_searches(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _answering_model(monkeypatch, [Turn(calls=[(SEARCH, {"query": "freeze"})])])
    monkeypatch.setattr(runtime.settings, "assistant_max_steps", 1)
    rows: list[dict[str, str]] = []
    monkeypatch.setattr(
        routes,
        "emit_agent_event",
        lambda **_: rows.append(request_work_columns(request_work.current())),
    )
    http, _ = client
    question = [{"role": "user", "content": "When do deploys freeze?"}]
    r = http.post(ROUTE, headers=HEADERS, json={"messages": question, "stream": True})
    assert '"reason": "step_budget"' in r.text
    (columns,) = rows
    assert columns["out_searched_count"] == "1"
    assert columns["out_coverage_legs"] == "memory=searched,knowledge=searched"


# ---- tools


def _descriptor(op_tool: str) -> dict[str, Any]:
    tool = tools.Tools("acme", "acme-handbook", "t", "r")
    name = tool.operations[op_tool].name
    (described,) = tool.descriptors({name})
    parameters: dict[str, Any] = described["function"]["parameters"]
    return parameters


def test_a_document_search_offers_exactly_its_row() -> None:
    (described,) = tools.Tools("acme", "acme-handbook", "t", "r").descriptors({"knowledge.search"})
    # The model learns where a name its source filter accepts comes from.
    assert "`synced_from.name`" in described["function"]["description"]
    offered = set(_descriptor(SEARCH)["properties"])
    assert offered == ASSISTANT_OP_INPUTS["knowledge.search"]
    assert {"sources", "tags", "uri_prefix", "since", "until", "date"} <= offered
    assert not {"sources", "tags", "since", "date"} & set(
        _descriptor("loom_memory_search")["properties"]
    )


def test_a_repository_file_is_narrowed_to_by_its_address_not_by_a_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repository's file names no source and no kind: its hit's `synced_from` is
    `repo:<id>` of kind `repo_file`, which no registered source has, so the description
    sends the model to the start of the file's address in `uri_prefix`, which the search
    runs."""
    (described,) = tools.Tools("acme", "acme-handbook", "t", "r").descriptors({"knowledge.search"})
    description = described["function"]["description"]
    for named in (f"`{REPO_FILE_KIND}`", f"`{REPO_PREFIX}<id>`", f"`{ADDRESS_ROOT}<id>:`"):
        assert named in description
    prefix = f"{ADDRESS_ROOT}abc123:"
    repo_file = {
        "source_uri": f"{prefix}docs/deploys.md",
        "section": "Freezes",
        "revision": 1,
        "synced_from": {"name": f"{REPO_PREFIX}abc123", "kind": REPO_FILE_KIND},
    }

    def found(name: str, _arguments: dict[str, Any]) -> dict[str, Any]:
        leg = LegCoverage(leg="knowledge" if name == SEARCH else "memory", state="searched")
        return {"results": [repo_file] if name == SEARCH else [], "coverage": _block(leg)}

    turns: list[Turn | str] = [
        Turn(calls=[(SEARCH, {"query": "deploy freeze"})]),
        Turn(calls=[(SEARCH, {"query": "deploy freeze", "uri_prefix": [prefix]})]),
        ABSTAIN,
    ]
    answer, events = run_answer(monkeypatch, "hi", turns=turns, progress=True, tools_answer=found)
    assert _citations(events)["searched"] == answer.searched
    assert answer.searched == [ALL_SOURCES, f"all sources (under {prefix})"]


def _calls(monkeypatch: pytest.MonkeyPatch) -> tuple[tools.Tools, list[dict[str, Any]]]:
    sent: list[dict[str, Any]] = []

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        sent.append(args)
        return {"results": []}

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
    return tools.Tools("acme", "acme-handbook", "t", "r"), sent


def test_a_search_input_outside_its_row_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    tool, sent = _calls(monkeypatch)
    call = {"query": "freeze", "lexical_weight": 0.5}
    with pytest.raises(AssistantUpstreamError, match="outside its bounded schema"):
        asyncio.run(tool_call(tool, SEARCH, call, origin="model_tool"))
    assert sent == []


def test_a_search_repeats_another_only_with_the_same_query_and_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool, sent = _calls(monkeypatch)

    async def scenario() -> None:
        await tool_call(
            tool, SEARCH, {"query": "Deploy  freeze"}, origin="host_context", call_id="c1"
        )
        one_source = {"query": "deploy freeze", "sources": ["team-wiki"]}
        await tool_call(tool, SEARCH, one_source, origin="model_tool", call_id="c2")
        # A filter sent empty or a date without a window searches the same again: the
        # model is pointed at the call that ran, and nothing is sent or counted.
        for again, first in (
            ({"query": "deploy freeze", "sources": []}, "c1"),
            ({"query": "deploy freeze", "date": "modified"}, "c1"),
            ({**one_source, "date": "created"}, "c2"),
        ):
            repeat = await tool_call(tool, SEARCH, again, origin="model_tool", call_id="c3")
            assert (repeat.outcome, repeat.result) == ("repeat", {"repeat_of": first})
        # Another top_k asks for more hits: it runs.
        await tool_call(tool, SEARCH, {**one_source, "top_k": 9}, origin="model_tool", call_id="c4")

    asyncio.run(scenario())
    assert [args.get("sources") for args in sent] == [None, ["team-wiki"], ["team-wiki"]]
    assert tool.calls_used == 3


def test_a_search_naming_the_same_sources_in_another_order_is_a_repeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool, sent = _calls(monkeypatch)

    async def scenario() -> None:
        await tool_call(
            tool, SEARCH, {"query": "freeze", "sources": ["a", "b"]}, origin="model_tool"
        )
        for again in (["b", "a"], ["a", "b", "a"]):
            repeat = await tool_call(
                tool, SEARCH, {"query": "freeze", "sources": again}, origin="model_tool"
            )
            assert repeat.outcome == "repeat"

    asyncio.run(scenario())
    assert len(sent) == 1


def test_a_window_bound_spelled_another_way_is_a_repeat(monkeypatch: pytest.MonkeyPatch) -> None:
    tool, sent = _calls(monkeypatch)

    async def scenario() -> None:
        call = {"query": "freeze", "since": "2026-01-01T00:00:00Z"}
        await tool_call(tool, SEARCH, call, origin="model_tool")
        again = {**call, "since": "2026-01-01T05:00:00+05:00"}
        assert (await tool_call(tool, SEARCH, again, origin="model_tool")).outcome == "repeat"

    asyncio.run(scenario())
    assert len(sent) == 1


def test_after_an_expired_page_its_filtered_search_runs_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page a filtered search's cut reply names carries none of its filters: its
    expiry still frees that search, so running it again, as the expiry asks, is no
    repeat, and its other searches stay completed."""
    follow = {"page": PAGE, "org": "acme", "namespace": "acme-handbook", "query": "freeze"}
    cut = {"results": [], "cut": {"reason": "reply_budget", "next": {"arguments": follow}}}
    said = "run the search again"
    expired = tools.Refusal({"abstain_code": "page_expired", "message": said}, said)
    answers = iter([cut, {"results": []}, expired, cut, {"results": []}])

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> tools.Reply:
        return next(answers)

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
    tool = tools.Tools("acme", "acme-handbook", "t", "r")
    filtered = {"query": "freeze", "sources": ["team-wiki"], "kinds": ["wiki"]}

    async def scenario() -> None:
        assert (await tool_call(tool, SEARCH, filtered, origin="model_tool")).result == cut
        await tool_call(tool, SEARCH, {"query": "freeze"}, origin="model_tool")
        page = await tool_call(tool, SEARCH, follow, origin="model_tool")
        assert page.result == {"error": {"code": "PAGE_EXPIRED", "message": said}}
        repeat = await tool_call(tool, SEARCH, {"query": "freeze"}, origin="model_tool")
        assert repeat.outcome == "repeat"
        assert (await tool_call(tool, SEARCH, filtered, origin="model_tool")).result == cut
        await tool_call(tool, SEARCH, follow, origin="model_tool")

    asyncio.run(scenario())


def test_a_page_repeats_only_the_same_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """A page serves the search whose reply named it, whatever else the call carries: the
    same page sent again with a source of its own is a repeat. A blank page runs the
    search its query and filters name, which a later call of them repeats."""
    follow = {"page": PAGE, "query": "freeze"}
    cut = {"results": [], "cut": {"reason": "reply_budget", "next": {"arguments": follow}}}
    answers = iter([cut, {"results": []}, {"results": []}])
    sent: list[dict[str, Any]] = []

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        sent.append(args)
        return next(answers)

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
    tool = tools.Tools("acme", "acme-handbook", "t", "r")
    handbook = {"query": "freeze", "sources": ["handbook"]}

    async def scenario() -> None:
        await tool_call(
            tool, SEARCH, {"query": "freeze", "sources": ["team-wiki"]}, origin="model_tool"
        )
        await tool_call(tool, SEARCH, follow, origin="model_tool")
        again = {**follow, "sources": ["handbook"]}
        assert (await tool_call(tool, SEARCH, again, origin="model_tool")).outcome == "repeat"
        await tool_call(tool, SEARCH, {**handbook, "page": " "}, origin="model_tool")
        assert (await tool_call(tool, SEARCH, handbook, origin="model_tool")).outcome == "repeat"

    asyncio.run(scenario())
    assert [args.get("page") for args in sent] == [None, PAGE, " "]

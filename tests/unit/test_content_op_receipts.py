"""Read receipts of the code reads, `knowledge.grep`, `memory.history` and `live.query`:
one row for each item an answer serves, at the revision the answer or its read holds."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_search import CodeSearchInput, CodeSearchOutput
from server.code.app import read_receipts as code_receipts
from server.knowledge.app import grep
from server.knowledge.store.document_grep import GrepKey, GrepRow
from server.live.api.models import LiveCallResult, LiveHandleRef
from server.live.app import query
from server.live.domain import jsonrows
from server.live.domain.model import ResultTable
from server.memory.app import after_write
from server.memory.app import read_receipts as rr
from server.memory.domain.read_receipts import (
    CODE_UNIT,
    DOCUMENT,
    MEMORY,
    Item,
    Noted,
    live_receipt_items,
    receipts,
    revision_of,
)
from tests.unit.receipt_fakes import OTHER_SHA, SHA, captured_inserts
from tests.unit.receipt_fakes import code_unit as _code_unit
from tests.unit.receipt_fakes import live_leg as _live_leg
from tests.unit.receipt_fakes import notes as _notes
from tests.unit.receipt_fakes import receipt as _receipt
from tests.unit.receipt_fakes import receipts_of as _receipts
from tests.unit.receipt_fakes import run as _run


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[list[dict[str, Any]]]]:
    """Receipts on and every live replica able to erase them: the rows of each insert."""
    yield from captured_inserts(monkeypatch)


def test_an_answers_hash_is_recorded_where_no_note_of_the_version_holds_one() -> None:
    unit = Item(CODE_UNIT, "n", "u1", 0, sha256=OTHER_SHA)
    assert revision_of(unit, {}) == Noted(0, OTHER_SHA)
    # a note of the version holds the read's own hash, which the answer's does not replace
    assert revision_of(unit, _notes((CODE_UNIT, "n", "u1", Noted(0, SHA)))) == Noted(0, SHA)


def test_a_fanned_out_searchs_unit_is_filed_under_the_namespace_that_served_it() -> None:
    """A search over several namespaces names each unit's namespace; a unit with no id is
    no item, and a hash that is not a content hash is not recorded."""
    out = CodeSearchOutput(
        results=[
            _code_unit(namespace="b", lessons=[]),
            _code_unit(unit_id="", lessons=[]),
            _code_unit(unit_id="u2", body_hash="short", lessons=[]),
        ],
        route="hybrid",
    )
    search = CodeSearchInput(org="o", namespace="a", namespaces=["a", "b"], query="q")
    assert code_receipts.unit_items(search, out) == [
        Item(CODE_UNIT, "b", "u1", 0, sha256=OTHER_SHA),
        Item(CODE_UNIT, "a", "u2", 0),
    ]


def test_a_search_of_a_group_with_one_member_is_filed_under_that_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repository group left with one indexed member is searched as that member: the
    answer names it (`_served_namespace`), which the input does not, and its units'
    receipts are filed there."""
    from server.code.app.search import handler

    group = CodeSearchInput(org="o", namespace="n", repo_group="g", query="q")
    narrowed = group.model_copy(update={"namespace": "member", "repo_group": ""})
    searched: list[str] = []

    async def fan_out_or_single(_input: Any) -> Any:
        return None, narrowed

    async def single_search(_input: Any, _org: str, ns: str, _started: float) -> Any:
        searched.append(ns)
        return CodeSearchOutput(results=[_code_unit(lessons=[])], route="hybrid")

    monkeypatch.setattr(handler, "require_code_intel", lambda: None)
    monkeypatch.setattr(handler, "_fan_out_or_single", fan_out_or_single)
    monkeypatch.setattr(handler, "resolve_code_identity", lambda org, ns: (org, ns))
    monkeypatch.setattr(handler, "_single_search", single_search)
    out = asyncio.run(handler.handle_code_search(group))
    assert searched == ["member"] and out._served_namespace == "member"
    assert code_receipts.unit_items(group, out) == [
        Item(CODE_UNIT, "member", "u1", 0, sha256=OTHER_SHA)
    ]


def test_a_cached_copy_of_the_trunks_answer_cites_the_trunks_units() -> None:
    """An answer served from a release branch's copy of its trunk's cached answer, on
    the reuse or on any later hit of the copy, names the trunk (`_cited_namespace`): its
    citations are units of the trunk's index."""
    from server.code.api.models_search import CodeAskInput, CodeAskOutput

    ask = CodeAskInput(org="o", namespace="release", question="q")
    citations = [{"unit_id": "u1", "path": "a.py"}]
    copy = CodeAskOutput(citations=citations, source="cached", cache="hit")
    copy._cited_namespace = "trunk"
    assert code_receipts.cited_items(ask, copy) == [Item(CODE_UNIT, "trunk", "u1", 0)]
    own = CodeAskOutput(citations=citations, source="cached", cache="hit")
    own._cited_namespace = "release"
    assert code_receipts.cited_items(ask, own) == [Item(CODE_UNIT, "release", "u1", 0)]


@pytest.mark.parametrize(("reads_trunk", "filed"), [(True, "trunk"), (False, "release")])
def test_code_ask_files_a_cached_copys_citations_in_the_trunk_its_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
    written: list[list[dict[str, Any]]],
    reads_trunk: bool,
    filed: str,
) -> None:
    """Through the registered op: a hit on a release branch's copy of its trunk's answer
    files the citations' receipts in the trunk the copy names, whose units they are, when
    the caller reads that trunk. The hit checked the branch alone, and a grant on a branch
    need not reach its trunk, so a caller who cannot read it files them in the branch."""
    from server.auth import authz
    from server.code.api.models_search import CodeAskInput
    from server.code.app import answers
    from server.code.app import ask as handler
    from server.code.app.answers_entry import AskResult
    from server.operations.registry import OPERATIONS_BY_NAME

    citations = [{"unit_id": "u1", "path": "a.py"}]
    hit = AskResult(answer="a", citations=citations, source="cached", cache="hit")
    hit.reused_from = "trunk"

    async def ask(*_a: Any, **_kw: Any) -> AskResult:
        return hit

    async def no_llm(*_a: Any) -> None:
        return None

    async def thresholds(*_a: Any) -> tuple[float, float, float]:
        return 0.0, 0.0, 0.0

    async def head_before(*_a: Any) -> tuple[Any, dict[str, Any], str]:
        return SimpleNamespace(watch=None), {}, ""

    monkeypatch.setattr(answers, "ask", ask)
    monkeypatch.setattr(handler, "require_code_intel", lambda: None)
    monkeypatch.setattr(handler, "resolve_code_identity", lambda org, ns: (org, ns))
    monkeypatch.setattr(handler, "CodeRepo", lambda: None)
    monkeypatch.setattr(handler, "_ask_llm", no_llm)
    monkeypatch.setattr(handler, "resolve_code_thresholds", thresholds)
    monkeypatch.setattr(handler, "head_before", head_before)
    monkeypatch.setattr(handler, "record_code_ask_cache", lambda **_kw: None)
    monkeypatch.setattr(handler, "schedule_code_trace", lambda **_kw: None)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: None)
    checked: list[str] = []

    async def row_in_scope(_org: str, namespace: str, *_a: Any, **_kw: Any) -> bool:
        checked.append(namespace)
        return reads_trunk

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    question = CodeAskInput(org="o", namespace="release", question="q")
    out = _run(OPERATIONS_BY_NAME["code.ask"].handler, question)
    assert (out.cache, out._cited_namespace, checked) == ("hit", filed, ["trunk"])
    assert _receipts(written) == [_receipt(CODE_UNIT, filed, "u1", 0)]


def test_a_lesson_takes_the_revision_its_read_noted_and_version_0_without_one() -> None:
    """A lesson names its row by key, as every keyed item does (`keyed_items`): it takes
    the revision the lesson read noted, and with no note it has a receipt at version 0,
    not recorded."""
    out = CodeSearchOutput(results=[_code_unit(lessons=[])], route="hybrid")
    out.lessons = [{"memory_key": "k", "namespace": "n", "excerpt": "e", "path": "a.py"}]
    items = code_receipts.unit_items(CodeSearchInput(org="o", namespace="n", query="q"), out)
    assert items[1:] == [Item(MEMORY, "n", "k"), Item(MEMORY, "n", "k", 0)]
    assert receipts(items, {}) == [
        (items[0], Noted(0, OTHER_SHA)),
        (Item(MEMORY, "n", "k", 0), Noted(0)),
    ]
    noted = _notes((MEMORY, "n", "k", Noted(7, SHA)))
    assert receipts(items, noted)[1:] == [(Item(MEMORY, "n", "k"), Noted(7, SHA))]


def test_the_grep_scan_notes_each_text_it_read_at_its_rows_revision(
    written: list[list[dict[str, Any]]],
) -> None:
    """A hit whose text was read at its row's revision is noted; one read at another
    revision, one whose text was not served and a row that did not hit are not."""
    rows = [
        GrepRow("n", "doc://a", 3, 10, True),
        GrepRow("n", "doc://b", 4, 10, True),
        GrepRow("n", "doc://c", 5, 10, True),
        GrepRow("n", "doc://d", 6, 10, False),
    ]
    texts = {GrepKey("n", "doc://a"): (3, "x"), GrepKey("n", "doc://b"): (9, "x")}

    async def handler(_input: Any) -> Any:
        grep._note_read(rows, texts)

    _run(rr.records_receipts()(handler))
    assert _receipts(written) == [_receipt(DOCUMENT, "n", "doc://a", 3)]


def test_a_history_page_receipts_each_version_it_lists(
    written: list[list[dict[str, Any]]],
) -> None:
    page = SimpleNamespace(rows=[SimpleNamespace(version=9), SimpleNamespace(version=4)])

    async def handler(_input: Any) -> Any:
        return page

    history = SimpleNamespace(org="o", namespace="n", memory_key="k")
    _run(rr.records_receipts(rr.history_items)(handler), history)
    assert _receipts(written) == [_receipt(MEMORY, "n", "k", 9), _receipt(MEMORY, "n", "k", 4)]


def test_a_timeline_receipts_each_event_at_the_version_its_statement_read(
    monkeypatch: pytest.MonkeyPatch, written: list[list[dict[str, Any]]]
) -> None:
    """Through the registered op: the statement selects each event's version and no hash,
    so the receipt holds the version alone."""
    from server.memory.api.models_temporal import MemoryTimelineInput
    from server.memory.app import curation
    from server.operations.registry import OPERATIONS_BY_NAME

    row = {"memory_key": "k", "memory_type": "semantic", "content_excerpt": "x", "version": 7}
    row |= {"valid_at": None, "created_at": _NOW, "namespace": "n", "total_matching": 1}

    async def fetch_timeline(**_kw: Any) -> list[dict[str, Any]]:
        return [row]

    async def no_trust(*_a: Any) -> None:
        return None

    monkeypatch.setattr(curation, "fetch_timeline", fetch_timeline)
    monkeypatch.setattr(curation, "apply_head_trust", no_trust)
    monkeypatch.setattr(curation, "request_scope", lambda: None)
    timeline = MemoryTimelineInput(org="o", namespace="n", agent="a", tags=["t"])
    out = _run(OPERATIONS_BY_NAME["memory.timeline"].handler, timeline)
    assert [e.memory_key for e in out.events] == ["k"]
    assert _receipts(written) == [_receipt(MEMORY, "n", "k", 7)]


def test_a_set_receipts_the_close_row_its_conflict_check_judged_it_against(
    monkeypatch: pytest.MonkeyPatch, written: list[list[dict[str, Any]]]
) -> None:
    """Through the registered op and the real conflict check, on a close row its peer
    statement returned: the write answers that row as a peer and files a receipt of it,
    with no revision, since the statement reads none."""
    from server.memory.app import conflicts as cf
    from server.operations.registry import OPERATIONS_BY_NAME
    from tests.unit.test_memory_set_verdict import _PEER_ID, _input, _wire

    check = cf.check_on_commit
    _, calls = _wire(monkeypatch, cf.ConflictResult(verdict="clear", peers=[]))
    monkeypatch.setattr(cf, "check_on_commit", check)
    close = {"memory_id": _PEER_ID, "memory_key": "deploy_day", "dist": 0.1, "pinned": False}
    close |= {"value": "Deploys happen on Tuesday", "agent": "cursor", "user_id": "-"}
    close |= {"session_id": "-", "scope_tags": []}  # a namespace-wide row, as the write is

    async def _peer_statement(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        return [close]

    monkeypatch.setattr(cf, "_read_peers", _peer_statement)
    out = _run(OPERATIONS_BY_NAME["memory.set"].handler, _input())
    assert (out.conflict_verdict, [p.memory_key for p in out.peers]) == ("conflict", ["deploy_day"])
    assert len(calls.marked) == 1
    assert _receipts(written) == [_receipt(MEMORY, "personal", "deploy_day", 0)]


_OP = "n/warehouse/orders_by_region"
# When a stored handle expires: any time, since nothing reads it.
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _filled(at: int, table: ResultTable, inline: int, id: str = "c0", **fields: Any) -> Any:
    """The call at place `at` of the request, which the planner filled in with the first
    `inline` rows of `table`."""
    base = LiveCallResult(id=id, op=_OP, status="ok")
    return query._Done(at=at, base=base, table=table, fmt="objects", inline=inline, **fields)


def test_live_query_hands_on_the_legs_of_the_calls_its_reply_answers() -> None:
    """A call the reply budget refused, and one that answers none of what its leg read (a
    reduction whose rows could not be stored or whose handle was gone, which the planner
    never fills in), served nothing: their legs leave no receipt. A reduction's groups
    stand for every row its leg read."""
    table = jsonrows.table_of([("region", "String")], [("eu",), ("us",)], exact=True)
    served = _live_leg(table=table)
    refused = dataclasses.replace(served, id="c1")
    unstored = dataclasses.replace(served, id="c2")
    reduced = dataclasses.replace(served, id="c3")
    groups = jsonrows.table_of([("n", "UInt64")], [(2,)], exact=True)
    done = [
        _filled(0, table, 2),
        _filled(1, table, 0, refusal={"min_reply_chars": 9}),
        _filled(3, groups, 1, reduced=LiveHandleRef(id="h", expires_at=_NOW, bytes=9)),
    ]
    legs = list(enumerate([served, refused, unstored, reduced]))
    assert query._served_legs(legs, done) == (served, reduced)


def test_a_cut_live_call_receipts_the_rows_its_reply_or_its_handle_holds() -> None:
    """A call whose reply holds its first rows, the rest stored in a handle for its
    `next`, served every row its leg read to this caller; one whose rest could not be
    stored served its first rows alone: its leg counts them, their bytes and their hits."""
    table = jsonrows.table_of([("region", "String")], [("eu",), ("us",), ("ap",)], exact=True)
    leg = _live_leg(table=table, rows=3, bytes=sum(table.sizes), locators=("a", "b", "c"))
    handle = LiveHandleRef(id="h", expires_at=_NOW, bytes=9)
    assert query._served_legs([(0, leg)], [_filled(0, table, 0, handle=handle)]) == (leg,)
    (cut,) = query._served_legs([(0, leg)], [_filled(0, table, 1)])
    assert (cut.rows, cut.bytes, cut.locators) == (1, table.sizes[0], ("a",))
    assert live_receipt_items([cut])[0].rows == 1
    # a reply that carries every row serves the leg as it read them
    assert query._served_legs([(0, leg)], [_filled(0, table, 3)]) == (leg,)


@pytest.mark.parametrize("second", ["refused", "stored"])
def test_live_legs_follow_their_calls_place_not_their_label(second: str) -> None:
    """A call's id is the caller's label, which another call's can equal: each leg is
    matched to its call by its place in the request, so a refused or handle-stored call
    never takes the receipts or the cut of another call with the same label."""
    table = jsonrows.table_of([("region", "String")], [("eu",), ("us",), ("ap",)], exact=True)
    first = _live_leg(id="x", table=table, rows=3, bytes=sum(table.sizes), locators=("a", "b", "c"))
    other = dataclasses.replace(first, registration_id="src-other")
    fields: dict[str, Any] = (
        {"refusal": {"min_reply_chars": 9}}
        if second == "refused"
        else {"handle": LiveHandleRef(id="h", expires_at=_NOW, bytes=9)}
    )
    # both calls labelled "x"; the first answers one row inline, its rest unstored
    done = [_filled(0, table, 1, id="x"), _filled(1, table, 0, id="x", **fields)]
    served = query._served_legs([(0, first), (1, other)], done)
    want_other = () if second == "refused" else (other,)
    assert [leg.registration_id for leg in served] == [
        "src-live",
        *(o.registration_id for o in want_other),
    ]
    assert served[0].rows == 1


def test_an_mcp_code_search_receipts_only_the_places_it_sent(
    monkeypatch: pytest.MonkeyPatch, written: list[list[dict[str, Any]]]
) -> None:
    """Over MCP a code.search lists places, and its last places leave past the places
    token budget (`code_search_places_token_budget`): a unit the reply does not send, and
    the lessons printed beside it, have no receipt."""
    from server.observability import invocation
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.settings import settings
    from server.transport import mcp_call
    from tests.unit.mcp_probe import serve_probe
    from tests.unit.test_read_receipts import _receipts_wrapper

    op = OPERATIONS_BY_NAME["code.search"]
    probe = serve_probe(monkeypatch)

    def unit(i: int) -> Any:
        lesson = {"memory_key": f"k{i}", "namespace": "n", "excerpt": "e", "path": f"m{i}.py"}
        return _code_unit(unit_id=f"u{i}", path=f"m{i}.py", lessons=[lesson])

    async def _search(_input: Any) -> Any:
        return CodeSearchOutput(results=[unit(i) for i in range(3)], route="hybrid")

    monkeypatch.setattr(_receipts_wrapper(op.handler), "__wrapped__", _search)
    monkeypatch.setattr(settings, "code_search_places_token_budget", 1)
    arguments = {"org": "acme", "namespace": "n", "query": "q"}

    async def _go() -> dict[str, Any]:
        with invocation.mcp_call({}, {}, op.name, toolset="coding"):
            out = await mcp_call._call_tool(
                1,
                {"name": op.mcp_tool_name, "arguments": arguments},
                auth=probe["tokens"]["alice"],
                mcp_session_id="conn-9",
            )
        await after_write.drain()
        return out

    out = asyncio.run(_go())
    assert out["result"]["isError"] is False, out
    sent = out["result"]["structuredContent"]["results"]
    assert [place["path"] for place in sent] == ["m0.py"]
    assert {(r[0], r[2]) for r in _receipts(written)} == {(CODE_UNIT, "u0"), (MEMORY, "k0")}


@pytest.mark.parametrize("reply_chars", [None, 1800])
def test_coding_behavior_search_receipts_only_the_source_it_sends(
    monkeypatch: pytest.MonkeyPatch, written: list[list[dict[str, Any]]], reply_chars: int | None
) -> None:
    from server.code.app.search_cursor import ServedPool
    from server.observability import invocation
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import mcp_call
    from tests.unit.mcp_probe import serve_probe
    from tests.unit.test_read_receipts import _receipts_wrapper

    op = OPERATIONS_BY_NAME["code.search"]
    probe = serve_probe(monkeypatch)
    body = "def dispatch():\n" + "    if empty(): return None\n" * 16
    units = [_code_unit(unit_id=f"u{i}", path=f"m{i}.py", body=body, lessons=[]) for i in range(4)]
    seen = []

    async def _search(request: CodeSearchInput) -> CodeSearchOutput:
        seen.append((request.bodies, request.token_budget, request.annotate))
        result = CodeSearchOutput(results=units, route="hybrid", next_cursor="next", has_more=True)
        result._pool = ServedPool(
            org="acme", ns="n", pool_id="p", params="q", indexed_commit="", at=[0, 1, 2, 3]
        )
        return result

    monkeypatch.setattr(_receipts_wrapper(op.handler), "__wrapped__", _search)
    args: dict[str, Any] = {
        "namespace": " n ",
        "query": "How does dispatch() handle an empty queue?",
    }
    params = {"name": op.mcp_tool_name, "arguments": args}
    if reply_chars:
        args["reply_chars"] = reply_chars

    async def _go() -> dict[str, Any]:
        with invocation.mcp_call(
            params, {"x-loom-caller-type": "plugin"}, op.name, toolset="coding"
        ):
            out = await mcp_call._call_tool(
                1,
                params,
                auth=probe["tokens"]["alice"],
                toolset="coding",
                client_name="codex",
                mcp_session_id="conn-9",
            )
        await after_write.drain()
        return out

    out = asyncio.run(_go())
    assert out["result"]["isError"] is False, out
    sent = out["result"]["structuredContent"]
    assert seen == [("auto", 2400, True)]
    if reply_chars:
        assert "cut" in sent and 0 < len(sent["results"]) < len(units)
        follow = sent["cut"]["next"]["arguments"]
        assert follow["cursor"] and follow["bodies"] == "auto" and follow["token_budget"] == 2400
    else:
        assert sent["next_cursor"] == "next" and len(sent["results"]) == len(units)
    assert all(row["body"] == body for row in sent["results"])
    assert [r[2] for r in _receipts(written) if r[0] == CODE_UNIT] == [
        f"u{i}" for i in range(len(sent["results"]))
    ]


def test_an_mcp_code_search_cut_twice_receipts_the_units_its_ledger_row_counts(
    monkeypatch: pytest.MonkeyPatch, written: list[list[dict[str, Any]]]
) -> None:
    """Through `_call_tool`, a code.search of ten units keeps four places within its
    `token_budget`, and a reply budget then cuts the places it sends: the units receipted
    are those sent, as many as the ledger row's `out_served_n` counts."""
    from server.code.domain.units import estimate_json_tokens
    from server.observability import invocation
    from server.observability import ledger as op_ledger
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import mcp_call, mcp_outcome, mcp_tools
    from server.transport.code_lean import lean_code
    from tests.unit.mcp_probe import serve_probe
    from tests.unit.test_read_receipts import _receipts_wrapper

    op = OPERATIONS_BY_NAME["code.search"]
    probe = serve_probe(monkeypatch)
    # A long path makes each place weigh what a reply budget can cut.
    units = [
        _code_unit(unit_id=f"u{i}", path=f"dir/{'x' * 400}/m{i}.py", lessons=[]) for i in range(10)
    ]

    async def _search(_input: Any) -> Any:
        return CodeSearchOutput(results=units, route="hybrid")

    monkeypatch.setattr(_receipts_wrapper(op.handler), "__wrapped__", _search)
    events: list[Any] = []
    monkeypatch.setattr(op_ledger, "get_emitter", lambda: SimpleNamespace(emit=events.append))
    monkeypatch.setattr(op_ledger, "_event_hold", None)
    monkeypatch.setattr(mcp_outcome, "_emit_mcp_event", mcp_tools._emit_mcp_event)
    unlimited = {"query": "q", "top_k": 10, "token_budget": 0}
    answer = CodeSearchOutput(results=units, route="hybrid").model_dump(mode="json")
    places = lean_code("code.search", answer, unlimited)["results"]
    arguments = {
        "org": "acme",
        "namespace": "n",
        **unlimited,
        "token_budget": estimate_json_tokens(places[:4]),
        "reply_chars": 1_200,
    }

    async def _go() -> dict[str, Any]:
        with invocation.mcp_call({}, {}, op.name, toolset="coding"):
            out = await mcp_call._call_tool(
                1,
                {"name": op.mcp_tool_name, "arguments": arguments},
                auth=probe["tokens"]["alice"],
                mcp_session_id="conn-9",
            )
        await after_write.drain()
        return out

    out = asyncio.run(_go())
    assert out["result"]["isError"] is False, out
    sent = out["result"]["structuredContent"]
    assert "cut" in sent and 0 < len(sent["results"]) < 4
    receipted = [r[2] for r in _receipts(written) if r[0] == CODE_UNIT]
    assert receipted == [f"u{i}" for i in range(len(sent["results"]))]
    [row] = [e for e in events if e.operation == op.name]
    assert row.args["out_served_n"] == str(len(receipted))


def test_a_lean_prefix_and_the_fits_cut_combine_into_the_answers_kept_items() -> None:
    """The fit cuts the lean reply's list, which holds a prefix of the answer's: the
    receipts follow the items of that prefix the fit kept, of all the answer held."""
    from server.transport.mcp_outcome import _answer_kept

    places = {"results": (0, 2, 4)}
    assert _answer_kept({}, places) == {"results": (0, 2, 4)}
    assert _answer_kept({"results": (0, 1, 2)}, places) == {"results": (0, 1, 4)}
    # a list the transport did not shorten, cut by the fit, stays as the fit cut it
    assert _answer_kept({"lessons": (0, 0, 1)}, {}) == {"lessons": (0, 0, 1)}

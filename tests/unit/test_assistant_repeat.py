"""A tool call that repeats an earlier one is answered with the call that already ran,
unsent and uncounted, and a wider search returns only the hits the earlier ones did not
(docs/architecture/assistant.md#repeats)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from starlette.responses import Response

from server.assistant.app import ledger_facts, tools
from server.assistant.domain.repeat import hit_ids, repeat_key, unseen, widen_key
from tests.unit._assistant_script import Turn, run_answer, tool_call

SEARCH = "loom_knowledge_search"


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ({"query": "Deploy  Freeze"}, {"query": "deploy freeze"}),
        ({"query": "q", "since": None}, {"query": "q"}),
        ({"query": "q", "sources": ["b", "a"]}, {"query": "q", "sources": ["a", "b", "a"]}),
        ({"query": "q", "page": " "}, {"query": "q"}),
        # A page is keyed by its handle alone: it reads what its search parked.
        ({"page": "p-1", "query": "q"}, {"page": "p-1", "sources": ["a"]}),
    ],
)
def test_calls_that_send_the_same_request_share_a_key(
    one: dict[str, Any], other: dict[str, Any]
) -> None:
    assert repeat_key("knowledge.search", one) == repeat_key("knowledge.search", other)


@pytest.mark.parametrize(
    ("op", "one", "other"),
    [
        ("knowledge.search", {"query": "q"}, {"query": "q", "sources": ["a"]}),
        ("knowledge.search", {"query": "q"}, {"query": "q", "top_k": 9}),
        ("knowledge.search", {"page": "p-1"}, {"page": "p-2"}),
        ("knowledge.search", {"query": "q"}, {"query": "q", "reply_chars": 10}),
        ("memory.search", {"query": "q"}, {"query": "q", "user_id": "u"}),
    ],
)
def test_calls_that_send_another_request_differ(
    op: str, one: dict[str, Any], other: dict[str, Any]
) -> None:
    assert repeat_key(op, one) != repeat_key(op, other)
    assert repeat_key("knowledge.search", one) != repeat_key("memory.search", one)


def test_a_wider_search_shares_the_key_of_its_narrower_one() -> None:
    five = widen_key("knowledge.search", {"query": "q", "top_k": 5})
    ten = widen_key("knowledge.search", {"query": "q", "top_k": 10})
    assert five is not None and ten is not None
    assert (five[0], five[1], ten[1]) == (ten[0], 5, 10)
    assert widen_key("knowledge.search", {"query": "q"}) is None
    assert widen_key("knowledge.search", {"page": "p-1", "top_k": 5}) is None
    assert widen_key("knowledge.get", {"source_uri": "a", "limit": 5}) is None


def test_a_hit_is_known_by_its_ref_key_or_address() -> None:
    result = {
        "results": [
            {"memory_key": "deploys", "version": 3},
            {"source_uri": "kb://a.md", "section": "Freeze", "chunk_idx": 1},
            {"content": "no identity"},
        ],
        "knowledge": {"results": [{"ref": "r-1"}]},
    }
    assert hit_ids(result) == {"deploys@3", "kb://a.md#Freeze#1", "r-1"}
    shown, removed = unseen(result, frozenset({"deploys@3", "r-1"}))
    assert removed == 2
    assert shown["results"] == result["results"][1:]
    assert shown["knowledge"] == {"results": []}


def _hits(count: int) -> list[dict[str, Any]]:
    return [{"source_uri": f"kb://acme/{i}.md", "chunk_idx": 0} for i in range(count)]


def test_a_wider_search_returns_only_the_hits_not_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"results": _hits(args["top_k"])}

    monkeypatch.setattr(tools.Tools, "_request", request)
    native = tools.Tools("acme", "acme-handbook", "t", "r")

    async def scenario() -> None:
        await tool_call(
            native, SEARCH, {"query": "q", "top_k": 5}, origin="model_tool", call_id="c1"
        )
        wider = await tool_call(
            native, SEARCH, {"query": "q", "top_k": 10}, origin="model_tool", call_id="c2"
        )
        assert wider.result["results"] == _hits(10)[5:]
        assert (wider.result["widens"], wider.result["already_returned"]) == ("c1", 5)
        # A narrower search than one already run is no widening: it runs as asked.
        narrower = await tool_call(
            native, SEARCH, {"query": "q", "top_k": 3}, origin="model_tool", call_id="c3"
        )
        assert narrower.result == {"results": _hits(3)}

    asyncio.run(scenario())
    assert native.calls_used == 3


def test_a_repeat_is_neither_sent_nor_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        sent.append(args)
        return {"results": []}

    monkeypatch.setattr(tools.Tools, "_request", request)
    native = tools.Tools("acme", "acme-handbook", "t", "r")

    async def scenario() -> None:
        await tool_call(native, SEARCH, {"query": "freeze"}, origin="model_tool", call_id="c1")
        repeat = await tool_call(
            native, SEARCH, {"query": "Freeze"}, origin="model_tool", call_id="c2"
        )
        assert (repeat.outcome, repeat.result, repeat.receipt) == (
            "repeat",
            {"repeat_of": "c1"},
            None,
        )

    asyncio.run(scenario())
    assert (len(sent), native.calls_used, len(native.receipts)) == (1, 1, 1)


def test_a_refused_call_sent_again_repeats_its_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []
    body = {"code": "VALIDATION_FAILED", "category": "input", "message": "no such kind"}

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> tools.Reply:
        sent.append(args)
        return tools.Refusal(body, "")

    monkeypatch.setattr(tools.Tools, "_request", request)
    native = tools.Tools("acme", "acme-handbook", "t", "r")
    call = {"query": "q", "kinds": ["nope"]}

    async def scenario() -> None:
        first = await tool_call(native, SEARCH, call, origin="model_tool", call_id="c1")
        assert first.outcome == "recoverable"
        repeat = await tool_call(native, SEARCH, call, origin="model_tool", call_id="c2")
        assert (repeat.outcome, repeat.result) == ("repeat", {"repeat_of": "c1"})

    asyncio.run(scenario())
    assert (len(sent), native.calls_used) == (1, 1)


def test_the_same_call_twice_in_one_turn_runs_once(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    def answer(name: str, args: dict[str, Any]) -> dict[str, Any] | Response:
        sent.append(args)
        return {"results": []}

    twice = (SEARCH, {"query": "rollback"})
    answer_, events = run_answer(
        monkeypatch,
        "How do we roll back?",
        turns=[Turn(calls=[twice, twice]), "Nothing stored in Loom answers this."],
        tools_answer=answer,
        live=True,
    )
    assert [a.get("query") for a in sent].count("rollback") == 1
    assert answer_.state is not None
    repeat = answer_.state.calls[-1]
    assert (repeat.outcome, repeat.result) == ("repeat", {"repeat_of": "call-1-0"})
    completion = next(e["completion"] for e in events if isinstance(e, dict) and "completion" in e)
    # The host's one read and the call that ran.
    assert completion["tool_calls"] == answer_.state.calls_used == 2
    assert ledger_facts.facts(answer_.state)["repeats"] == "1"
    # A repeat is no step of its own: the client sees the call that ran.
    assert [s.op for s in answer_.state.steps if s.origin == "model_tool"] == ["knowledge.search"]


def test_a_repeat_points_at_the_call_that_ran_whose_result_still_backs_a_citation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two searches with one query and different filters both run; the first sent again
    runs nothing, and the answer's citation of what it returned verifies."""
    hit = {
        "source_uri": "handbook/rollback.md",
        "chunk_idx": 0,
        "content": "Roll back with the deploy tool's revert command.",
        "section": "Rollback",
        "title": "Rollback guide",
    }
    sent: list[dict[str, Any]] = []

    def answer(name: str, args: dict[str, Any]) -> dict[str, Any]:
        sent.append(args)
        found = args.get("query") == "rollback" and not args.get("tags")
        return {"results": [hit] if found else []}

    first = (SEARCH, {"query": "rollback"})
    tagged = (SEARCH, {"query": "rollback", "tags": ["ops"]})
    answered, _ = run_answer(
        monkeypatch,
        "How do we roll back?",
        turns=[
            Turn(calls=[first, tagged]),
            Turn(calls=[first]),
            "Roll back with the deploy tool's revert command [doc:handbook/rollback.md § Rollback].",
        ],
        tools_answer=answer,
    )
    assert answered.state is not None
    planned = [c for c in answered.state.calls if c.origin == "host_context"]
    ran, filtered, repeat = [c for c in answered.state.calls if c.origin == "model_tool"]
    assert [c.outcome for c in (ran, filtered, repeat)] == ["ok", "ok", "repeat"]
    assert repeat.result == {"repeat_of": ran.call_id}
    assert [a.get("query") for a in sent].count("rollback") == 2
    assert answered.state.calls_used == len(planned) + 2
    (cited,) = answered.citations
    assert cited.verified

"""A tool call that repeats an earlier one is answered with the call that already ran,
unsent and uncounted, and a wider search returns only the hits the earlier ones did not
(docs/architecture/assistant.md#repeats)."""

from __future__ import annotations

import asyncio
from typing import Any

import pydantic
import pytest
from starlette.responses import Response

from server.assistant.app import agent, ledger_facts, runtime, tools
from server.assistant.domain.repeat import hit_ids, repeat_key, sent_key, unseen, widen_key
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit._assistant_script import Turn, run_answer, tool_call, unlabelled

SEARCH = "loom_knowledge_search"
# The width a `knowledge.search` naming none searches at.
DEFAULT_WIDTH = 5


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
    five = widen_key("knowledge.search", {"query": "q", "top_k": 5}, DEFAULT_WIDTH)
    ten = widen_key("knowledge.search", {"query": "q", "top_k": 10}, DEFAULT_WIDTH)
    assert five is not None and ten is not None
    assert (five[0], five[1], ten[1]) == (ten[0], 5, 10)
    # A call that names no width searches at its op's default.
    assert widen_key("knowledge.search", {"query": "q"}, DEFAULT_WIDTH) == five
    assert widen_key("knowledge.search", {"query": "q", "top_k": None}, DEFAULT_WIDTH) == five
    assert widen_key("knowledge.search", {"query": "q"}, None) is None
    assert widen_key("knowledge.search", {"page": "p-1", "top_k": 5}, DEFAULT_WIDTH) is None
    assert widen_key("knowledge.get", {"source_uri": "a", "top_k": 5}, DEFAULT_WIDTH) is None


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


# The first search names its width, or names none and searches at the op's default.
@pytest.mark.parametrize("first", [{"query": "q", "top_k": 5}, {"query": "q"}])
def test_a_wider_search_returns_only_the_hits_not_returned(
    monkeypatch: pytest.MonkeyPatch, first: dict[str, Any]
) -> None:
    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"results": _hits(args.get("top_k", 5))}

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
    native = tools.Tools("acme", "acme-handbook", "t", "r")

    async def scenario() -> None:
        await tool_call(native, SEARCH, first, origin="model_tool", call_id="c1")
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


# A search naming its op's default width sends the request one naming none does.
@pytest.mark.parametrize(
    ("first", "again"),
    [
        ({"query": "q"}, {"query": "q", "top_k": DEFAULT_WIDTH}),
        ({"query": "q", "top_k": DEFAULT_WIDTH}, {"query": "q"}),
    ],
)
def test_a_search_at_its_default_width_repeats_one_naming_none(
    monkeypatch: pytest.MonkeyPatch, first: dict[str, Any], again: dict[str, Any]
) -> None:
    sent: list[dict[str, Any]] = []

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        sent.append(args)
        return {"results": _hits(DEFAULT_WIDTH)}

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
    native = tools.Tools("acme", "acme-handbook", "t", "r")

    async def scenario() -> None:
        await tool_call(native, SEARCH, first, origin="model_tool", call_id="c1")
        repeat = await tool_call(native, SEARCH, again, origin="model_tool", call_id="c2")
        assert (repeat.outcome, repeat.result) == ("repeat", {"repeat_of": "c1"})

    asyncio.run(scenario())
    assert (len(sent), native.calls_used) == (1, 1)


def test_a_wider_search_sent_with_a_narrower_one_returns_only_the_hits_not_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Calls sent together are kept in call order, so the wider search of a turn leaves
    out the hits of the narrower one before it, though it ends first."""
    ended: list[int] = []

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(0.01 if args["top_k"] == 5 else 0)
        ended.append(args["top_k"])
        return {"results": _hits(args["top_k"])}

    async def affordable(*_: Any) -> None:
        return None

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
    monkeypatch.setattr(runtime, "_afford", affordable)
    native = tools.Tools("acme", "acme-handbook", "t", "r")

    async def scenario() -> list[tools.CallRecord]:
        checked = [
            native.prepare(
                f"c{k}", SEARCH, {"query": "q", "top_k": k}, origin="model_tool", wrapped=False
            )
            for k in (5, 10)
        ]
        return await agent._send_checked(native, agent.State(), checked)

    narrow, wide = asyncio.run(scenario())
    assert ended == [10, 5]
    assert narrow.result == {"results": _hits(5)}
    assert wide.result["results"] == _hits(10)[5:]
    assert (wide.result["widens"], wide.result["already_returned"]) == ("c5", 5)
    # The receipts hold what the model is shown.
    assert [r.result for r in native.receipts] == [narrow.result, wide.result]


def test_a_repeat_is_neither_sent_nor_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> dict[str, Any]:
        sent.append(args)
        return {"results": []}

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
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

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
    native = tools.Tools("acme", "acme-handbook", "t", "r")
    call = {"query": "q", "kinds": ["nope"]}

    async def scenario() -> None:
        first = await tool_call(native, SEARCH, call, origin="model_tool", call_id="c1")
        assert first.outcome == "recoverable"
        repeat = await tool_call(native, SEARCH, call, origin="model_tool", call_id="c2")
        assert (repeat.outcome, repeat.result) == ("repeat", {"repeat_of": "c1"})

    asyncio.run(scenario())
    assert (len(sent), native.calls_used) == (1, 1)


@pytest.mark.parametrize(
    "refused",
    [{"since": ""}, {"date": ""}, {"date": "updated"}, {"tags": [1]}, {"sources": [""]}],
)
def test_the_correction_of_a_refused_call_is_sent(
    monkeypatch: pytest.MonkeyPatch, refused: dict[str, Any]
) -> None:
    """The repeat key leaves out a value the search refuses, so the refused call holds
    the key of what it sent: sent again it repeats its refusal, and the call without the
    value runs."""
    sent: list[dict[str, Any]] = []
    body = {"code": "VALIDATION_FAILED", "category": "input", "message": "invalid input"}

    async def request(self: tools.Tools, name: str, args: dict[str, Any]) -> tools.Reply:
        sent.append(args)
        try:
            OPERATIONS_BY_NAME["knowledge.search"].input_model.model_validate(args)
        except pydantic.ValidationError:
            return tools.Refusal(body, "")
        return {"results": []}

    monkeypatch.setattr(tools.Tools, "_request", unlabelled(request))
    native = tools.Tools("acme", "acme-handbook", "t", "r")
    call, corrected = {"query": "deploy freeze", **refused}, {"query": "deploy freeze"}
    assert repeat_key("knowledge.search", call) == repeat_key("knowledge.search", corrected)
    assert sent_key("knowledge.search", call) != sent_key("knowledge.search", corrected)

    async def scenario() -> None:
        first = await tool_call(native, SEARCH, call, origin="model_tool", call_id="c1")
        assert first.outcome == "recoverable"
        again = await tool_call(native, SEARCH, call, origin="model_tool", call_id="c2")
        assert (again.outcome, again.result) == ("repeat", {"repeat_of": "c1"})
        fixed = await tool_call(native, SEARCH, corrected, origin="model_tool", call_id="c3")
        assert (fixed.outcome, fixed.result) == ("ok", {"results": []})
        # Once the correction ran, it is the call its key repeats.
        rerun = await tool_call(native, SEARCH, corrected, origin="model_tool", call_id="c4")
        assert (rerun.outcome, rerun.result) == ("repeat", {"repeat_of": "c3"})

    asyncio.run(scenario())
    assert (len(sent), native.calls_used) == (2, 2)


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
        progress=True,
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

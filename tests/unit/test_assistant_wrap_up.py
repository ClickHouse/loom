"""An answer near its hard budgets wraps up: it is asked once to answer from what it
holds, calls it asks for after that are refused unsent, and the hard budgets still end
an answer that does not fit (docs/architecture/assistant.md#wrap-up)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Sequence
from typing import Any

import pytest

from server.assistant.api.models import AssistantNotChecked
from server.assistant.app import agent, ledger_facts, runtime, service
from server.assistant.domain.budgets import WRAP_UP_MESSAGE, WRAPPED_UP_CODE
from server.llm import agent as model
from server.llm import agent_http, agent_vertex
from server.llm.billing import Usage
from server.llm.customer import Customer
from server.observability import cost_accumulator, metrics
from server.settings import settings
from server.settings.catalog import AssistantSettings
from tests.unit import _assistant_script
from tests.unit._assistant_script import ScriptedModel, Turn, run_answer
from tests.unit.clock_fake import ManualClock

SEARCH = "loom_knowledge_search"
CITED = "[doc:handbook/deploys.md § Deploys > Freeze]"
HIT = {
    "source_uri": "handbook/deploys.md",
    "chunk_idx": 2,
    "content": "Deploys freeze from Friday noon until Monday morning.",
    "section": "Deploys > Freeze",
    "title": "Deploy handbook",
}
ANSWER = f"Deploys freeze from Friday noon {CITED}."
# A price reference with a rate, so the cost budget is projected.
PRICED = "claude-haiku-4-5"
# A first turn's usage, and what it costs at `PRICED`.
HEAVY = Usage(400_000, 10)
HEAVY_USD = cost_accumulator.turn_cost_usd(
    PRICED, input_tokens=HEAVY.input, output_tokens=HEAVY.output
)


class _Recording(ScriptedModel):
    """A scripted model that keeps the messages, the tools and the tool switch each turn
    was sent, as they were when it was sent."""

    def __init__(self, turns: Sequence[Turn | str]) -> None:
        super().__init__(turns)
        self.sent: list[list[dict[str, Any]]] = []
        self.tools: list[str] = []
        self.tools_off: list[bool] = []

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        turn: model.Turn,
    ) -> AsyncGenerator[str]:
        self.sent.append(json.loads(json.dumps(messages)))
        self.tools.append(json.dumps(tools, sort_keys=True))
        self.tools_off.append(turn.tools_off)
        async for text in super().stream(messages, tools, max_tokens, turn):
            yield text


def _recorded(monkeypatch: pytest.MonkeyPatch) -> list[_Recording]:
    made: list[_Recording] = []

    def recording(turns: Sequence[Turn | str]) -> _Recording:
        made.append(_Recording(turns))
        return made[-1]

    monkeypatch.setattr(_assistant_script, "ScriptedModel", recording)
    return made


def _sent(into: list[tuple[str, dict[str, Any]]]) -> Any:
    def answer(name: str, args: dict[str, Any]) -> dict[str, Any]:
        into.append((name, args))
        return {"results": [HIT] if name == SEARCH else []}

    return answer


def _wrap_ups(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    ticks: list[str] = []
    monkeypatch.setattr(metrics, "record_assistant_wrap_up", ticks.append)
    return ticks


def _of(events: list[Any], kind: str) -> list[dict[str, Any]]:
    return [e for e in events if isinstance(e, dict) and e.get("object") == kind]


def _completion(events: list[Any]) -> dict[str, Any]:
    return next(e["completion"] for e in events if isinstance(e, dict) and "completion" in e)


def _searches(*queries: str) -> Turn:
    return Turn(calls=[(SEARCH, {"query": q}) for q in queries])


def test_a_call_past_the_tool_share_is_refused_and_the_answer_wraps_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Eight calls at the default share: the host's two and the model's first four are
    sent, the seventh is refused unsent, and the model is asked once to finish. The
    refused call's arguments were never checked: its source names, a string the model
    wrote and an object, name nothing in its label."""
    made, ticks = _recorded(monkeypatch), _wrap_ups(monkeypatch)
    sent: list[tuple[str, dict[str, Any]]] = []
    refused = {"query": "rollback", "sources": ["text-the-model-wrote", {"name": "Wiki"}]}
    answer, events = run_answer(
        monkeypatch,
        "When do deploys freeze?",
        turns=[
            Turn(calls=[*_searches("a", "b", "c", "d").calls, (SEARCH, refused)]),
            ANSWER,
        ],
        tools_answer=_sent(sent),
        progress=True,
        assistant_max_tool_calls=8,
    )
    assert len(sent) == 6 and refused not in [args for _, args in sent]
    second = made[0].sent[1]
    assert [m["content"] for m in second if m["role"] == "user"].count(WRAP_UP_MESSAGE) == 1
    assert WRAPPED_UP_CODE in json.dumps(second)
    # The same tools in the same order on every turn.
    assert len(set(made[0].tools)) == 1
    assert [e["trigger"] for e in _of(events, "loom.wrap_up")] == ["tool_calls"] == ticks
    assert [e["outcome"] for e in _of(events, "loom.tool")] == ["ok"] * 4 + ["wrapped_up"]
    # The refused call is named without the source names the model made up.
    label = AssistantNotChecked(op="knowledge.search", label="Searching documents")
    assert answer.wrapped_up and answer.not_checked == [label]
    citations = _of(events, "loom.citations")[0]
    # The answer cites a search sent before the wrap-up, and that citation backs it.
    (cited,) = answer.citations
    assert cited.verified and citations["support"] == "supported"
    assert citations["wrapped_up"] is True
    assert citations["not_checked"] == [label.model_dump()]
    phases = [s["phase"] for s in citations["steps"]]
    assert phases[-2:] == ["wrapping_up", "answering"]
    completion = _completion(events)
    assert (completion["outcome"], completion["tool_calls"]) == ("ok_partial", 6)
    facts = ledger_facts.facts(answer.state)
    assert (facts["wrapped_up"], facts["wrap_up_trigger"]) == ("true", "tool_calls")


def test_tools_switch_off_after_two_refused_turns_and_the_tool_list_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = _recorded(monkeypatch)
    sent: list[tuple[str, dict[str, Any]]] = []
    answer, events = run_answer(
        monkeypatch,
        "When do deploys freeze?",
        turns=[
            _searches("a", "b", "c", "d", "e"),
            _searches("f"),
            _searches("g"),
            ANSWER,
        ],
        tools_answer=_sent(sent),
        assistant_max_tool_calls=8,
    )
    assert made[0].tools_off == [False, False, False, True]
    assert len(set(made[0].tools)) == 1
    assert len(sent) == 6
    assert _completion(events)["outcome"] == "ok_partial"
    assert [n.label for n in answer.not_checked] == ["Searching documents"] * 3


# A request's conversation and its one tool, as the providers' bodies are built from them.
_MESSAGES = [{"role": "system", "content": "rules"}, {"role": "user", "content": "question"}]
_TOOLS = [
    {
        "type": "function",
        "function": {"name": SEARCH, "description": "search", "parameters": {"type": "object"}},
    }
]


@pytest.mark.parametrize(
    ("provider", "switch"),
    [
        ("anthropic", {"tool_choice": {"type": "none"}}),
        ("openai", {"tool_choice": "none"}),
        ("local", {}),
    ],
)
def test_a_turn_with_its_tools_off_changes_only_the_tool_choice(
    monkeypatch: pytest.MonkeyPatch, provider: str, switch: dict[str, Any]
) -> None:
    """The tool list is sent byte for byte as on every other turn, so the cached prefix
    holds; a local server takes no tool choice, so its request does not change."""

    async def customer() -> Customer:
        return Customer()

    async def bearer(_key: str, _url: str) -> str:
        return "fixture-key"

    monkeypatch.setattr(agent_http.customer, "require", customer)
    monkeypatch.setattr(agent_http.gateway, "bearer", bearer)
    monkeypatch.setattr(agent_http, "provider_key", lambda _: "fixture-key")
    http = agent_http.HTTPAgentModel(provider, "explicit-model")

    def body(tools_off: bool) -> dict[str, Any]:
        turn = model.Turn(tools_off=tools_off)
        return asyncio.run(http._request(_MESSAGES, _TOOLS, 100, turn))[2]

    on, off = body(False), body(True)
    assert json.dumps(off["tools"]) == json.dumps(on["tools"]) and on["tools"]
    assert off == {**on, **switch}


def test_a_vertex_turn_with_its_tools_off_asks_for_no_function_call() -> None:
    on = agent_vertex._body(_MESSAGES, _TOOLS, 100)
    off = agent_vertex._body(_MESSAGES, _TOOLS, 100, tools_off=True)
    assert json.dumps(off["tools"]) == json.dumps(on["tools"])
    assert off == {**on, "toolConfig": {"functionCallingConfig": {"mode": "NONE"}}}


def test_a_turn_past_the_step_share_wraps_up_before_it_is_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Four steps at 0.8: the fourth turn crosses, so the request it sends asks the model
    to finish."""
    made, ticks = _recorded(monkeypatch), _wrap_ups(monkeypatch)
    answer, events = run_answer(
        monkeypatch,
        "When do deploys freeze?",
        turns=[_searches("a"), _searches("b"), _searches("c"), ANSWER],
        tools_answer=_sent([]),
        progress=True,
        assistant_max_steps=4,
    )
    assert ticks == ["steps"]
    assert [WRAP_UP_MESSAGE in json.dumps(r) for r in made[0].sent] == [False] * 3 + [True]
    assert answer.wrapped_up and answer.not_checked == []
    assert _completion(events)["outcome"] == "ok_partial"
    assert ledger_facts.facts(answer.state)["wrap_up_trigger"] == "steps"


def test_tokens_past_their_share_wrap_up(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = _wrap_ups(monkeypatch)
    heavy = Turn(calls=[(SEARCH, {"query": "a"})], usage=Usage(790_000, 10))
    answer, _ = run_answer(
        monkeypatch,
        "When do deploys freeze?",
        turns=[heavy, ANSWER],
        tools_answer=_sent([]),
        assistant_max_tokens=1_000_000,
    )
    assert ticks == ["tokens"]
    assert answer.wrapped_up


def test_cost_past_its_share_wraps_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """A first turn that spends the share of the ceiling: the next turn's reservation
    would take the spend past it, so that turn is asked to finish, and still fits under
    the ceiling."""
    ticks = _wrap_ups(monkeypatch)
    answer, events = run_answer(
        monkeypatch,
        "When do deploys freeze?",
        turns=[Turn(calls=[(SEARCH, {"query": "a"})], usage=HEAVY), ANSWER],
        tools_answer=_sent([]),
        assistant_price_model=PRICED,
        assistant_answer_ceiling_usd=HEAVY_USD / 0.8,
    )
    assert ticks == ["cost"]
    assert answer.wrapped_up and _completion(events)["outcome"] == "ok_partial"
    assert ledger_facts.facts(answer.state)["wrap_up_trigger"] == "cost"


def test_time_past_its_share_wraps_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """A first turn of 50 seconds of a 100-second answer: the next, taken to last as long,
    would end past 80, so it is asked to finish."""
    ticks = _wrap_ups(monkeypatch)

    async def no_unknown_names(_text: str, _receipts: object) -> list[str]:
        return []

    # The name check builds the docs index in a thread on its first call in a process: a
    # wait the idle clock would run to the answer's deadline.
    monkeypatch.setattr(runtime.citations, "unknown_names", no_unknown_names)
    slow = Turn(calls=[(SEARCH, {"query": "a"})], stall=50)
    answer, events = run_answer(
        monkeypatch,
        "When do deploys freeze?",
        turns=[slow, ANSWER],
        tools_answer=_sent([]),
        clock=ManualClock(t=1000.0),
        assistant_answer_ttl_s=100,
    )
    assert ticks == ["time"]
    assert answer.wrapped_up and _completion(events)["outcome"] == "ok_partial"


def test_an_answer_that_fits_its_budgets_never_wraps_up(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = _wrap_ups(monkeypatch)
    answer, events = run_answer(
        monkeypatch,
        "When do deploys freeze?",
        turns=[_searches("a"), ANSWER],
        tools_answer=_sent([]),
        progress=True,
    )
    assert ticks == [] and _of(events, "loom.wrap_up") == []
    assert not answer.wrapped_up and answer.not_checked == []
    assert _completion(events)["outcome"] == "ok"
    facts = ledger_facts.facts(answer.state)
    assert (facts["wrapped_up"], facts["wrap_up_trigger"]) == ("false", "")


@pytest.mark.parametrize(
    ("overrides", "turns", "trigger", "reason"),
    [
        ({"assistant_max_steps": 1}, [_searches("a")], "steps", "step_budget"),
        # A host plan longer than the budget: the model's calls never reach it, since the
        # share refuses them first.
        ({"assistant_max_tool_calls": 1}, [ANSWER], None, "tool_budget"),
        # The first turn leaves the spend just under the ceiling: the next turn's
        # reservation crosses the share and then the ceiling.
        (
            {"assistant_price_model": PRICED, "assistant_answer_ceiling_usd": HEAVY_USD * 1.01},
            [Turn(calls=[(SEARCH, {"query": "a"})], usage=HEAVY), ANSWER],
            "cost",
            "cost_ceiling",
        ),
        ({"assistant_max_context_bytes": 4096}, [ANSWER], "tokens", "context_bound"),
        # The first turn's tokens fit, and the next turn's projection crosses the share
        # and then the budget.
        (
            {"assistant_max_tokens": 1_000_000},
            [Turn(calls=[(SEARCH, {"query": "a"})], usage=Usage(999_000, 10)), ANSWER],
            "tokens",
            "token_budget",
        ),
        (
            {"assistant_max_steps": 2},
            [_searches("a"), Turn(text=ANSWER, usage=Usage(100, 5000))],
            "steps",
            "output_token_cap",
        ),
        (
            {"assistant_max_steps": 2, "assistant_max_output_chars": len(ANSWER) - 1},
            [_searches("a"), ANSWER],
            "steps",
            "output_bound",
        ),
        # Half the time on the first turn: the next is asked to finish and outlasts it.
        (
            {"assistant_answer_ttl_s": 100, "clock": ManualClock(t=1000.0)},
            [Turn(calls=[(SEARCH, {"query": "a"})], stall=50), Turn(text="ok", stall=60)],
            "time",
            "deadline",
        ),
    ],
)
def test_the_hard_budgets_still_end_a_wrap_up_that_does_not_fit(
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, Any],
    turns: list[Any],
    trigger: str | None,
    reason: str,
) -> None:
    """The answer is asked to finish, and the turn that would finish fails its hard
    budget: the answer ends with that budget's reason, and no completion is sent. Only the
    host's plan reaches the tool budget, before any wrap-up."""
    ticks = _wrap_ups(monkeypatch)
    _, events = run_answer(
        monkeypatch,
        "When do deploys freeze?",
        turns=turns,
        tools_answer=_sent([]),
        progress=True,
        **overrides,
    )
    assert events[-1]["error"]["reason"] == reason
    assert not any(isinstance(e, dict) and "completion" in e for e in events)
    assert [e["trigger"] for e in _of(events, "loom.wrap_up")] == ticks
    assert ticks == ([trigger] if trigger else [])


# The bounds a first turn is checked against, at their defaults: `run_answer` raises the
# context and token bounds for the other cases here.
DEFAULT_BOUNDS = {
    name: AssistantSettings.model_fields[name].default
    for name in (
        "assistant_max_context_bytes",
        "assistant_max_tokens",
        "assistant_max_output_tokens",
        "assistant_answer_ceiling_usd",
        "assistant_wrap_up_share",
        "assistant_prompt_cache",
    )
}
# A thread of ten messages, about 17 KB, inside the default history share: with the
# instructions and tools it makes a first request of about 51 KB.
THREAD = [
    {"role": "user" if n % 2 == 0 else "assistant", "content": f"{n:02} " + "w" * 1_647}
    for n in range(10)
]


@pytest.mark.parametrize(
    ("provider", "marker", "rate"),
    [
        # The marker on the last message can book the whole request as a write at its
        # lifetime's rate.
        ("anthropic", {"type": "ephemeral"}, cost_accumulator.CACHE_WRITE_5M_MULT),
        ("anthropic", {"type": "ephemeral", "ttl": "1h"}, cost_accumulator.CACHE_WRITE_1H_MULT),
        ("bedrock", {"type": "ephemeral"}, cost_accumulator.CACHE_WRITE_5M_MULT),
        # Caching off, or a route that sends no marker, books no write: the input rate.
        ("anthropic", None, 1.0),
        ("openai", {"type": "ephemeral", "ttl": "1h"}, 1.0),
        ("vertex", {"type": "ephemeral"}, 1.0),
        ("fake", {"type": "ephemeral", "ttl": "1h"}, 1.0),
    ],
)
def test_a_turn_is_reserved_at_the_highest_rate_loom_books_its_input_at(
    monkeypatch: pytest.MonkeyPatch, provider: str, marker: dict[str, str] | None, rate: float
) -> None:
    monkeypatch.setattr(settings, "assistant_price_model", PRICED)
    size, output = 50_000, settings.assistant_max_output_tokens
    fresh, out = cost_accumulator.price_per_1k_tokens(PRICED)
    reserved = agent._reservation(size, service.Definition(provider, "model"), marker)
    assert reserved == pytest.approx((size * fresh * rate + output * out) / 1000)


# A price with a long-context tier: five times its rates past 100,000 input tokens.
LONG_CONTEXT = "claude-haiku-5-5"
FIVE_MINUTES = {"type": "ephemeral"}


@pytest.mark.parametrize(("size", "tier"), [(100_000, 1.0), (100_001, 5.0), (208_000, 5.0)])
def test_a_reservation_past_its_model_s_long_context_threshold_is_priced_at_the_tier(
    monkeypatch: pytest.MonkeyPatch, size: int, tier: float
) -> None:
    """The reservation counts the request's bytes as tokens, so a request of more bytes
    than the price's long-context threshold is reserved at the tier's rates, input and
    output alike, and one at the threshold at the base rates."""
    monkeypatch.setattr(settings, "assistant_price_model", LONG_CONTEXT)
    output = settings.assistant_max_output_tokens
    fresh, out = cost_accumulator.price_per_1k_tokens(LONG_CONTEXT)
    reserved = agent._reservation(size, service.Definition("anthropic", "model"), FIVE_MINUTES)
    write = cost_accumulator.CACHE_WRITE_5M_MULT
    assert reserved == pytest.approx(tier * (size * fresh * write + output * out) / 1000)


def test_the_guide_s_long_context_ceiling_holds_the_first_turn_it_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The operations guide's example: with the context bound at 260,000, a first turn of
    208,000 bytes priced at `LONG_CONTEXT` on the anthropic route at `5m` reserves about
    $0.135, so its ceiling is at least $0.17, where the base rates give $0.034."""
    monkeypatch.setattr(settings, "assistant_price_model", LONG_CONTEXT)
    monkeypatch.setattr(
        settings, "assistant_max_output_tokens", DEFAULT_BOUNDS["assistant_max_output_tokens"]
    )
    share = DEFAULT_BOUNDS["assistant_wrap_up_share"]
    reserved = agent._reservation(208_000, service.Definition("anthropic", "model"), FIVE_MINUTES)
    assert round(reserved, 3) == 0.135
    assert 0.16 < reserved / share <= 0.17
    assert round(reserved / 5 / share, 3) == 0.034


def test_the_offline_route_books_no_more_input_than_its_turn_reserved() -> None:
    """Fails when the `fake` route counts a request's input in more bytes than the answer
    loop sizes it at (`_size`), as an escape of each character outside ASCII would."""
    messages = [
        {"role": "system", "content": "Réponds en français."},
        {"role": "user", "content": "Größe — 東京の締め切りはいつですか? " * 200},
    ]
    turn = model.Turn()

    async def played() -> None:
        async for _ in model.FakeAgentModel().stream(messages, [], 10, turn):
            pass

    asyncio.run(played())
    assert turn.usage is not None
    assert turn.usage.input <= agent._size(messages, [])


class _Sized(ScriptedModel):
    """A scripted model that keeps each request's size as the answer measures it."""

    def __init__(self, turns: Sequence[Turn | str]) -> None:
        super().__init__(turns)
        self.sizes: list[int] = []

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
        turn: model.Turn,
    ) -> AsyncGenerator[str]:
        self.sizes.append(agent._size(messages, tools))
        async for text in super().stream(messages, tools, max_tokens, turn):
            yield text


@pytest.mark.parametrize("ttl", ["5m", "1h"])
def test_a_follow_up_priced_at_haiku_makes_its_first_turn_under_the_default_ceiling(
    monkeypatch: pytest.MonkeyPatch, ttl: str
) -> None:
    """A follow-up whose first request is about 51 KB, on the anthropic route priced at
    `PRICED`, at the default bounds. With the default five-minute lifetime its first turn
    is reserved at 1.25 times the input rate, under the wrap-up share of the default
    ceiling, so it is sent and answers without wrapping up. With the one-hour lifetime the
    same request is reserved at twice the input rate, past the ceiling: the answer ends on
    `cost_ceiling` before any model turn."""
    # The SQL tool's schema puts this follow-up between the two price ceilings.
    monkeypatch.setattr(settings, "ch_analysis_enabled", True)
    ticks = _wrap_ups(monkeypatch)
    played = _Sized([ANSWER])
    answer, events = run_answer(
        monkeypatch,
        "When do deploys freeze?",
        agent_model=played,
        tools_answer=_sent([]),
        history=THREAD,
        assistant_provider="anthropic",
        assistant_model=PRICED,
        assistant_prompt_cache_ttl=ttl,
        **DEFAULT_BOUNDS,
    )
    if ttl == "1h":
        assert played.sizes == [] and events[-1]["error"]["reason"] == "cost_ceiling"
        assert ticks == ["cost"]
        return
    assert ticks == [] and not answer.wrapped_up
    assert _completion(events)["outcome"] == "ok"
    assert answer.state is not None and answer.state.history_used is not None
    assert answer.state.history_used.read == 10
    (size,) = played.sizes
    # A request whose bytes fit under the share at the five-minute write rate, and pass
    # the ceiling at the one-hour rate.
    output = settings.assistant_max_output_tokens
    five = cost_accumulator.turn_cost_usd(
        PRICED, input_tokens=0, output_tokens=output, cache_creation_5m_tokens=size
    )
    hour = cost_accumulator.turn_cost_usd(
        PRICED, input_tokens=0, output_tokens=output, cache_creation_1h_tokens=size
    )
    ceiling = settings.assistant_answer_ceiling_usd
    assert five <= settings.assistant_wrap_up_share * ceiling < ceiling < hour

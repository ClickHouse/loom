"""An ask whose deep pass is known before synthesis (depth="raw",
or the temporal trigger) awaits the selector and synthesizes ONCE with the raw
turns; the excerpt synthesis runs only when the block is empty or the deep
answer fails the citation contract. The selector runs on its own tier."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.memory.api.models_ask import MemoryAskInput
from server.memory.api.models_search import MemorySearchOutput, _MemorySearchHit

pytestmark = pytest.mark.asyncio

_SELECTOR_MARK = "worth opening at full detail"  # the selector's system prompt
_RAW_BLOCK = "[user @ 2023-05-21 10:00] I met Samantha at the beach outing [m1]"


class _RecordingLLM:
    """Answers synthesis with `text`; answers the selector with a JSON pick."""

    provider = "fake"

    def __init__(self, text: str, model: str = "fake-llm") -> None:
        self._text = text
        self.model = model
        self.calls: list[tuple[str, str]] = []

    async def complete(self, system: str, user: str, max_tokens: int = 0, **kw: Any) -> Any:
        self.calls.append((system, user))
        if _SELECTOR_MARK in system:
            return SimpleNamespace(text=json.dumps({"picks": [1]}))
        return SimpleNamespace(text=self._text)

    def synth_calls(self) -> list[tuple[str, str]]:
        return [c for c in self.calls if _SELECTOR_MARK not in c[0]]

    def selector_calls(self) -> list[tuple[str, str]]:
        return [c for c in self.calls if _SELECTOR_MARK in c[0]]


def _hit(key: str, excerpt: str) -> _MemorySearchHit:
    return _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=excerpt,
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
    )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    import server.llm.client as llm_client
    import server.memory.app.deep_evidence as deep
    import server.memory.app.search as hsearch
    import server.observability.budget as budget
    from server.settings import settings

    e = SimpleNamespace()
    e.llm = _RecordingLLM("She met Samantha on 21 May 2023 [m1].")
    e.turns_block = _RAW_BLOCK
    e.signals = {}
    e.settings = settings

    async def fake_search(search_input: Any) -> MemorySearchOutput:
        return MemorySearchOutput(
            results=[_hit("m1", "met Samantha at the beach"), _hit("m2", "likes hiking")],
            embedding_model="fake-embed",
            **e.signals,
        )

    async def fake_over_cap(org: str, ns: str, *, user_id: str = "") -> bool:
        return False

    async def fake_fetch(**kw: Any) -> list[Any]:
        if not e.turns_block:
            return []
        return [
            deep.EvidenceTurn(
                memory_keys=("m1",),
                role="user",
                observed_at="2023-05-21 10:00",
                content="I met Samantha at the beach outing",
            )
        ]

    monkeypatch.setattr(hsearch, "handle_memory_search", fake_search)
    monkeypatch.setattr(budget, "namespace_over_cap", fake_over_cap)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: e.llm)
    monkeypatch.setattr(deep, "fetch_raw_evidence", fake_fetch)
    monkeypatch.setattr(settings, "memory_ask_synth_model", "")
    monkeypatch.setattr(settings, "memory_ask_synth_model_cheap", "")
    monkeypatch.setattr(settings, "memory_ask_deep_select_tier", "cheap")
    monkeypatch.setattr(settings, "memory_ask_consistency_check", False, raising=False)
    monkeypatch.setattr(settings, "memory_ask_precedents", False, raising=False)
    return e


async def _ask(**overrides: Any) -> Any:
    from server.memory.app.ask.handler import handle_memory_ask

    body: dict[str, Any] = {
        "org": "o",
        "namespace": "ns",
        "agent": "*",
        "query": "when did she meet Samantha",
        "decompose": "off",
    }
    body.update(overrides)
    return await handle_memory_ask(MemoryAskInput(**body))


async def test_deep_first_synthesizes_once_with_the_raw_turns(env) -> None:
    out = await _ask(depth="raw")
    assert out.source == "synthesized" and out.deep_fired
    synth = env.llm.synth_calls()
    assert len(synth) == 1, "one synthesis, not excerpt-then-deep"
    assert "beach outing" in synth[0][1], "the single synthesis carried the raw turns"
    assert out.depth == "raw"
    assert out.deep_first == "single"
    assert out.answer.startswith("She met Samantha")


async def test_empty_block_falls_back_to_the_excerpt_synthesis(env) -> None:
    env.turns_block = ""
    out = await _ask(depth="raw")
    assert out.source == "synthesized" and out.deep_fired
    synth = env.llm.synth_calls()
    assert len(synth) == 1
    assert "beach outing" not in synth[0][1], "no raw block: the excerpt synthesis alone"
    assert out.depth == "excerpt"
    assert out.deep_first == "empty_block"


async def test_a_deep_answer_that_fails_the_contract_runs_the_excerpt_synthesis(env) -> None:
    """The keep-or-replace rule needs the excerpt answer only when
    the deep answer is empty or fails the citation contract; then it runs."""
    env.llm._text = "The memories do not record when this happened."  # uncited hedge
    out = await _ask(depth="raw")
    synth = env.llm.synth_calls()
    assert len(synth) == 2, "deep failed the contract → excerpt synthesis ran"
    assert "beach outing" in synth[0][1] and "beach outing" not in synth[1][1]
    assert out.deep_first == "deep_failed"


async def test_request_off_keeps_the_serial_order(env) -> None:
    out = await _ask(depth="raw", deep_first=False)
    synth = env.llm.synth_calls()
    assert len(synth) == 2, "first synthesis beside the selector, then the deep one"
    assert "beach outing" not in synth[0][1] and "beach outing" in synth[1][1]
    assert out.depth == "raw"
    assert out.deep_first == ""


async def test_temporal_trigger_takes_the_deep_first_order(env, monkeypatch) -> None:
    monkeypatch.setattr(env.settings, "memory_ask_temporal_deep_select", "llm")
    out = await _ask(query="When did she meet Samantha?")
    assert out.deep_fired and out.deep_reason == "temporal"
    assert len(env.llm.synth_calls()) == 1
    assert out.deep_first == "single"


async def test_selector_runs_on_the_cheap_client_when_configured(env, monkeypatch) -> None:
    import server.llm.client as llm_client
    import server.observability.budget as budget

    strong = _RecordingLLM("She met Samantha on 21 May 2023 [m1].", model="strong-model")
    cheap = _RecordingLLM("Blue [m1].", model="cheap-model")

    def for_model(model: str | None) -> Any:
        return {"strong-model": strong, "cheap-model": cheap}[model]

    async def ratio(org: str, ns: str, *, user_id: str = "") -> float:
        return 0.1

    monkeypatch.setattr(llm_client, "get_llm_client_for_model", for_model)
    monkeypatch.setattr(budget, "namespace_budget_ratio", ratio)
    monkeypatch.setattr(env.settings, "memory_ask_synth_model", "strong-model")
    monkeypatch.setattr(env.settings, "memory_ask_synth_model_cheap", "cheap-model")
    # A breadth question routes strong (synth_policy), so the pre-start runs.
    out = await _ask(query="which places and people did she meet and when", depth="raw")
    assert out.route_tier == "strong"
    assert len(cheap.selector_calls()) == 1, "the selector went to the cheap client"
    assert strong.selector_calls() == []
    assert len(strong.synth_calls()) == 1 and cheap.synth_calls() == []

    cheap.calls.clear()
    strong.calls.clear()
    monkeypatch.setattr(env.settings, "memory_ask_deep_select_tier", "routed")
    out = await _ask(query="which places and people did she meet and when", depth="raw")
    assert len(strong.selector_calls()) == 1, "routed: the synthesizing client selects"
    assert cheap.selector_calls() == []


async def test_selection_is_awaited_before_the_single_synthesis(env) -> None:
    """Under deep-first the synthesis does not start until the selection
    (and the raw read) has finished, because the synthesis needs the block."""
    order: list[str] = []
    inner = env.llm.complete

    async def observed(system: str, user: str, max_tokens: int = 0, **kw: Any) -> Any:
        tag = "select" if _SELECTOR_MARK in system else "synth"
        order.append(f"{tag}_start")
        await asyncio.sleep(0.01)
        order.append(f"{tag}_end")
        return await inner(system, user, max_tokens, **kw)

    env.llm.complete = observed  # type: ignore[method-assign]
    await _ask(depth="raw")
    assert order.index("select_end") < order.index("synth_start"), order


async def test_per_request_override_both_ways(env) -> None:
    out = await _ask(depth="raw", deep_first=False)
    assert len(env.llm.synth_calls()) == 2 and out.deep_first == ""
    env.llm.calls.clear()
    out = await _ask(depth="raw", deep_first=True)
    assert len(env.llm.synth_calls()) == 1 and out.deep_first == "single"


# ---- the premise verdict is that of the answer served ------------------------------

_PREMISE = "Premise: she met Samantha"
_SUPPORTED = f"{_PREMISE} — supported\n\nThey met at the beach [m1]."
_UNSUPPORTED = f"{_PREMISE} — unsupported — The memories do not record that she met Samantha."


class _TwoAnswers(_RecordingLLM):
    """`deep` when the prompt holds the source turns, else `excerpt`."""

    def __init__(self, excerpt: str, deep: str) -> None:
        super().__init__(excerpt)
        self._deep = deep

    async def complete(self, system: str, user: str, max_tokens: int = 0, **kw: Any) -> Any:
        reply = await super().complete(system, user, max_tokens, **kw)
        if "beach outing" in user and _SELECTOR_MARK not in system:
            return SimpleNamespace(text=self._deep)
        return reply


@pytest.mark.parametrize(
    ("excerpt", "deep", "depth"),
    [
        pytest.param(_UNSUPPORTED, _SUPPORTED, "raw", id="deep-replaces-the-first"),
        pytest.param(_SUPPORTED, _UNSUPPORTED, "excerpt", id="deep-is-dropped"),
    ],
)
async def test_the_verdict_is_that_of_the_answer_kept(
    env, excerpt: str, deep: str, depth: str
) -> None:
    env.llm = _TwoAnswers(excerpt, deep)
    out = await _ask(depth="raw", deep_first=False)
    assert len(env.llm.synth_calls()) == 2
    assert (out.answer, out.depth) == ("They met at the beach [m1].", depth)
    assert out.premise_verdict == "supported"


@pytest.mark.parametrize("verdict", ["supported", "unsupported"])
async def test_a_deep_answer_served_after_an_excerpt_call_keeps_its_own_verdict(
    env, verdict: str
) -> None:
    # Neither answer cites a memory, so the excerpt call runs and the deep answer stays.
    uncited = f"{_PREMISE} — supported\n\nThey met at the beach."
    excerpt, deep = (_UNSUPPORTED, uncited) if verdict == "supported" else (uncited, _UNSUPPORTED)
    env.llm = _TwoAnswers(excerpt, deep)
    out = await _ask(depth="raw", deep_first=True)
    assert len(env.llm.synth_calls()) == 2
    assert (out.deep_first, out.depth, out.premise_verdict) == ("deep_failed", "raw", verdict)


# ---- the count mark is that of the answer served -----------------------------------

_COUNT = "How many friends did I meet at the beach?"
_FRIENDS = ("Samantha", "Ben", "Carla")
_RECOUNTED = "3 friends [m1] (recounted from the listed items)"


def _listing(items: int, answer: str) -> str:
    """A count reply: `items` friends that qualify, then the number the model states."""
    lines = [f"- {name} — qualifies" for name in _FRIENDS[:items]]
    return "\n".join(["ITEMS:", *lines, f"ANSWER: {answer}"])


@pytest.mark.parametrize(
    ("excerpt", "deep", "served"),
    [
        pytest.param(
            _listing(3, "2 friends [m1]"),
            _listing(2, "2 friends"),
            (_RECOUNTED, "excerpt", True),
            id="the-kept-first-answer-was-recounted",
        ),
        pytest.param(
            _listing(2, "2 friends [m1]"),
            _listing(3, "2 friends"),
            ("2 friends [m1]", "excerpt", False),
            id="a-dropped-deep-answer-was-recounted",
        ),
        pytest.param(
            _listing(3, "2 friends [m1]"),
            _listing(3, "3 friends [m1]"),
            ("3 friends [m1]", "raw", False),
            id="deep-replaces-a-recounted-first",
        ),
    ],
)
async def test_the_count_mark_is_that_of_the_answer_kept(
    env, excerpt: str, deep: str, served: tuple[str, str, bool]
) -> None:
    """`count_recomputed` is the mark of the call that wrote the answer served. Fails
    when it is the mark of the last call of the ask, is kept from an earlier call, or is
    set where any call of the ask was recounted."""
    env.llm = _TwoAnswers(excerpt, deep)
    out = await _ask(query=_COUNT, depth="raw", deep_first=False)
    assert len(env.llm.synth_calls()) == 2
    assert (out.answer.splitlines()[0], out.depth, out.count_recomputed) == served


@pytest.mark.parametrize("recounted", [True, False])
async def test_a_deep_answer_served_after_an_excerpt_call_keeps_its_own_count_mark(
    env, recounted: bool
) -> None:
    # Neither answer cites a memory, so the excerpt call runs and the deep answer stays.
    miscounted, counted = _listing(3, "2 friends"), _listing(2, "2 friends")
    excerpt, deep = (counted, miscounted) if recounted else (miscounted, counted)
    env.llm = _TwoAnswers(excerpt, deep)
    out = await _ask(query=_COUNT, depth="raw", deep_first=True)
    assert len(env.llm.synth_calls()) == 2
    assert (out.deep_first, out.depth, out.count_recomputed) == ("deep_failed", "raw", recounted)


# ---- what a later call reads beside the memories --------------------------------------

_RUN_NOTES = "Goal: find the date of the beach trip"
_PREMISE_NOTE = " Do NOT adopt the question's premise."
_ORDER_TURNS = "[turn @ 2023-05-01] I went to the harbour concert"
_ORDER_NOTE = " The turns are the user's own."
_UNCITED = "They met in May."
# The retrieval signals that send an ask to each lower tier.
_CHEAP_SIGNALS = {
    "retrieval_confidence": 0.9,
    "retrieval_risk": "low",
    "route_agreement": 0.9,
}
_MID_SIGNALS = {**_CHEAP_SIGNALS, "retrieval_confidence": 0.5}


@pytest.fixture
def tiers(env, monkeypatch) -> SimpleNamespace:
    """`env` with a cheap and a mid client, whose answers cite nothing and so escalate."""
    import server.llm.client as llm_client
    import server.observability.budget as budget

    env.cheap = _RecordingLLM(_UNCITED, model="cheap-model")
    env.mid = _RecordingLLM(_UNCITED, model="mid-model")
    clients = {"strong-model": env.llm, "cheap-model": env.cheap, "mid-model": env.mid}
    monkeypatch.setattr(llm_client, "get_llm_client_for_model", clients.__getitem__)
    monkeypatch.setattr(budget, "namespace_budget_ratio", AsyncMock(return_value=0.0))
    monkeypatch.setattr(env.settings, "memory_ask_synth_model", "strong-model")
    monkeypatch.setattr(env.settings, "memory_ask_synth_model_cheap", "cheap-model")
    monkeypatch.setattr(env.settings, "memory_ask_mid_model", "mid-model")
    monkeypatch.setattr(env.settings, "memory_ask_synth_mid_routes", "uncertain")
    return env


@pytest.mark.parametrize(
    ("signals", "lower", "strong"),
    [
        pytest.param({}, 0, 1, id="deep-alone"),
        pytest.param(_CHEAP_SIGNALS, 1, 2, id="cheap-then-escalated-then-deep"),
        pytest.param(_MID_SIGNALS, 2, 1, id="mid-deep-and-excerpt-then-escalated"),
    ],
)
async def test_every_call_of_an_ask_reads_the_run_notes_and_the_premise_note(
    tiers, monkeypatch, signals: dict[str, Any], lower: int, strong: int
) -> None:
    import server.memory.app.working_memory as working_memory
    from server.memory.app.answer_consistency import PremiseVerdict
    from server.memory.app.ask import pipeline

    conflict = (PremiseVerdict(conflict=True, memory_key="m1"), _PREMISE_NOTE)
    monkeypatch.setattr(working_memory, "render_run_blocks", AsyncMock(return_value=_RUN_NOTES))
    monkeypatch.setattr(pipeline, "_check_premise", AsyncMock(return_value=conflict))
    tiers.signals = signals
    out = await _ask(depth="raw", run_id="run-1")
    assert out.depth == "raw"
    lower_calls = tiers.cheap.synth_calls() + tiers.mid.synth_calls()
    assert (len(lower_calls), len(tiers.llm.synth_calls())) == (lower, strong)
    for system, user in lower_calls + tiers.llm.synth_calls():
        assert _RUN_NOTES in user
        assert _PREMISE_NOTE in system
    assert "beach outing" in tiers.llm.synth_calls()[-1][1]


async def test_the_turns_of_an_ordering_question_change_only_the_first_call(
    tiers, monkeypatch
) -> None:
    from server.memory.app.ask import cascade

    tiers.signals = _CHEAP_SIGNALS
    monkeypatch.setattr(cascade, "_order_window_turns", AsyncMock(return_value=("", "")))
    await _ask(depth="raw")
    plain = tiers.llm.synth_calls()
    assert len(plain) == 2, "the escalated call and the deep one"

    tiers.cheap.calls.clear()
    tiers.llm.calls.clear()
    found = AsyncMock(return_value=(_ORDER_TURNS, _ORDER_NOTE))
    monkeypatch.setattr(cascade, "_order_window_turns", found)
    await _ask(depth="raw")
    [(system, user)] = tiers.cheap.synth_calls()
    assert _ORDER_TURNS in user and _ORDER_NOTE in system
    assert tiers.llm.synth_calls() == plain

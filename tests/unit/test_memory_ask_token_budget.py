"""memory.ask `token_budget`: the synthesis window is packed to an input budget
in estimated tokens, never mid-excerpt (memory.domain.ask_budget)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.memory.api.models_ask import MemoryAskInput
from server.memory.api.models_search import MemorySearchOutput, _MemorySearchHit
from server.memory.domain.ask_budget import (
    estimate_memory_tokens,
    trim_to_token_budget,
    window_tokens,
)
from server.memory.domain.use_guidance import DefinitionDisputeDetail, OtherClaim


def _hit(key: str, excerpt: str) -> _MemorySearchHit:
    return _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=excerpt,
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
    )


def test_estimate_uses_the_rendered_line_and_the_prose_rate() -> None:
    m = _hit("k", "x" * 420)
    # 420 excerpt + 1 key + 32 overhead ≈ 453 chars / 4.2 ≈ 108 tokens
    assert 100 <= estimate_memory_tokens(m) <= 115
    assert estimate_memory_tokens(_hit("k", "")) >= 1
    # The excerpt cap the synthesizer applies is respected in the estimate.
    assert estimate_memory_tokens(_hit("k", "y" * 10_000)) == estimate_memory_tokens(
        _hit("k", "y" * 2000)
    )


def test_no_budget_keeps_everything_and_reports_the_estimate() -> None:
    ms = [_hit("a", "x" * 400), _hit("b", "y" * 400)]
    kept, est, dropped = trim_to_token_budget(ms, None)
    assert kept == ms and dropped == 0
    assert est == sum(estimate_memory_tokens(m) for m in ms)
    assert trim_to_token_budget(ms, 0)[0] == ms


def test_budget_drops_from_the_tail_and_keeps_rank_order() -> None:
    ms = [_hit(f"m{i}", "z" * 400) for i in range(6)]  # ≈ 103 tokens each
    kept, est, dropped = trim_to_token_budget(ms, 320)
    assert [m.memory_key for m in kept] == ["m0", "m1", "m2"]
    assert dropped == 3 and est <= 320


def test_a_later_row_that_fits_the_room_left_is_kept() -> None:
    big = [_hit(f"m{i}", "z" * 400) for i in range(3)]
    small = _hit("tail", "short fact")
    one = estimate_memory_tokens(big[0])
    budget = one * 2 + estimate_memory_tokens(small)
    kept, est, dropped = trim_to_token_budget([*big, small], budget)
    assert [m.memory_key for m in kept] == ["m0", "m1", "tail"]
    assert dropped == 1 and est <= budget


def _claim(key: str, body: str) -> OtherClaim:
    return OtherClaim(
        memory_key=key,
        memory_id=key,
        version=1,
        content_sha256="a" * 64,
        actor="writer",
        term="Active User",
        applies_to={},
        body=body,
    )


def _definition(key: str, excerpt: str, others: list[OtherClaim]) -> _MemorySearchHit:
    hit = _hit(key, excerpt)
    hit.memory_type = "definition"
    hit.use_guidance = SimpleNamespace(
        definition_dispute=DefinitionDisputeDetail(
            state="suspected",
            names=["active user"],
            applies_to={},
            others=others,
            incomplete=False,
        )
    )
    return hit


def test_a_skipped_definition_does_not_cheapen_a_later_one() -> None:
    """The later definition's precomputed cost takes back a line the skipped
    definition printed. That line is not in the window, so the later definition
    stays out when its real lines do not fit."""
    plain = _hit("m0", "fact")
    first = _definition("definition/a", "z" * 2000, [_claim("definition/b", "x" * 40)])
    later = _definition("definition/b", "w" * 200, [_claim("definition/a", "y" * 800)])
    memories = [plain, first, later]
    costs = window_tokens(memories)
    true_later = sum(window_tokens([plain, later]))
    budget = costs[0] + costs[2]
    assert costs[2] > 0 and budget < true_later
    kept, sized, dropped = trim_to_token_budget(memories, budget)
    assert [m.memory_key for m in kept] == ["m0"]
    assert sized == costs[0] and dropped == 2


def test_a_later_definition_that_fits_the_kept_window_is_kept() -> None:
    plain = _hit("m0", "fact")
    huge = _hit("m1", "z" * 2000)
    later = _definition("definition/b", "short body", [])
    memories = [plain, huge, later]
    budget = estimate_memory_tokens(plain) + estimate_memory_tokens(later)
    kept, sized, dropped = trim_to_token_budget(memories, budget)
    assert [m.memory_key for m in kept] == ["m0", "definition/b"]
    assert sized == sum(window_tokens(kept)) and sized <= budget and dropped == 1


def test_rows_that_fit_the_budget_are_not_elided() -> None:
    ms = [_hit(f"m{i}", "fact") for i in range(15)]
    total = sum(estimate_memory_tokens(m) for m in ms)
    kept, est, dropped = trim_to_token_budget(ms, total)
    assert dropped == 0 and len(kept) == 15 and est == total


def test_the_top_memory_is_always_kept() -> None:
    ms = [_hit("m0", "z" * 1500), _hit("m1", "q" * 10)]
    kept, est, dropped = trim_to_token_budget(ms, 50)
    assert [m.memory_key for m in kept] == ["m0"]
    assert dropped == 1 and est > 50


def test_empty_pool() -> None:
    assert trim_to_token_budget([], 500) == ([], 0, 0)


# ---- through the handler ------------------------------------------------------


class _FakeLLM:
    provider = "fake"
    model = "fake-llm"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def complete(self, system: str, user: str, max_tokens: int = 0, **kw: Any) -> Any:
        self.calls.append((system, user))
        return SimpleNamespace(text="Blue [m0].")


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    import server.llm.client as llm_client
    import server.memory.app.search as hsearch
    import server.observability.budget as budget
    from server.settings import settings

    e = SimpleNamespace(llm=_FakeLLM())
    e.search_output = MemorySearchOutput(
        results=[_hit(f"m{i}", f"fact number {i} " + "w" * 380) for i in range(8)],
        embedding_model="fake-embed",
    )

    async def fake_search(search_input: Any) -> MemorySearchOutput:
        return e.search_output

    async def fake_over_cap(org: str, ns: str, *, user_id: str = "") -> bool:
        return False

    monkeypatch.setattr(hsearch, "handle_memory_search", fake_search)
    monkeypatch.setattr(budget, "namespace_over_cap", fake_over_cap)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: e.llm)
    monkeypatch.setattr(settings, "memory_ask_synth_model", "")
    monkeypatch.setattr(settings, "memory_ask_synth_model_cheap", "")
    return e


async def _run(**overrides: Any):
    from server.memory.app.ask.handler import handle_memory_ask

    base: dict[str, Any] = {
        "org": "o",
        "namespace": "ns",
        "agent": "*",
        "query": "what is my favorite color",
    }
    base.update(overrides)
    return await handle_memory_ask(MemoryAskInput(**base))


async def test_default_is_unbounded_and_reports_the_estimate(env) -> None:
    out = await _run()
    assert out.context_trimmed == 0
    assert out.context_tokens_est > 0
    # All eight excerpts reached the synthesizer.
    assert env.llm.calls[0][1].count("[m") == 8


async def test_budget_cuts_the_window_the_synthesizer_reads(env) -> None:
    out = await _run(token_budget=300)
    assert out.source == "synthesized"
    assert out.context_trimmed >= 4
    assert out.context_tokens_est <= 300
    user = env.llm.calls[0][1]
    assert "[m0]" in user and "[m7]" not in user
    # The caller's raw results are unaffected by the synthesis budget.
    assert len(out.results) == 8


def test_budget_bounds_are_validated() -> None:
    with pytest.raises(ValidationError):
        MemoryAskInput(org="o", namespace="n", query="q", token_budget=10)
    assert MemoryAskInput(org="o", namespace="n", query="q", token_budget=256).token_budget == 256


async def test_summary_hits_counts_summary_leg_rows_in_the_window(env) -> None:
    """How many source="summary" rows the synthesizer saw."""
    hits = [_hit(f"m{i}", f"fact {i} " + "w" * 400) for i in range(3)]  # ≈103 tokens each
    s1 = _hit("summary:s1", "Session digest about colours.")
    s1.source = "summary"
    env.search_output = MemorySearchOutput(results=hits + [s1], embedding_model="fake-embed")
    out = await _run()
    assert out.summary_hits == 1
    # Two facts fit. The third does not, and the short summary after it does.
    out2 = await _run(token_budget=256)
    assert out2.context_trimmed == 1 and out2.summary_hits == 1

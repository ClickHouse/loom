"""The below-threshold gate may read the best cosine in the window."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_search import _MemorySearchHit
from server.memory.app.search.verdict import (
    _calibrate_final_hits,
    _gate_top_sim,
    _has_cosine,
    _select_gate_hits,
)
from server.memory.domain.search_types import REPLACED_LIFT


class _Hit:
    def __init__(self, distance: float) -> None:
        self.distance = distance


def _wire_hit(key: str, distance: float, source: str = "fact", **comps: float) -> _MemorySearchHit:
    return _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt="x",
        distance=distance,
        similarity=1.0 - distance,
        rank_score=1.0 - distance,
        source=source,
        score_components=dict(comps),
    )


def _calibrate_ctx() -> tuple[Any, Any]:
    ctx = SimpleNamespace(
        input=SimpleNamespace(agent="*", scope="private", query="plain query"),
        actual_work={},
        query_triples=[],
    )
    run = SimpleNamespace(ns_calibration=None, graph_seeds=0, graph_neighbors=0, triples_matched=0)
    return ctx, run


def test_default_scope_reads_the_first_row(monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_abstain_top_sim_scope", "first", raising=False)
    hits = [_Hit(0.74), _Hit(0.645)]  # rank-1 lexical match at 0.26, relevant row at 0.355
    assert abs(_gate_top_sim(hits) - 0.26) < 1e-9
    assert _gate_top_sim([]) is None


def test_window_scope_reads_the_best_row(monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_abstain_top_sim_scope", "window", raising=False)
    hits = [_Hit(0.74), _Hit(0.645)]
    assert abs(_gate_top_sim(hits) - 0.355) < 1e-9


def test_window_scope_keeps_an_exact_match(monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_abstain_top_sim_scope", "window", raising=False)
    assert _gate_top_sim([_Hit(0.5), _Hit(0.0)]) == 1.0


def test_has_cosine_distinguishes_genuine_and_synthesized_distances() -> None:
    assert _has_cosine(_wire_hit("fact", 0.4, source="fact"))
    assert _has_cosine(_wire_hit("chunk", 0.4, source="chunk"))
    assert _has_cosine(_wire_hit("obs", 0.4, source="observation"))
    assert not _has_cosine(_wire_hit("rec", 0.1, source="record"))
    assert not _has_cosine(_wire_hit("derived", 0.0, source="derived"))
    assert not _has_cosine(_wire_hit("computed", 0.0, source="computed"))
    assert not _has_cosine(_wire_hit("anchor", 1.0, source="fact", anchor_first=1.0))
    assert not _has_cosine(_wire_hit("recent", 1.0, source="fact", recent_first=1.0))


@pytest.mark.parametrize(
    "leading",
    [
        _wire_hit("rec", 0.85, source="record"),
        _wire_hit("anchor", 1.0, source="fact", anchor_first=1.0),
        _wire_hit("recent", 1.0, source="fact", recent_first=1.0),
    ],
)
def test_non_cosine_rank_zero_does_not_cause_false_abstain(
    monkeypatch: pytest.MonkeyPatch, leading: _MemorySearchHit
) -> None:
    """A synthesized-distance hit at rank 0 must not hide a strong cosine hit at rank 1."""
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_abstain_top_sim_scope", "first", raising=False)
    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.30, raising=False)
    monkeypatch.setattr(settings, "memory_search_identifier_grounding", False, raising=False)

    strong = _wire_hit("strong", 0.37, source="fact")  # cosine 0.63
    runner_up = _wire_hit("runner", 0.60, source="fact")  # cosine 0.40
    hits = [leading, strong, runner_up]

    assert _gate_top_sim(hits) == pytest.approx(0.63)
    ctx, run = _calibrate_ctx()
    cal, (abstain, code, _reason) = _calibrate_final_hits(ctx, run, hits, 0)
    assert (abstain, code) == (False, "")
    assert "top_similarity=0.63" in cal.explanation
    assert "margin=0.23" in cal.explanation


@pytest.mark.parametrize(
    "synthesized",
    [
        _wire_hit("rec", 0.05, source="record"),  # synthesized lexical score 0.95
        _wire_hit("derived", 0.0, source="derived"),
        _wire_hit("computed", 0.0, source="computed"),
        _wire_hit("tier", 0.0, source="fact", recent_first=1.0),
    ],
)
def test_window_scope_ignores_synthesized_distances_for_abstention(
    monkeypatch: pytest.MonkeyPatch, synthesized: _MemorySearchHit
) -> None:
    """Under window scope, a high synthesized score must not suppress abstention."""
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_abstain_top_sim_scope", "window", raising=False)
    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.30, raising=False)
    monkeypatch.setattr(settings, "memory_search_identifier_grounding", False, raising=False)

    weak_a = _wire_hit("weak_a", 0.80, source="fact")  # cosine 0.20
    weak_b = _wire_hit("weak_b", 0.75, source="fact")  # cosine 0.25
    hits = [synthesized, weak_a, weak_b]

    assert _gate_top_sim(hits) == pytest.approx(0.25)
    ctx, run = _calibrate_ctx()
    _cal, (abstain, code, reason) = _calibrate_final_hits(ctx, run, hits, 0)
    assert (abstain, code) == (True, "below_threshold")
    assert "0.25" in reason


def test_out_of_order_cosine_pool_keeps_gate_order_margin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runner-up stays the first other non-replaced cosine row in gate_order, so
    margin does not collapse to the smallest gap in the pool."""
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_abstain_threshold", 0.30, raising=False)
    monkeypatch.setattr(settings, "memory_search_identifier_grounding", False, raising=False)

    # [0.35, 0.05, 0.34]: second-highest-by-value (0.34) would collapse margin to 0.01
    # and push confidence into abstain; gate_order keeps 0.05 (margin 0.30, risk="high").
    hits = [_wire_hit("a", 0.65), _wire_hit("b", 0.95), _wire_hit("c", 0.66)]
    for scope in ("first", "window"):
        monkeypatch.setattr(settings, "memory_search_abstain_top_sim_scope", scope, raising=False)
        ctx, run = _calibrate_ctx()
        cal, (abstain, _code, _reason) = _calibrate_final_hits(ctx, run, hits, 0)
        assert abstain is False
        assert cal.risk == "high"
        assert "margin=0.30" in cal.explanation

    # Under window scope with best hit at rank 1, runner-up is rank 0 (not rank 2)
    # and replaced rows are still skipped.
    monkeypatch.setattr(settings, "memory_search_abstain_top_sim_scope", "window", raising=False)
    replaced = _wire_hit("rep", 0.70, **{REPLACED_LIFT: 1.0})
    first_live = _wire_hit("low", 0.75)
    best = _wire_hit("best", 0.65)
    close = _wire_hit("close", 0.66)
    top, second = _select_gate_hits([replaced, first_live, best, close])
    assert top is best
    assert second is first_live


def test_non_cosine_only_pool_falls_back_to_first_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """When no hit carries a genuine cosine, fall back to gated[0] rather than no_match
    or scanning max() over synthesized distances."""
    from server.settings import settings

    rec_a = _wire_hit("rec_a", 0.40, source="record")
    rec_b = _wire_hit("rec_b", 0.05, source="record")
    for scope in ("first", "window"):
        monkeypatch.setattr(settings, "memory_search_abstain_top_sim_scope", scope, raising=False)
        top, second = _select_gate_hits([rec_a, rec_b])
        assert top is rec_a
        assert second is rec_b
        assert _gate_top_sim([rec_a, rec_b]) == pytest.approx(0.60)


@pytest.mark.asyncio
async def test_iterative_judge_aligns_with_cosine_gate_top_hit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The iterative judge reads the same cosine-backed top hit as the abstain gate."""
    from server.memory.app import search_llm
    from server.memory.app.search import fallbacks
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_abstain_top_sim_scope", "first", raising=False)
    judged: list[str] = []

    async def _judge(query: str, excerpts: list[str]) -> tuple[bool, str]:
        judged.append(query)
        return True, ""

    def _ctx(hits: list[_MemorySearchHit], query: str) -> Any:
        budget = SimpleNamespace(
            fallback_affordable=lambda **_k: True,
            try_spend_llm=lambda _n: True,
            note_llm_call=lambda _n: None,
        )
        return SimpleNamespace(
            input=SimpleNamespace(
                org="o", namespace="n", query=query, recipe="quality", _pass_depth=0
            ),
            final_hits=hits,
            chronological_intent=None,
            llm_free=False,
            search_budget=budget,
            namespaces=["n"],
            actual_work={},
        )

    monkeypatch.setattr(search_llm, "judge_results_iteratively", _judge)

    # Weak record hit at rank 0 (0.10) + mid-range cosine hit at rank 1 (0.50): judge runs.
    await fallbacks._maybe_iterative_retry(
        _ctx([_wire_hit("rec", 0.90, source="record"), _wire_hit("fact", 0.50)], "q_mid")
    )
    # Mid-range synthesized record hit at rank 0 (0.50) + weak cosine hit (0.15): judge skips.
    await fallbacks._maybe_iterative_retry(
        _ctx([_wire_hit("rec", 0.50, source="record"), _wire_hit("fact", 0.85)], "q_weak")
    )
    assert judged == ["q_mid"]

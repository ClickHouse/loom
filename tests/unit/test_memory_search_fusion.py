"""Handler-stage fusion / rerank / budget helpers — pure functions."""

from __future__ import annotations

import pytest

from server.memory.api.models_search import _MemorySearchHit
from server.memory.app.search.budget import SearchBudget
from server.memory.app.search.evidence import (
    _apply_min_similarity_floor,
    _derived_evidence_hit,
)
from server.memory.app.search.scoring import (
    _anchor_rank_score,
    _effective_ann_boosts,
)
from server.memory.app.search.telemetry import _actual_work_payload


def _hit(
    key: str,
    *,
    rank_score: float,
    distance: float = 0.4,
    ann_boost: float = 0.0,
    sql_entity_boost: float = 0.0,
    excerpt: str = "",
) -> _MemorySearchHit:
    comps: dict[str, float] = {"rank_score_raw": rank_score}
    if ann_boost:
        comps["entity_ann_boost"] = ann_boost
    if sql_entity_boost:
        comps["entity_boost_sql"] = sql_entity_boost
    return _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=excerpt or f"content for {key}",
        distance=distance,
        similarity=1.0 - distance,
        rank_score=rank_score,
        score_components=comps,
    )


def test_ann_boost_cannot_exceed_pool_max_on_rrf_pool() -> None:
    pool = [
        _hit("answer", rank_score=2 / 61),
        _hit("weak_entity_row", rank_score=2 / 64, ann_boost=0.4),
    ]
    boosts = _effective_ann_boosts(pool, rrf_pool=True)
    pool_max = max(h.rank_score for h in pool)
    assert boosts, "boosted row must receive a contribution"
    assert max(boosts.values()) <= pool_max
    assert max(boosts.values()) == pytest.approx(1.0 / 61.0)
    assert 0 not in boosts


def test_ann_boost_rrf_arm_ranks_by_boost_strength() -> None:
    pool = [
        _hit("strong_boost", rank_score=0.030, ann_boost=0.45),
        _hit("weak_boost", rank_score=0.031, ann_boost=0.10),
        _hit("no_boost", rank_score=0.032),
    ]
    boosts = _effective_ann_boosts(pool, rrf_pool=True)
    assert boosts[0] == pytest.approx(1.0 / 61.0)
    assert boosts[1] == pytest.approx(1.0 / 62.0)
    assert 2 not in boosts


def test_ann_boost_clamped_to_pool_ceiling_on_additive_pool() -> None:
    weak_pool = [
        _hit("a", rank_score=0.30),
        _hit("b", rank_score=0.20, ann_boost=0.5),
    ]
    boosts = _effective_ann_boosts(weak_pool, rrf_pool=False)
    assert boosts[1] == pytest.approx(0.30)  # clamped to pool max

    strong_pool = [
        _hit("a", rank_score=1.5),
        _hit("b", rank_score=1.0, ann_boost=0.4),
    ]
    boosts2 = _effective_ann_boosts(strong_pool, rrf_pool=False)
    assert boosts2[1] == pytest.approx(0.4)  # below ceiling, untouched


def test_ann_boost_attenuated_when_sql_entity_boost_already_fired() -> None:
    pool = [
        _hit("a", rank_score=1.5),
        _hit("double_counted", rank_score=1.0, ann_boost=0.4, sql_entity_boost=0.5),
        _hit("ann_only", rank_score=1.0, ann_boost=0.4),
    ]
    boosts = _effective_ann_boosts(pool, rrf_pool=False)
    assert boosts[1] == pytest.approx(0.2)  # halved
    assert boosts[2] == pytest.approx(0.4)  # full


def test_ann_boost_empty_and_unboosted_pools() -> None:
    assert _effective_ann_boosts([], rrf_pool=True) == {}
    pool = [_hit("a", rank_score=0.5), _hit("b", rank_score=0.4)]
    assert _effective_ann_boosts(pool, rrf_pool=False) == {}


def test_anchor_rows_land_below_pool_min() -> None:
    pool_floor = 0.0163  # rrf-scale pool minimum
    for sim in (0.0, 0.3, 0.7, 0.99, 1.0):
        assert _anchor_rank_score(sim, pool_floor) < pool_floor


def test_anchor_rows_ordered_by_similarity_below_floor() -> None:
    pool_floor = 0.5
    strong = _anchor_rank_score(0.8, pool_floor)
    weak = _anchor_rank_score(0.3, pool_floor)
    assert weak < strong < pool_floor


def test_anchor_rows_below_negative_pool_floor() -> None:
    assert _anchor_rank_score(0.9, -0.2) < -0.2


def test_floor_exempts_pools_smaller_than_top_k() -> None:
    hits = [
        _hit("a", rank_score=0.5, distance=0.6),  # sim 0.40
        _hit("b", rank_score=0.4, distance=0.75),  # sim 0.25 < floor
        _hit("c", rank_score=0.3, distance=0.80),  # sim 0.20 < floor
    ]
    kept = _apply_min_similarity_floor(hits, 0.30, top_k=10)
    assert kept == hits


def test_floor_fills_explicit_top_k_instead_of_deleting() -> None:
    hits = [
        _hit("a", rank_score=0.5, distance=0.6),  # sim 0.40
        _hit("b", rank_score=0.4, distance=0.75),  # sim 0.25 < floor
    ]
    kept = _apply_min_similarity_floor(hits, 0.30, top_k=2)
    assert [h.memory_key for h in kept] == ["a", "b"]
    assert "below_floor" not in kept[0].score_components
    assert kept[1].score_components["below_floor"] == 1.0


def test_floor_fill_keeps_confident_rows_first_in_score_order() -> None:
    hits = [
        _hit("weak_top", rank_score=0.9, distance=0.76),  # sim 0.24 < floor
        _hit("strong", rank_score=0.8, distance=0.5),  # sim 0.50
        _hit("weak_2", rank_score=0.7, distance=0.78),  # sim 0.22 < floor
        _hit("weak_3", rank_score=0.6, distance=0.79),  # sim 0.21 < floor
    ]
    kept = _apply_min_similarity_floor(hits, 0.30, top_k=4)
    assert [h.memory_key for h in kept] == ["strong", "weak_top", "weak_2", "weak_3"]


def test_floor_fill_is_capped_at_requested_top_k() -> None:
    hits = [
        _hit("a", rank_score=0.9, distance=0.5),  # sim 0.50 — survives
        _hit("b", rank_score=0.8, distance=0.75),  # sim 0.25 — filler 1
        _hit("c", rank_score=0.7, distance=0.78),  # sim 0.22 — filler 2 (cut)
    ]
    kept = _apply_min_similarity_floor(hits, 0.30, top_k=2)
    assert [h.memory_key for h in kept] == ["a", "b"]


def test_floor_fill_never_admits_zero_similarity_noise() -> None:
    hits = [
        _hit("a", rank_score=0.9, distance=0.5),  # sim 0.50
        _hit("noise", rank_score=0.8, distance=1.0),  # sim 0.00
    ]
    kept = _apply_min_similarity_floor(hits, 0.30, top_k=2)
    assert [h.memory_key for h in kept] == ["a"]


def test_floor_fill_when_nothing_survives_keeps_above_zero_pool() -> None:
    hits = [
        _hit("a", rank_score=0.9, distance=0.72),  # sim 0.28
        _hit("b", rank_score=0.8, distance=0.75),  # sim 0.25
    ]
    kept = _apply_min_similarity_floor(hits, 0.30, top_k=2)
    assert [h.memory_key for h in kept] == ["a", "b"]
    assert all(h.score_components["below_floor"] == 1.0 for h in kept)


def test_floor_without_top_k_keeps_legacy_behavior() -> None:
    hits = [_hit("a", rank_score=0.5, distance=0.9)]  # sim 0.10
    assert _apply_min_similarity_floor(hits, 0.30) == []
    # floor=0 disables filtering entirely.
    assert _apply_min_similarity_floor(hits, 0.0, top_k=5) == hits


def test_derived_evidence_count_row_pins_above_pool() -> None:
    pool = [_hit("a", rank_score=2.4), _hit("b", rank_score=1.1)]
    agg = {
        "op": "count",
        "count": 3,
        "items": [
            {"object": "vase", "numeric_value": 2000.0, "unit": "usd", "occurred_at": "2023-05-24"},
            {
                "object": "first-edition book",
                "numeric_value": 800.0,
                "unit": "usd",
                "occurred_at": "2023-06-01",
            },
        ],
    }
    row = _derived_evidence_hit(agg, pool, namespace="ns1")
    assert row.source == "derived"
    assert row.memory_key == "derived_aggregate"
    assert row.namespace == "ns1"
    assert row.rank_score > max(h.rank_score for h in pool)
    assert row.similarity == 1.0
    assert row.content_excerpt.startswith("Computed from 3 dated records: count = 3")
    assert "vase (2000 usd, 2023-05-24)" in row.content_excerpt
    assert row.score_components["derived_aggregate"] == 1.0
    assert row.explanation


def test_derived_evidence_sum_renders_currency_total() -> None:
    agg = {
        "op": "sum",
        "count": 2,
        "sum": 185.0,
        "items": [
            {"object": "helmet", "numeric_value": 120.0, "unit": "usd", "occurred_at": "2024-01-05"}
        ],
    }
    row = _derived_evidence_hit(agg, [], namespace="ns")
    assert "total = $185" in row.content_excerpt
    assert row.rank_score > 0.0  # above an empty pool's max


def test_derived_evidence_date_span_renders_first_and_last() -> None:
    from datetime import datetime

    agg = {
        "op": "date_span",
        "count": 2,
        "span_days": 10.0,
        "first_at": datetime(2023, 3, 15),
        "last_at": datetime(2023, 3, 25),
        "items": [],
    }
    row = _derived_evidence_hit(agg, [], namespace="ns")
    assert "span = 10 days (first 2023-03-15, last 2023-03-25)" in row.content_excerpt


def test_derived_evidence_flags_broadened_category() -> None:
    agg = {"op": "count", "count": 1, "items": [], "category_broadened": True}
    row = _derived_evidence_hit(agg, [], namespace="ns")
    assert "[category filter broadened]" in row.content_excerpt


def test_note_llm_call_meters_without_consuming_fallback_budget() -> None:
    b = SearchBudget(max_rounds=1, max_wall_ms=60_000, max_llm_calls=2)
    for _ in range(5):
        b.note_llm_call(1)
    assert b.llm_calls_metered == 5
    # Metering never denies and never consumes the rationed counters.
    assert b.llm_calls_used == 0
    assert b.rounds_used == 0
    assert not b.exhausted
    assert b.try_spend_fallback(rounds=1, llm_calls=1) is True


def test_judge_split_spend_refunds_round_on_approval() -> None:
    b = SearchBudget(max_rounds=1, max_wall_ms=60_000, max_llm_calls=2)
    # Judge admission spends the LLM unit only.
    assert b.try_spend_llm(1) is True
    assert b.rounds_used == 0
    # Approval spends no round; the HyDE leg can still fire.
    assert b.try_spend_fallback(rounds=1, llm_calls=1, vector_queries=1) is True
    assert b.rounds_used == 1


def test_actual_work_payload_reports_total_llm_calls() -> None:
    b = SearchBudget(max_rounds=1, max_wall_ms=60_000)
    b.note_llm_call(3)
    b.try_spend_llm(1)
    payload = _actual_work_payload({}, b)
    assert payload["llm_calls_total"] == 3
    assert payload["fallback_llm_calls_used"] == 1


def test_remaining_wall_s_floors_at_point_one() -> None:
    b = SearchBudget(max_wall_ms=0)
    assert b.remaining_wall_s() == pytest.approx(0.1)
    b2 = SearchBudget(max_wall_ms=60_000)
    assert 0.1 < b2.remaining_wall_s() <= 60.0


def test_search_budget_plan_cache_isolated_per_instance():
    a, b = SearchBudget(), SearchBudget()
    a.plan_cache[("enrich", "q", "")] = ("cached",)
    assert b.plan_cache == {}
    assert a.plan_cache[("enrich", "q", "")] == ("cached",)


# ---------------------------------------------------------------------------
# RRF scores are a function of the hits. A zero lexical score adds no lexical
# term, and equal values share a rank, so the order the legs returned the
# candidates does not move a score.
# ---------------------------------------------------------------------------


def test_rrf_zero_lexical_rows_take_no_lexical_term() -> None:
    """Sixty-row pool, the fact leg's page: one row matches 3 of 5 query tokens
    and is 30th by distance, ten match 1 of 5, and the rest match none. The
    3 of 5 row ranks above every row with no match, and a no-match row scores
    exactly its semantic term."""
    from types import SimpleNamespace

    from server.memory.app.retrieval.fusion import rrf_scores

    hits = []
    for place in range(1, 61):
        if place == 30:
            key, lexical = "match_3", 3 / 5
        elif 5 <= place <= 14:
            key, lexical = f"match_1_{place:02d}", 1 / 5
        else:
            key, lexical = f"none_{place:02d}", 0.0
        hits.append(SimpleNamespace(memory_key=key, rank_score=lexical, distance=place / 100))
    scores = dict(zip((h.memory_key for h in hits), rrf_scores(hits, w_lex=1.0), strict=True))
    none_keys = [key for key in scores if key.startswith("none_")]
    assert scores["match_3"] > max(scores[key] for key in none_keys)
    # Distance order is the semantic rank: the nearest no-match is rank 1.
    assert scores["none_01"] == 1.0 / 61.0
    assert scores["none_15"] == 1.0 / (60.0 + 15)
    assert scores["match_3"] == 1.0 / (60.0 + 30) + 1.0 / 61.0
    # The ten rows that match 1 of 5 share one lexical rank.
    for place in range(5, 15):
        assert scores[f"match_1_{place:02d}"] == 1.0 / (60.0 + place) + 1.0 / 62.0


def test_rrf_a_prior_is_not_a_lexical_match() -> None:
    """Confidence and the other priors sit inside `rank_score`. A row with no
    token overlap takes no lexical term, even when that score is positive and
    the row is the nearest. Two rows with the same overlap share a rank."""
    from types import SimpleNamespace

    from server.memory.app.retrieval.fusion import rrf_scores

    hits = [
        SimpleNamespace(
            memory_key="weak",
            rank_score=0.3,
            distance=0.40,
            score_components={"lexical": 0.2},
        ),
        SimpleNamespace(
            memory_key="prior",
            rank_score=0.5,
            distance=0.10,
            score_components={"lexical": 0.0},
        ),
        SimpleNamespace(
            memory_key="same",
            rank_score=0.9,
            distance=0.50,
            score_components={"lexical": 0.2},
        ),
    ]
    scores = dict(zip((h.memory_key for h in hits), rrf_scores(hits, w_lex=1.0), strict=True))
    # Distances 0.10, 0.40, 0.50 are semantic ranks 1, 2, 3. The two overlaps
    # share lexical rank 1. The prior is a miss.
    assert scores["prior"] == 1.0 / 61.0
    assert scores["weak"] == 1.0 / 62.0 + 1.0 / 61.0
    assert scores["same"] == 1.0 / 63.0 + 1.0 / 61.0
    assert scores["weak"] > scores["prior"]


def test_rrf_chunk_and_record_rank_scores_are_not_lexical_matches() -> None:
    """A chunk's rank_score is cosine plus boosts, and a record's adds recency.
    Neither is a token overlap unless the hit records one."""
    from types import SimpleNamespace

    from server.memory.app.retrieval.fusion import rrf_scores

    hits = [
        SimpleNamespace(
            memory_key="chunk_miss",
            rank_score=0.95,
            distance=0.05,
            score_components={"semantic": 0.95, "rank_score": 0.95},
        ),
        SimpleNamespace(
            memory_key="record_recent",
            rank_score=0.8,
            distance=0.20,
            score_components={"record_lexical": 0.0, "rank_score": 0.8},
        ),
        SimpleNamespace(
            memory_key="record_overlap",
            rank_score=0.7,
            distance=0.40,
            score_components={"record_lexical": 0.4, "rank_score": 0.7},
        ),
        SimpleNamespace(
            memory_key="chunk_overlap",
            rank_score=0.6,
            distance=0.50,
            score_components={"lexical": 0.5, "semantic": 0.5, "rank_score": 0.6},
        ),
    ]
    scores = dict(zip((h.memory_key for h in hits), rrf_scores(hits, w_lex=1.0), strict=True))
    # Distances 0.05, 0.20, 0.40, 0.50 are semantic ranks 1 through 4.
    # Overlaps 0.5 and 0.4 are lexical ranks 1 and 2. The two misses add nothing.
    assert scores["chunk_miss"] == 1.0 / 61.0
    assert scores["record_recent"] == 1.0 / 62.0
    assert scores["record_overlap"] == 1.0 / 63.0 + 1.0 / 62.0
    assert scores["chunk_overlap"] == 1.0 / 64.0 + 1.0 / 61.0
    assert scores["chunk_overlap"] > scores["chunk_miss"]
    assert scores["record_overlap"] > scores["record_recent"]


def test_rrf_equal_values_share_a_rank() -> None:
    """Equal lexical scores share the best rank of the group (1, 2, 2, 4), and
    equal distances do the same on the semantic side. A non-positive lexical
    score adds no lexical term."""
    from types import SimpleNamespace

    from server.memory.app.retrieval.fusion import rrf_scores

    hits = [
        SimpleNamespace(memory_key="top", rank_score=0.9, distance=0.10),
        SimpleNamespace(memory_key="mid_a", rank_score=0.4, distance=0.20),
        SimpleNamespace(memory_key="mid_b", rank_score=0.4, distance=0.30),
        SimpleNamespace(memory_key="low", rank_score=0.1, distance=0.40),
        SimpleNamespace(memory_key="none", rank_score=0.0, distance=0.20),
        SimpleNamespace(memory_key="sunk", rank_score=-0.2, distance=0.50),
    ]
    scores = dict(zip((h.memory_key for h in hits), rrf_scores(hits, w_lex=1.0), strict=True))
    # Distances 0.10, 0.20, 0.20, 0.30, 0.40, 0.50. The two at 0.20 share rank 2,
    # so the next distance is rank 4. Lexical 0.9, 0.4, 0.4, 0.1 is 1, 2, 2, 4.
    assert scores["top"] == 1.0 / 61.0 + 1.0 / 61.0
    assert scores["mid_a"] == 1.0 / 62.0 + 1.0 / 62.0
    assert scores["mid_b"] == 1.0 / 64.0 + 1.0 / 62.0
    assert scores["low"] == 1.0 / 65.0 + 1.0 / 64.0
    assert scores["none"] == 1.0 / 62.0
    assert scores["sunk"] == 1.0 / 66.0


def test_rrf_scores_are_a_function_of_the_hits_not_their_arrival_order() -> None:
    import random
    from types import SimpleNamespace

    from server.memory.app.retrieval.fusion import rrf_scores

    # a cold conversational namespace: most candidates carry lex_score 0
    hits = [
        SimpleNamespace(memory_key=f"k{i:02d}", rank_score=0.0, distance=0.30 + 0.01 * i)
        for i in range(12)
    ]
    hits += [
        SimpleNamespace(memory_key="lex_a", rank_score=2.5, distance=0.62),
        SimpleNamespace(memory_key="lex_b", rank_score=2.5, distance=0.41),
    ]
    base = dict(zip((h.memory_key for h in hits), rrf_scores(hits, w_lex=1.0), strict=True))
    rng = random.Random(7)
    for _ in range(25):
        perm = hits[:]
        rng.shuffle(perm)
        got = dict(zip((h.memory_key for h in perm), rrf_scores(perm, w_lex=1.0), strict=True))
        assert got == base
    # lex_a and lex_b share a lexical score, so the nearer one leads on distance alone
    assert base["lex_b"] > base["lex_a"]
    # a zero lexical score adds nothing; the nearer zero leads on distance alone
    assert base["k00"] > base["k11"]


@pytest.mark.parametrize(
    ("named", "held", "served"),
    [
        ({"source_class": ""}, True, "derived"),
        ({"source_class": "external"}, False, "external"),
        ({"source_class": "external"}, True, "external"),
        ({}, True, "imported"),
    ],
)
def test_derived_evidence_takes_the_class_of_the_aggregate(
    named: dict[str, str], held: bool, served: str
) -> None:
    """An aggregate that names no class is served as copied. An external one is kept by
    the pool's probation only when read for memory.ask's pool (`held`), which counts no
    external memory nobody attested; the wire's `verified` names no attestation either way."""
    from server.memory.domain import probation

    agg = {"op": "count", "count": 1, "items": [], **named}
    with probation.holding_out(held):
        hit = _derived_evidence_hit(agg, [], namespace="ns")
    assert (hit.source_class, hit.verified) == (served, False)
    assert "_probation_read" not in hit.model_dump() and "verified" in hit.model_dump()
    assert probation.exclude_unverified_external([hit])[1] == (served == "external" and not held)

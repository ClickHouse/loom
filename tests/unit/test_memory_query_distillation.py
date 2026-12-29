"""Long task prompts keep their topic and identifiers in the search legs."""

from __future__ import annotations

from typing import Any

from server.memory.api.models_search import MemorySearchInput
from server.memory.app.retrieval.lexical import _lexical_score_expr
from server.memory.app.search.embed import _embed_text_and_window
from server.memory.domain.search_types import SearchQuery


def _long_query() -> str:
    return (
        "Please make sure that you follow all the instructions. Before you begin, "
        "review the requirements, review the existing work and ensure the result "
        "is correct. Provide an explanation and make sure that all checks pass. "
        * 8
        + "Investigate cache invalidation in server/cache/store.py under CacheManager "
        "when refresh_snapshot raises TimeoutError with --force-refresh."
    )


def _query(text: str) -> SearchQuery:
    return SearchQuery(
        org="test",
        namespace="test",
        scope="private",
        agent="test",
        embedding_model="fake",
        query_vec=[0.1],
        top_k=5,
        query_text=text,
        search_mode="hybrid",
    )


def test_long_prompt_lexical_bindings_keep_tail_anchor_and_drop_boilerplate() -> None:
    params: dict[str, Any] = {}
    _lexical_score_expr(_query(_long_query()), params)
    assert "refresh_snapshot" in params["score_tokens"]
    assert "server/cache/store.py" in params["score_tokens"]
    assert "please" not in params["score_tokens"]
    assert len(params["score_tokens"]) <= 32
    assert params["q_text_raw"] == _long_query()


def test_long_prompt_lexical_bindings_preserve_multilingual_terms() -> None:
    query = _long_query() + " 使用ClickHouse存储"
    params: dict[str, Any] = {}
    _lexical_score_expr(_query(query), params)
    assert {"使用", "clickhouse", "存储", "refresh_snapshot"} <= set(params["score_tokens"])
    assert len(params["score_tokens"]) <= 32


def test_long_prompt_embedding_retains_tail_anchors_and_resolved_date() -> None:
    work: dict[str, Any] = {}
    query = _long_query()
    input = MemorySearchInput(org="test", namespace="test", query=query, explain=True)
    suffix, text, _ = _embed_text_and_window(input, ["2026-12-24"], None, work)
    assert "server/cache/store.py" in text
    assert "refresh_snapshot" in text
    assert "TimeoutError" in text
    assert text.endswith(suffix)
    assert len(text.encode()) <= 512
    assert input.query == query


def test_short_query_preserves_original_inputs() -> None:
    query = "Where did CacheManager refresh_snapshot fail?"
    params: dict[str, Any] = {}
    _lexical_score_expr(_query(query), params)
    work: dict[str, Any] = {}
    input = MemorySearchInput(org="test", namespace="test", query=query)
    _, text, _ = _embed_text_and_window(input, [], None, work)
    assert text == query
    assert params["q_text_raw"] == query
    assert "query_distilled" not in work


def test_overlap_signal_for_topic_is_stronger_than_raw_prompt() -> None:
    # These are the actual bound terms in the SQL's token-overlap fraction.
    from server.memory.domain.lemmatize import lemma_tokens

    query = _long_query()
    params: dict[str, Any] = {}
    _lexical_score_expr(_query(query), params)
    excerpt = "cache invalidation: refresh_snapshot in server/cache/store.py raises TimeoutError"
    before = lemma_tokens(query)
    after = params["score_tokens"]
    distractor = (
        "please make sure follow all instructions before begin review requirements "
        "existing work ensure result correct provide explanation checks pass"
    )

    def score(terms: list[str], document: str) -> float:
        return sum(t in document.lower() for t in terms) / len(terms)

    assert score(before, distractor) > score(before, excerpt)
    assert score(after, excerpt) > score(after, distractor)
    assert score(after, excerpt) > score(before, excerpt)


def test_bm25_term_and_idf_cap_stays_aligned_and_prefers_tail_anchor() -> None:
    from server.memory.domain.query_distillation import MAX_TERMS, cap_bm25_terms, distill_query

    distilled = distill_query(_long_query())
    tokens = [f"term{i}" for i in range(50)] + ["snapshot", "timeout", "cache"]
    idfs = [float(i) for i in range(50)] + [0.01, 0.02, 0.03]
    kept, weights = cap_bm25_terms(distilled, tokens, idfs)
    assert len(kept) == MAX_TERMS
    assert len(kept) == len(weights)
    assert "snapshot" in kept and "cache" in kept
    assert "term49" in kept and "term0" not in kept
    assert weights == [idfs[tokens.index(t)] for t in kept]
    cold, cold_weights = cap_bm25_terms(distilled, tokens, [])
    assert len(cold) == MAX_TERMS and "snapshot" in cold and not cold_weights


def test_distillation_is_deterministic_and_keeps_quoted_literal_negation() -> None:
    from server.memory.domain.query_distillation import distill_query

    text = "\n".join(
        ["Please follow all the instructions and make sure you review the requirements."] * 15
    )
    text += '\nNever call service.clearCache with "PERMISSION DENIED"; prefer --dry-run instead.'
    plan = distill_query(text)
    assert plan == distill_query(text)
    assert "service.clearCache" in plan.embed_text
    assert "PERMISSION DENIED" in plan.embed_text
    assert "--dry-run" in plan.embed_text
    assert "Never" in plan.lexical_text
    assert len(plan.embed_text.encode()) <= 384


def test_disabled_deployment_preserves_long_query(monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_query_distill_min_words", 0)
    query = _long_query()
    params: dict[str, Any] = {}
    _lexical_score_expr(_query(query), params)
    input = MemorySearchInput(org="test", namespace="test", query=query)
    work: dict[str, Any] = {}
    _, text, _ = _embed_text_and_window(input, [], None, work)
    assert text == query
    assert "query_distilled" not in work
    assert "please" in params["score_tokens"]


def test_bm25_precursor_uses_distilled_terms_and_actual_idfs() -> None:
    import asyncio
    from dataclasses import replace
    from unittest.mock import AsyncMock, patch

    from server.memory.app.retrieval.lexical import _bm25_precursor

    # Force a sizeable candidate pool. The corpus statistics are deterministic
    # test data, not a claim about a deployed namespace.
    query = _long_query() + " ".join(f"domainword{i}" for i in range(60))
    q = replace(_query(query), search_mode="bm25_hybrid")

    async def stats(_ch: Any, **kwargs: Any) -> tuple[list[str], list[float], float]:
        tokens = kwargs["tokens"]
        assert "please" not in tokens
        assert "snapshot" in tokens
        assert kwargs["probes"] == []  # no fabricated adjacency after reordering
        return tokens, [float(i + 1) for i in range(len(tokens))], 100.0

    with patch(
        "server.memory.app.retrieval.lexical.fetch_bm25_corpus_stats_probing",
        new=AsyncMock(side_effect=stats),
    ) as read:
        ranked = asyncio.run(_bm25_precursor(None, q))  # type: ignore[arg-type]
    read.assert_awaited_once()
    assert len(ranked.bm25_tokens) <= 32
    assert len(ranked.bm25_tokens) == len(ranked.bm25_idfs)
    assert "snapshot" in ranked.bm25_tokens
    assert ranked.query_text == query
    assert ranked.bm25_avgdl == 100.0


def test_explanation_discloses_terms_only_when_requested() -> None:
    query = _long_query()
    for explain in (True, False):
        work: dict[str, Any] = {}
        input = MemorySearchInput(org="test", namespace="test", query=query, explain=explain)
        _embed_text_and_window(input, [], None, work)
        assert work["query_distilled"]
        assert ("distilled_query_terms" in work) is explain


def test_embedding_budget_keeps_tail_anchors_after_many_background_paths() -> None:
    from server.memory.domain.query_distillation import distill_query

    paths = [
        "server/memory/app/retrieval/lexical.py",
        "server/memory/app/search/query_spelling.py",
        "server/memory/domain/temporal_confidence.py",
        "server/memory/app/retrieval/fact_rank.py",
        "server/memory/domain/search_types.py",
        "server/memory/app/search/vector_legs.py",
        "server/memory/app/search/shared_definitions.py",
        "server/memory/app/search/trace.py",
        "server/memory/store/query_spellings.py",
        "server/memory/domain/search_sql.py",
        "server/core/bm25.py",
    ]
    query = (
        "Please follow the instructions. Review existing work and ensure the result "
        "is correct before you begin. Review background implementation files: "
        + ", ".join(paths)
        + ". Actual failure: server/cache/store.py refresh_snapshot TimeoutError CacheManager."
    )
    plan = distill_query(query)
    assert plan.active
    assert paths[0] in plan.embed_text
    for anchor in ("server/cache/store.py", "refresh_snapshot", "TimeoutError", "CacheManager"):
        assert anchor in plan.anchors
        assert anchor in plan.embed_text
    assert len(plan.embed_text.encode("utf-8")) <= 384
    assert plan.embed_text == distill_query(query).embed_text

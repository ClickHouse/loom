"""The INFO lines for a query Loom composed and an entity it drew from stored records give
the text's length, never its words: those records may hold a rolling copy's words, which
no trace row stores either."""

from __future__ import annotations

import logging
from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.settings import settings

_DRAWN = "Jane Roe"


def _words_logged(caplog: pytest.LogCaptureFixture) -> str:
    return " ".join(r.getMessage() for r in caplog.records)


async def test_the_iterative_judges_retry_query_is_logged_by_its_length(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The judge writes its retry query from the excerpts it was shown. Fails when the
    retry's log line prints the query's text."""
    import server.memory.app.search as search_pkg
    from server.memory.app import search_llm
    from server.memory.app.search import fallbacks

    suggested = f"where does {_DRAWN} work?"

    async def _judge(query: str, excerpts: list[str]) -> tuple[bool, str]:
        return False, suggested

    async def _search(_input: Any) -> Any:
        return NS(results=[])

    hit = _MemorySearchHit(
        memory_key="user_employer",
        memory_type="semantic",
        content_excerpt=f"{_DRAWN} works at the mill",
        distance=0.5,
        similarity=0.5,
        rank_score=0.5,
        source="fact",
        namespace="n",
    )
    budget = NS(
        fallback_affordable=lambda **_k: True,
        try_spend_llm=lambda _n: True,
        note_llm_call=lambda _n: None,
        try_spend_fallback=lambda **_k: True,
        remaining_wall_s=lambda: 5.0,
    )
    ctx = NS(
        input=MemorySearchInput(org="o", namespace="n", query="q", recipe="quality", top_k=5),
        final_hits=[hit],
        chronological_intent=None,
        llm_free=False,
        search_budget=budget,
        namespaces=["n"],
        actual_work={},
    )
    monkeypatch.setattr(search_llm, "judge_results_iteratively", _judge)
    monkeypatch.setattr(search_pkg, "handle_memory_search", _search)
    with caplog.at_level(logging.INFO, logger=fallbacks.log.name):
        await fallbacks._maybe_iterative_retry(ctx)  # type: ignore[arg-type]
    logged = _words_logged(caplog)
    assert f"retrying with a query of {len(suggested)} characters" in logged
    assert "Roe" not in logged


async def test_a_bridge_entity_is_logged_by_its_length(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A chain question's bridge entity is a name the pool's hits state. Fails when the
    entity follow's log line prints the name."""
    from server.memory.app.ask import pool

    async def _by_key(*_: Any, **__: Any) -> list[Any]:
        return [NS(memory_key="jane_roe_citizen_of", source="fact", source_class="asserted")]

    monkeypatch.setattr(pool, "bridge_rows_by_key", _by_key)
    question = "What is the citizenship of the CEO of Acme Corp?"
    run = pool._AskRun(
        search_input=NS(query=question, namespace="n", org="o", observation_date=None),
        question=question,
        settings=settings,
        target_k=10,
        window=10,
        recency_weight=0.0,
    )
    run.ranked = [NS(memory_key="acme_ceo", source="fact", entities=[_DRAWN])]
    run.query_text = question
    with caplog.at_level(logging.INFO, logger=pool.logger.name):
        await pool._widen_by_question(run, llm=None, llm_cheap=None, decompose=None)
    assert run.entity_followed == [_DRAWN]
    logged = _words_logged(caplog)
    assert f"entity-follow of {len(_DRAWN)} characters via key added 1 hit(s)" in logged
    assert "Roe" not in logged

"""The callers that cut a search declare the cut (`cut_deadline`), so the local reranker's
wait for its slot inside ends before it (tests/unit/test_rerank_builtin_local.py)."""

from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import cut_deadline
from server.memory.api.models_search import _MemorySearchHit


def test_a_nested_cut_holds_the_sooner_of_the_two() -> None:
    assert cut_deadline.left_s() == math.inf
    with cut_deadline.cut_by(lambda: 5.0):
        with cut_deadline.cut_by(lambda: 10.0):
            assert cut_deadline.left_s() == 5.0
        with cut_deadline.cut_by(lambda: 2.0):
            assert cut_deadline.left_s() == 2.0
        assert cut_deadline.left_s() == 5.0
    assert cut_deadline.left_s() == math.inf


@pytest.mark.asyncio
async def test_wait_for_declares_its_cut_to_the_work_and_its_tasks() -> None:
    async def _read() -> float:
        return cut_deadline.left_s()

    async def _left() -> tuple[float, float]:
        task = asyncio.create_task(_read())
        return cut_deadline.left_s(), await task

    here, in_task = await cut_deadline.wait_for(_left(), 3.0)
    assert 2.5 < in_task <= here <= 3.0
    assert cut_deadline.left_s() == math.inf


@pytest.mark.asyncio
async def test_context_pack_sections_run_under_the_pack_s_cut() -> None:
    from server.memory.app.context_pack import _sections_by

    async def _left() -> float:
        return cut_deadline.left_s()

    until = asyncio.get_running_loop().time() + 3.0
    cut: list[str] = []
    [left] = await _sections_by(until, {"memories": _left()}, cut)
    assert 2.5 < left <= 3.0 and cut == []


@pytest.mark.asyncio
async def test_the_iterative_retry_runs_under_the_wall_budget_s_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.memory.app.search as search_package
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import search_llm
    from server.memory.app.search import fallbacks

    seen: list[float] = []

    async def _judge(query: str, excerpts: list[str]) -> tuple[bool, str]:
        return False, "another query"

    async def _search(_input: Any) -> Any:
        seen.append(cut_deadline.left_s())
        return SimpleNamespace(results=[])

    hit = _MemorySearchHit(
        memory_key="k",
        memory_type="semantic",
        content_excerpt="e",
        distance=0.5,
        similarity=0.5,
        rank_score=0.5,
        source="fact",
        namespace="n",
    )
    budget = SimpleNamespace(
        fallback_affordable=lambda **_k: True,
        try_spend_llm=lambda _n: True,
        note_llm_call=lambda _n: None,
        try_spend_fallback=lambda **_k: True,
        remaining_wall_s=lambda: 3.0,
    )
    ctx = SimpleNamespace(
        input=MemorySearchInput(org="o", namespace="n", query="q", recipe="quality", top_k=5),
        final_hits=[hit],
        chronological_intent=None,
        llm_free=False,
        search_budget=budget,
        namespaces=["n"],
        actual_work={},
    )
    monkeypatch.setattr(search_llm, "judge_results_iteratively", _judge)
    monkeypatch.setattr(search_package, "handle_memory_search", _search)
    await fallbacks._maybe_iterative_retry(ctx)  # type: ignore[arg-type]
    assert len(seen) == 1 and 2.5 < seen[0] <= 3.0


@pytest.mark.asyncio
async def test_an_assistant_tool_call_runs_under_the_answer_s_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.assistant.app import agent, runtime
    from server.assistant.app.tools import Receipt

    seen: list[float] = []

    async def _afford(org: str, namespace: str) -> None:
        return None

    class _Tools:
        org, namespace = "o", "n"

        async def call(self, op: str, args: dict[str, Any], *, origin: str) -> Receipt:
            seen.append(cut_deadline.left_s())
            return Receipt(op, args, {}, origin, 0)

    monkeypatch.setattr(runtime, "_afford", _afford)
    state = agent.State(ends=asyncio.get_running_loop().time() + 3.0)
    await agent._call(_Tools(), "memory.search", {}, origin="model", state=state)  # type: ignore[arg-type]
    assert len(seen) == 1 and 2.5 < seen[0] <= 3.0

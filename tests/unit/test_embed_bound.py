"""A slow embedder does not hold the search: every embed a search makes is bounded per
attempt and retried once; the query embed then answers a 503 the caller can retry, and a
side leg's embed drops its leg."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import EmbedTimeoutError
from server.memory.app.search.embed import _bounded_embed
from server.observability import degradations

_SEARCH_PKG = Path(__file__).resolve().parents[2] / "server" / "memory" / "app" / "search"


class _Embedder:
    def __init__(self, delays: list[float]) -> None:
        self.delays = list(delays)
        self.calls = 0

    async def embed(self, text: str) -> list[float]:
        self.calls += 1
        d = self.delays.pop(0) if self.delays else 0.0
        await asyncio.sleep(d)
        return [0.1, 0.2]


@pytest.fixture
def bound(monkeypatch: pytest.MonkeyPatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 0.05)
    monkeypatch.setattr(settings, "memory_search_embed_bound_retries", 1)
    yield


def test_a_fast_embed_passes_through(bound) -> None:
    e = _Embedder([0.0])
    assert asyncio.run(_bounded_embed(e, "q")) == [0.1, 0.2] and e.calls == 1


def test_one_slow_attempt_is_cancelled_and_retried(bound) -> None:
    e = _Embedder([1.0, 0.0])
    work: dict = {}
    assert asyncio.run(_bounded_embed(e, "q", work)) == [0.1, 0.2]
    assert e.calls == 2 and work["embed_timeouts"] == 1


def test_two_slow_attempts_answer_503_embed_timeout(bound) -> None:
    e = _Embedder([1.0, 1.0])
    with pytest.raises(EmbedTimeoutError) as ei:
        asyncio.run(_bounded_embed(e, "q"))
    assert ei.value.status_code == 503 and ei.value.code == "EMBED_TIMEOUT"
    assert ei.value.message.endswith("on 2 attempt(s)")
    assert e.calls == 2


def test_a_zero_bound_keeps_the_unbounded_call(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_embed_bound_s", 0)
    e = _Embedder([0.02])
    assert asyncio.run(_bounded_embed(e, "q")) == [0.1, 0.2]


class _Stalled:
    """An embedder that never answers."""

    model_name = "m"

    async def embed(self, text: str) -> list[float]:
        await asyncio.Event().wait()
        return []


def _leg_ctx(**kw: Any) -> Any:
    return SimpleNamespace(
        input=SimpleNamespace(org="o", namespace="n", agent="a", user_id="-", query="q", run_id=""),
        embedder=_Stalled(),
        actual_work={"embedding_calls": 0, "vector_queries": 0},
        namespaces=["n"],
        **kw,
    )


@pytest.mark.asyncio
async def test_a_stalled_sub_query_embed_drops_only_its_leg(bound) -> None:
    from server.memory.app.search import supplemental

    ctx = _leg_ctx()
    degradations.begin()
    async with asyncio.timeout(1):
        assert await supplemental._supplemental_leg(ctx, "the move", 5, set()) == []
    assert ctx.actual_work["embed_timeouts"] == 2
    assert degradations.current()[0].startswith("embedder: sub_query_dropped (EMBED_TIMEOUT")


@pytest.mark.asyncio
async def test_a_stalled_set_expansion_phrase_keeps_the_main_hits(bound) -> None:
    from server.memory.app.search import supplemental

    main = SimpleNamespace(
        namespace="n", memory_key="k", content_excerpt="v", rank_score=0.5, score_components={}
    )
    ctx = _leg_ctx(set_expansion_phrases=["apple pie"], all_hits=[main])
    degradations.begin()
    async with asyncio.timeout(1):
        await supplemental._run_set_expansion(ctx)
    assert ctx.all_hits == [main] and ctx.actual_work["set_expansion_added"] == 0
    assert ctx.actual_work["embed_timeouts"] == 2
    assert degradations.current()[0].startswith("embedder: sub_query_dropped (EMBED_TIMEOUT")


class _StalledOn:
    """An embedder that never answers for `stalled` and answers at once for the rest."""

    model_name = "m"

    def __init__(self, stalled: str) -> None:
        self.stalled = stalled

    async def embed(self, text: str) -> list[float]:
        if text == self.stalled:
            await asyncio.Event().wait()
        return [0.1, 0.2]


def _entity_store(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """An entity_vectors store that answers every read with one close edge; returns the
    vectors it was queried with."""
    from server.memory.app.search import ann_entity_boosts

    queried: list[Any] = []

    async def _query_all(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        queried.append(params["q"])
        return [{"namespace": "n", "memory_key": "k", "distance": 0.1}]

    monkeypatch.setattr(
        ann_entity_boosts, "get_client", lambda: SimpleNamespace(query_all=_query_all)
    )
    return queried


@pytest.mark.asyncio
async def test_a_stalled_entity_embed_drops_only_that_entity(
    bound, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app.search import ann_entity_boosts

    queried = _entity_store(monkeypatch)
    work: dict[str, Any] = {}
    degradations.begin()
    async with asyncio.timeout(1):
        boosts = await ann_entity_boosts._ann_entity_boosts(
            org="o",
            namespaces=["n"],
            agent="a",
            user_id=None,
            query_entities=["lab", "pool"],
            embedder=_StalledOn("lab"),
            actual_work=work,
        )
    assert queried == [[0.1, 0.2]] and set(boosts) == {("n", "k")}
    assert work["embed_timeouts"] == 2
    assert degradations.current()[0].startswith(
        "memory.search: entity_boost_dropped (EMBED_TIMEOUT"
    )


@pytest.mark.asyncio
async def test_the_launched_entity_boost_counts_into_the_search(
    bound, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app.search import side_legs

    _entity_store(monkeypatch)
    ctx = _leg_ctx(effective_entity_filter=["lab"], identity_by_ns={})
    task = side_legs._launch_entity_boost(ctx)
    assert task is not None
    async with asyncio.timeout(1):
        assert await task == {}
    assert ctx.actual_work["embed_timeouts"] == 2


@pytest.mark.asyncio
async def test_a_stalled_date_difference_operand_drops_the_leg(bound) -> None:
    from server.memory.app.search import computed

    ctx = _leg_ctx(
        temporal_diff_cache={},
        temporal_diff_spec={"operands": ["the move", "the wedding"], "to_observation": False},
        obs_date=None,
    )
    degradations.begin()
    async with asyncio.timeout(1):
        assert await computed._maybe_temporal_diff(ctx) is None
    assert degradations.current()[0].startswith(
        "memory.search: temporal_diff_dropped (EMBED_TIMEOUT"
    )


def test_every_search_embed_goes_through_the_bound() -> None:
    """Each embed a search makes waits at most the bound: the only `.embed(` call under
    server/memory/app/search is the one inside `_bounded_embed`."""
    callers: set[tuple[str, str]] = set()
    for path in sorted(_SEARCH_PKG.glob("*.py")):
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(fn):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "embed"
                ):
                    callers.add((path.name, fn.name))
    assert callers == {("embed.py", "_bounded_embed")}

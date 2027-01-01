"""The computed-answer legs of memory.search name a failed read in `degraded`: the hits
answer without the date difference, and calibration without the support count."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.llm.embedding_route import Reads
from server.memory.app.search import computed
from server.observability import degradations


class _Embedder:
    model_name = "fake"

    async def embed(self, text: str) -> list[float]:
        raise RuntimeError("embedder down")


@pytest.mark.asyncio
async def test_a_date_difference_whose_operands_did_not_embed_is_named() -> None:
    ctx: Any = SimpleNamespace(
        temporal_diff_cache={},
        temporal_diff_spec={"operands": ["the move", "the wedding"], "to_observation": False},
        input=SimpleNamespace(
            org="o",
            namespace="n",
            agent="a",
            user_id="-",
            run_id="",
            session_id=None,
            session_ids=[],
        ),
        embedder=_Embedder(),
        reads=Reads.of("o", ("n",)),
        actual_work={"embedding_calls": 0},
        obs_date=None,
    )
    degradations.begin()
    assert await computed._maybe_temporal_diff(ctx) is None
    assert degradations.current() == ["memory.search: temporal_diff_dropped (RuntimeError)"]


@pytest.mark.asyncio
async def test_a_support_count_that_failed_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none(ctx: Any) -> None:
        return None

    async def _down(input: Any, hits: Any) -> int:
        raise TimeoutError("support read timed out")

    monkeypatch.setattr(computed, "_apply_min_similarity_floor", lambda hits, *a, **k: hits)
    monkeypatch.setattr(computed, "_noise_floor", lambda *a: 0.0)
    monkeypatch.setattr(computed, "_floor_mode", lambda *a: "")
    monkeypatch.setattr(computed, "_maybe_temporal_diff", _none)
    monkeypatch.setattr(computed, "_maybe_derived_aggregate", _none)
    monkeypatch.setattr(computed, "_evidence_support_count", _down)
    ctx: Any = SimpleNamespace(
        input=SimpleNamespace(top_k=5, namespace="n", min_similarity=None),
        clock=SimpleNamespace(mark=lambda *_: None),
        actual_work={},
        page_tail=[],
    )
    degradations.begin()
    hits, aggregate, support = await computed._floor_and_computed_evidence(
        ctx, SimpleNamespace(ns_calibration={}), []
    )
    assert (hits, aggregate, support) == ([], None, 0)
    assert degradations.current() == ["memory.search: evidence_support_unread (TimeoutError)"]


def _phase(monkeypatch: pytest.MonkeyPatch, leg: Any, count: Any) -> Any:
    """Phase 20's context with the date difference leg `leg` and the support count `count`."""

    async def _none(ctx: Any) -> None:
        return None

    monkeypatch.setattr(computed, "_apply_min_similarity_floor", lambda hits, *a, **k: hits)
    monkeypatch.setattr(computed, "_noise_floor", lambda *a: 0.0)
    monkeypatch.setattr(computed, "_floor_mode", lambda *a: "")
    monkeypatch.setattr(computed, "_maybe_temporal_diff", leg)
    monkeypatch.setattr(computed, "_maybe_derived_aggregate", _none)
    monkeypatch.setattr(computed, "_evidence_support_count", count)
    return SimpleNamespace(
        input=SimpleNamespace(top_k=5, namespace="n", min_similarity=None),
        clock=SimpleNamespace(mark=lambda *_: None),
        actual_work={},
        page_tail=[],
    )


@pytest.mark.asyncio
async def test_a_computed_leg_that_fails_stops_the_support_count_and_its_error_escapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The support count runs beside the computed legs; a leg's refusal stops it and escapes
    as it was raised. Fails when the count outlives the phase or its cleanup takes the
    leg's error's place."""
    from server.core.errors import VectorInputTooLargeError

    counting, stopped = asyncio.Event(), asyncio.Event()
    refusal = VectorInputTooLargeError("aggregate input exceeds 256 names")

    async def count(input: Any, hits: Any) -> int:
        counting.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        return 0

    async def leg(ctx: Any) -> None:
        await counting.wait()  # the count runs beside the leg
        raise refusal

    ctx = _phase(monkeypatch, leg, count)
    async with asyncio.timeout(2):
        with pytest.raises(VectorInputTooLargeError) as raised:
            await computed._floor_and_computed_evidence(ctx, SimpleNamespace(ns_calibration={}), [])
    assert raised.value is refusal
    assert stopped.is_set()


@pytest.mark.asyncio
async def test_a_cancel_during_the_counts_cleanup_keeps_the_legs_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request cancelled twice while the stopped count cleans up still raises the leg's
    refusal, once the count has stopped. Fails when the cleanup's wait is cancelled and its
    `CancelledError` takes the refusal's place."""
    from server.core.errors import VectorInputTooLargeError

    counting, cleaning, release, stopped = (asyncio.Event() for _ in range(4))
    refusal = VectorInputTooLargeError("aggregate input exceeds 256 names")

    async def count(input: Any, hits: Any) -> int:
        counting.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            stopped.set()
        return 0

    async def leg(ctx: Any) -> None:
        await counting.wait()
        raise refusal

    ctx = _phase(monkeypatch, leg, count)
    request = asyncio.create_task(
        computed._floor_and_computed_evidence(ctx, SimpleNamespace(ns_calibration={}), [])
    )
    try:
        async with asyncio.timeout(2):
            await cleaning.wait()
            assert request.cancel()
            await asyncio.sleep(0)
            assert request.cancel()
            release.set()
            with pytest.raises(VectorInputTooLargeError) as raised:
                await request
        assert raised.value is refusal
        assert stopped.is_set()
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_cancelled_request_stops_the_support_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request cancelled while a computed leg reads stops the count beside it."""
    counting, stopped = asyncio.Event(), asyncio.Event()

    async def count(input: Any, hits: Any) -> int:
        counting.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        return 0

    async def leg(ctx: Any) -> None:
        await asyncio.Event().wait()

    ctx = _phase(monkeypatch, leg, count)
    request = asyncio.create_task(
        computed._floor_and_computed_evidence(ctx, SimpleNamespace(ns_calibration={}), [])
    )
    async with asyncio.timeout(2):
        await counting.wait()
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    assert stopped.is_set()

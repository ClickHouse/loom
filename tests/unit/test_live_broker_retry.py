"""A live leg runs once more after a transient failure, a runner's or a dropped
connection, while `live_leg_min_ms` is left; it is still one leg with one audit row. A
permanent failure, a rate limit and a deadline are never run again."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from server.live.app import broker
from server.live.domain.model import EngineAnswer, Leg, LegContext
from server.settings import settings
from tests.fixtures.live.engine import Answer, Fail, RateLimit, ScriptedEngine
from tests.fixtures.live.registrations import leg, reach, registration


@pytest.fixture
def engine() -> ScriptedEngine:
    return ScriptedEngine()


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The subject of every audit row the broker writes."""
    written: list[dict[str, Any]] = []

    async def emit(
        event: str, org: str, namespace: str, actor: str, subjects: list[Any], *_: Any
    ) -> None:
        written.extend(subjects)

    monkeypatch.setattr(broker, "_emit", emit)
    return written


async def _run(engine: Any, reg: Any = None, seconds: float = 3) -> Any:
    one = leg(reg or registration(), engine)
    [result] = await broker.run([one], time.monotonic() + seconds, reach())
    while pending := [t for t in broker._TASKS if not t.done()]:
        await asyncio.gather(*pending, return_exceptions=True)
    return result


async def test_transient_retried_once(engine: ScriptedEngine, rows: list[dict[str, Any]]) -> None:
    engine.script("live:docs", Fail(transient=True), Answer(items=2))
    result = await _run(engine)
    assert (result.state, result.rows) == ("searched", 2)
    assert engine.calls["live:docs"] == 2
    assert result.stats is not None and result.stats.upstream_calls == 2
    assert len(rows) == 1 and rows[0]["state"] == "searched"
    first, second = engine.attempts["live:docs"]
    assert (first.attempt, second.attempt) == (0, 1)
    assert first.nonce != second.nonce
    assert broker._breaker(registration()).consecutive_failures == 0


async def test_second_transient_not_retried(engine: ScriptedEngine) -> None:
    engine.script("live:docs", Fail(transient=True))
    result = await _run(engine)
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert engine.calls["live:docs"] == 2
    # One leg, one breaker verdict.
    assert broker._breaker(registration()).consecutive_failures == 1


async def test_a_dropped_connection_is_retried(engine: ScriptedEngine) -> None:
    calls: list[int] = []

    async def runner(one: Leg, ctx: LegContext) -> EngineAnswer:
        calls.append(ctx.attempt)
        if not ctx.attempt:
            raise ConnectionResetError("the peer closed the connection")
        return EngineAnswer()

    assert (await _run(runner)).state == "searched"
    assert calls == [0, 1]


@pytest.mark.parametrize("step", [Fail(cls="other"), Fail(), RateLimit(5)])
async def test_permanent_not_retried(engine: ScriptedEngine, step: Any) -> None:
    engine.script("live:docs", step, Answer(items=1))
    result = await _run(engine)
    assert result.state in ("unavailable", "rate_limited")
    assert engine.calls["live:docs"] == 1


async def test_no_retry_without_min_ms_left() -> None:
    calls: list[int] = []

    async def runner(one: Leg, ctx: LegContext) -> EngineAnswer:
        calls.append(ctx.attempt)
        # Fail transiently with less than `live_leg_min_ms` left.
        await asyncio.sleep(max(0.0, ctx.remaining_s() - settings.live_leg_min_ms / 2000))
        raise ConnectionResetError("the peer closed the connection")

    result = await _run(runner, seconds=1)
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert calls == [0]

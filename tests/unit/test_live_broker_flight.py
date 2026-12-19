"""Identical live legs that miss the cache share one upstream call in a process: a leg that
joins it never cancels it, and makes its own call when the shared one ran out of a shorter
deadline than its own."""

from __future__ import annotations

import asyncio
import time

import pytest

from server.live.app import broker
from server.live.domain.model import Leg
from tests.fixtures.live.engine import Answer, Hang, ScriptedEngine
from tests.fixtures.live.registrations import leg, operation, reach, registration

REG = registration("events")
OP = operation(cache_ttl_s=60)


@pytest.fixture
def engine() -> ScriptedEngine:
    return ScriptedEngine()


def _leg(engine: ScriptedEngine, leg_id: str) -> Leg:
    return leg(REG, engine, leg_id=leg_id, op=OP, params={"service": "api"})


async def test_identical_concurrent_legs_one_call(engine: ScriptedEngine) -> None:
    ids = [f"call-{n}" for n in range(5)]
    for leg_id in ids:
        engine.script(leg_id, Answer(delay_s=0.2, items=3))
    results = await broker.run([_leg(engine, i) for i in ids], time.monotonic() + 3, reach())
    assert sum(engine.calls.values()) == 1
    assert [(r.id, r.state, r.rows) for r in results] == [(i, "searched", 3) for i in ids]
    # The four legs that joined the call sent nothing of their own, and none of them was
    # served from the cache.
    assert sorted(r.stats.upstream_calls for r in results if r.stats) == [0, 0, 0, 0, 1]
    assert not any(r.from_cache for r in results)


async def test_follower_with_more_time_runs_own_call(engine: ScriptedEngine) -> None:
    engine.script("short", Hang())
    engine.script("long", Answer(items=1))
    began = time.monotonic()
    leader = asyncio.create_task(broker.run([_leg(engine, "short")], began + 0.6, reach()))
    await asyncio.sleep(0.05)
    [follower] = await broker.run([_leg(engine, "long")], began + 3, reach())
    [cut] = await leader
    assert (cut.state, cut.reason) == ("cut_off", "deadline")
    assert (follower.state, follower.rows) == ("searched", 1)
    assert engine.calls == {"short": 1, "long": 1}


async def test_leaving_waiter_does_not_cancel_leader(engine: ScriptedEngine) -> None:
    engine.script("leader", Answer(delay_s=0.6, items=2))
    began = time.monotonic()
    leader = asyncio.create_task(broker.run([_leg(engine, "leader")], began + 3, reach()))
    await asyncio.sleep(0.05)
    [left] = await broker.run([_leg(engine, "waiter")], began + 0.3, reach())
    assert (left.state, left.reason) == ("cut_off", "deadline")
    assert time.monotonic() - began < 0.5
    [answered] = await leader
    assert (answered.state, answered.rows) == ("searched", 2)
    assert "leader" not in engine.cancelled
    assert engine.calls == {"leader": 1}

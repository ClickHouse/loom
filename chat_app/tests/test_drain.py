"""A drain gives the turns in flight their grace, then hands the rest back uncounted."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest
from conftest import ask, eventually
from fake_loom import FakeLoom
from loom_chat_app import intake
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.scheduler import Scheduler
from loom_chat_app.store.base import Store, turn_id

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)


async def test_a_drain_returns_the_turn_it_could_not_finish(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(shutdown_grace_s=1)
    first = Scheduler(store, runner, runner.cfg, holder=runner.holder)
    serving = asyncio.create_task(first.run())
    fake_loom.gate.clear()
    event = ask(platform, "m1")
    tid = turn_id(event.platform, event.workspace, event.conversation, event.key)
    await intake.take(event, store, platform, first.wake)
    await eventually(lambda: tid in fake_loom.open_keys())

    started = asyncio.get_running_loop().time()
    await first.drain()
    await serving
    assert asyncio.get_running_loop().time() - started < 2

    drained = await store.turn(tid)
    assert drained is not None
    assert (drained.state, drained.attempts, drained.reason) == ("admitted", 0, "drained")
    await eventually(lambda: fake_loom.disconnects[tid] == 1 and not fake_loom.open_keys())

    fake_loom.gate.set()
    again = make_runner(holder="replica-b")
    second = Scheduler(store, again, again.cfg, holder=again.holder)
    serving = asyncio.create_task(second.run())
    await eventually(lambda: len(platform.posts) == 1)
    await second.drain()
    await serving
    assert fake_loom.completions[tid] == 1
    done = await store.turn(tid)
    assert done is not None and done.state == "posted"

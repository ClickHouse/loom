"""A drain gives the turns in flight their grace, then hands the rest back uncounted;
the next attempt first looks for an answer the cancelled one posted."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping

import pytest
from conftest import ask, eventually
from fake_loom import FakeLoom
from loom_chat_app import intake
from loom_chat_app.adapters.base import Posted, Target
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.renderer import ir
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
    # The progress message the first replica posted waits with the turn, and the
    # second replica's answer replaces it.
    await eventually(lambda: [p.metadata["part"] for p in platform.posts] == ["answer"])
    await second.drain()
    await serving
    assert fake_loom.completions[tid] == 1
    done = await store.turn(tid)
    assert done is not None and done.state == "posted"


async def test_a_turn_drained_after_its_post_settles_from_it_without_asking_again(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = make_runner()
    event = ask(platform, "m1")
    tid = turn_id(event.platform, event.workspace, event.conversation, event.key)
    await intake.take(event, store, platform, lambda: None)
    admitting = await store.pick_stored(runner.holder, 30)
    assert admitting is not None
    await runner.run_turn(admitting)
    answering = await store.pick(runner.holder, 30)
    assert answering is not None

    posting = platform.post

    async def post_then_hang(
        target: Target, payload: ir.Rendered, *, metadata: Mapping[str, str]
    ) -> Posted:
        await posting(target, payload, metadata=metadata)
        await asyncio.Future()  # the post is in chat; the drain cancels the call here
        raise AssertionError("unreachable")

    monkeypatch.setattr(platform, "post", post_then_hang)
    running = asyncio.create_task(runner.run_turn(answering))
    await eventually(lambda: any(p.metadata["part"] == "answer" for p in platform.posts))
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    drained = await store.turn(tid)
    assert drained is not None
    assert (drained.state, drained.attempts, drained.reason) == ("admitted", 0, "drained")

    again = await store.pick(runner.holder, 30)
    assert again is not None and again.attempts == 1
    await runner.run_turn(again)
    done = await store.turn(tid)
    assert done is not None and (done.state, done.reason) == ("posted", "found_post")
    assert fake_loom.requests == [tid]
    assert [p.metadata["part"] for p in platform.posts] == ["answer"]

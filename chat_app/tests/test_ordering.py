"""A requester's questions in one thread are answered in the order they were posted."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import timedelta

import pytest
from conftest import T0, ask, eventually
from fake_loom import FakeLoom
from loom_chat_app import intake
from loom_chat_app.adapters.base import PlatformEvent
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.scheduler import Scheduler
from loom_chat_app.store.base import Store, turn_id


def tid(e: PlatformEvent) -> str:
    return turn_id(e.platform, e.workspace, e.conversation, e.key)


@pytest.fixture
async def scheduler(
    store: Store, make_runner: Callable[..., Runner], fake_loom: FakeLoom
) -> AsyncIterator[Scheduler]:
    runner = make_runner()
    scheduler = Scheduler(store, runner, runner.cfg, holder=runner.holder)
    running = asyncio.create_task(scheduler.run())
    fake_loom.gate.clear()
    yield scheduler
    fake_loom.gate.set()
    await scheduler.drain()
    await running


async def take(
    store: Store, platform: MemoryPlatform, s: Scheduler, *events: PlatformEvent
) -> None:
    for e in events:
        await intake.take(e, store, platform, s.wake)


def answered(platform: MemoryPlatform) -> list[str]:
    return [p.metadata["turn_id"] for p in platform.posts if p.metadata["part"] == "answer"]


async def test_a_later_question_waits_for_the_requesters_earlier_one(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, scheduler: Scheduler
) -> None:
    q1 = ask(platform, "m1", thread_key="t1", posted_at=T0)
    q2 = ask(platform, "m2", thread_key="t1", posted_at=T0 + timedelta(seconds=1))
    q3 = ask(
        platform, "m3", thread_key="t1", requester="member-2", posted_at=T0 + timedelta(seconds=2)
    )
    await take(store, platform, scheduler, q1, q2, q3)
    await eventually(lambda: fake_loom.open_keys() == {tid(q1), tid(q3)})
    # Q2's admission pass ran while Q1 was being answered; its answering pass waits.
    held = await store.turn(tid(q2))
    assert held is not None and held.state == "admitted"
    await asyncio.sleep(0.6)
    assert tid(q2) not in fake_loom.requests
    fake_loom.key_gate(tid(q1)).set()
    await eventually(lambda: tid(q2) in fake_loom.open_keys())
    assert answered(platform) == [tid(q1)]
    fake_loom.gate.set()
    await eventually(lambda: len(platform.posts) == 3)
    order = answered(platform)
    assert order.index(tid(q1)) < order.index(tid(q2))


@pytest.mark.parametrize(
    "shape",
    ["redelivered_earlier", "follow_up_in_the_thread", "direct_conversation"],
)
async def test_the_earlier_question_runs_first(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, scheduler: Scheduler, shape: str
) -> None:
    later_at = T0 + timedelta(seconds=1)
    if shape == "direct_conversation":
        # The top of a direct conversation is one ordering scope.
        earlier = ask(platform, "m1", conversation="dm-1", thread_key="", kind="direct")
        later = ask(
            platform, "m2", conversation="dm-1", thread_key="", kind="direct", posted_at=later_at
        )
    else:
        # A top-level question's own key is the thread its follow-ups carry.
        earlier = ask(platform, "m1")
        later = ask(platform, "m2", thread_key="m1", kind="follow_up", posted_at=later_at)
    events = (later, earlier) if shape == "redelivered_earlier" else (earlier, later)
    await take(store, platform, scheduler, *events)
    await eventually(lambda: fake_loom.open_keys() == {tid(earlier)})
    await asyncio.sleep(0.6)
    assert tid(later) not in fake_loom.requests
    fake_loom.gate.set()
    await eventually(lambda: len(platform.posts) == 2)
    assert answered(platform) == [tid(earlier), tid(later)]

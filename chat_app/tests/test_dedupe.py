"""Each chat event is one turn, answered once, however often and however it arrives."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace

import pytest
from conftest import Backend, ask, eventually
from fake_loom import FakeLoom
from loom_chat_app import intake
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import NewTurn, Store, StoreUnavailable, turn_id

TTL = 30


async def answer_all(store: Store, runner: Runner) -> None:
    """Run every due turn through both passes."""
    while (admitting := await store.pick_stored(runner.holder, TTL)) is not None:
        await runner.run_turn(admitting)
    while (answering := await store.pick(runner.holder, TTL)) is not None:
        await runner.run_turn(answering)


async def test_one_event_taken_twice_at_once_is_one_turn(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    event = ask(platform, "m1")
    await asyncio.gather(
        intake.take(event, store, platform, lambda: None),
        intake.take(event, store, platform, lambda: None),
    )
    assert len(platform.acks) == 2
    await answer_all(store, make_runner())
    assert len(fake_loom.requests) == 1
    assert len(platform.posts) == 1


async def test_a_redelivered_event_after_the_answer_asks_nothing(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    event = ask(platform, "m1")
    await intake.take(event, store, platform, lambda: None)
    await answer_all(store, make_runner())
    tid = turn_id(event.platform, event.workspace, event.conversation, event.key)
    assert (await store.turn(tid)).state == "posted"  # type: ignore[union-attr]
    woken: list[bool] = []
    await intake.take(event, store, platform, lambda: woken.append(True))
    assert len(platform.acks) == 2 and woken == []
    await answer_all(store, make_runner())
    assert len(fake_loom.requests) == 1 and len(platform.posts) == 1


async def test_a_post_delivered_as_a_mention_and_as_a_direct_message_is_one_turn(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    mention = ask(platform, "m1")
    await intake.take(mention, store, platform, lambda: None)
    await intake.take(replace(mention, kind="direct"), store, platform, lambda: None)
    await answer_all(store, make_runner())
    assert len(fake_loom.requests) == 1 and len(platform.posts) == 1


class _Down:
    async def put(self, new: NewTurn) -> bool:
        raise StoreUnavailable("ConnectionRefusedError")


async def test_an_event_the_store_cannot_take_is_not_acked(
    platform: MemoryPlatform, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(StoreUnavailable):
        await intake.take(ask(platform, "m1"), _Down(), platform, lambda: None)  # type: ignore[arg-type]
    platform.emit(ask(platform, "m2"))
    loop = asyncio.create_task(intake.run(platform, _Down(), lambda: None))  # type: ignore[arg-type]
    await eventually(lambda: "event_not_stored" in capsys.readouterr().err)
    loop.cancel()
    assert platform.acks == []


async def test_a_turn_key_lets_one_replica_answer_after_its_lease_lapsed(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    a, b = make_runner("replica-a"), make_runner("replica-b")
    event = ask(platform, "m1")
    tid = turn_id(event.platform, event.workspace, event.conversation, event.key)
    await intake.take(event, store, platform, lambda: None)
    fake_loom.gate.clear()
    admitting = await store.pick_stored(a.holder, TTL)
    assert admitting is not None
    await a.run_turn(admitting)
    answering = await store.pick(a.holder, TTL)
    assert answering is not None
    running = asyncio.create_task(a.run_turn(answering))
    await eventually(lambda: tid in fake_loom.open_keys())
    # A's lease lapses while its answer is still being written; B takes the turn.
    await backend.lapse_leases()
    assert await store.reap(max_attempts=5) == [(tid, "stored")]
    await answer_all(store, b)
    assert fake_loom.refused["running"] == 1
    held = await store.turn(tid)
    assert held is not None and (held.state, held.reason) == ("admitted", "loom_running")
    # A's answer ends: its fence takes the released lease back, and A posts once.
    fake_loom.gate.set()
    await running
    done = await store.turn(tid)
    assert done is not None and (done.state, done.run_id) == ("posted", "run-1")
    assert len(platform.posts) == 1
    assert fake_loom.completions[tid] == 1

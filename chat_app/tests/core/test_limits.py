"""The protective limits: a turn waits for an answer slot, is told the app is busy once
its wait runs out, and a person past their questions in the window is told once and
marked; a limited question is never answered later. Each case runs on both stores."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from conftest import T0, Backend, eventually
from fake_loom import FakeLoom
from loom_chat_app import metrics
from loom_chat_app.adapters.base import MessageRef, PlatformError, Posted, Target
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.scheduler import Scheduler
from loom_chat_app.store.base import Store, StoreUnavailable, Turn
from loom_chat_app.store.embedded import iso

from core.turns import TTL, put, turn

NOTICE = "You can ask 6 questions every 60 seconds. Ask this one again in a moment."
BUSY = "I'm busy right now; try again in a minute."
QUEUED = "I'll answer this after the current question."


async def waited(backend: Backend, seconds: float) -> None:
    """Every turn's wait for a slot began `seconds` earlier than it did."""
    if backend.kind == "postgres":
        await backend.pg(
            "UPDATE chat_turns SET queued_since = queued_since - make_interval(secs => $1) "
            "WHERE queued_since IS NOT NULL",
            float(seconds),
        )
        return
    rows = backend.lite(
        "SELECT turn_id, queued_since FROM chat_turns WHERE queued_since IS NOT NULL"
    )
    for row in rows:
        began = datetime.strptime(row["queued_since"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        earlier = iso(began - timedelta(seconds=seconds))
        backend.lite("UPDATE chat_turns SET queued_since = ? WHERE turn_id = ?", (earlier, row[0]))


async def admit_all(store: Store, runner: Runner) -> None:
    """Every stored turn's admission pass, in the order the store hands them out."""
    while (admitting := await store.pick_stored(runner.holder, TTL)) is not None:
        await runner.run_turn(admitting)


async def answer_all(store: Store, runner: Runner) -> None:
    while (answering := await store.pick(runner.holder, TTL)) is not None:
        await runner.run_turn(answering)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def texts(platform: MemoryPlatform) -> list[str]:
    """The notes posted: neither an answer nor a progress message."""
    return [p.text for p in platform.posts if p.metadata.get("part") not in ("answer", "progress")]


def answers(platform: MemoryPlatform) -> int:
    return sum(p.metadata.get("part") == "answer" for p in platform.posts)


def limited(platform: MemoryPlatform) -> list[tuple[MessageRef, str]]:
    """The marks of the limited questions."""
    return [m for m in platform.marks if m[1] == "hourglass"]


async def test_a_turn_behind_a_full_slot_waits_admitted_and_runs_once_the_slot_frees(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(limits={"inflight_per_replica": 1})
    scheduler = Scheduler(store, runner, runner.cfg, holder=runner.holder)
    fake_loom.gate.clear()
    running = asyncio.create_task(scheduler.run())
    try:
        first = await put(store, platform, "m1")
        scheduler.wake()
        await eventually(lambda: fake_loom.open_keys() == {first})
        second = await put(store, platform, "m2", requester="member-2", conversation="dm-2")
        scheduler.wake()

        async def admitted() -> bool:
            return (await turn(store, second)).state == "admitted"

        # Its admission pass ran while the one slot was held; its answer waits.
        await eventually(admitted)
        await asyncio.sleep(0.6)
        assert fake_loom.requests == [first] and runner.slots.in_use == 1
        fake_loom.gate.set()
        await eventually(lambda: answers(platform) == 2)
        assert fake_loom.requests == [first, second]
    finally:
        fake_loom.gate.set()
        await scheduler.drain()
        await running
    assert runner.slots.in_use == 0


async def test_a_turn_whose_wait_for_a_slot_ran_out_is_told_the_app_is_busy(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    await admit_all(store, runner)
    assert await store.expire_queued(runner.holder, queue_wait_s=30, ttl_s=TTL) is None
    await waited(backend, 31)
    expired = await store.expire_queued(runner.holder, queue_wait_s=30, ttl_s=TTL)
    assert expired is not None and expired.turn_id == tid
    await runner.expire(expired)
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("failed", "rate_limited", "queue_wait")
    assert texts(platform) == [BUSY]
    assert fake_loom.requests == []
    assert await store.pick(runner.holder, TTL) is None


async def test_one_failed_busy_note_leaves_no_other_expired_turn_behind(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = make_runner()
    scheduler = Scheduler(store, runner, runner.cfg, holder=runner.holder)
    first = await put(store, platform, "m1", posted_at=at(0))
    second = await put(
        store, platform, "m2", requester="member-2", conversation="dm-2", posted_at=at(1)
    )
    await admit_all(store, runner)
    await waited(backend, 31)
    post = platform.post
    failed: list[Target] = []

    async def fails_first(target: Target, *args: Any, **kwargs: Any) -> Posted:
        if not failed:
            failed.append(target)
            raise RuntimeError("adapter fault")
        return await post(target, *args, **kwargs)

    monkeypatch.setattr(platform, "post", fails_first)
    await scheduler._expire()
    # The oldest wait's note failed: that turn stays leased until the reaper, and the
    # other is still told the app is busy and settled.
    stuck, told = await turn(store, first), await turn(store, second)
    assert (stuck.state, stuck.lease_holder) == ("running", runner.holder)
    assert (told.state, told.outcome, told.reason) == ("failed", "rate_limited", "queue_wait")
    assert texts(platform) == [BUSY]
    assert fake_loom.requests == []


async def test_a_follow_up_behind_the_asker_s_own_held_answer_is_answered_after_it(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner(limits={"queue_wait_s": 30})
    first = await put(store, platform, "m1", posted_at=at(0))
    follow_up = await put(store, platform, "m2", posted_at=at(1))
    other = await put(
        store, platform, "m3", requester="member-2", conversation="dm-2", posted_at=at(2)
    )
    await admit_all(store, runner)
    held = await store.pick(runner.holder, TTL)
    assert held is not None and held.turn_id == first
    # The first answer is held 45 s: the follow-up waits behind its asker's own turn,
    # and only the other asker's turn, behind a full slot, expires.
    await waited(backend, 45)
    expired = await store.expire_queued(runner.holder, queue_wait_s=30, ttl_s=TTL)
    assert expired is not None and expired.turn_id == other
    await runner.expire(expired)
    assert await store.expire_queued(runner.holder, queue_wait_s=30, ttl_s=TTL) is None
    await runner.run_turn(held)
    # The follow-up's wait began when the turn before it ended.
    assert await store.expire_queued(runner.holder, queue_wait_s=30, ttl_s=TTL) is None
    await answer_all(store, runner)
    states = [(await turn(store, t)).state for t in (first, follow_up, other)]
    assert states == ["posted", "posted", "failed"]
    assert fake_loom.requests == [first, follow_up]
    # The follow-up was told it waits for the asker's earlier answer.
    assert texts(platform) == [QUEUED, BUSY]


async def test_a_reaped_turn_is_counted_once_and_the_question_after_it_is_limited(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner(limits={"per_person": {"questions": 1, "window_s": 3600}})
    reaped = await put(store, platform, "m1", posted_at=at(0))
    assert await store.pick_stored("replica-gone", TTL) is not None
    await backend.lapse_leases()
    assert await store.reap(max_attempts=5) == [(reaped, "stored")]
    second = await put(store, platform, "m2", posted_at=at(1))
    await admit_all(store, runner)
    # The count leaves the turn's own row out, so its second pass is not limited by it.
    again = await turn(store, reaped)
    assert (again.state, again.attempts) == ("admitted", 1)
    limited = await turn(store, second)
    assert (limited.state, limited.outcome, limited.reason) == (
        "failed",
        "rate_limited",
        "limited_notice",
    )
    await answer_all(store, runner)
    assert (await turn(store, reaped)).state == "posted"
    assert fake_loom.requests == [reaped]


async def test_a_question_whose_first_pass_failed_before_its_count_is_counted_in_the_next(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner(limits={"per_person": {"questions": 1, "window_s": 3600}})
    answered = await put(store, platform, "m1", posted_at=at(0))
    await admit_all(store, runner)
    second = await put(store, platform, "m2", posted_at=at(1))
    platform.person_error = PlatformError("ratelimited", retryable=True)
    await admit_all(store, runner)
    waiting = await turn(store, second)
    assert (waiting.state, waiting.attempts, waiting.reason) == ("stored", 1, "ratelimited")
    platform.person_error = None
    await backend.make_due()
    await admit_all(store, runner)
    await answer_all(store, runner)
    done = await turn(store, second)
    assert (done.state, done.outcome, done.reason) == ("failed", "rate_limited", "limited_notice")
    assert limited(platform) == [(MessageRef("dm-1", "m2"), "hourglass")]
    assert fake_loom.requests == [answered]


async def test_past_the_limit_one_notice_then_marks_and_no_late_answer(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    tids = [await put(store, platform, f"m{i}", posted_at=at(i)) for i in range(1, 9)]
    await admit_all(store, runner)
    await answer_all(store, runner)
    done = [await turn(store, t) for t in tids]
    assert [t.state for t in done] == ["posted"] * 6 + ["failed", "failed"]
    assert [(t.outcome, t.reason) for t in done[6:]] == [
        ("rate_limited", "limited_notice"),
        ("rate_limited", "per_person"),
    ]
    # Each question admitted while an earlier one was open was told it waits.
    assert texts(platform) == [QUEUED] * 5 + [NOTICE]
    # Each answered question shows done; each limited one, the hourglass alone.
    assert platform.marks == [
        (MessageRef("dm-1", "m7"), "hourglass"),
        (MessageRef("dm-1", "m8"), "hourglass"),
        *((MessageRef("dm-1", f"m{i}"), "white_check_mark") for i in range(1, 7)),
    ]
    assert fake_loom.requests == tids[:6]
    assert await store.pick_stored(runner.holder, TTL) is None
    assert await store.pick(runner.holder, TTL) is None


async def test_a_burst_stored_at_once_is_counted_in_the_order_it_was_posted(
    store: Store, platform: MemoryPlatform, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(limits={"per_person": {"questions": 2, "window_s": 60}})
    # Stored newest first, as a redelivery can leave them.
    tids = [await put(store, platform, f"m{i}", posted_at=at(i)) for i in (3, 2, 1)]
    await admit_all(store, runner)
    states = {t: (await turn(store, t)).state for t in tids}
    assert [states[t] for t in reversed(tids)] == ["admitted", "admitted", "failed"]


async def test_two_replicas_counting_past_the_limit_at_once_post_one_notice(
    store: Store, platform: MemoryPlatform, make_runner: Callable[..., Runner]
) -> None:
    replicas = (make_runner("replica-a"), make_runner("replica-b"))
    for i in range(1, 9):
        await put(store, platform, f"m{i}", posted_at=at(i))
    for _ in range(6):
        admitting = await store.pick_stored(replicas[0].holder, TTL)
        assert admitting is not None
        await replicas[0].run_turn(admitting)
    racing: list[Turn] = []
    for replica in replicas:
        picked = await store.pick_stored(replica.holder, TTL)
        assert picked is not None
        racing.append(picked)
    await asyncio.gather(*(r.run_turn(t) for r, t in zip(replicas, racing, strict=True)))
    assert texts(platform) == [QUEUED] * 5 + [NOTICE]
    assert len(limited(platform)) == 2
    reasons = sorted([(await turn(store, t.turn_id)).reason for t in racing])
    assert reasons == ["limited_notice", "per_person"]


async def test_a_question_over_the_longest_is_refused_before_any_loom_call(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    longest = await put(store, platform, "m1", text="a" * 20_000, posted_at=at(0))
    too_long = await put(store, platform, "m2", text="a" * 20_001, posted_at=at(1))
    await admit_all(store, runner)
    await answer_all(store, runner)
    done = await turn(store, too_long)
    assert (done.state, done.outcome, done.reason) == ("failed", "too_long", "question_too_long")
    assert texts(platform) == ["Your message is over 20,000 characters; send the relevant part."]
    assert fake_loom.requests == [longest]


async def test_the_slot_gauge_counts_the_held_slots_while_the_store_is_out(
    store: Store, make_runner: Callable[..., Runner], monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = make_runner(limits={"inflight_per_replica": 2})
    scheduler = Scheduler(store, runner, runner.cfg, holder=runner.holder)
    held: list[int] = []

    class Gauge:
        def set(self, amount: int, attributes: dict[str, str] | None = None) -> None:
            held.append(amount)

    async def out() -> None:
        raise StoreUnavailable("unreachable")

    monkeypatch.setattr(metrics, "IN_FLIGHT", Gauge())
    monkeypatch.setattr(store, "due", out)
    runner.slots.take()
    with pytest.raises(StoreUnavailable):
        await scheduler._queue_gauges()
    assert held == [1]

"""Stop: the asker's click on the Stop button, or the platform's stop of the session,
closes the Loom stream within two seconds and posts `Stopped.`; anyone else's click is
refused privately and the answer goes on. Each case runs on both stores."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import Backend, eventually
from core.test_limits import waited
from core.turns import QUESTION, TTL, put, turn
from fake_loom import FakeLoom
from loom_chat_app import intake, metrics
from loom_chat_app.adapters.base import MessageRef, PlatformError, PlatformEvent, Posted
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import State, Store

CHART = Path(__file__).parent / "fixtures" / "answers" / "chart.json"


@pytest.fixture
def stops(monkeypatch: pytest.MonkeyPatch) -> Counter[tuple[str, str]]:
    """`loom.chat_app.stops` by source and result, counted during the test."""
    seen: Counter[tuple[str, str]] = Counter()

    class Recorder:
        def add(self, amount: int, attributes: dict[str, str]) -> None:
            seen[attributes["source"], attributes["result"]] += amount

    monkeypatch.setattr(metrics, "STOPS", Recorder())
    return seen


def click(platform: MemoryPlatform, turn_id: str, by: str = "member-1") -> PlatformEvent:
    """A click on the turn's progress message's Stop button."""
    [message] = [p for p in platform.posts if p.metadata.get("part") == "progress"]
    return action(message.posted.conversation, message.posted.key, turn_id, by)


def action(conversation: str, key: str, turn_id: str, by: str) -> PlatformEvent:
    return PlatformEvent(
        "action",
        "testing",
        "workspace-1",
        conversation,
        key,
        key,
        by,
        datetime.now(UTC),
        False,
        "",
        "tag-click",
        action="stop",
        value=turn_id,
    )


def session_stopped(thread: str, by: str = "member-1") -> PlatformEvent:
    """The platform's stop of the session in `thread` of the direct conversation."""
    return PlatformEvent(
        "stop", "testing", "workspace-1", "dm-1", "", thread, by, datetime.now(UTC), False, "", "t"
    )


async def running(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, runner: Runner
) -> tuple[str, asyncio.Task[None]]:
    """A turn whose answer Loom holds open, and the task running it."""
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    fake_loom.gate.clear()
    task = asyncio.create_task(runner.run_turn(answering))
    await eventually(lambda: tid in fake_loom.open_keys())
    return tid, task


def texts(platform: MemoryPlatform) -> list[str]:
    return [p.text for p in platform.posts]


async def assert_stopped(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, tid: str, source: str
) -> None:
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("posted", "stopped", source)
    assert texts(platform) == ["Stopped."]
    assert platform.marks == [(MessageRef("dm-1", "m1"), "white_check_mark")]
    assert platform.statuses[-1][1] == "idle"
    assert done.marks["open"] == {}
    assert fake_loom.completions[tid] == 0


async def test_the_asker_s_button_closes_the_stream_within_two_seconds(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    stops: Counter[tuple[str, str]],
) -> None:
    runner = make_runner()
    tid, task = await running(store, platform, fake_loom, runner)
    clicked = click(platform, tid)
    started = asyncio.get_running_loop().time()
    await intake.take(clicked, store, platform, lambda: None, on_stop=runner.progress.on_stop)
    await eventually(lambda: fake_loom.disconnects[tid] == 1, 2)
    await task
    assert asyncio.get_running_loop().time() - started < 2
    assert platform.acks[-1] == clicked
    await assert_stopped(store, platform, fake_loom, tid, "button")
    assert stops == {("button", "stopped"): 1}


async def test_the_platform_s_stop_of_the_session_stops_the_answer(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    stops: Counter[tuple[str, str]],
) -> None:
    runner = make_runner()
    tid, task = await running(store, platform, fake_loom, runner)
    # The session of a question at the top of the conversation is the question's thread.
    await runner.progress.stop(session_stopped("m1"))
    await asyncio.wait_for(task, 2)
    assert fake_loom.disconnects[tid] == 1
    await assert_stopped(store, platform, fake_loom, tid, "platform")
    assert stops == {("platform", "stopped"): 1}


async def test_a_stop_by_anyone_else_is_refused_privately_and_the_answer_goes_on(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    stops: Counter[tuple[str, str]],
) -> None:
    runner = make_runner()
    tid, task = await running(store, platform, fake_loom, runner)
    await runner.progress.stop(click(platform, tid, by="member-2"))
    await runner.progress.stop(session_stopped("m1", by="member-2"))
    refused = [p for p in platform.posts if p.private_to]
    assert [(p.payload.entry, p.private_to) for p in refused] == [("stop_refused", "member-2")]
    fake_loom.gate.set()
    await task
    done = await turn(store, tid)
    assert (done.state, done.outcome) == ("posted", "ok")
    assert stops == {("button", "refused"): 1, ("platform", "ended"): 1}


async def test_a_platform_stop_naming_nobody_changes_nothing(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    stops: Counter[tuple[str, str]],
) -> None:
    runner = make_runner()
    tid, task = await running(store, platform, fake_loom, runner)
    await runner.progress.stop(session_stopped("m1", by=""))
    await runner.progress.poll_stops()
    held = await turn(store, tid)
    assert (held.state, held.stop_requested_at) == ("running", None)
    assert tid in fake_loom.open_keys() and not task.done()
    fake_loom.gate.set()
    await task
    done = await turn(store, tid)
    assert (done.state, done.outcome) == ("posted", "ok")
    assert fake_loom.disconnects[tid] == 0 and "Stopped." not in texts(platform)
    assert stops == {("platform", "ended"): 1}


async def test_a_stop_once_the_stream_ended_is_ignored_and_the_answer_posts_whole(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    stops: Counter[tuple[str, str]],
) -> None:
    runner = make_runner()
    tid, task = await running(store, platform, fake_loom, runner)
    post_parts = runner.post_parts
    posting, release = asyncio.Event(), asyncio.Event()

    async def held(*args: Any, **kwargs: Any) -> list[Posted]:
        posting.set()
        await release.wait()
        return await post_parts(*args, **kwargs)

    monkeypatch.setattr(runner, "post_parts", held)
    fake_loom.gate.set()
    # Loom's stream ended; the answer's post is under way.
    await asyncio.wait_for(posting.wait(), 5)
    await runner.progress.stop(click(platform, tid))
    await runner.progress.poll_stops()
    release.set()
    await task
    done = await turn(store, tid)
    assert (done.state, done.outcome) == ("posted", "ok")
    assert [p.metadata.get("part") for p in platform.posts] == ["answer"]
    assert "Stopped." not in texts(platform)
    assert (fake_loom.completions[tid], fake_loom.disconnects[tid]) == (1, 0)
    assert stops == {("button", "ended"): 1}


async def test_a_stop_while_the_charts_post_comes_too_late_and_they_post(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    stops: Counter[tuple[str, str]],
) -> None:
    runner = make_runner()
    fake_loom.charts = [json.loads(CHART.read_text("utf-8"))["chart"]]
    tid, task = await running(store, platform, fake_loom, runner)
    [progress] = [p for p in platform.posts if p.metadata.get("part") == "progress"]
    upload = platform.upload
    uploading, release = asyncio.Event(), asyncio.Event()

    async def held(png: bytes, *, title: str, alt: str) -> Posted:
        uploading.set()
        await release.wait()
        return await upload(png, title=title, alt=alt)

    monkeypatch.setattr(platform, "upload", held)
    fake_loom.gate.set()
    # The answer shows and its progress message is gone; a click sent before it went
    # arrives while the chart uploads.
    await asyncio.wait_for(uploading.wait(), 5)
    assert progress not in platform.posts
    stale = action(progress.posted.conversation, progress.posted.key, tid, "member-1")
    await runner.progress.stop(stale)
    await runner.progress.poll_stops()
    release.set()
    await task
    done = await turn(store, tid)
    assert (done.state, done.outcome) == ("posted", "ok")
    assert [p.metadata.get("part") for p in platform.posts] == ["answer", "chart"]
    assert stops == {("button", "ended"): 1}


async def test_a_stop_while_the_turn_waits_ends_it_with_no_loom_call(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    stops: Counter[tuple[str, str]],
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    assert (await turn(store, tid)).state == "admitted"
    await runner.progress.stop(click(platform, tid))
    await assert_stopped(store, platform, fake_loom, tid, "button")
    assert fake_loom.requests == [] and await store.pick(runner.holder, TTL) is None
    assert stops == {("button", "stopped"): 1}


# Where a pass is when the asker's Stop reaches it, with no answer running: the admission
# pass before it admits the turn, one whose grant check asks for a retry, the answering
# pass before it asks Loom, and one Loom had no room for.
PASSES = ("admitting", "retrying", "answering", "no_room")


@pytest.mark.parametrize("where", PASSES)
async def test_a_stop_that_reaches_a_pass_before_it_hands_the_turn_back_ends_it_there(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    stops: Counter[tuple[str, str]],
    where: str,
) -> None:
    runner = make_runner()
    tid = await put(store, platform)

    def stop_after(owner: Any, name: str) -> None:
        call = getattr(owner, name)

        async def then_stop(*args: Any, **kwargs: Any) -> Any:
            done = await call(*args, **kwargs)
            await runner.progress.stop(action("dm-1", "", tid, "member-1"))
            return done

        monkeypatch.setattr(owner, name, then_stop)

    if where == "admitting":
        stop_after(runner.progress, "begin")
    elif where == "retrying":  # Loom could not read the person's grants
        fake_loom.who = {"holds_own_grant": None}
        stop_after(platform, "message")
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    if where in ("answering", "no_room"):
        if where == "answering":
            stop_after(runner.progress, "begin")
        else:
            detail = {"code": "OVERLOADED", "reason": "answer_slots", "retry_after_s": 7}
            fake_loom.errors[QUESTION] = (503, detail)
            stop_after(runner.progress, "show_now")
        answering = await store.pick(runner.holder, TTL)
        assert answering is not None
        await runner.run_turn(answering)
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("posted", "stopped", "button")
    assert texts(platform) == ["Stopped."] and not done.marks.get("open")
    assert fake_loom.requests == ([tid] if where == "no_room" else [])
    assert stops == {("button", "stopped"): 1}


async def test_a_stopped_turn_whose_wait_ran_out_ends_stopped_not_busy(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner(limits={"queue_wait_s": 30})
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    # Asked while a pass held the turn, which handed it back to wait.
    assert await store.request_stop(tid) == "admitted"
    await waited(backend, 31)
    expired = await store.expire_queued(runner.holder, queue_wait_s=30, ttl_s=TTL)
    assert expired is not None
    await runner.expire(expired)
    await assert_stopped(store, platform, fake_loom, tid, "remote")


@pytest.mark.parametrize("retryable", [False, True])
async def test_a_stopped_turn_whose_note_the_platform_refuses_still_ends_stopped(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    retryable: bool,
) -> None:
    runner = make_runner(limits={"queue_wait_s": 30})
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    assert await store.request_stop(tid) == "admitted"
    await waited(backend, 31)
    expired = await store.expire_queued(runner.holder, queue_wait_s=30, ttl_s=TTL)
    assert expired is not None
    # `Stopped.` is best effort: the conversation was archived, or the platform failed.
    platform.fail["post"] = [PlatformError("is_archived", retryable=retryable)]
    await runner.expire(expired)
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("posted", "stopped", "remote")
    assert texts(platform) == [] and done.marks["open"] == {}
    assert platform.marks == [(MessageRef("dm-1", "m1"), "white_check_mark")]


async def test_two_stops_at_once_end_a_waiting_turn_once(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    stops: Counter[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    # The asker's click and the platform's stop of the session, handled together: each
    # records its Stop before either ends the turn.
    request_stop, recorded = store.request_stop, asyncio.Barrier(2)

    async def together(turn_id: str) -> State | None:
        state = await request_stop(turn_id)
        await recorded.wait()
        return state

    monkeypatch.setattr(store, "request_stop", together)
    both = (click(platform, tid), session_stopped("m1"))
    await asyncio.gather(*(runner.progress.stop(e) for e in both))
    done = await turn(store, tid)
    assert (done.state, done.outcome) == ("posted", "stopped")
    assert texts(platform) == ["Stopped."]
    assert platform.marks == [(MessageRef("dm-1", "m1"), "white_check_mark")]
    assert stops == {("button", "stopped"): 1, ("platform", "stopped"): 1}


async def test_a_stop_on_another_replica_reaches_the_answer_at_its_next_poll(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    a, b = make_runner("replica-a"), make_runner("replica-b")
    tid, task = await running(store, platform, fake_loom, a)
    await b.progress.stop(click(platform, tid))
    assert (await turn(store, tid)).stop_requested_at is not None
    await asyncio.sleep(0.2)
    assert not task.done()  # replica A has not polled yet
    await a.progress.poll_stops()
    await asyncio.wait_for(task, 2)
    await assert_stopped(store, platform, fake_loom, tid, "remote")


async def test_a_turn_picked_after_its_stop_ends_with_no_loom_call(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    # The Stop reached the store while a replica held the turn and was then lost.
    assert await store.request_stop(tid) == "admitted"
    # A replica that never checked the person ends it before its checks.
    other = make_runner("replica-b")
    answering = await store.pick(other.holder, TTL)
    assert answering is not None
    looked_up, confirmed = platform.lookups["person"], len(fake_loom.who_asked)
    await other.run_turn(answering)
    await assert_stopped(store, platform, fake_loom, tid, "remote")
    assert fake_loom.requests == [] and len(fake_loom.who_asked) == confirmed
    assert platform.lookups["person"] == looked_up


async def test_a_click_on_a_finished_turn_s_leftover_message_deletes_it(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    stops: Counter[tuple[str, str]],
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    # A process stopped between posting a progress message and recording it.
    vars = {"label": "Searching…", "stop": tid}
    target = runner.answer_target(admitting)
    left = await runner.post(admitting, target, "progress", vars, part="progress")
    assert left is not None
    await runner.run_turn(admitting)
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    await runner.run_turn(answering)
    assert (await turn(store, tid)).state == "posted"
    await runner.progress.stop(action(left.conversation, left.key, tid, "member-1"))
    assert left in platform.deleted
    assert [p.metadata["part"] for p in platform.posts] == ["answer"]
    # Clicked again, or after its turn's own clear: nothing is left, and nothing fails.
    await runner.progress.stop(action(left.conversation, left.key, tid, "member-1"))
    assert stops == {("button", "ended"): 2}


async def test_any_other_click_or_event_reaches_no_stop(
    store: Store, platform: MemoryPlatform
) -> None:
    handed: list[PlatformEvent] = []
    other = PlatformEvent(
        "action",
        "testing",
        "workspace-1",
        "dm-1",
        "m1",
        "m1",
        "member-1",
        datetime.now(UTC),
        False,
        "",
        "tag-other",
        action="approve",
        value="x",
    )
    await intake.take(other, store, platform, lambda: None, on_stop=handed.append)
    stop = session_stopped("m1")
    await intake.take(stop, store, platform, lambda: None, on_stop=handed.append)
    assert handed == [stop] and platform.acks == [other, stop]

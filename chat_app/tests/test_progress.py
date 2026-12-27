"""What a turn shows its asker while it is answered: the start mark, the session status
and the progress message, placed before Loom answers, kept to the newest step, and
cleared on every exit. Each case runs on both stores."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conftest import T0, Backend, eventually
from core.turns import QUESTION, TTL, both_passes, in_channel, put, turn
from fake_loom import FakeLoom
from loom.assistant import AssistantStep
from loom_chat_app import inventory, metrics, progress
from loom_chat_app.adapters.base import (
    ConversationInfo,
    ConversationKind,
    MessageRef,
    PlatformError,
    PlatformRateLimited,
    Posted,
    Target,
    ThreadRef,
)
from loom_chat_app.adapters.testing import MemoryPlatform, dm_conversation, member, message
from loom_chat_app.adapters.testing.memory import MemoryPost
from loom_chat_app.audience import Resolution
from loom_chat_app.lifecycle import Runner, TurnContext
from loom_chat_app.loom_client import Asker, Step
from loom_chat_app.progress import Label, label_of, label_text
from loom_chat_app.renderer import ir
from loom_chat_app.scheduler import Scheduler
from loom_chat_app.store.base import Store

ROWS: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "fixtures" / "outcomes.json").read_text(encoding="utf-8")
)
# The rows the app settles from at once: no room in Loom waits, and an answer another
# request is running is asked again.
ENDING = [
    r
    for r in ROWS
    if r["code"] != "OVERLOADED"
    and (r["code"], r["reason"]) != ("ANSWER_ALREADY_STARTED", "running")
]
WORKING = "Working on your question…"
QUEUED = "Queued; I'll start as soon as I can."
CONTEXT = TurnContext(
    "direct",
    Asker("person", "member-1@example.com"),
    message(MessageRef("dm-1", "m1"), "member-1", QUESTION, T0),
    Resolution(None, "thread", False, "direct"),
)


@pytest.fixture(autouse=True)
def short_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    """Progress updates at most every 0.2 s, so a held answer shows its newest step soon."""
    monkeypatch.setattr(progress, "PROGRESS_MIN_INTERVAL_S", 0.2)


@pytest.fixture
def firsts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The surface of each `loom.chat_app.first_signal` recorded during the test."""
    seen: list[str] = []

    class Recorder:
        def record(self, amount: float, attributes: dict[str, str]) -> None:
            seen.append(attributes["surface"])

    monkeypatch.setattr(metrics, "FIRST_SIGNAL", Recorder())
    return seen


def shown(platform: MemoryPlatform) -> list[str]:
    """The text of each progress message the platform shows."""
    return [p.text for p in platform.posts if p.metadata.get("part") == "progress"]


def parts(platform: MemoryPlatform) -> list[str]:
    return [p.metadata.get("part", "private") for p in platform.posts]


# The question `put` asks by default.
ASKED = MessageRef("dm-1", "m1")


async def opened(store: Store, tid: str) -> dict[str, Any]:
    return dict((await turn(store, tid)).marks.get("open") or {})


async def assert_cleared(
    store: Store,
    platform: MemoryPlatform,
    tid: str,
    end: str,
    question: MessageRef = ASKED,
) -> None:
    """The ended turn left no signal: no progress message, its session idle, and only the
    end mark on its question."""
    assert shown(platform) == []
    if platform.statuses:
        assert platform.statuses[-1][1] == "idle"
    assert platform.marks == [(question, end)]
    assert await opened(store, tid) == {}


# Where a question delivered in its thread was asked, by the surface its first signal is
# counted under: the conversation's kind and the question's thread.
SURFACES: dict[str, tuple[ConversationKind, str]] = {
    "im_top": ("direct", ""),
    "im_thread": ("direct", "m0"),
    "public": ("public", ""),
    "private": ("private", ""),
}


@pytest.mark.parametrize("surface", SURFACES)
async def test_the_signals_come_before_loom_answers_and_clear_after_it(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    firsts: list[str],
    surface: str,
) -> None:
    platform.latency_s = 0.1
    marking = platform.mark

    async def traced(ref: MessageRef, mark: str) -> None:
        fake_loom.trace.append(f"mark:{mark}")
        await marking(ref, mark)

    monkeypatch.setattr(platform, "mark", traced)
    kind, thread_key = SURFACES[surface]
    conversation = "dm-1" if kind == "direct" else "channel-1"
    if kind != "direct":
        platform.conversations[conversation] = ConversationInfo(kind, external=False)
    # A private conversation's answer is read for everyone in it, in its thread.
    runner = make_runner(audience={"private": "everyone"})
    asked = {"conversation": conversation, "thread_key": thread_key}
    tid = await put(store, platform, kind="direct" if kind == "direct" else "mention", **asked)
    fake_loom.gate.clear()
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    # The admission pass placed every signal; Loom was not asked yet.
    assert fake_loom.requests == []
    question = MessageRef(conversation, "m1")
    assert platform.marks == [(question, "eyes")]
    session = ThreadRef(conversation, thread_key or "m1")
    # The session's title is its question, set with no model call.
    assert platform.statuses == [(session, "processing", QUESTION)]
    assert shown(platform) == [WORKING] and firsts == [surface]
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    running = asyncio.create_task(runner.run_turn(answering))
    # The held answer's newest step shows; the stream's last one before its text.
    await eventually(lambda: shown(platform) == ["Writing the answer"])
    assert fake_loom.trace.index("mark:eyes") < fake_loom.trace.index("loom:first")
    fake_loom.gate.set()
    await running
    assert parts(platform) == ["answer"]
    await assert_cleared(store, platform, tid, "white_check_mark", question)
    # The answering pass set the status again, after any wait for a slot.
    assert [s[1] for s in platform.statuses] == ["processing", "processing", "idle"]
    assert {s[0] for s in platform.statuses} == {session} and firsts == [surface]


async def test_the_session_status_is_set_again_while_the_answer_runs(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(progress, "STATUS_REFRESH_S", 0.1)
    runner = make_runner()
    await put(store, platform)
    fake_loom.gate.clear()
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    running = asyncio.create_task(runner.run_turn(answering))
    # Each pass sets it with the question as its title, then the held answer sets it
    # again every 0.1 s with none, and the platform keeps the title.
    await eventually(lambda: len(platform.statuses) >= 5)
    fake_loom.gate.set()
    await running
    session = ThreadRef("dm-1", "m1")
    first, second, *held, last = platform.statuses
    assert first == second == (session, "processing", QUESTION)
    assert set(held) == {(session, "processing", "")} and last == (session, "idle", "")
    # Not once the answer ended.
    await asyncio.sleep(0.3)
    assert platform.statuses[-1] == last


async def test_a_turn_admitted_again_shows_queued_on_its_message_before_the_pass_ends(
    store: Store, platform: MemoryPlatform, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(limits={"inflight_per_replica": 1})
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    assert shown(platform) == [WORKING]
    # Its answering pass gave it back, as after a retryable failure, and every slot is
    # busy when it is admitted again.
    assert await store.pick(runner.holder, TTL) is not None
    back = await store.requeue(
        tid, runner.holder, to="stored", counted=True, delay_s=0, reason="internal", max_attempts=5
    )
    assert back == "stored"
    runner.slots.take()
    again = await store.pick_stored(runner.holder, TTL)
    assert again is not None
    platform.latency_s = 0.5  # each platform call outlasts the pass's own store calls
    await runner.run_turn(again)
    # The pass waited for the update, which its end would have cancelled.
    assert shown(platform) == [QUEUED]
    assert [p.metadata.get("part") for p in platform.posts] == ["progress"]


async def test_a_question_behind_a_full_slot_shows_queued_on_the_message_it_keeps(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(limits={"inflight_per_replica": 1})
    scheduler = Scheduler(store, runner, runner.cfg, holder=runner.holder)
    fake_loom.gate.clear()
    serving = asyncio.create_task(scheduler.run())
    try:
        first = await put(store, platform, "m1")
        scheduler.wake()
        await eventually(lambda: fake_loom.open_keys() == {first})
        second = await put(store, platform, "m2", requester="member-2", conversation="dm-2")
        scheduler.wake()

        def waiting() -> list[MemoryPost]:
            return [p for p in platform.posts if p.posted.conversation == "dm-2"]

        async def queued() -> bool:
            admitted = (await turn(store, second)).state == "admitted"
            return admitted and [p.text for p in waiting()] == [QUEUED]

        # Its admission pass showed it queued while the one slot was held.
        await eventually(queued, 3)
        [message] = waiting()
        fake_loom.gate.set()
        await eventually(lambda: sum(p.metadata["part"] == "answer" for p in platform.posts) == 2)
    finally:
        fake_loom.gate.set()
        await scheduler.drain()
        await serving
    # The waiting message was the one the answer's steps updated, then deleted.
    assert any(u.posted == message.posted and u.text != QUEUED for u in platform.updates)
    assert message.posted in platform.deleted
    assert shown(platform) == []


async def test_the_answering_pass_leaves_the_line_the_admission_pass_posted_alone(
    store: Store, platform: MemoryPlatform, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    assert shown(platform) == [WORKING]
    assert (await opened(store, tid))["progress"]["phase"] == ""
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    await runner.progress.begin(answering, CONTEXT)
    # Read once: the answer's steps change the line.
    assert "phase" not in (await opened(store, tid))["progress"]
    runner.progress.show(answering, Label("searching", "Searching 1"))
    await eventually(lambda: shown(platform) == ["Searching 1"])
    # The first step is the first update.
    assert [u.text for u in platform.updates] == ["Searching 1"]


async def test_an_admission_pass_that_reuses_the_message_records_the_line_it_showed(
    store: Store, platform: MemoryPlatform, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(limits={"inflight_per_replica": 1})
    tid = await put(store, platform)
    runner.slots.take()  # admitted while every slot is busy, so its message says queued
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    assert shown(platform) == [QUEUED]
    # Given back before its answering pass ran, and admitted again with a slot free.
    assert await store.pick(runner.holder, TTL) is not None
    back = await store.requeue(
        tid, runner.holder, to="stored", counted=True, delay_s=0, reason="internal", max_attempts=5
    )
    assert back == "stored"
    runner.slots.release()
    again = await store.pick_stored(runner.holder, TTL)
    assert again is not None
    await runner.run_turn(again)
    assert shown(platform) == [WORKING]
    assert (await opened(store, tid))["progress"]["phase"] == ""
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    await runner.progress.begin(answering, CONTEXT)
    runner.progress.show(answering, Label("searching", "Searching 1"))
    await eventually(lambda: shown(platform) == ["Searching 1"])
    # The line the second admission pass showed is not sent again, so the first step
    # goes out at once.
    assert [u.text for u in platform.updates] == [WORKING, "Searching 1"]


def step(phase: str, label: str) -> AssistantStep:
    return AssistantStep("knowledge.search", True, "model_tool", 0, phase, label)


def test_a_step_shows_its_label_else_its_phase_words_else_the_working_words() -> None:
    newest = Step((step("reading", "Reading x"), step("searching", "Searching a, b")))
    assert label_text(label_of(newest)) == "Searching a, b"
    assert label_text(label_of(Step((step("counting", ""),)))) == "Counting…"
    assert label_text(label_of(Step((step("unknown_phase", ""),)))) == WORKING
    # An older server's steps carry no label, so its step events carry none.
    assert label_text(label_of(Step(()))) == WORKING
    assert label_text(Label("queued")) == QUEUED


async def test_labels_inside_the_interval_go_out_as_one_update_holding_the_newest(
    store: Store, platform: MemoryPlatform, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.progress.begin(admitting, CONTEXT)
    for n in range(1, 6):
        runner.progress.show(admitting, Label("searching", f"Searching {n}"))
        await asyncio.sleep(0.01)
    await eventually(lambda: shown(platform) == ["Searching 5"])
    assert [u.text for u in platform.updates] == ["Searching 1", "Searching 5"]


async def test_a_rate_limited_update_holds_the_next_ones_and_is_dropped(
    store: Store,
    platform: MemoryPlatform,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dropped: list[int] = []

    class Recorder:
        def add(self, amount: int, attributes: dict[str, str] | None = None) -> None:
            dropped.append(amount)

    monkeypatch.setattr(metrics, "PROGRESS_UPDATES_DROPPED", Recorder())
    runner = make_runner()
    await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.progress.begin(admitting, CONTEXT)
    platform.fail["update"] = [PlatformRateLimited(0.3)]
    runner.progress.show(admitting, Label("searching", "Searching 1"))
    await eventually(lambda: dropped == [1])
    started = asyncio.get_running_loop().time()
    runner.progress.show(admitting, Label("reading", "Reading 2"))
    await eventually(lambda: shown(platform) == ["Reading 2"])
    assert asyncio.get_running_loop().time() - started >= 0.25
    assert [u.text for u in platform.updates] == ["Reading 2"] and dropped == [1]


async def test_with_the_stop_button_off_the_progress_message_has_none(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(ui={"stop_button": False})
    await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    [message] = platform.posts
    assert message.payload.body == {"text": WORKING}
    on = make_runner()
    await put(store, platform, "m2", conversation="dm-2")
    admitting = await store.pick_stored(on.holder, TTL)
    assert admitting is not None
    await on.run_turn(admitting)
    assert platform.posts[-1].payload.body["buttons"] == [["stop", "Stop", admitting.turn_id]]


def _outcome(row: dict[str, Any]) -> str:
    return f"{row['code']}-{row['reason'] or 'none'}"


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
@pytest.mark.parametrize("row", ENDING, ids=_outcome)
async def test_every_error_loom_ends_a_turn_with_clears_its_signals(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    row: dict[str, Any],
) -> None:
    error = {"code": row["code"], "next_step": row["next_step"], "outcome": row["outcome"]}
    if row["reason"]:
        error["reason"] = row["reason"]
    if row["in_stream"]:
        fake_loom.stream_errors[QUESTION] = {**error, "status": row["status"]}
    else:
        fake_loom.errors[QUESTION] = (row["status"], error)
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    assert (await turn(store, tid)).state == "failed"
    await assert_cleared(store, platform, tid, "x")


@pytest.mark.parametrize("case", ["answer", "empty", "busy", "broken_stream"])
async def test_every_other_exit_clears_the_signals(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    case: str,
) -> None:
    runner = make_runner(limits={"queue_wait_s": 5}, max_attempts=1)
    if case == "empty":
        fake_loom.answers[QUESTION] = " "
    elif case == "busy":  # Loom has no room for 7 s, past the turn's wait
        row = next(r for r in ROWS if r["code"] == "OVERLOADED" and r["reason"])
        detail = {"code": row["code"], "reason": row["reason"], "retry_after_s": 7}
        fake_loom.errors[QUESTION] = (row["status"], detail)
    elif case == "broken_stream":  # the stream stops after its text, and the turn is dead
        fake_loom.events = fake_loom.events[:8]
    tid = await put(store, platform)
    await both_passes(store, runner)
    ended = await turn(store, tid)
    want = {"answer": "posted", "empty": "failed", "busy": "failed", "broken_stream": "dead"}
    assert ended.state == want[case]
    await assert_cleared(store, platform, tid, "white_check_mark" if case == "answer" else "x")


async def test_two_callers_at_once_keep_one_progress_message(
    store: Store,
    platform: MemoryPlatform,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform.latency_s = 0.05
    a, b = make_runner("replica-a"), make_runner("replica-b")
    tid = await put(store, platform)
    admitting = await store.pick_stored(a.holder, TTL)
    assert admitting is not None
    # As when a lease moved between the two: each fence passed when its post was made.
    monkeypatch.setattr(store, "fence", _always)
    await asyncio.gather(a.progress.begin(admitting, CONTEXT), b.progress.begin(admitting, CONTEXT))
    [kept] = [p.posted for p in platform.posts if p.metadata.get("part") == "progress"]
    assert len(platform.deleted) == 1 and platform.deleted[0] != kept
    recorded = (await opened(store, tid))["progress"]
    assert Posted(recorded["conversation"], recorded["key"]) == kept
    assert platform.marks == [(MessageRef("dm-1", "m1"), "eyes")]


async def _always(*args: Any, **kwargs: Any) -> bool:
    return True


async def age(backend: Backend, seconds: float) -> None:
    """Every turn's last change and next attempt happened `seconds` earlier."""
    if backend.kind == "postgres":
        await backend.pg(
            "UPDATE chat_turns SET updated_at = updated_at - make_interval(secs => $1), "
            "next_attempt_at = next_attempt_at - make_interval(secs => $1)",
            float(seconds),
        )
    else:
        backend.clock.advance(seconds)


async def test_the_sweep_retries_a_refused_clear_with_a_growing_backoff_then_forgets_it(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counted: Counter[str] = Counter()

    class Recorder:
        def add(self, amount: int, attributes: dict[str, str]) -> None:
            counted[attributes["result"]] += amount

    monkeypatch.setattr(metrics, "UNSETTLED_MARKS", Recorder())
    runner = make_runner()
    refused = PlatformError("internal_error", retryable=False)
    platform.fail["delete"] = [refused, refused, refused]
    tid = await put(store, platform)
    await both_passes(store, runner)
    # The answer posted; the progress message stays open after the inline clear failed.
    assert list(await opened(store, tid)) == ["progress"]
    await runner.progress.settle_leftovers()
    assert platform.calls.count("delete") == 1  # not due for 5 s
    await age(backend, 6)
    await runner.progress.settle_leftovers()  # the second refusal
    await age(backend, 6)
    await runner.progress.settle_leftovers()
    assert platform.calls.count("delete") == 2  # the next is due after 10 s
    await age(backend, 11)
    await runner.progress.settle_leftovers()
    assert platform.calls.count("delete") == 3
    await age(backend, 21)
    await runner.progress.settle_leftovers()
    assert shown(platform) == [] and await opened(store, tid) == {}
    assert counted == {"retry": 2, "settled": 1}

    # A clear the platform keeps refusing is forgotten after the last attempt.
    monkeypatch.setattr(progress, "SETTLE_MAX_ATTEMPTS", 2)
    platform.fail["delete"] = [refused] * 3
    stuck = await put(store, platform, "m2", conversation="dm-2")
    await both_passes(store, runner)
    for _ in range(3):
        await age(backend, 11)
        await runner.progress.settle_leftovers()
    assert await opened(store, stuck) == {}
    assert counted["abandoned"] == 1 and len(shown(platform)) == 1


async def test_a_dead_turn_keeps_the_time_it_died_while_the_sweep_retries_its_clear(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner(max_attempts=1)
    fake_loom.events = fake_loom.events[:8]  # the stream stops after its text: each dies
    refused = PlatformError("internal_error", retryable=False)
    platform.fail["delete"] = [refused]
    first = await put(store, platform)
    await both_passes(store, runner)
    second = await put(store, platform, "m2", conversation="dm-2")
    await both_passes(store, runner)
    assert list(await opened(store, first)) == ["progress"]
    platform.fail["delete"] = [refused]
    await age(backend, 6)
    await runner.progress.settle_leftovers()
    assert (await turn(store, first)).marks["settle_attempts"] == 1
    # Listed by when each died, not by the sweep's last try.
    assert [t.turn_id for t in await store.dead(10)] == [second, first]


async def test_a_conversation_whose_status_was_refused_is_not_asked_again(
    store: Store, platform: MemoryPlatform, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    platform.fail["set_status"] = [PlatformError("not_allowed", retryable=False)]
    for key in ("m1", "m2"):
        await put(store, platform, key)
        admitting = await store.pick_stored(runner.holder, TTL)
        assert admitting is not None
        await runner.run_turn(admitting)
    assert platform.calls.count("set_status") == 1
    assert "status" not in await opened(store, admitting.turn_id)


async def test_a_session_another_running_turn_holds_is_left_processing(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    first = await put(store, platform, "m1", thread_key="t1")
    second = await put(store, platform, "m2", thread_key="t1", requester="member-2")
    for _ in range(2):
        admitting = await store.pick_stored(runner.holder, TTL)
        assert admitting is not None
        await runner.run_turn(admitting)
    fake_loom.gate.clear()
    fake_loom.key_gate(first).set()  # the first answer ends while the second runs
    picked = [await store.pick(runner.holder, TTL) for _ in range(2)]
    running = [asyncio.create_task(runner.run_turn(t)) for t in picked if t is not None]
    await eventually(lambda: fake_loom.completions[first] == 1)
    await eventually(lambda: second in fake_loom.open_keys())
    await eventually(lambda: platform.marks.count((MessageRef("dm-1", "m1"), "white_check_mark")))
    session = ThreadRef("dm-1", "t1")
    assert [s for s in platform.statuses if s[1] == "idle"] == []
    assert "status" not in await opened(store, first)
    fake_loom.gate.set()
    await asyncio.gather(*running)
    assert platform.statuses[-1] == (session, "idle", "")


async def test_under_delivery_to_the_asker_the_conversation_shows_marks_alone(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    platform.conversations["channel-1"] = ConversationInfo("private", external=False)
    runner = make_runner()
    tid = await put(store, platform, conversation="channel-1", thread_key="m1", kind="mention")
    fake_loom.gate.clear()
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    dm = dm_conversation("member-1")
    [message] = platform.posts
    assert (message.posted.conversation, message.metadata["part"]) == (dm, "progress")
    assert message.payload.body["buttons"] == [["stop", "Stop", tid]]
    assert (await turn(store, tid)).dm_conversation == dm
    question = MessageRef("channel-1", "m1")
    assert platform.marks == [(question, "eyes")]
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    task = asyncio.create_task(runner.run_turn(answering))
    await eventually(lambda: tid in fake_loom.open_keys())
    fake_loom.gate.set()
    await task
    # In the conversation: the marks, and the pointer only the asker sees.
    there = [p for p in platform.posts if p.posted.conversation == "channel-1"]
    assert [(p.payload.entry, p.private_to) for p in there] == [("delivered_pointer", "member-1")]
    assert platform.statuses == []
    assert {u.posted.conversation for u in platform.updates} <= {dm}
    assert message.posted in platform.deleted
    assert platform.marks == [(question, "white_check_mark")]
    assert await opened(store, tid) == {}


async def readmitted(store: Store, runner: Runner, tid: str) -> None:
    """Run the turn's admission pass again on `runner`, after its answering pass gave it
    back, as after a Loom retry."""
    assert await store.pick(runner.holder, TTL) is not None
    back = await store.requeue(
        tid, runner.holder, to="stored", counted=True, delay_s=0, reason="internal", max_attempts=5
    )
    assert back == "stored"
    again = await store.pick_stored(runner.holder, TTL)
    assert again is not None
    await runner.run_turn(again)


async def test_a_turn_sent_to_the_asker_once_admitted_to_the_thread_moves_its_signals_off_it(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    in_channel(platform, "public")
    tid = await put(store, platform, conversation="channel-1", thread_key="m1", kind="mention")
    first = make_runner("replica-gone")
    admitting = await store.pick_stored(first.holder, TTL)
    assert admitting is not None
    await first.run_turn(admitting)
    [in_thread] = platform.posts
    assert in_thread.posted.conversation == "channel-1"
    session = ThreadRef("channel-1", "m1")
    assert platform.statuses == [(session, "processing", QUESTION)]
    # A guest joined before the turn was admitted again, on a replica that reads the
    # members afresh: the answer goes to the asker alone, read with their own reach.
    platform.members_of["channel-1"].append("guest-1")
    platform.people["guest-1"] = member("guest-1", is_guest=True)
    runner = make_runner()
    fake_loom.gate.clear()
    await readmitted(store, runner, tid)
    dm = dm_conversation("member-1")
    assert (await turn(store, tid)).delivery == "asker"
    assert in_thread.posted in platform.deleted
    assert platform.statuses[-1] == (session, "idle", "")
    [message] = platform.posts
    assert (message.posted.conversation, message.metadata["part"]) == (dm, "progress")
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    task = asyncio.create_task(runner.run_turn(answering))
    await eventually(lambda: shown(platform) == ["Writing the answer"])
    fake_loom.gate.set()
    await task
    # Every step went to the asker's direct conversation; the thread kept the marks and
    # the pointer only the asker sees.
    assert platform.updates and {u.posted.conversation for u in platform.updates} == {dm}
    there = [p for p in platform.posts if p.posted.conversation == "channel-1"]
    assert [(p.payload.entry, p.private_to) for p in there] == [("delivered_pointer", "member-1")]
    assert [s[1] for s in platform.statuses] == ["processing", "idle"]
    assert message.posted in platform.deleted
    assert platform.marks == [(MessageRef("channel-1", "m1"), "white_check_mark")]
    assert await opened(store, tid) == {}


async def test_a_turn_sent_back_to_the_thread_moves_its_progress_message_there(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    in_channel(platform, "public", "guest-1")
    platform.people["guest-1"] = member("guest-1", is_guest=True)
    tid = await put(store, platform, conversation="channel-1", thread_key="m1", kind="mention")
    first = make_runner("replica-gone")
    admitting = await store.pick_stored(first.holder, TTL)
    assert admitting is not None
    await first.run_turn(admitting)
    [in_dm] = platform.posts
    assert in_dm.posted.conversation == dm_conversation("member-1")
    # The guest left before the turn was admitted again.
    platform.members_of["channel-1"].remove("guest-1")
    await readmitted(store, make_runner(), tid)
    assert (await turn(store, tid)).delivery == "thread"
    assert in_dm.posted in platform.deleted
    [message] = platform.posts
    assert (message.posted.conversation, message.metadata["part"]) == ("channel-1", "progress")
    assert platform.statuses == [(ThreadRef("channel-1", "m1"), "processing", QUESTION)]


async def test_a_claim_lost_to_a_message_where_the_answer_no_longer_goes_takes_its_place(
    store: Store,
    platform: MemoryPlatform,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    in_channel(platform, "public", "guest-1")
    platform.people["guest-1"] = member("guest-1", is_guest=True)
    tid = await put(store, platform, conversation="channel-1", thread_key="m1", kind="mention")
    claim_mark = store.claim_mark
    stale: list[Posted] = []

    async def raced(turn_id: str, key: str, value: dict[str, str]) -> bool:
        # A pass whose lease lapsed, which sent the answer to the thread before the guest
        # joined, records its progress message there first.
        if key == "progress" and not stale:
            payload = inventory.render(platform, "progress", {"label": WORKING, "stop": ""})
            meta = {"part": "progress"}
            stale.append(await platform.post(Target("channel-1", "m1"), payload, metadata=meta))
            record = {"conversation": "channel-1", "key": stale[0].key}
            assert await claim_mark(turn_id, key, record)
        return await claim_mark(turn_id, key, value)

    monkeypatch.setattr(store, "claim_mark", raced)
    runner = make_runner()
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    admitted = await turn(store, tid)
    dm = dm_conversation("member-1")
    # The stale message is deleted, and the asker's direct conversation shows this pass's,
    # as when the stale one is found before the post.
    assert (admitted.delivery, admitted.dm_conversation) == ("asker", dm)
    assert stale[0] in platform.deleted
    [message] = [p for p in platform.posts if p.metadata.get("part") == "progress"]
    assert (message.posted.conversation, message.text) == (dm, WORKING)
    assert (await opened(store, tid))["progress"]["key"] == message.posted.key
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    await runner.run_turn(answering)
    assert (await turn(store, tid)).dm_conversation == dm
    # The thread kept the marks and the pointer only the asker sees; every step went to
    # the asker's direct conversation.
    there = [p for p in platform.posts if p.posted.conversation == "channel-1"]
    assert [(p.payload.entry, p.private_to) for p in there] == [("delivered_pointer", "member-1")]
    assert {u.posted.conversation for u in platform.updates} <= {dm}
    assert await opened(store, tid) == {}


async def test_a_resumed_turn_looks_for_its_answer_where_its_progress_message_went(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    platform.conversations["channel-1"] = ConversationInfo("private", external=False)
    tid = await put(store, platform, conversation="channel-1", thread_key="m1", kind="mention")
    gone = make_runner("replica-gone")
    admitting = await store.pick_stored(gone.holder, TTL)
    assert admitting is not None
    await gone.run_turn(admitting)
    answering = await store.pick(gone.holder, TTL)
    assert answering is not None
    # The answer reached the asker's direct conversation, and the replica was lost
    # before it recorded where.
    part = (ir.Paragraph((ir.Text("Fridays."),)),)
    target = gone.answer_target(answering)
    [sent] = await gone.post_parts(
        answering, target, "answer", [part], {"answer": "Fridays."}, run_id="", place="dm"
    )
    assert sent.conversation == dm_conversation("member-1")
    await backend.lapse_leases()
    assert await store.reap(max_attempts=5) == [(tid, "stored")]
    again = await store.pick_stored("replica-a", TTL)
    assert again is not None
    await make_runner().run_turn(again)
    done = await turn(store, tid)
    assert (done.state, done.reason) == ("posted", "found_post")
    assert fake_loom.requests == [] and shown(platform) == []
    assert platform.marks == [(MessageRef("channel-1", "m1"), "white_check_mark")]


async def test_a_pass_that_takes_the_progress_message_records_the_direct_conversation(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    platform.conversations["channel-1"] = ConversationInfo("private", external=False)
    tid = await put(store, platform, conversation="channel-1", thread_key="m1", kind="mention")
    set_delivery, add_posted = store.set_delivery, store.add_posted

    async def lapsed(*args: Any, dm_conversation: str = "", **kwargs: Any) -> bool:
        # The lease lapsed, and moved on, between the progress message's claim and its
        # record of the direct conversation.
        if dm_conversation:
            return False
        return await set_delivery(*args, **kwargs)

    monkeypatch.setattr(store, "set_delivery", lapsed)
    gone = make_runner("replica-gone")
    admitting = await store.pick_stored(gone.holder, TTL)
    assert admitting is not None
    await gone.run_turn(admitting)
    assert "progress" in await opened(store, tid)
    assert (await turn(store, tid)).dm_conversation == ""
    monkeypatch.setattr(store, "set_delivery", set_delivery)
    await backend.lapse_leases()
    assert await store.reap(max_attempts=5) == [(tid, "stored")]
    runner = make_runner()
    again = await store.pick_stored(runner.holder, TTL)
    assert again is not None
    await runner.run_turn(again)
    assert (await turn(store, tid)).dm_conversation == dm_conversation("member-1")
    # The answer reached the direct conversation, and its replica was lost before it
    # recorded the post.
    answering = await store.pick(gone.holder, TTL)
    assert answering is not None

    async def lost(*args: Any) -> None:
        return None

    monkeypatch.setattr(store, "add_posted", lost)
    part = (ir.Paragraph((ir.Text("Fridays."),)),)
    target = gone.answer_target(answering)
    await gone.post_parts(
        answering, target, "answer", [part], {"answer": "Fridays."}, run_id="", place="dm"
    )
    monkeypatch.setattr(store, "add_posted", add_posted)
    await backend.lapse_leases()
    assert await store.reap(max_attempts=5) == [(tid, "stored")]
    resumed = await store.pick_stored(runner.holder, TTL)
    assert resumed is not None
    await runner.run_turn(resumed)
    done = await turn(store, tid)
    assert (done.state, done.reason) == ("posted", "found_post")
    assert fake_loom.requests == [] and parts(platform) == ["answer"]


async def test_a_rate_limited_clear_waits_a_bounded_time_then_is_left_to_the_sweep(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(progress, "SETTLE_RATE_WAIT_MAX_S", 0.2)
    runner = make_runner()
    settle = runner.progress.settle
    took: list[float] = []

    async def timed(*args: Any, **kwargs: Any) -> bool:
        started = asyncio.get_running_loop().time()
        try:
            return await settle(*args, **kwargs)
        finally:
            took.append(asyncio.get_running_loop().time() - started)

    monkeypatch.setattr(runner.progress, "settle", timed)
    platform.fail["unmark"] = [PlatformRateLimited(30.0)] * 3
    tid = await put(store, platform)
    await both_passes(store, runner)
    # Two waits of 0.2 s, not of the platform's 30 s, then the sweep's turn.
    [finishing] = took
    assert 0.35 <= finishing < 2
    assert platform.calls.count("unmark") == 3
    assert list(await opened(store, tid)) == ["start"]
    assert (MessageRef("dm-1", "m1"), "white_check_mark") in platform.marks


async def test_a_status_set_by_the_admission_pass_is_cleared_when_setting_it_again_failed(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    platform.fail["set_status"] = [PlatformError("ratelimited", retryable=True)]
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    await runner.run_turn(answering)
    assert [s[1] for s in platform.statuses] == ["processing", "idle"]
    await assert_cleared(store, platform, tid, "white_check_mark")


@pytest.mark.parametrize("paused", [False, True], ids=["free", "rate_limited"])
async def test_a_turn_loom_has_no_room_for_says_queued_before_it_is_given_back(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    paused: bool,
) -> None:
    row = next(r for r in ROWS if r["code"] == "OVERLOADED" and r["reason"])
    detail = {"code": row["code"], "reason": row["reason"], "retry_after_s": 1}
    fake_loom.errors[QUESTION] = (row["status"], detail)
    requeue = store.requeue_kept
    seen: list[list[str]] = []

    async def requeue_kept(*args: Any, **kwargs: Any) -> bool:
        seen.append(shown(platform))
        return await requeue(*args, **kwargs)

    monkeypatch.setattr(store, "requeue_kept", requeue_kept)
    runner = make_runner(limits={"inflight_per_replica": 1})
    tid = await put(store, platform)
    if paused:  # admitted while every slot was busy, so its message says queued
        runner.slots.take()
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    if paused:  # the answering pass's first update meets a long rate limit
        runner.slots.release()
        platform.fail["update"] = [PlatformRateLimited(60.0)]
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    await asyncio.wait_for(runner.run_turn(answering), 5)
    # Shown while the pass still leased the turn; a held update is dropped, not waited for.
    assert seen == [[QUEUED]]
    assert platform.calls.count("update") == 1
    assert (await turn(store, tid)).state == "admitted"


async def test_a_replayed_turn_s_question_ends_with_one_end_mark(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    firsts: list[str],
) -> None:
    runner = make_runner(max_attempts=1)
    question, events = MessageRef("dm-1", "m1"), fake_loom.events
    fake_loom.events = events[:8]  # the stream stops after its text, and the turn is dead
    tid = await put(store, platform)
    await both_passes(store, runner)
    assert (await turn(store, tid)).state == "dead"
    assert platform.marks == [(question, "x")]
    assert await store.replay(tid)
    replayed = await turn(store, tid)
    assert (replayed.stop_requested_at, replayed.marks["settle_attempts"]) == (None, 0)
    assert await opened(store, tid) == {
        "replayed": {"conversation": "dm-1", "key": "m1", "mark": "failed"}
    }
    fake_loom.events = events
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    # The start mark replaced the failed one; a replay counts no first signal.
    assert platform.marks == [(question, "eyes")]
    assert firsts == ["im_top"]
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    await runner.run_turn(answering)
    assert ((await turn(store, tid)).state, parts(platform)) == ("posted", ["answer"])
    await assert_cleared(store, platform, tid, "white_check_mark")


async def test_a_replay_s_start_mark_that_fails_in_its_admission_is_placed_by_the_answering_pass(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(max_attempts=1)
    question, events = MessageRef("dm-1", "m1"), fake_loom.events
    fake_loom.events = events[:8]  # the stream stops after its text, and the turn is dead
    tid = await put(store, platform)
    await both_passes(store, runner)
    assert await store.replay(tid)
    fake_loom.events = events
    # The admission pass's start mark meets a rate limit past its retries.
    platform.fail["mark"] = [PlatformRateLimited(0.01)] * (progress.SETTLE_INLINE_RETRIES + 1)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    # The question keeps the mark it had until a pass places the start mark.
    assert platform.marks == [(question, "x")]
    fake_loom.gate.clear()
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    running = asyncio.create_task(runner.run_turn(answering))
    await eventually(lambda: shown(platform) == ["Writing the answer"])
    # The answering pass placed the start mark and removed the failed one before Loom answered.
    assert platform.marks == [(question, "eyes")]
    fake_loom.gate.set()
    await running
    assert (await turn(store, tid)).state == "posted"
    await assert_cleared(store, platform, tid, "white_check_mark")


async def test_a_replay_whose_failed_mark_stays_past_its_admission_shows_one_mark_while_answered(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(max_attempts=1)
    question, events = MessageRef("dm-1", "m1"), fake_loom.events
    fake_loom.events = events[:8]  # the stream stops after its text, and the turn is dead
    tid = await put(store, platform)
    await both_passes(store, runner)
    assert await store.replay(tid)
    fake_loom.events = events
    # The admission pass places the start mark, and the failed mark's removal meets a rate
    # limit past its retries.
    platform.fail["unmark"] = [PlatformRateLimited(0.01)] * (progress.SETTLE_INLINE_RETRIES + 1)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    assert platform.marks == [(question, "x"), (question, "eyes")]
    fake_loom.gate.clear()
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    running = asyncio.create_task(runner.run_turn(answering))
    await eventually(lambda: shown(platform) == ["Writing the answer"])
    # The answering pass removed the failed mark before Loom answered.
    assert platform.marks == [(question, "eyes")]
    fake_loom.gate.set()
    await running
    assert (await turn(store, tid)).state == "posted"
    await assert_cleared(store, platform, tid, "white_check_mark")


async def test_a_replay_that_finds_its_answer_posted_ends_with_one_done_mark(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner, gone = make_runner(max_attempts=1), make_runner("replica-gone")
    question = MessageRef("dm-1", "m1")
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    # The answer posted, and its replica stopped before the turn settled.
    answering = await store.pick(gone.holder, TTL)
    assert answering is not None
    part = (ir.Paragraph((ir.Text("Fridays."),)),)
    target = gone.answer_target(answering)
    await gone.post_parts(answering, target, "answer", [part], {"answer": "Fridays."}, run_id="")
    await backend.lapse_leases()
    calls = len(platform.calls)
    await runner.maintain()
    assert (await turn(store, tid)).state == "dead"
    assert len(platform.calls) == calls  # the reaper leaves the clear to the sweep
    await age(backend, 6)
    await runner.progress.settle_leftovers()
    assert (platform.marks, await opened(store, tid)) == ([(question, "x")], {})
    assert await store.replay(tid)
    again = await store.pick_stored(runner.holder, TTL)
    assert again is not None
    await runner.run_turn(again)
    done = await turn(store, tid)
    assert (done.state, done.reason) == ("posted", "found_post")
    assert fake_loom.requests == [] and parts(platform) == ["answer"]
    assert platform.marks == [(question, "white_check_mark")]
    assert await opened(store, tid) == {}


async def test_the_sweep_leaves_a_turn_replayed_since_its_claim_to_the_replay(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runner, gone = make_runner(max_attempts=1), make_runner("replica-gone")
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    # Its answering replica was lost, and the reaper made it dead with its signals open.
    assert await store.pick(gone.holder, TTL) is not None
    await backend.lapse_leases()
    await runner.maintain()
    assert (await turn(store, tid)).state == "dead"
    claim = store.claim_unsettled

    async def replayed(**kwargs: Any) -> list[str]:
        claimed = await claim(**kwargs)
        assert await store.replay(tid)  # between the sweep's claim and its clear
        return claimed

    monkeypatch.setattr(store, "claim_unsettled", replayed)
    await age(backend, 6)
    calls = len(platform.calls)
    await runner.progress.settle_leftovers()
    monkeypatch.setattr(store, "claim_unsettled", claim)
    assert len(platform.calls) == calls
    assert set(await opened(store, tid)) == {"start", "status", "progress", "replayed"}
    # The replay reuses the signals and ends with one done mark.
    await both_passes(store, runner)
    assert ((await turn(store, tid)).state, parts(platform)) == ("posted", ["answer"])
    await assert_cleared(store, platform, tid, "white_check_mark")

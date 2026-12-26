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
from core.turns import QUESTION, TTL, both_passes, put, turn
from fake_loom import FakeLoom
from loom.assistant import AssistantStep
from loom_chat_app import metrics, progress
from loom_chat_app.adapters.base import (
    ConversationInfo,
    MessageRef,
    PlatformError,
    PlatformRateLimited,
    Posted,
    ThreadRef,
)
from loom_chat_app.adapters.testing import MemoryPlatform, dm_conversation, message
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
# The rows the app settles from at once: the others wait, or are asked again.
ENDING = [
    r
    for r in ROWS
    if (r["code"], r["reason"])
    not in {
        ("ANSWER_ALREADY_STARTED", "running"),
        ("OVERLOADED", ""),
        ("OVERLOADED", "answer_slots"),
        ("OVERLOADED", "rollout_incomplete"),
    }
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


def shown(platform: MemoryPlatform) -> list[str]:
    """The text of each progress message the platform shows."""
    return [p.text for p in platform.posts if p.metadata.get("part") == "progress"]


def parts(platform: MemoryPlatform) -> list[str]:
    return [p.metadata.get("part", "private") for p in platform.posts]


async def opened(store: Store, tid: str) -> dict[str, Any]:
    return dict((await turn(store, tid)).marks.get("open") or {})


async def assert_cleared(store: Store, platform: MemoryPlatform, tid: str, end: str) -> None:
    """The ended turn left no signal: no progress message, its session idle, and only the
    end mark on its question."""
    assert shown(platform) == []
    if platform.statuses:
        assert platform.statuses[-1][1] == "idle"
    assert platform.marks == [(MessageRef("dm-1", "m1"), end)]
    assert await opened(store, tid) == {}


@pytest.mark.parametrize("thread_key", ["", "m0"], ids=["top", "thread"])
async def test_the_signals_come_before_loom_answers_and_clear_after_it(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    thread_key: str,
) -> None:
    platform.latency_s = 0.1
    marking = platform.mark

    async def traced(ref: MessageRef, mark: str) -> None:
        fake_loom.trace.append(f"mark:{mark}")
        await marking(ref, mark)

    monkeypatch.setattr(platform, "mark", traced)
    runner = make_runner()
    tid = await put(store, platform, thread_key=thread_key)
    fake_loom.gate.clear()
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    # The admission pass placed every signal; Loom was not asked yet.
    assert fake_loom.requests == []
    assert platform.marks == [(MessageRef("dm-1", "m1"), "eyes")]
    session = ThreadRef("dm-1", thread_key or "m1")
    # The session's title is its question, set with no model call.
    assert platform.statuses == [(session, "processing", QUESTION)]
    assert shown(platform) == [WORKING]
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    running = asyncio.create_task(runner.run_turn(answering))
    # The held answer's newest step shows; the stream's last one before its text.
    await eventually(lambda: shown(platform) == ["Writing the answer"])
    assert fake_loom.trace.index("mark:eyes") < fake_loom.trace.index("loom:first")
    fake_loom.gate.set()
    await running
    assert parts(platform) == ["answer"]
    await assert_cleared(store, platform, tid, "white_check_mark")
    # The answering pass set the status again, after any wait for a slot.
    assert [s[1] for s in platform.statuses] == ["processing", "processing", "idle"]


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
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.progress.begin(admitting, CONTEXT)
    for n in range(1, 6):
        runner.progress.show(admitting, Label("searching", f"Searching {n}"))
        await asyncio.sleep(0.01)
    await runner.progress.flush(tid)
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
    await runner.progress.flush(admitting.turn_id)
    started = asyncio.get_running_loop().time()
    runner.progress.show(admitting, Label("reading", "Reading 2"))
    await runner.progress.flush(admitting.turn_id)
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
    """Every turn's last change happened `seconds` earlier."""
    if backend.kind == "postgres":
        await backend.pg(
            "UPDATE chat_turns SET updated_at = updated_at - make_interval(secs => $1)",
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

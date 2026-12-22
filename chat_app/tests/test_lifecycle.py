"""One turn through its two passes: what it posts, how it resumes and how it fails."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from conftest import Backend, ask
from fake_loom import FakeLoom
from loom_chat_app import intake, inventory
from loom_chat_app.adapters.base import MessageRef, Posted, Target
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.admission import Admission, Admit, Refuse
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import Store, Turn, turn_id

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

TTL = 30
QUESTION = "When are deploys frozen?"


class Refusing(Admission):
    async def admit(self, turn: Turn) -> Admit | Refuse:
        return Refuse("refused", "not_admitted")


async def put(store: Store, platform: MemoryPlatform, key: str = "m1") -> str:
    """Ask on the platform and store the turn, as intake does; the turn id."""
    event = ask(platform, key, text=QUESTION)
    await intake.take(event, store, platform, lambda: None)
    return turn_id(event.platform, event.workspace, event.conversation, event.key)


async def posted_earlier(
    platform: MemoryPlatform, tid: str, entry: str, part: str, run_id: str = ""
) -> Posted:
    """A post of the turn made before this attempt: the entry's example, rendered."""
    payload = inventory.render(platform, entry, inventory.load()[entry].example)
    metadata = {"type": "loom_answer", "run_id": run_id, "turn_id": tid, "part": part}
    return await platform.post(Target("channel-1", "m1"), payload, metadata=metadata)


async def both_passes(store: Store, runner: Runner) -> None:
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    await runner.run_turn(answering)


async def picked_again(store: Store, backend: Backend, tid: str) -> Turn:
    """The turn picked for its admission pass after an earlier attempt's lease lapsed."""
    assert await store.pick_stored("replica-gone", TTL) is not None
    await backend.lapse_leases()
    assert await store.reap(max_attempts=5) == [(tid, "stored")]
    again = await store.pick_stored("replica-a", TTL)
    assert again is not None and again.attempts == 2
    return again


async def turn(store: Store, tid: str) -> Turn:
    found = await store.turn(tid)
    assert found is not None
    return found


async def test_the_admission_pass_asks_nothing_and_the_answer_pass_posts(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    turn_events: list[str],
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    assert (await turn(store, tid)).state == "admitted"
    assert fake_loom.requests == []
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    await runner.run_turn(answering)
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.run_id) == ("posted", "ok", "run-1")
    assert fake_loom.requests == [tid] and fake_loom.questions == [QUESTION]
    [post] = platform.posts
    assert post.target == Target("channel-1", "m1")
    assert (post.payload.entry, post.payload.place) == ("answer", "thread")
    assert post.payload.entry in inventory.ids()
    assert post.payload.vars["answer"].startswith("Deploys freeze from Friday noon")
    assert post.text == post.payload.vars["answer"]
    assert post.metadata == {
        "type": "loom_answer",
        "run_id": "run-1",
        "turn_id": tid,
        "part": "answer",
    }
    assert done.marks["posted"] == [
        {"conversation": "channel-1", "key": post.posted.key, "kind": "message", "part": "answer"}
    ]
    assert turn_events == ["stored", "posted"]


async def test_a_lost_fence_posts_nothing(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    make_runner: Callable[..., Runner],
    turn_events: list[str],
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    await backend.lapse_leases()
    assert await store.fence(tid, "replica-b", TTL)  # another replica now holds it
    await runner.run_turn(answering)
    assert platform.posts == []
    assert turn_events[-1] == "lease_lost"
    assert (await turn(store, tid)).lease_holder == "replica-b"


async def test_a_resumed_turn_settles_from_its_answer_post_before_any_check(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner(admission=Refusing())
    tid = await put(store, platform)
    earlier = await posted_earlier(platform, tid, "answer", "answer", "run-0")
    await runner.run_turn(await picked_again(store, backend, tid))
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("posted", "ok", "found_post")
    assert done.marks["posted"] == [
        {"conversation": "channel-1", "key": earlier.key, "kind": "message", "part": "answer"}
    ]
    assert len(platform.posts) == 1
    assert fake_loom.requests == []


async def test_a_replayed_turn_settles_from_the_answer_its_last_attempt_posted(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner(max_attempts=1)
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    # The last attempt posts the answer, and its replica stops before it settles.
    assert await store.pick("replica-gone", TTL) is not None
    await platform.post(
        Target("channel-1", "m1"),
        "the answer the last attempt posted",
        metadata={"type": "loom_answer", "run_id": "run-0", "turn_id": tid, "part": "answer"},
    )
    await backend.lapse_leases()
    await runner.maintain()
    assert (await turn(store, tid)).state == "dead"
    assert await store.replay(tid)
    replayed = await store.pick_stored(runner.holder, TTL)
    assert replayed is not None and (replayed.attempts, replayed.reason) == (1, "replayed")
    await runner.run_turn(replayed)
    done = await turn(store, tid)
    assert (done.state, done.reason) == ("posted", "found_post")
    assert len(platform.posts) == 1
    assert fake_loom.requests == []


async def test_a_note_is_not_taken_for_the_answer(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    await posted_earlier(platform, tid, "lost_answer", "note")
    await runner.run_turn(await picked_again(store, backend, tid))
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    await runner.run_turn(answering)
    assert fake_loom.requests == [tid]
    assert [p.metadata["part"] for p in platform.posts] == ["note", "answer"]
    assert (await turn(store, tid)).state == "posted"


@pytest.mark.parametrize("answered", [False, True])
async def test_a_completed_turn_key_settles_from_the_answer_post_or_posts_lost_answer(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    answered: bool,
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    fake_loom.complete(tid, "run-7")
    if answered:
        await posted_earlier(platform, tid, "answer", "answer", "run-7")
    await both_passes(store, runner)
    done = await turn(store, tid)
    if answered:
        assert (done.state, done.reason, done.run_id) == ("posted", "found_post", "run-7")
        assert len(platform.posts) == 1
        return
    assert (done.state, done.outcome, done.reason, done.run_id) == (
        "failed",
        "error",
        "lost_answer",
        "run-7",
    )
    [note] = platform.posts
    assert note.target == runner.answer_target(done)
    assert (note.payload.entry, note.payload.vars) == (
        "lost_answer",
        {"request_id": done.request_id},
    )
    assert note.text == (
        f"I lost this answer while posting it; please ask again. Request {done.request_id}."
    )
    assert note.metadata == {
        "type": "loom_answer",
        "run_id": "run-7",
        "turn_id": tid,
        "part": "note",
    }
    assert done.marks["posted"][0]["part"] == "note"


async def test_a_running_turn_key_waits_for_the_other_answer(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    fake_loom.errors[QUESTION] = (
        409,
        {"code": "ANSWER_ALREADY_STARTED", "reason": "running", "run_id": "run-9"},
    )
    await both_passes(store, runner)
    waiting = await turn(store, tid)
    assert (waiting.state, waiting.reason, waiting.attempts) == ("admitted", "loom_running", 1)
    assert platform.posts == []


async def test_a_retryable_failure_backs_off_until_the_turn_is_dead(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    turn_events: list[str],
) -> None:
    runner = make_runner(max_attempts=2)
    tid = await put(store, platform)
    fake_loom.errors[QUESTION] = (503, {"code": "BACKEND_UNAVAILABLE", "retryable": True})
    await both_passes(store, runner)
    retried = await turn(store, tid)
    assert (retried.state, retried.attempts, retried.reason) == ("stored", 1, "BACKEND_UNAVAILABLE")
    assert (retried.next_attempt_at - retried.updated_at).total_seconds() == 5
    assert turn_events[-1] == "requeued"
    await backend.make_due()
    await both_passes(store, runner)
    dead = await turn(store, tid)
    assert (dead.state, dead.reason) == ("dead", "max_attempts")
    assert platform.posts == []


async def test_a_terminal_failure_settles_failed_with_loom_s_outcome(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    fake_loom.errors[QUESTION] = (
        403,
        {
            "code": "AUTH_INSUFFICIENT",
            "reason": "subject_refused",
            "outcome": "refused",
            "retryable": False,
        },
    )
    await both_passes(store, runner)
    failed = await turn(store, tid)
    assert (failed.state, failed.outcome, failed.reason) == ("failed", "refused", "subject_refused")


async def test_a_deleted_question_is_not_asked(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    del platform.messages[MessageRef("channel-1", "m1")]
    await both_passes(store, runner)
    gone = await turn(store, tid)
    assert (gone.state, gone.outcome, gone.reason) == ("failed", "no_answer", "question_gone")
    assert fake_loom.requests == []


async def test_a_refused_turn_is_settled_in_its_admission_pass(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(admission=Refusing())
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    refused = await turn(store, tid)
    assert (refused.state, refused.outcome, refused.reason) == ("failed", "refused", "not_admitted")
    assert fake_loom.requests == [] and platform.posts == []


async def test_maintain_dead_letters_a_lapsed_turn_at_the_attempt_limit(
    store: Store, backend: Backend, platform: MemoryPlatform, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner(max_attempts=1)
    tid = await put(store, platform)
    assert await store.pick_stored("replica-gone", TTL) is not None
    await backend.lapse_leases()
    await runner.maintain()
    assert (await turn(store, tid)).state == "dead"
    assert await store.replay(tid)
    replayed = await turn(store, tid)
    assert (replayed.state, replayed.attempts) == ("stored", 0)

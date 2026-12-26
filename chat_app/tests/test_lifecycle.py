"""One turn through its two passes: what it posts, how it resumes and how it fails."""

from __future__ import annotations

import re
from collections.abc import Callable

import pytest
from conftest import Backend, ask
from fake_loom import FakeLoom, refusal
from loom_chat_app import intake, inventory
from loom_chat_app.adapters.base import (
    ConversationInfo,
    MessageRef,
    PlatformError,
    Posted,
    Target,
)
from loom_chat_app.adapters.testing import MemoryPlatform, member
from loom_chat_app.lifecycle import Runner
from loom_chat_app.renderer import ir
from loom_chat_app.store.base import Store, Turn, posted_item, turn_id

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

TTL = 30
QUESTION = "When are deploys frozen?"
ANSWER_PART = (ir.Paragraph((ir.Text("Deploys freeze on Fridays [1]."),)),)
HANDBOOK = "https://wiki.example.com/handbook/deploys"


async def put(store: Store, platform: MemoryPlatform, key: str = "m1", kind: str = "direct") -> str:
    """Ask on the platform and store the turn, as intake does; the turn id."""
    event = ask(platform, key, text=QUESTION, kind=kind)
    await intake.take(event, store, platform, lambda: None)
    return turn_id(event.platform, event.workspace, event.conversation, event.key)


async def posted_earlier(
    platform: MemoryPlatform, tid: str, entry: str, part: str, run_id: str = ""
) -> Posted:
    """A post of the turn made before this attempt: the entry's example, rendered; the
    answer as one message."""
    metadata = {"type": "loom_answer", "run_id": run_id, "turn_id": tid, "part": part}
    if entry == "answer":
        [payload] = inventory.render_parts(platform, entry, [ANSWER_PART], {})
        metadata["seq"] = "1/1"
    else:
        payload = inventory.render(platform, entry, inventory.load()[entry].example)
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
    # Loom's ledger row is found by the id the turn holds, and the answer acts for the
    # person who asked.
    assert re.fullmatch(r"chat-[0-9a-f]{24}", done.request_id)
    assert fake_loom.headers == [
        {
            "X-Request-Id": done.request_id,
            "X-Loom-On-Behalf-Of": "member-1@example.com",
            "X-Loom-Unmapped-Person": "",
        }
    ]
    [post] = platform.posts
    assert post.target == Target("channel-1", "m1")
    assert (post.payload.entry, post.payload.place) == ("answer", "thread")
    assert post.payload.entry in inventory.ids()
    assert post.payload.vars == {"answer": "Deploys freeze from Friday noon [1].", "part": "1/1"}
    assert post.text == (
        "Deploys freeze from Friday noon [1].\nSources\n"
        f"[1] Deploy handbook (Mar 2026) ({HANDBOOK})"
    )
    assert post.metadata == {
        "type": "loom_answer",
        "run_id": "run-1",
        "turn_id": tid,
        "part": "answer",
        "seq": "1/1",
    }
    assert done.marks["posted"] == [
        {
            "conversation": "channel-1",
            "key": post.posted.key,
            "kind": "message",
            "part": "answer",
            "seq": "1/1",
        }
    ]
    assert turn_events == ["stored", "posted"]


async def test_an_answer_that_wrapped_up_is_posted_and_settles_as_ok_partial(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    turn_events: list[str],
) -> None:
    # The contract's `ok_partial` stream: the model wrapped up before it read every
    # source, and the completion's outcome says so.
    fake_loom.events = FakeLoom("ok_partial").events
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason, done.run_id) == (
        "posted",
        "ok_partial",
        "",
        "run-1",
    )
    assert fake_loom.completions[tid] == 1
    [post] = platform.posts
    assert (post.payload.entry, post.payload.place) == ("answer", "thread")
    assert post.payload.vars == {"answer": "Deploys freeze from Friday noon [1].", "part": "1/1"}
    # The answer stopped early, and says so above its sources.
    lines = post.text.split("\n")
    stopped = lines.index("I stopped early; not checked: Searching memories.")
    assert stopped < lines.index("Sources")
    assert post.metadata == {
        "type": "loom_answer",
        "run_id": "run-1",
        "turn_id": tid,
        "part": "answer",
        "seq": "1/1",
    }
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
    # Only the admission pass's progress message, which the turn's next holder owns.
    assert [p.payload.entry for p in platform.posts] == ["progress"]
    assert turn_events[-1] == "lease_lost"
    assert (await turn(store, tid)).lease_holder == "replica-b"


async def test_a_resumed_turn_settles_from_its_answer_post_before_any_check(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner()
    platform.people["member-1"] = member("member-1", is_guest=True)  # a check would refuse
    tid = await put(store, platform)
    earlier = await posted_earlier(platform, tid, "answer", "answer", "run-0")
    await runner.run_turn(await picked_again(store, backend, tid))
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("posted", "ok", "found_post")
    assert done.marks["posted"] == [
        {
            "conversation": "channel-1",
            "key": earlier.key,
            "kind": "message",
            "part": "answer",
            "seq": "1/1",
        }
    ]
    assert len(platform.posts) == 1
    assert fake_loom.requests == []


async def test_a_resumed_direct_turn_finds_its_answer_while_the_lookup_fails(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    # A new process's empty cache meets a rate-limited platform: the direct event tells
    # the kind, and the answer an earlier attempt posted settles the turn.
    runner = make_runner()
    tid = await put(store, platform)
    await posted_earlier(platform, tid, "answer", "answer", "run-0")
    platform.conversation_error = PlatformError("ratelimited", retryable=True)
    await runner.run_turn(await picked_again(store, backend, tid))
    done = await turn(store, tid)
    assert (done.state, done.reason) == ("posted", "found_post")
    assert [p.payload.entry for p in platform.posts] == ["answer"]
    assert fake_loom.requests == [] and fake_loom.who_asked == []


@pytest.mark.parametrize("recorded", [True, False])
async def test_a_resumed_channel_turn_settles_from_its_record_while_the_lookup_fails(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    recorded: bool,
) -> None:
    # Without the conversation's kind no channel thread is read, but the turn's record of
    # its posts tells whether an earlier attempt posted the answer.
    runner = make_runner()
    tid = await put(store, platform, kind="mention")
    earlier = await posted_earlier(platform, tid, "answer", "answer", "run-0")
    if recorded:
        item = posted_item(earlier.conversation, earlier.key, earlier.kind, "answer")
        await store.add_posted(tid, item)
    platform.conversation_error = PlatformError("ratelimited", retryable=True)
    await runner.run_turn(await picked_again(store, backend, tid))
    done = await turn(store, tid)
    if recorded:
        assert (done.state, done.reason) == ("posted", "found_post")
        assert [p.payload.entry for p in platform.posts] == ["answer"]
    else:
        assert (done.state, done.reason) == ("failed", "conversation_lookup")
    assert fake_loom.requests == [] and fake_loom.who_asked == []


async def test_a_resumed_turn_with_no_answer_asks_for_its_failing_conversation_once(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    # The resume read and the checks share the pass's one lookup, a failed one included.
    runner = make_runner()
    tid = await put(store, platform)
    platform.conversation_error = PlatformError("ratelimited", retryable=True)
    await runner.run_turn(await picked_again(store, backend, tid))
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("failed", "refused", "conversation_lookup")
    assert platform.lookups["conversation"] == 1
    assert fake_loom.requests == [] and fake_loom.who_asked == []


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
    await posted_earlier(platform, tid, "answer", "answer", run_id="run-0")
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
        "duplicate",
        "completed",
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


async def test_a_running_turn_key_comes_back_after_the_other_answers_lease(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    fake_loom.errors[QUESTION] = refusal("running", "run-9")
    await both_passes(store, runner)
    waiting = await turn(store, tid)
    assert (waiting.state, waiting.reason, waiting.attempts) == ("stored", "running", 1)
    assert (waiting.next_attempt_at - waiting.updated_at).total_seconds() == TTL
    assert [p.payload.entry for p in platform.posts] == ["progress"]  # it waits with the turn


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
    assert (retried.state, retried.attempts, retried.reason) == ("stored", 1, "backend_unavailable")
    assert (retried.next_attempt_at - retried.updated_at).total_seconds() == 5
    assert turn_events[-1] == "requeued"
    await backend.make_due()
    await both_passes(store, runner)
    dead = await turn(store, tid)
    assert (dead.state, dead.reason) == ("dead", "max_attempts")
    assert platform.posts == []


async def test_a_terminal_failure_posts_loom_s_next_step_and_settles_with_its_outcome(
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
            "reason": "namespace_refused",
            "outcome": "refused",
            "next_step": "You cannot ask this app; ask an admin for access.",
            "retryable": False,
        },
    )
    await both_passes(store, runner)
    failed = await turn(store, tid)
    assert (failed.state, failed.outcome, failed.reason) == (
        "failed",
        "refused",
        "namespace_refused",
    )
    [note] = platform.posts
    assert (note.payload.entry, note.metadata["part"]) == ("loom_failure", "note")
    assert note.text == (
        f"You cannot ask this app; ask an admin for access.\nRequest {failed.request_id}"
    )


async def test_a_failure_with_no_next_step_posts_the_fixed_sentence(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    fake_loom.errors[QUESTION] = (500, {"code": "INTERNAL_ERROR", "message": "boom"})
    await both_passes(store, runner)
    failed = await turn(store, tid)
    assert (failed.state, failed.outcome, failed.reason) == ("failed", "error", "internal_error")
    [note] = platform.posts
    assert note.payload.entry == "unavailable"
    assert note.payload.vars == {"request_id": failed.request_id}


async def test_a_deleted_question_is_not_asked(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    runner = make_runner()
    tid = await put(store, platform)
    del platform.messages[MessageRef("channel-1", "m1")]
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    gone = await turn(store, tid)
    assert (gone.state, gone.outcome, gone.reason) == ("failed", "skipped", "question_gone")
    assert platform.posts == []
    assert fake_loom.requests == []


async def test_a_refused_turn_is_settled_in_its_admission_pass(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    platform.people["member-1"] = member("member-1", is_guest=True)
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    refused = await turn(store, tid)
    assert (refused.state, refused.outcome, refused.reason) == ("failed", "refused", "guest")
    assert [p.payload.entry for p in platform.posts] == ["guest_refused"]
    assert fake_loom.requests == [] and fake_loom.who_asked == []
    assert await store.pick(runner.holder, TTL) is None


async def test_the_admission_pass_records_where_the_answer_goes_before_any_answer(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    platform.conversations["channel-1"] = ConversationInfo("private", external=False)
    event = ask(platform, "m1", kind="mention")
    await intake.take(event, store, platform, lambda: None)
    tid = turn_id(event.platform, event.workspace, event.conversation, event.key)
    admitting = await store.pick_stored("replica-a", TTL)
    assert admitting is not None
    await make_runner().run_turn(admitting)
    admitted = await turn(store, tid)
    assert (admitted.state, admitted.delivery) == ("admitted", "asker")
    # Only the progress message, in the asker's direct conversation, which it recorded.
    [progress] = platform.posts
    assert (progress.metadata["part"], progress.posted.conversation) == (
        "progress",
        admitted.dm_conversation,
    )
    assert fake_loom.requests == []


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

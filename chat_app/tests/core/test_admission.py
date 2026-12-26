"""A conversation the app does not answer in, or cannot look up, is refused with the app's
own sentence before any Loom call."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
from conftest import Backend
from fake_loom import FakeLoom
from loom_chat_app import admission
from loom_chat_app.adapters.base import (
    ConversationInfo,
    ConversationRef,
    FoundPost,
    PlatformError,
    Target,
)
from loom_chat_app.adapters.testing import MemoryPlatform, dm_conversation, member
from loom_chat_app.lifecycle import Runner
from loom_chat_app.renderer import ir
from loom_chat_app.store.base import Store

from core.turns import both_passes, put, turn

# The turn cases run on the embedded store; the lookup cases need none.
embedded = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

REF = ConversationRef("workspace-1", "channel-1")


async def refused_in(
    store: Store,
    platform: MemoryPlatform,
    runner: Runner,
    info: ConversationInfo,
    **event: Any,
) -> tuple[Any, list[Any]]:
    """A mention in `channel-1` of kind `info`, through both passes: the turn and its posts."""
    platform.conversations["channel-1"] = info
    tid = await put(store, platform, conversation="channel-1", thread_key="m1", **event)
    await both_passes(store, runner)
    return await turn(store, tid), platform.posts


@embedded
async def test_a_mention_in_a_group_direct_conversation_is_refused_privately(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    info = ConversationInfo("group_direct", external=False)
    done, posts = await refused_in(store, platform, make_runner(), info, kind="mention")
    assert (done.state, done.outcome, done.reason) == ("failed", "refused", "group_dm")
    [note] = posts
    assert (note.payload.entry, note.private_to, note.metadata) == ("group_dm", "member-1", {})
    assert note.text == "I answer in direct messages."
    assert fake_loom.requests == [] and fake_loom.who_asked == []


@embedded
async def test_a_group_direct_turn_picked_again_reads_no_thread_for_an_earlier_answer(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The app never answers there and may not read its threads: the platform refuses
    # the read, so a second attempt must settle from the checks alone.
    platform.conversations["channel-1"] = ConversationInfo("group_direct", external=False)
    posting = platform.post_private
    failures = [PlatformError("ratelimited", retryable=True)]

    async def rate_limited_once(target: Target, user_id: str, payload: ir.Rendered) -> None:
        if failures:
            raise failures.pop()
        await posting(target, user_id, payload)

    async def no_history_scope(target: Target, turn_id: str) -> list[FoundPost]:
        raise PlatformError("missing_scope", retryable=False)

    monkeypatch.setattr(platform, "post_private", rate_limited_once)
    monkeypatch.setattr(platform, "find_post", no_history_scope)
    tid = await put(store, platform, conversation="channel-1", thread_key="m1", kind="mention")
    runner = make_runner()
    await both_passes(store, runner)
    assert (await turn(store, tid)).state == "stored"
    await backend.make_due()
    await both_passes(store, runner)
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason, done.attempts) == (
        "failed",
        "refused",
        "group_dm",
        2,
    )
    [note] = platform.posts
    assert (note.payload.entry, note.private_to) == ("group_dm", "member-1")
    assert fake_loom.requests == [] and fake_loom.who_asked == []


@embedded
async def test_a_shared_conversation_is_refused_with_nothing_posted_in_its_thread(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    info = ConversationInfo("public", external=True)
    done, posts = await refused_in(store, platform, make_runner(), info, kind="mention")
    assert (done.state, done.outcome, done.reason) == ("failed", "refused", "external")
    assert [(p.payload.entry, p.private_to) for p in posts] == [("shared_conversation", "member-1")]
    assert posts[0].text == "I don't answer in conversations shared with other organisations."
    assert done.marks.get("posted", []) == []
    assert fake_loom.requests == [] and fake_loom.who_asked == []


@embedded
async def test_a_shared_direct_conversation_is_refused_in_its_thread(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    done, posts = await refused_in(
        store, platform, make_runner(), ConversationInfo("direct", external=True)
    )
    assert (done.state, done.reason) == ("failed", "external")
    [note] = posts
    assert (note.payload.entry, note.private_to, note.metadata["part"]) == (
        "shared_conversation",
        "",
        "note",
    )
    assert fake_loom.requests == []


@embedded
async def test_a_conversation_that_cannot_be_looked_up_is_refused_and_its_error_logged(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # An app installed without a scope this build uses: the log names the scope error.
    async def failed(ref: ConversationRef) -> ConversationInfo:
        raise PlatformError("missing_scope", retryable=False)

    monkeypatch.setattr(platform, "conversation", failed)
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("failed", "refused", "conversation_lookup")
    [note] = platform.posts
    assert note.text == "I couldn't check this conversation; please try again."
    assert fake_loom.requests == [] and fake_loom.who_asked == []
    logged = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    failed = [line for line in logged if line["event"] == "conversation_lookup_failed"]
    assert failed == [
        {"level": "warning", "event": "conversation_lookup_failed", "error": "missing_scope"}
    ]


@embedded
async def test_a_guest_asker_is_refused(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    platform.people["member-1"] = member("member-1", is_guest=True)
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("failed", "refused", "guest")
    [note] = platform.posts
    assert note.text == "I can't answer guests of this workspace."
    assert fake_loom.requests == [] and fake_loom.who_asked == []


@embedded
async def test_a_mention_in_a_public_channel_is_answered_in_its_thread_for_everyone(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    info = ConversationInfo("public", external=False)
    done, posts = await refused_in(store, platform, make_runner(), info, kind="mention")
    assert (done.state, done.outcome, done.delivery) == ("posted", "ok", "thread")
    [answer] = posts
    assert (answer.payload.entry, answer.target) == ("answer", Target("channel-1", "m1"))
    assert fake_loom.options[-1]["audience"] == "everyone"


@embedded
async def test_a_mention_in_a_private_channel_is_answered_to_the_asker_alone(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    info = ConversationInfo("private", external=False)
    done, posts = await refused_in(store, platform, make_runner(), info, kind="mention")
    assert (done.state, done.outcome, done.delivery) == ("posted", "ok", "asker")
    answer, pointer = posts
    # In the direct conversation the progress message, posted there first, recorded.
    assert (answer.payload.entry, answer.target) == (
        "answer",
        Target(dm_conversation("member-1"), ""),
    )
    assert (pointer.payload.entry, pointer.target) == (
        "delivered_pointer",
        Target("channel-1", "m1"),
    )
    assert pointer.private_to == "member-1"
    assert "audience" not in fake_loom.options[-1]


async def test_admission_reads_the_conversation_once_and_never_keeps_a_failure() -> None:
    platform = MemoryPlatform()
    platform.conversations["channel-1"] = ConversationInfo("public", external=False)
    cache = admission.ConversationCache()
    platform.conversation_error = PlatformError("internal_error", retryable=True)
    failed = await admission.lookup(platform, REF, cache=cache)
    assert admission.admit(failed) == admission.Refused(
        "check_failed", "refused", "conversation_lookup"
    )
    platform.conversation_error = None
    info = await admission.lookup(platform, REF, cache=cache)
    assert admission.admit(info) == admission.ConversationFacts("public")
    assert await admission.lookup(platform, REF, cache=cache) == info
    # The failed lookup was asked again, the one that answered was not; nothing else is
    # read, not even a channel's members.
    assert platform.lookups == {"conversation": 2}

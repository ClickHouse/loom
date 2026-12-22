"""A conversation the app does not answer in, or cannot look up, is refused with the app's
own sentence before any Loom call."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from fake_loom import FakeLoom
from loom_chat_app import admission
from loom_chat_app.adapters.base import ConversationInfo, ConversationRef, PlatformError
from loom_chat_app.adapters.testing import MemoryPlatform, member
from loom_chat_app.lifecycle import Runner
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
    assert note.text == "I answer in channels and direct messages."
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
async def test_a_conversation_that_cannot_be_looked_up_is_refused(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def failed(ref: ConversationRef) -> ConversationInfo:
        raise PlatformError("channel_not_found", retryable=False)

    monkeypatch.setattr(platform, "conversation", failed)
    tid = await put(store, platform)
    await both_passes(store, make_runner())
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("failed", "refused", "conversation_lookup")
    [note] = platform.posts
    assert note.text == "I couldn't check this conversation; please try again."
    assert fake_loom.requests == [] and fake_loom.who_asked == []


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
@pytest.mark.parametrize("kind", ["public", "private"])
async def test_a_mention_in_a_channel_that_passes_every_check_is_not_set_up_yet(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    kind: str,
) -> None:
    platform.members_of["channel-1"] = ["member-1", "member-2"]
    info = ConversationInfo(kind, external=False)  # type: ignore[arg-type]
    done, posts = await refused_in(store, platform, make_runner(), info, kind="mention")
    assert (done.state, done.outcome, done.reason) == ("failed", "misconfigured", "no_audience")
    [note] = posts
    assert (note.payload.entry, note.private_to) == ("not_set_up", "member-1")
    assert note.text == "Answers in this conversation aren't set up yet."
    assert fake_loom.requests == [] and fake_loom.who_asked == []


async def test_admission_reads_each_lookup_once_and_never_keeps_a_failure() -> None:
    platform = MemoryPlatform()
    platform.conversations["channel-1"] = ConversationInfo("public", external=False)
    platform.members_of["channel-1"] = ["member-1", "guest-1", "member-2"]
    platform.people["guest-1"] = member("guest-1", is_guest=True)
    caches = admission.Caches()
    platform.conversation_error = PlatformError("internal_error", retryable=True)
    assert await admission.admit(platform, REF, caches=caches) == admission.Refused(
        "check_failed", "refused", "conversation_lookup"
    )
    platform.conversation_error = None
    platform.members_error = PlatformError("internal_error", retryable=True)
    assert isinstance(await admission.admit(platform, REF, caches=caches), admission.Refused)
    platform.members_error = None
    facts = await admission.admit(platform, REF, caches=caches)
    assert facts == admission.ConversationFacts(REF, "public", external=False, has_guests=True)
    assert await admission.admit(platform, REF, caches=caches) == facts
    # Each lookup that failed was asked again; the members stop at the first guest.
    assert platform.lookups == {"conversation": 2, "members": 2, "person": 2}


async def test_a_direct_conversation_reads_no_members() -> None:
    platform = MemoryPlatform()
    facts = await admission.admit(platform, REF, caches=admission.Caches())
    assert facts == admission.ConversationFacts(REF, "direct", external=False, has_guests=False)
    assert platform.lookups == {"conversation": 1}

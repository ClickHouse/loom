"""A turn whose answer goes to the asker alone fails there too: every note goes to the
asker's direct conversation with a pointer only they see, a replica whose lease another
one took posts nothing, and an answer lost on the way is said lost in the direct
conversation, never in the conversation asked in."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from conftest import Backend
from fake_loom import FakeLoom
from loom_chat_app.adapters.base import ConversationInfo, Target
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import Store

from core.turns import QUESTION, TTL, both_passes, put, turn

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

THREAD = Target("channel-1", "m1")
DM = Target.dm("member-1")
MISCONFIGURED: dict[str, Any] = {
    "code": "AUTH_INSUFFICIENT",
    "message": "the caller cannot read the namespace",
    "next_step": "The assistant is misconfigured; the team has been told.",
    "outcome": "misconfigured",
    "reason": "no_read",
}


async def asked_in_private(store: Store, platform: MemoryPlatform) -> str:
    """A mention in a private conversation the map does not list: answered to the
    asker alone."""
    platform.conversations["channel-1"] = ConversationInfo("private", external=False)
    platform.members_of["channel-1"] = ["member-1", "member-2"]
    return await put(store, platform, conversation="channel-1", thread_key="m1", kind="mention")


def in_conversation(platform: MemoryPlatform) -> list[str]:
    """The entries posted where everyone in the conversation reads them."""
    return [
        p.payload.entry
        for p in platform.posts
        if p.posted.conversation == "channel-1" and not p.private_to
    ]


async def test_a_loom_failure_goes_to_the_asker_with_the_pointer(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.errors[QUESTION] = (403, MISCONFIGURED)
    tid = await asked_in_private(store, platform)
    await both_passes(store, make_runner())
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.delivery) == ("failed", "misconfigured", "asker")
    note, pointer = platform.posts
    assert (note.payload.entry, note.target, note.payload.place) == ("loom_failure", DM, "dm")
    assert (pointer.payload.entry, pointer.target, pointer.private_to) == (
        "delivered_pointer",
        THREAD,
        "member-1",
    )
    assert in_conversation(platform) == []
    # The note is a post of the turn, marked as every one is.
    assert (note.metadata["turn_id"], note.metadata["part"]) == (tid, "note")


async def test_a_lost_lease_before_the_answer_posts_nothing_anywhere(
    store: Store,
    backend: Backend,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
) -> None:
    fake_loom.coverage = {"withheld": {"audience": 1}}  # a note would follow the answer
    tid = await asked_in_private(store, platform)
    runner = make_runner()
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    answering = await store.pick(runner.holder, TTL)
    assert answering is not None
    await backend.lapse_leases()
    assert await store.fence(tid, "replica-b", TTL)  # another replica now holds it
    await runner.run_turn(answering)
    assert platform.posts == []
    assert (await turn(store, tid)).lease_holder == "replica-b"


async def test_an_answer_lost_on_the_way_is_said_lost_in_the_direct_conversation(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    tid = await asked_in_private(store, platform)
    fake_loom.complete(tid, "run-7")
    await both_passes(store, make_runner())
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("failed", "duplicate", "completed")
    note, pointer = platform.posts
    assert (note.payload.entry, note.target, note.metadata["part"]) == ("lost_answer", DM, "note")
    assert (pointer.payload.entry, pointer.private_to) == ("delivered_pointer", "member-1")
    assert in_conversation(platform) == []

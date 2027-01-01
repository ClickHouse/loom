"""A member asks for a channel to be read: the app is invited to a public channel, the
member sees it wait for confirmation with its age when they ask for their sources, an
admin confirms it from their work list, and once the member's kept view ends the channel
leaves the list.

The admin's steps are the dashboard's, entered as the answers their ops serve, read from
the journey fixtures: the app calls neither of their ops."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fake_loom import FakeLoom
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.catalog import first_sentence
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import Store

from core.catalogs import At, catalogue, journey
from core.turns import both_passes, put

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

MEMBER = "member-1"


async def sources(store: Store, platform: MemoryPlatform, runner: Runner, key: str) -> str:
    await put(store, platform, key, text="sources")
    await both_passes(store, runner)
    return catalogue(platform)[-1]


async def test_an_invited_channel_waits_with_its_age_and_leaves_the_list_once_confirmed(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    clock = At()
    runner = make_runner(clock=clock)

    # A member invites the indexing app to a public channel: the catalogue lists it as
    # waiting for confirmation, nothing of it read.
    waiting = journey("catalog_channel_waiting")
    [pending] = [p for c in waiting["sources"] for p in c["pending_notice"]]
    channel = pending["item_key"].removeprefix("channel:")
    platform.members_of[channel] = ["member-2", MEMBER]
    fake_loom.catalogs[f"{MEMBER}@example.com"] = waiting

    # The member asks for their sources: one catalogue read, acting for them, lists each
    # source with the description the catalogue shows, and the channel with its age.
    reply = await sources(store, platform, runner, "m1")
    assert [h["X-Loom-On-Behalf-Of"] for _, h in fake_loom.catalog_asked] == [
        f"{MEMBER}@example.com"
    ]
    for shown in waiting["sources"]:
        assert f"• {shown['name']} — {first_sentence(shown['description'])}" in reply
    assert reply.endswith(
        "Waiting for confirmation before Loom reads them:\n• #design, waiting 3 days"
    )

    # The admin's work list holds the channel, and the admin confirms it.
    worklist = journey("worklist_channel_waiting")
    [entry] = [e for e in worklist["entries"] if e["kind"] == "channel_pending_notice"]
    assert (entry["ref"], entry["label"], entry["target_key"]) == (
        channel,
        "#design",
        pending["source"],
    )
    confirmed = journey("source_confirm_channels")
    assert (confirmed["name"], confirmed["confirmed"]) == (pending["source"], [channel])

    # The catalogue no longer lists it waiting; once the member's kept view ends, their
    # sources leave it out.
    fake_loom.catalogs[f"{MEMBER}@example.com"] = journey("catalog_channel_confirmed")
    clock.advance(601)
    reply = await sources(store, platform, runner, "m2")
    assert "#design" not in reply and "Waiting for confirmation" not in reply
    assert fake_loom.ops == ["knowledge.catalog", "knowledge.source.list"] * 2

    # The member saw the channel wait with its age and leave the list once confirmed.

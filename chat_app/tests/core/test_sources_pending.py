"""The sources reply lists the public channels the asker is in that wait for
confirmation before Loom reads them, with how long each has waited when Loom recorded
it; a channel whose membership cannot be read, or that may be private, is left out."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from conftest import T0
from fake_loom import FakeLoom
from loom_chat_app.adapters.base import PlatformError
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import Store

from core.catalogs import At, answer, card, catalogue, replies, waiting
from core.turns import both_passes, put

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

ASKER = "member-1@example.com"
HEADING = "Waiting for confirmation before Loom reads them:"


def days_ago(days: float) -> Any:
    return T0 - timedelta(days=days)


async def sources(store: Store, platform: MemoryPlatform, runner: Runner, key: str) -> str:
    """Send the sources command, run its passes, and read the catalogue it replies with."""
    await put(store, platform, key, text="sources")
    await both_passes(store, runner)
    return catalogue(platform)[-1]


async def test_a_public_channel_the_asker_is_in_is_listed_with_its_age(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    pending = [
        waiting("C1", "design", days_ago(3.2)),
        waiting("C2", "launch", days_ago(1.5)),
        waiting("C3", "standup", T0 - timedelta(hours=2)),
    ]
    fake_loom.catalogs[ASKER] = answer(card("Team chat", pending=pending))
    for channel in ("C1", "C2", "C3"):
        platform.members_of[channel] = ["member-2", "member-1"]
    reply = await sources(store, platform, make_runner(), "m1")
    assert reply.split("\n")[2:] == [
        HEADING,
        "• #design, waiting 3 days",
        "• #launch, waiting 1 day",
        "• #standup, waiting since today",
    ]


async def test_a_channel_whose_wait_has_no_recorded_start_is_listed_last_with_no_age(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    pending = [
        waiting("C1", "launch", T0, pending_since=None),
        waiting("C2", "design", days_ago(3)),
    ]
    fake_loom.catalogs[ASKER] = answer(card("Team chat", pending=pending))
    for channel in ("C1", "C2"):
        platform.members_of[channel] = ["member-1"]
    reply = await sources(store, platform, make_runner(), "m1")
    assert reply.endswith(f"{HEADING}\n• #design, waiting 3 days\n• #launch, waiting")


async def test_a_channel_the_asker_is_not_in_is_left_out(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    pending = [waiting("C1", "design", days_ago(3)), waiting("C2", "finance", days_ago(4))]
    fake_loom.catalogs[ASKER] = answer(card("Team chat", pending=pending))
    platform.members_of["C1"] = ["member-1"]
    platform.members_of["C2"] = ["member-2"]
    reply = await sources(store, platform, make_runner(), "m1")
    assert "#finance" not in reply
    assert reply.endswith(f"{HEADING}\n• #design, waiting 3 days")


async def test_a_failed_membership_lookup_leaves_the_channel_out(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.catalogs[ASKER] = answer(
        card("Team chat", pending=[waiting("C1", "design", days_ago(3))])
    )
    platform.members_of["C1"] = ["member-1"]
    platform.members_error = PlatformError("ratelimited", retryable=True)
    assert await sources(store, platform, make_runner(), "m1") == (
        "Sources you can search:\n• Team chat"
    )


async def test_the_channel_shows_once_the_platform_answers_again(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.catalogs[ASKER] = answer(
        card("Team chat", pending=[waiting("C1", "design", days_ago(3))])
    )
    platform.members_of["C1"] = ["member-1"]
    platform.members_error = PlatformError("ratelimited", retryable=True)
    runner = make_runner()
    assert "#design" not in await sources(store, platform, runner, "m1")
    platform.members_error = None
    assert "#design, waiting 3 days" in await sources(store, platform, runner, "m2")
    # The view the failed lookup left the channel out of was not kept.
    assert len(fake_loom.catalog_asked) == 2


@pytest.mark.parametrize("code", ["too_many_members", "channel_not_found"])
async def test_a_lookup_refused_for_good_leaves_the_channel_out_of_a_kept_view(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    code: str,
) -> None:
    fake_loom.catalogs[ASKER] = answer(
        card("Team chat", pending=[waiting("C1", "design", days_ago(3))])
    )
    platform.members_error = PlatformError(code, retryable=False)
    runner = make_runner()
    assert "#design" not in await sources(store, platform, runner, "m1")
    assert "#design" not in await sources(store, platform, runner, "m2")
    # Asking again cannot change the answer: the second reply reads the kept view.
    assert len(fake_loom.catalog_asked) == 1


@pytest.mark.parametrize("private", [{"private": True}, {"private": None}, "missing"])
async def test_a_channel_that_may_be_private_is_left_out(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    private: Any,
) -> None:
    item = waiting("C1", "design", days_ago(3))
    if private == "missing":
        del item["private"]
    else:
        item |= private
    fake_loom.catalogs[ASKER] = answer(card("Team chat", pending=[item]))
    platform.members_of["C1"] = ["member-1"]
    assert await sources(store, platform, make_runner(), "m1") == (
        "Sources you can search:\n• Team chat"
    )


async def test_a_confirmed_channel_leaves_the_list_once_the_kept_view_ends(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    clock = At()
    runner = make_runner(clock=clock)
    fake_loom.catalogs[ASKER] = answer(
        card("Team chat", pending=[waiting("C1", "design", days_ago(3))])
    )
    platform.members_of["C1"] = ["member-1"]
    assert "#design" in await sources(store, platform, runner, "m1")
    fake_loom.catalogs[ASKER] = answer(card("Team chat"))
    clock.advance(599)
    assert "#design" in await sources(store, platform, runner, "m2")
    clock.advance(2)
    assert "#design" not in await sources(store, platform, runner, "m3")
    assert len(fake_loom.catalog_asked) == 2


async def test_only_the_ten_oldest_waiting_channels_are_looked_up(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    pending = [waiting(f"C{n:02}", f"room-{n:02}", days_ago(n)) for n in range(1, 13)]
    fake_loom.catalogs[ASKER] = answer(card("Team chat", pending=pending))
    for n in range(1, 13):
        platform.members_of[f"C{n:02}"] = ["member-1"]
    reply = await sources(store, platform, make_runner(), "m1")
    listed = [line.split(",")[0] for line in reply.split("\n") if line.startswith("• #")]
    assert listed == [f"• #room-{n:02}" for n in range(12, 2, -1)]


async def test_an_automation_lists_no_waiting_channel(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    from loom_chat_app.adapters.testing import member

    platform.people["bot-1"] = member("bot-1", is_bot=True, bot_id="B1")
    fake_loom.catalogs[""] = answer(
        card("Team chat", pending=[waiting("C1", "design", days_ago(3))])
    )
    platform.members_of["C1"] = ["bot-1"]
    runner = make_runner(identity={"automations": ["B1"]})
    await put(store, platform, "m1", text="sources", requester="bot-1")
    await both_passes(store, runner)
    assert replies(platform) == ["Sources you can search:\n• Team chat"]
    [(_, headers)] = fake_loom.catalog_asked
    assert (headers["X-Loom-On-Behalf-Of"], headers["X-Loom-Unmapped-Person"]) == ("", "")

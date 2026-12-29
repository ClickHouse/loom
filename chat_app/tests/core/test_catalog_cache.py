"""Each person's catalogue view is kept for ten minutes in the process, and never shown
to anyone else: not to a person of another reach, nor to another platform person who maps
to the same Loom subject."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fake_loom import FakeLoom
from loom_chat_app import catalog
from loom_chat_app.adapters.testing import MemoryPlatform, member
from loom_chat_app.lifecycle import Runner
from loom_chat_app.store.base import Store

from core.catalogs import At, answer, card, catalogue, home_opened
from core.turns import both_passes, put

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)


async def sources(
    store: Store, platform: MemoryPlatform, runner: Runner, key: str, who: str
) -> str:
    await put(store, platform, key, text="sources", requester=who, conversation=f"dm-{who}")
    await both_passes(store, runner)
    return catalogue(platform)[-1]


async def test_a_person_never_sees_another_s_sources(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.catalogs["ada@example.com"] = answer(card("Research notes"), card("Team wiki"))
    fake_loom.catalogs["bob@example.com"] = answer(card("Team wiki"))
    runner = make_runner()
    assert "Research notes" in await sources(store, platform, runner, "m1", "ada")
    assert await sources(store, platform, runner, "m2", "bob") == (
        "Sources you can search:\n• Team wiki"
    )
    await runner.home.home_opened(home_opened(platform, "bob"))
    [(user, view)] = platform.homes
    assert user == "bob" and "Research notes" not in view.text
    assert [h["X-Loom-On-Behalf-Of"] for _, h in fake_loom.catalog_asked] == [
        "ada@example.com",
        "bob@example.com",
    ]


async def test_two_platform_people_of_one_subject_each_read_their_own(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    platform.people["ada-2"] = member("ada-2", email="ada@example.com")
    fake_loom.catalogs["ada@example.com"] = answer(card("Team wiki"))
    runner = make_runner()
    await sources(store, platform, runner, "m1", "ada")
    await sources(store, platform, runner, "m2", "ada-2")
    assert len(fake_loom.catalog_asked) == 2


async def test_a_person_loom_cannot_name_is_read_for_as_the_app_naming_them(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    for who in ("ada", "bob"):
        platform.people[who] = member(who, email=f"{who}@acme.test")
    fake_loom.catalogs[""] = answer(card("Team wiki"))
    runner = make_runner(identity={"unmapped": "service", "email_domains": ["example.com"]})
    await runner.home.home_opened(home_opened(platform, "ada"))
    assert await sources(store, platform, runner, "m1", "ada") == (
        "Sources you can search:\n• Team wiki"
    )
    await sources(store, platform, runner, "m2", "bob")
    # Ada's Home and command share her view; Bob's is his own.
    assert [
        (h["X-Loom-On-Behalf-Of"], h["X-Loom-Unmapped-Person"]) for _, h in fake_loom.catalog_asked
    ] == [("", "ada"), ("", "bob")]
    [(user, view)] = platform.homes
    assert (user, view.entry) == ("ada", "home")


async def test_the_view_is_read_again_once_ten_minutes_passed(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    clock = At()
    runner = make_runner(clock=clock)
    fake_loom.catalogs["ada@example.com"] = answer(card("Team wiki"))
    await sources(store, platform, runner, "m1", "ada")
    clock.advance(600 - 1)
    fake_loom.catalogs["ada@example.com"] = answer(card("Team wiki"), card("Tickets"))
    assert await sources(store, platform, runner, "m2", "ada") == (
        "Sources you can search:\n• Team wiki"
    )
    assert len(fake_loom.catalog_asked) == 1
    clock.advance(2)
    assert await sources(store, platform, runner, "m3", "ada") == (
        "Sources you can search:\n• Team wiki\n• Tickets"
    )
    assert len(fake_loom.catalog_asked) == 2


async def test_the_home_and_the_command_share_a_person_s_view(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.catalogs["ada@example.com"] = answer(card("Team wiki"))
    runner = make_runner()
    await runner.home.home_opened(home_opened(platform, "ada"))
    await sources(store, platform, runner, "m1", "ada")
    assert len(fake_loom.catalog_asked) == 1


async def test_past_its_bound_the_oldest_view_is_dropped(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(catalog, "CACHE_MAX_ENTRIES", 2)
    runner = make_runner()
    for n, who in enumerate(("ada", "bob", "cy", "bob", "ada")):
        await sources(store, platform, runner, f"m{n}", who)
    asked = [h["X-Loom-On-Behalf-Of"].split("@")[0] for _, h in fake_loom.catalog_asked]
    assert asked == ["ada", "bob", "cy", "ada"]

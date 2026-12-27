"""Opening the app's Home publishes the welcome and the person's sources after the checks
a question passes; a person the app does not serve, a replica that is not ready and a
catalogue Loom did not answer each get the welcome and a line saying why."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
from conftest import eventually
from fake_loom import FakeLoom
from loom_chat_app import intake
from loom_chat_app.adapters.base import PlatformError
from loom_chat_app.adapters.testing import MemoryPlatform, member
from loom_chat_app.lifecycle import Runner
from loom_chat_app.readiness import Failure, State
from loom_chat_app.store.base import Store

from core.catalogs import answer, card, home_opened, lines

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

WELCOME = "Ask me about your organisation's sources. I answer with dated citations."
ASKER = "member-1@example.com"


def home(platform: MemoryPlatform) -> tuple[str, str]:
    """The one Home published: its entry and its text, one line a block."""
    [(user, view)] = platform.homes
    assert (user, view.place) == ("member-1", "home")
    return view.entry, lines(view.text)


async def test_opening_home_publishes_the_welcome_and_the_sources(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    home_views: list[str],
) -> None:
    fake_loom.catalogs[ASKER] = answer(card("Team wiki", description="Runbooks. And more."))
    await make_runner().home.home_opened(home_opened(platform))
    assert home(platform) == (
        "home",
        f"{WELCOME}\nSources you can search:\n• Team wiki — Runbooks.",
    )
    assert home_views == ["published"]
    [(body, headers)] = fake_loom.catalog_asked
    assert headers["X-Loom-On-Behalf-Of"] == ASKER
    assert headers["X-Request-Id"].startswith("home-")
    assert body["include_items"] is False


async def test_a_person_with_no_source_reads_that_there_is_none(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    home_views: list[str],
) -> None:
    await make_runner().home.home_opened(home_opened(platform))
    assert home(platform) == (
        "home_limited",
        f"{WELCOME}\nYou have no sources to search here yet.",
    )
    assert home_views == ["published"]


@pytest.mark.parametrize(
    ("person", "sentence"),
    [
        ({"is_guest": True}, "I can't answer guests of this workspace."),
        ({"email": ""}, "I can't tell who you are, so I can't answer. For help: #help."),
        ({"deactivated": True}, "Your account can't use this app. For help: #help."),
    ],
)
async def test_a_person_the_app_does_not_serve_reads_why_and_loom_is_not_asked(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    home_views: list[str],
    person: dict[str, object],
    sentence: str,
) -> None:
    platform.people["member-1"] = member("member-1", **person)
    await make_runner(ui={"help_pointer": "#help"}).home.home_opened(home_opened(platform))
    assert home(platform) == ("home_limited", f"{WELCOME}\n{sentence}")
    assert home_views == ["refused"]
    assert (fake_loom.ops, fake_loom.who_asked) == ([], [])


async def test_a_person_loom_refuses_to_act_for_reads_why(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    home_views: list[str],
) -> None:
    fake_loom.who = {"holds_own_grant": False}
    await make_runner().home.home_opened(home_opened(platform))
    entry, text = home(platform)
    assert (entry, text.split("\n")[1]) == (
        "home_limited",
        "You don't have access to any source I answer from yet; ask for access.",
    )
    assert (home_views, fake_loom.ops) == (["refused"], [])


async def test_a_replica_that_is_not_ready_says_answers_are_unavailable(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    home_views: list[str],
) -> None:
    down = State(0.0, (Failure("loom_not_ready", ""),), (), ("handbook",))
    await make_runner(readiness=lambda: down).home.home_opened(home_opened(platform))
    assert home(platform) == ("home_limited", f"{WELCOME}\nAnswers are unavailable right now.")
    assert home_views == ["unavailable"]
    assert (fake_loom.ops, fake_loom.who_asked) == ([], [])


async def test_a_catalogue_loom_did_not_answer_counts_failed(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    home_views: list[str],
) -> None:
    fake_loom.catalog_error = (404, {"code": "UNKNOWN_OP", "message": "no"})
    await make_runner().home.home_opened(home_opened(platform))
    assert home(platform) == (
        "home_limited",
        f"{WELCOME}\nI couldn't list your sources right now.",
    )
    assert home_views == ["failed"]


@pytest.mark.parametrize(
    ("who", "logged"),
    [
        # Loom could not read the grants: a Home is not tried again, so it warns.
        ({"holds_own_grant": None}, ("warning", "whoami")),
        # The app's own setup, logged as a question's grant check logs it.
        ({"impersonated_by": ""}, ("error", "not_trusted_caller")),
    ],
    ids=["unread", "untrusted"],
)
async def test_a_person_loom_could_not_confirm_reads_that_the_sources_are_unread(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    home_views: list[str],
    capsys: pytest.CaptureFixture[str],
    who: dict[str, Any],
    logged: tuple[str, str],
) -> None:
    fake_loom.who = who
    await make_runner().home.home_opened(home_opened(platform))
    assert home(platform) == (
        "home_limited",
        f"{WELCOME}\nI couldn't list your sources right now.",
    )
    assert (home_views, fake_loom.ops) == (["failed"], [])
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    events = [(line["event"], line["level"], line.get("reason")) for line in lines]
    assert [e[1:] for e in events if e[0] == "grant_check_failed"] == [logged]


async def test_a_person_refused_the_home_namespace_reads_that_there_is_none(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    home_views: list[str],
) -> None:
    fake_loom.catalog_error = (403, {"code": "AUTH_INSUFFICIENT", "message": "no"})
    runner = make_runner()
    await runner.home.home_opened(home_opened(platform))
    assert home(platform) == ("home_limited", f"{WELCOME}\nYou have no sources to search here yet.")
    await runner.home.home_opened(home_opened(platform))
    assert home_views == ["published", "published"]
    assert len(fake_loom.catalog_asked) == 1


async def test_a_person_loom_refuses_to_act_for_at_the_catalogue_read_reads_why(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    home_views: list[str],
) -> None:
    refused = {"code": "AUTH_INSUFFICIENT", "message": "no", "reason": "subject_refused"}
    fake_loom.catalog_error = (403, refused)
    runner = make_runner(ui={"help_pointer": "#help"})
    await runner.home.home_opened(home_opened(platform))
    assert home(platform) == (
        "home_limited",
        f"{WELCOME}\nYour account can't use this app. For help: #help.",
    )
    # The refusal is not kept: the next open reads again.
    fake_loom.catalog_error = None
    await runner.home.home_opened(home_opened(platform))
    assert (home_views, len(fake_loom.catalog_asked)) == (["refused", "published"], 2)


async def test_a_view_the_platform_refuses_counts_failed(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    home_views: list[str],
) -> None:
    platform.fail["publish_home"] = [PlatformError("invalid_blocks", retryable=False)]
    await make_runner().home.home_opened(home_opened(platform))
    assert (platform.homes, home_views) == ([], ["failed"])


@pytest.mark.parametrize("automations", [[], ["B1"]])
async def test_a_bot_gets_no_home_even_one_the_config_lists_as_an_automation(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    home_views: list[str],
    automations: list[str],
) -> None:
    platform.people["member-1"] = member("member-1", is_bot=True, bot_id="B1")
    runner = make_runner(identity={"automations": automations})
    await runner.home.home_opened(home_opened(platform))
    assert (platform.homes, home_views, fake_loom.ops) == ([], ["refused"], [])


async def test_intake_acks_a_home_open_and_hands_it_over_with_no_turn(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    home_views: list[str],
) -> None:
    runner = make_runner()
    event = home_opened(platform)
    await intake.take(event, store, platform, lambda: None, on_home=runner.home.on_event)
    assert platform.acks == [event]
    await eventually(lambda: home_views == ["published"])
    assert await store.pick_stored(runner.holder, 30) is None


async def test_a_person_the_platform_cannot_look_up_gets_no_view_and_counts_failed(
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    home_views: list[str],
) -> None:
    platform.person_error = PlatformError("user_not_found", retryable=False)
    await make_runner().home.home_opened(home_opened(platform))
    assert (platform.homes, home_views, fake_loom.ops) == ([], ["failed"], [])

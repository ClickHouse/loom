"""Who a question is asked for: decided from the platform's facts, then confirmed by Loom
for a mapped person, before the assistant is asked."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from typing import Any

import pytest
from conftest import ask
from fake_loom import ABSENT, FakeLoom
from loom.errors import AuthInvalid
from loom_chat_app import cli, identity, intake, inventory
from loom_chat_app.adapters.testing import MemoryPlatform, member
from loom_chat_app.admission import Refused
from loom_chat_app.config import IdentityConfig
from loom_chat_app.lifecycle import Runner
from loom_chat_app.loom_client import LoomFailure
from loom_chat_app.store.base import Store, turn_id

from core.turns import TTL, both_passes, put, turn

embedded = pytest.mark.parametrize("backend", ["embedded"], indirect=True)

HELP = "#help"
REFUSE = IdentityConfig(email_domains=["example.com", ".corp.example.org"], automations=["B1"])
SERVICE = IdentityConfig(unmapped="service")


@pytest.mark.parametrize(
    ("changes", "cfg", "decided"),
    [
        ({}, REFUSE, identity.Mapped("member-1@example.com")),
        ({"email": "Ada@EXAMPLE.com"}, REFUSE, identity.Mapped("ada@example.com")),
        ({"email": "ada@corp.example.org"}, REFUSE, identity.Mapped("ada@corp.example.org")),
        ({"email": "ada@eu.corp.example.org"}, REFUSE, identity.Mapped("ada@eu.corp.example.org")),
        ({"deactivated": True}, REFUSE, Refused("revoked", "refused", "deactivated")),
        ({"is_guest": True}, REFUSE, Refused("guest_refused", "refused", "guest")),
        ({"email": ""}, REFUSE, Refused("unmapped", "refused", "no_email")),
        ({"email_verified": False}, REFUSE, Refused("unmapped", "refused", "no_email")),
        ({"email": "ada@acme.test"}, REFUSE, Refused("unmapped", "refused", "outside_domain")),
        # A suffix that is not a subdomain, and a parent of a listed domain, are outside.
        ({"email": "ada@notexample.com"}, REFUSE, Refused("unmapped", "refused", "outside_domain")),
        ({"email": "ada@example.org"}, REFUSE, Refused("unmapped", "refused", "outside_domain")),
        ({"is_bot": True, "bot_id": "B1"}, REFUSE, identity.Automation("B1")),
        ({"is_bot": True, "bot_id": "B2"}, REFUSE, identity.Skip("bot")),
        ({"is_bot": True, "bot_id": ""}, REFUSE, identity.Skip("bot")),
        ({"email": "ada@acme.test"}, SERVICE, identity.Unmapped("member-1")),
        ({"deactivated": True}, SERVICE, Refused("revoked", "refused", "deactivated")),
    ],
)
def test_decide_takes_the_first_rule_that_holds(
    changes: dict[str, Any], cfg: IdentityConfig, decided: identity.Decision
) -> None:
    assert identity.decide(member("member-1", **changes), cfg) == decided


def bot_post(platform: MemoryPlatform, key: str, bot_id: str) -> Any:
    """A post by the bot `bot_id` in a direct conversation with the app."""
    platform.people["bot-user"] = member("bot-user", email="", is_bot=True, bot_id=bot_id)
    e = ask(platform, key, requester="bot-user", conversation="dm-1", thread_key="")
    return dataclasses.replace(e, from_bot=True, bot_id=bot_id)


@embedded
async def test_a_listed_automation_is_asked_as_the_app_with_no_person_named(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    e = bot_post(platform, "m1", "B1")
    await intake.take(e, store, platform, lambda: None, automations={"B1"})
    tid = turn_id(e.platform, e.workspace, e.conversation, e.key)
    await both_passes(store, make_runner(identity={"automations": ["B1"]}))
    done = await turn(store, tid)
    assert (done.event_kind, done.state, done.outcome) == ("automation", "posted", "ok")
    assert fake_loom.headers == [
        {"X-Request-Id": done.request_id, "X-Loom-On-Behalf-Of": "", "X-Loom-Unmapped-Person": ""}
    ]
    assert fake_loom.who_asked == []


@embedded
async def test_a_bot_the_config_does_not_list_starts_no_turn(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom
) -> None:
    e = bot_post(platform, "m1", "B2")
    await intake.take(e, store, platform, lambda: None, automations={"B1"})
    assert platform.acks == [e]
    assert await store.pick_stored("replica-a", TTL) is None
    assert platform.posts == [] and fake_loom.requests == []


@pytest.mark.parametrize(
    ("who", "error", "settled", "text"),
    [
        (
            {"acted_for_active": False},
            None,
            ("refused", "acted_for_refused"),
            "Your account can't use this app. For help: #help.",
        ),
        (
            {"holds_own_grant": False},
            None,
            ("refused", "no_grant"),
            "You don't have access to any source I answer from yet; ask for access. "
            "For help: #help.",
        ),
        # The app's own setup, never the person: each is logged as an error.
        (
            {},
            # The body `/v1/whoami` sends for an acting-for header the token may not send.
            (403, {"code": "AUTH_INSUFFICIENT", "message": "a strict caller acts for a person"}),
            ("error", "whoami_refused"),
            None,
        ),
        (
            {"authenticated": False, "subject": ABSENT, "impersonated_by": ABSENT},
            None,
            ("error", "not_authenticated"),
            None,
        ),
        # Any other refusal asking again cannot change, named by its code.
        (
            {},
            (401, {"code": "AUTH_INVALID", "message": "the token expired"}),
            ("error", "auth_invalid"),
            None,
        ),
        (
            {"impersonated_by": ""},
            None,
            ("error", "not_trusted_caller"),
            None,
        ),
        (
            {"holds_own_grant": ABSENT},
            None,
            ("error", "contract_too_old"),
            None,
        ),
    ],
    ids=[
        "acted_for_refused",
        "no_grant",
        "whoami_refused",
        "not_authenticated",
        "token_refused",
        "untrusted",
        "contract_too_old",
    ],
)
@embedded
async def test_a_person_loom_does_not_confirm_is_refused_before_the_answer_is_asked(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    capsys: pytest.CaptureFixture[str],
    who: dict[str, Any],
    error: tuple[int, dict[str, Any]] | None,
    settled: tuple[str, str],
    text: str | None,
) -> None:
    fake_loom.who = who
    fake_loom.who_error = error
    tid = await put(store, platform)
    await both_passes(store, make_runner(ui={"help_pointer": HELP}))
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason) == ("failed", *settled)
    [note] = platform.posts
    expected = (
        text or inventory.render(platform, "unavailable", {"request_id": done.request_id}).text
    )
    assert note.text == expected
    assert fake_loom.requests == []
    assert [a["X-Loom-On-Behalf-Of"] for a in fake_loom.who_asked] == ["member-1@example.com"]
    logged = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    failed = [line["reason"] for line in logged if line["event"] == "grant_check_failed"]
    assert failed == ([] if text else [done.reason])


@embedded
async def test_a_grant_check_the_sdk_refuses_to_send_reads_unavailable_at_once(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The SDK refused the app's own key before anything was sent: a status-0 failure
    # asking again cannot change, so the turn is not put back to wait for it.
    runner = make_runner()

    async def key_refused(**_: Any) -> dict[str, Any]:
        raise LoomFailure.of(AuthInvalid("the bot's key was refused"), "chat-0")

    monkeypatch.setattr(runner.loom, "whoami", key_refused)
    tid = await put(store, platform)
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    done = await turn(store, tid)
    assert (done.state, done.outcome, done.reason, done.attempts) == (
        "failed",
        "error",
        "auth_invalid",
        1,
    )
    [note] = platform.posts
    assert note.payload.entry == "unavailable"
    assert fake_loom.requests == []
    logged = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    failed = [line["reason"] for line in logged if line["event"] == "grant_check_failed"]
    assert failed == ["auth_invalid"]


@pytest.mark.parametrize(
    ("who", "error"),
    [({"holds_own_grant": None}, None), ({}, (503, {"code": "BACKEND_UNAVAILABLE"}))],
    ids=["unread", "unreachable"],
)
@embedded
async def test_a_grant_loom_could_not_read_is_checked_again_later(
    store: Store,
    platform: MemoryPlatform,
    fake_loom: FakeLoom,
    make_runner: Callable[..., Runner],
    who: dict[str, Any],
    error: tuple[int, dict[str, Any]] | None,
) -> None:
    fake_loom.who = who
    fake_loom.who_error = error
    tid = await put(store, platform)
    runner = make_runner()
    admitting = await store.pick_stored(runner.holder, TTL)
    assert admitting is not None
    await runner.run_turn(admitting)
    waiting = await turn(store, tid)
    assert (waiting.state, waiting.reason) == ("stored", "whoami")
    assert platform.posts == [] and fake_loom.requests == []


@embedded
async def test_without_a_required_grant_the_person_is_asked_for_with_no_check(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    fake_loom.who = {"holds_own_grant": False}
    tid = await put(store, platform)
    await both_passes(store, make_runner(identity={"required_grant": False}))
    assert (await turn(store, tid)).state == "posted"
    assert fake_loom.who_asked == []
    assert [h["X-Loom-On-Behalf-Of"] for h in fake_loom.headers] == ["member-1@example.com"]


@embedded
async def test_a_confirmed_grant_is_kept_so_the_person_s_next_question_asks_no_whoami(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    runner = make_runner()
    await put(store, platform, "m1")
    await both_passes(store, runner)
    await put(store, platform, "m2")
    await both_passes(store, runner)
    assert len(fake_loom.requests) == 2 and len(fake_loom.who_asked) == 1
    # A refusal is never kept: the next question asks again.
    fake_loom.who = {"holds_own_grant": False}
    platform.people["member-2"] = member("member-2")
    await put(store, platform, "m3", requester="member-2", conversation="dm-2")
    await both_passes(store, runner)
    fake_loom.who = {}
    await put(store, platform, "m4", requester="member-2", conversation="dm-2")
    await both_passes(store, runner)
    asked = [a["X-Loom-On-Behalf-Of"] for a in fake_loom.who_asked]
    assert asked == ["member-1@example.com", "member-2@example.com", "member-2@example.com"]


@pytest.mark.parametrize(
    ("argv", "text"),
    [
        (
            [],
            "You don't have access to any source I answer from yet; ask for access. "
            "For help: #help.",
        ),
        (
            ["--var", "help="],
            "You don't have access to any source I answer from yet; ask for access.",
        ),
    ],
)
def test_the_no_grant_preview_ends_with_the_help_pointer_only_when_one_is_set(
    capsys: pytest.CaptureFixture[str], argv: list[str], text: str
) -> None:
    assert cli.main(["--json", "preview", "no_grant", "--adapter", "testing", *argv]) == 0
    assert json.loads(capsys.readouterr().out) == {"text": text}


@pytest.mark.parametrize("entry", ["revoked", "no_grant", "guest_refused"])
def test_each_person_refusal_renders_its_own_text_as_its_preview_shows_it(entry: str) -> None:
    platform = MemoryPlatform()
    rendered = inventory.render(platform, entry, inventory.load()[entry].example)
    assert inventory.preview(platform.name, entry) == dict(rendered.body)
    others = {"revoked", "no_grant", "guest_refused"} - {entry}
    for other in others:
        assert inventory.preview(platform.name, other) != dict(rendered.body)

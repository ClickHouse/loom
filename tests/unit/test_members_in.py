"""identity.members_in: a bot registered with audience groups learns whether everyone in a
list is in one of them, and nothing else; every other caller, and every group outside the
registration, gets one refusal, decided before anything keyed by the group is read."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest

from server.auth import aliases, bot_flags, machines, sharing
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core.errors import (
    BackendUnavailableError,
    LoomServerError,
    RateLimitedError,
)
from server.core.ratelimit import get_limiter
from server.identity.api.models_members_in import IdentityMembersInInput
from server.identity.app import account_admin, members_in
from server.operations.base import Role
from server.settings import settings

ORG = "acme"
BOT = "helper"
GROUP = "group:eng"
# The directory: each address's spellings, and the group map by spelling.
SPELLINGS = {
    "ada@example.com": ["ada@example.com", "ada"],
    "bob@example.com": ["bob@example.com"],
    "cyd@example.com": ["cyd@example.com"],
    "dee@example.com": ["dee@example.com"],
    "eve@example.com": ["eve@example.com"],
}
GROUPS = {
    "ada": [GROUP],
    "bob@example.com": [GROUP, "group:ops"],
    "cyd@example.com": [GROUP],
    "dee@example.com": [GROUP],
    "user:fay": [GROUP],
    "eve@example.com": ["group:ops"],
}


def _bot_auth(**over: Any) -> AuthInfo:
    base: dict[str, Any] = {
        "subject": f"sa:{BOT}",
        "org": ORG,
        "namespaces": ("support",),
        "roles": (Role.VIEWER,),
        "is_service_account": True,
    }
    return AuthInfo(**{**base, **over})


class _Rows:
    """Bot rows by name, and the reads made of them."""

    def __init__(self) -> None:
        self.groups: dict[str, tuple[str, ...]] = {BOT: (GROUP,), "plain": ()}
        self.reads: list[str] = []
        self.fail = False

    async def for_subject(self, org: str, name: str) -> bot_flags.BotFlags:
        self.reads.append(name)
        if self.fail:
            raise BackendUnavailableError("cannot read the bot's flags")
        if org != ORG or name not in self.groups:
            return bot_flags.NO_FLAGS
        return replace(bot_flags.NO_FLAGS, audience_groups=self.groups[name])


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Rows]:
    held = _Rows()

    async def tie(org: str, subject: str, **_: Any) -> tuple[list[str], bool]:
        assert org == ORG
        return (SPELLINGS[subject], True) if subject in SPELLINGS else ([subject], False)

    async def groups_of(org: str, principal: str) -> list[str]:
        assert org == ORG
        return GROUPS.get(principal, [])

    monkeypatch.setattr(bot_flags, "for_subject", held.for_subject)
    monkeypatch.setattr(aliases, "verified_tie", tie)
    monkeypatch.setattr(sharing, "groups_of", groups_of)
    monkeypatch.setattr(settings, "identity_members_in_per_minute", 6000)
    get_limiter().reset()
    set_current_auth(_bot_auth())
    yield held
    set_current_auth(None)
    get_limiter().reset()


async def _check(persons: list[str], group: str = GROUP, **over: Any) -> dict[str, Any]:
    body = {"group": group, "persons": persons, **over}
    out = await members_in.handle_members_in(IdentityMembersInInput(**body))
    return out.model_dump()


async def _refusal(persons: list[str], group: str = GROUP, **over: Any) -> dict[str, Any]:
    with pytest.raises(LoomServerError) as e:
        await _check(persons, group, **over)
    return {"status": e.value.status_code, **e.value.to_detail()}


async def test_one_person_outside_the_group_makes_the_answer_false_and_names_nobody(
    rows: _Rows,
) -> None:
    persons = [*sorted(SPELLINGS)]  # eve is in another group only
    out = await _check(persons)
    assert out == {"all_members": False, "unresolved": 0}
    said = json.dumps(out)
    assert not any(p.split("@")[0] in said for p in persons) and "group" not in said


async def test_everyone_in_the_group_reads_true_through_any_spelling(rows: _Rows) -> None:
    # ada is in the group under her handle, `ada`, not the address asked.
    out = await _check(["ada@example.com", "bob@example.com", "user:fay", " cyd@example.com "])
    assert out == {"all_members": True, "unresolved": 0}


async def test_a_person_with_no_loom_identity_is_counted_and_makes_it_false(rows: _Rows) -> None:
    out = await _check(["ada@example.com", "stranger@example.com", "stranger@example.com"])
    assert out == {"all_members": False, "unresolved": 1}


async def test_a_malformed_user_principal_names_no_identity(rows: _Rows) -> None:
    assert await _check(["user:Not Valid"]) == {"all_members": False, "unresolved": 1}


async def test_every_unregistered_case_gets_one_refusal(rows: _Rows) -> None:
    unregistered = await _refusal(["ada@example.com"], "group:ops")
    assert unregistered == {
        "status": 403,
        "code": "AUTH_INSUFFICIENT",
        "message": members_in.NOT_REGISTERED,
        "reason": "group_not_registered",
    }
    assert await _refusal(["ada@example.com"], "group:no-such-group") == unregistered
    set_current_auth(_bot_auth(subject="sa:plain"))  # a bot with no groups
    assert await _refusal(["ada@example.com"]) == unregistered
    set_current_auth(_bot_auth(subject="sa:unregistered"))
    assert await _refusal(["ada@example.com"]) == unregistered
    set_current_auth(_bot_auth())
    assert await _refusal(["ada@example.com"], org="other") == unregistered


@pytest.mark.parametrize(
    "auth",
    [
        # A trusted caller acting for a person: the call is the person's.
        {"subject": "ada@example.com", "impersonated_by": f"sa:{BOT}"},
        # A delegation token: the person, read by the bot.
        {"subject": "ada@example.com", "act": f"sa:{BOT}", "is_service_account": False},
        # A person's own token.
        {"subject": "ada@example.com", "is_service_account": False},
        # A token the bot minted for another, and an agent of a workload trust.
        {"creator": f"sa:{BOT}"},
        {"subject": f"sa:{BOT}:worker"},
        # The bot's token acting for someone, and one of every org.
        {"impersonated_by": "front-door"},
        {"org": "*"},
    ],
)
async def test_a_call_that_is_not_the_bots_own_reads_no_bot_row(
    rows: _Rows, auth: dict[str, Any]
) -> None:
    expected = await _refusal(["ada@example.com"], "group:ops")
    rows.reads.clear()
    set_current_auth(_bot_auth(**auth))
    assert await _refusal(["ada@example.com"]) == expected
    assert rows.reads == []


async def test_an_unread_bot_row_answers_503_and_no_answer(rows: _Rows) -> None:
    rows.fail = True
    with pytest.raises(BackendUnavailableError):
        await _check(["ada@example.com"])


async def test_an_unread_membership_answers_503(
    rows: _Rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(org: str, principal: str) -> list[str]:
        raise RuntimeError("the group map cannot be read")

    monkeypatch.setattr(sharing, "groups_of", broken)
    refused = await _refusal(["ada@example.com"])
    assert refused["status"] == 503 and refused["reason"] == "membership_unreadable"


async def test_every_call_draws_the_budget_before_the_registration_check(
    rows: _Rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "identity_members_in_per_minute", 2)
    assert (await _refusal(["ada@example.com"], "group:ops"))["status"] == 403
    assert (await _check(["ada@example.com"]))["all_members"] is True
    with pytest.raises(RateLimitedError):
        await _check(["ada@example.com"])
    assert rows.reads == [BOT, BOT]  # the refused draw read no row


async def test_a_limiter_that_cannot_be_read_refuses(
    rows: _Rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any) -> None:
        raise OSError("the shared bucket table cannot be opened")

    monkeypatch.setattr(get_limiter(), "check_named", broken)
    refused = await _refusal(["ada@example.com"])
    assert refused["status"] == 503 and refused["reason"] == "rate_limiter_unavailable"
    assert rows.reads == []


def _registered(groups: list[str] | None = None) -> machines.Machine:
    return account_admin.bot_from(
        name=BOT,
        org=ORG,
        namespace_roles=["support=viewer"],
        public_key_pem=_PEM,
        audience_groups=groups,
    )


_PEM = machines.generate_key()[1].decode()


def test_a_bot_is_registered_with_its_audience_groups() -> None:
    bot = _registered([GROUP, "group:ops"])
    assert bot["audience_groups"] == [GROUP, "group:ops"]
    assert bot_flags.from_row(bot).audience_groups == (GROUP, "group:ops")
    assert _registered()["audience_groups"] == []


@pytest.mark.parametrize(
    ("groups", "said"),
    [
        (["eng"], "an audience group is group:<id>"),
        (["group:Eng"], "an audience group is group:<id>"),
        (["everyone"], "an audience group is group:<id>"),
        ([GROUP, GROUP], "each audience group is given once"),
        ([f"group:g{i}" for i in range(account_admin.MAX_AUDIENCE_GROUPS + 1)], "at most"),
    ],
)
def test_a_malformed_audience_group_is_refused(groups: list[str], said: str) -> None:
    with pytest.raises(ValueError, match=said):
        _registered(groups)


def test_a_platform_admin_bot_takes_no_audience_group() -> None:
    with pytest.raises(ValueError, match="platform-admin"):
        account_admin.bot_from(
            name=BOT,
            org=ORG,
            namespace_roles=[],
            public_key_pem=_PEM,
            platform_admin=True,
            audience_groups=[GROUP],
        )


def test_a_replace_that_leaves_the_groups_out_names_each() -> None:
    held = bot_flags.from_row(_registered([GROUP]))
    assert bot_flags.dropped(held, bot_flags.from_row(_registered())) == (
        f"--audience-groups {GROUP}",
    )
    assert bot_flags.dropped(held, bot_flags.from_row(_registered(["group:ops"]))) == ()


async def test_the_groups_are_read_from_the_bots_row_at_each_call(rows: _Rows) -> None:
    assert (await _check(["eve@example.com"], "group:eng"))["all_members"] is False
    rows.groups[BOT] = ("group:ops",)  # a replace saved new groups
    assert await _check(["eve@example.com", "bob@example.com"], "group:ops") == {
        "all_members": True,
        "unresolved": 0,
    }
    assert (await _refusal(["eve@example.com"]))["reason"] == "group_not_registered"

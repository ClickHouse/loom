"""identity.members_in: a bot registered with audience groups learns whether everyone in a
list is a member of the one it names, and nothing else, for one directory lookup and one
group read; every other caller, and every group outside the registration, gets one refusal,
decided before anything keyed by the group is read."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import aliases, authz, bot_flags, machines, revocation, sharing
from server.auth.authz import check_authorized, gate_flags
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core.errors import (
    BackendUnavailableError,
    LoomServerError,
    RateLimitedError,
)
from server.core.ratelimit import get_limiter
from server.identity.api.models_members_in import (
    MAX_MEMBERS_PER_CHECK,
    IdentityMembersInInput,
)
from server.identity.app import account_admin, members_in
from server.identity.store import namespaces
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings

# The bot row's and the directory's readers, kept before a fixture replaces them.
_FOR_SUBJECT = bot_flags.for_subject
_VERIFIED_TIES = aliases.verified_ties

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
    """A token as the bot exchange mints one: the bot's namespace roles and no other."""
    base: dict[str, Any] = {
        "subject": f"sa:{BOT}",
        "org": ORG,
        "namespaces": ("support",),
        "roles": (),
        "ns_roles": (("support", "viewer"),),
        "is_service_account": True,
    }
    return AuthInfo(**{**base, **over})


class _Rows:
    """Bot rows by name, and the reads made of them, of the bot rows, the directory and
    the group."""

    def __init__(self) -> None:
        self.groups: dict[str, tuple[str, ...]] = {BOT: (GROUP,), "plain": ()}
        self.reads: list[str] = []
        self.fail = False
        self.ties: list[list[str]] = []
        self.listed: list[tuple[str, set[str]]] = []

    async def verified_ties(self, org: str, subjects: Any, **_: Any) -> dict[str, list[str]]:
        assert org == ORG
        self.ties.append(list(subjects))
        return {s: SPELLINGS[s] for s in subjects if s in SPELLINGS}

    async def listed_in(self, org: str, group: str, spellings: Any) -> frozenset[str]:
        assert org == ORG
        self.listed.append((group, set(spellings)))
        return frozenset(p for p in spellings if group in GROUPS.get(p, []))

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
    monkeypatch.setattr(bot_flags, "for_subject", held.for_subject)
    monkeypatch.setattr(aliases, "verified_ties", held.verified_ties)
    monkeypatch.setattr(sharing, "listed_in", held.listed_in)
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


async def test_the_gate_admits_the_bots_own_token_in_its_own_org() -> None:
    """The call names no namespace, and the bot's token holds namespace roles alone: the
    gate admits it on its best role in its own org, so the handler decides, and refuses it
    in another org."""
    op = OPERATIONS_BY_NAME["identity.members_in"]
    # What both transports pass the gate for the op.
    assert gate_flags(op) == {
        "deployment_scoped": True,
        "row_scoped": False,
        "administers_access": False,
    }
    await check_authorized(_bot_auth(), op.required_role, ORG, None, deployment_scoped=True)
    with pytest.raises(PermissionError, match="another org"):
        await check_authorized(_bot_auth(), op.required_role, "other", None, deployment_scoped=True)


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


async def test_a_verified_alias_matches_under_its_persons_spellings_alone(
    rows: _Rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verified alias names its person, who matches under the spellings the directory
    gives (`aliases.verified_ties`): a group that lists only the alias's address does not
    hold the person, and an alias still names an identity."""
    here = sys.modules[__name__]
    monkeypatch.setattr(here, "SPELLINGS", SPELLINGS | {"ada@chat.example": ["ada"]})
    monkeypatch.setattr(here, "GROUPS", GROUPS | {"eve@chat.example": [GROUP]})
    out = await _check(["ada@chat.example", "bob@example.com"])
    assert out == {"all_members": True, "unresolved": 0}
    monkeypatch.setattr(here, "SPELLINGS", SPELLINGS | {"eve@chat.example": ["eve@example.com"]})
    assert await _check(["eve@chat.example"]) == {"all_members": False, "unresolved": 0}


async def test_a_person_with_no_loom_identity_is_counted_and_makes_it_false(rows: _Rows) -> None:
    out = await _check(["ada@example.com", "stranger@example.com", "Stranger@Example.com"])
    # One stranger, written in two cases: the directory matches a spelling in any case.
    assert out == {"all_members": False, "unresolved": 1}
    # The answer is false already: no group is read.
    assert rows.listed == []


async def test_an_address_two_accounts_verified_is_unresolved_while_one_is_listed(
    rows: _Rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An address two accounts verified may be either person, so neither account's
    membership answers for it (`aliases.verified_ties`): it counts as unresolved though
    one of the two is in the group, while each account's own address matches under that
    account's spellings alone."""
    accounts = [
        {"owner_email": "ada", "contact_email": "desk@example.com"},
        {"owner_email": "ada", "contact_email": "ada@example.com"},
        {"owner_email": "eve", "contact_email": "desk@example.com"},
        {"owner_email": "eve", "contact_email": "eve@example.com"},
    ]

    async def tie_rows(org: str, keys: list[str], ch: Any, addresses: Any = None, **_: Any) -> Any:
        tied = {k: [r for r in accounts if k in r.values()] for k in keys}
        return {k: found for k, found in tied.items() if found}, []

    monkeypatch.setattr(aliases, "verified_ties", _VERIFIED_TIES)
    monkeypatch.setattr(aliases, "_tie_rows", tie_rows)
    assert await _check(["desk@example.com"]) == {"all_members": False, "unresolved": 1}
    assert await _check(["ada@example.com"]) == {"all_members": True, "unresolved": 0}
    assert await _check(["eve@example.com"]) == {"all_members": False, "unresolved": 0}


async def test_a_whole_list_costs_one_directory_lookup_and_one_group_read(
    rows: _Rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However long the list, the persons not named as `user:<id>` are looked up together
    (`aliases.verified_ties`), and the group read once for every spelling found."""
    persons = [f"p{i}@example.com" for i in range(MAX_MEMBERS_PER_CHECK - 2)]
    here = sys.modules[__name__]
    monkeypatch.setattr(here, "SPELLINGS", SPELLINGS | {p: [p] for p in persons})
    monkeypatch.setattr(here, "GROUPS", GROUPS | {p: [GROUP] for p in persons})
    out = await _check([*persons, "ada@example.com", "user:fay"])
    assert out == {"all_members": True, "unresolved": 0}
    assert rows.ties == [[*persons, "ada@example.com"]]
    assert rows.listed == [(GROUP, {*persons, "ada@example.com", "ada", "user:fay"})]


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


@pytest.mark.parametrize(("module", "read"), [(aliases, "verified_ties"), (sharing, "listed_in")])
async def test_an_unread_directory_or_membership_answers_503(
    rows: _Rows, monkeypatch: pytest.MonkeyPatch, module: Any, read: str
) -> None:
    async def broken(*_: Any) -> Any:
        raise RuntimeError("the directory or the group cannot be read")

    monkeypatch.setattr(module, read, broken)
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


async def test_a_call_for_a_person_draws_the_bearers_budget(
    rows: _Rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A trusted caller acting for a person, and a bot holding a person's delegation, spend
    the bot's own budget: the person's stays whole."""
    monkeypatch.setattr(settings, "identity_members_in_per_minute", 2)
    for acting in (
        {"subject": "ada@example.com", "impersonated_by": f"sa:{BOT}"},
        {"subject": "ada@example.com", "act": f"sa:{BOT}", "is_service_account": False},
    ):
        set_current_auth(_bot_auth(**acting))
        assert (await _refusal(["ada@example.com"]))["status"] == 403
    set_current_auth(_bot_auth())
    with pytest.raises(RateLimitedError):
        await _check(["ada@example.com"])
    set_current_auth(_bot_auth(subject="ada@example.com", is_service_account=False))
    assert (await _refusal(["ada@example.com"]))["status"] == 403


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


async def test_a_replace_that_changes_the_groups_is_read_at_the_next_call(
    rows: _Rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bot's groups change only through a replace (`account_admin.create_bot`), which ends
    the bot's earlier tokens and, as it saves the row, drops this process's memo of it
    (`machines.save`): the next call, with a new token, reads the new groups at once."""
    stored: dict[str, machines.Machine] = {BOT: _registered([GROUP])}
    ended: list[tuple[str, str]] = []

    async def get(name: str, *, active_only: bool = True) -> machines.Machine | None:
        return stored.get(name)

    class _Client:
        async def insert(self, table: str, saved: list[Any]) -> None:
            stored.update((row["name"], row) for row in saved)

    async def end_tokens(subject: str, *, by: str, reason: str) -> None:
        ended.append((subject, reason))

    monkeypatch.setattr(bot_flags, "for_subject", _FOR_SUBJECT)  # the real memo
    monkeypatch.setattr(machines, "get", get)
    monkeypatch.setattr(machines, "get_client", _Client)
    monkeypatch.setattr(machines, "next_version", AsyncMock(return_value=2))
    monkeypatch.setattr(account_admin, "end_tokens", end_tokens)
    monkeypatch.setattr(namespaces, "is_active", AsyncMock(return_value=True))
    monkeypatch.setattr(revocation, "revoked_outright", AsyncMock(return_value=False))
    monkeypatch.setattr(account_admin.audit, "emit", AsyncMock(return_value=""))
    authz.forget_ended("bot", BOT)
    assert (await _check(["ada@example.com"]))["all_members"] is True  # the memo holds it now
    unregistered = await _refusal(["ada@example.com"], "group:ops")
    assert await account_admin.create_bot(_registered(["group:ops"]), by="ops", replace=True)
    assert ended == [(f"sa:{BOT}", "bot replaced")]
    set_current_auth(_bot_auth(token_id="after-the-replace"))
    assert await _check(["eve@example.com", "bob@example.com"], "group:ops") == {
        "all_members": True,
        "unresolved": 0,
    }
    assert await _refusal(["ada@example.com"]) == unregistered

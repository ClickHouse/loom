"""The audiences a person's consent binds (`server.auth.consent`, `delegation.consent_link`):
the link signs them, a renewal names none, the op takes only groups of the org, everyone or
public, and waits for the fleet before it asks for any; and what a bot's own read for a
person who has not consented says in its coverage (`consent.delegation_state`)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pydantic
import pytest

from server.auth import aliases, bot_flags, consent, machines, reach, sharing
from server.auth.jwt import open_artifact, sign_artifact
from server.core import ch, instances
from server.core.errors import BackendUnavailableError, OverloadedError, ValidationError
from server.core.read_envelope import Coverage
from server.identity.api.models_delegation import DelegationConsentLinkInput
from server.settings import settings
from tests.unit.principals import acting_as, principal

RETURN = "https://helpdesk.example.com/loom/callback"
CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
ORG = "acme"


def _now() -> datetime:
    return datetime.now(UTC)


def _state(**over: Any) -> str:
    fields: dict[str, Any] = {
        "hint": "ada@example.com",
        "return_url": RETURN,
        "client_state": "s-1",
        "code_challenge": CHALLENGE,
        "now": _now(),
        **over,
    }
    return consent.link(ORG, "helpdesk", **fields)[0]


# -- the link --------------------------------------------------------------------------------


def test_a_link_signs_the_audiences_it_asks_for_and_a_link_without_names_none() -> None:
    asked = consent.read_link(_state(audiences=("everyone", "group:eng")), now=_now())
    assert asked.audiences == ("everyone", "group:eng")
    plain = _state()
    assert consent.read_link(plain, now=_now()).audiences == ()
    assert "a" not in open_artifact(plain, audience=consent._audience("link"), allow_expired=True)


def test_a_renewal_link_names_no_audience() -> None:
    with pytest.raises(ValueError, match="names none"):
        consent.link(
            ORG,
            "helpdesk",
            hint="ada",
            return_url="",
            client_state="",
            code_challenge="",
            now=_now(),
            renew_of="c" * 32,
            audiences=("everyone",),
        )


@pytest.mark.parametrize("held", ["everyone", [1], [["group:eng"]], {"group:eng": 1}])
def test_a_link_whose_audiences_are_not_a_list_of_names_is_no_link(held: Any) -> None:
    claims = open_artifact(_state(), audience=consent._audience("link"), allow_expired=True)
    claims = {k: v for k, v in claims.items() if k not in ("aud", "iat", "exp", "iss", "kid")}
    forged = sign_artifact({**claims, "a": held}, audience=consent._audience("link"), ttl_s=600)
    with pytest.raises(consent.LinkInvalid):
        consent.read_link(forged, now=_now())


# -- delegation.consent_link -----------------------------------------------------------------


@pytest.fixture
def link_op(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The consented bot, its groups, and the migrations the fleet was asked for."""
    state: dict[str, Any] = {"fleet": [], "behind": set(), "groups": {"group:eng"}}
    bot = {
        "name": "helpdesk",
        "org": ORG,
        "ns_roles": [("support", "writer")],
        "delegation": "consented",
        "redirect_uris": [RETURN],
    }

    async def fleet_at(client: Any, migration: int) -> bool:
        state["fleet"].append(migration)
        return migration not in state["behind"]

    async def groups_with_members(org: str) -> frozenset[str]:
        assert org == ORG
        return frozenset(state["groups"])

    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(settings, "oauth_issuer", "https://loom.example.com")
    monkeypatch.setattr(consent, "consented_bot", AsyncMock(return_value=bot))
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(ch, "get_client", lambda: None)
    monkeypatch.setattr(sharing, "groups_with_members", groups_with_members)
    return state


async def _link(*audiences: str) -> Any:
    from server.identity.app import delegation

    asked = DelegationConsentLinkInput(
        platform_user_hint="ada@example.com",
        return_url=RETURN,
        code_challenge=CHALLENGE,
        audiences=list(audiences),
    )
    with acting_as(principal(subject="sa:helpdesk", org=ORG)):
        return await delegation.handle_consent_link(asked)


async def test_consent_link_signs_each_audience_once_in_the_spelling_a_token_names(
    link_op: dict[str, Any],
) -> None:
    out = await _link("Group:ENG", "everyone", "group:eng", " public ")
    assert out.audiences == ["everyone", "group:eng", "public"]
    from urllib.parse import parse_qs, urlsplit

    state = parse_qs(urlsplit(out.url).query)["state"][0]
    assert consent.read_link(state, now=_now()).audiences == ("everyone", "group:eng", "public")
    assert link_op["fleet"] == [
        consent.DELEGATION_CONSENTS_MIGRATION,
        consent.CONSENT_AUDIENCES_MIGRATION,
    ]


async def test_a_link_without_audiences_waits_for_no_audience_gate(
    link_op: dict[str, Any],
) -> None:
    link_op["behind"] = {consent.CONSENT_AUDIENCES_MIGRATION}
    out = await _link()
    assert out.audiences == [] and link_op["fleet"] == [consent.DELEGATION_CONSENTS_MIGRATION]
    with pytest.raises(OverloadedError) as waiting:
        await _link("everyone")
    assert waiting.value.status_code == 503 and waiting.value.extra["retry_after_s"] == 30
    assert waiting.value.extra["reason"] == "rollout_incomplete"


@pytest.mark.parametrize(
    ("audience", "reason"),
    [
        ("user:ada", "consent_audience_kind"),
        ("user:ada@example.com", "consent_audience_kind"),
        # A group the org does not have, or one with no member, which a bound token
        # could never read under.
        ("group:nobody", "audience_unresolved"),
        ("group:", "audience_unresolved"),
        ("agent:x", "audience_unresolved"),
    ],
)
async def test_consent_link_takes_only_a_group_of_the_org_everyone_or_public(
    link_op: dict[str, Any], audience: str, reason: str
) -> None:
    with pytest.raises(ValidationError) as refused:
        await _link("everyone", audience)
    assert refused.value.extra == {"field": "audiences", "reason": reason}
    assert link_op["fleet"] == [consent.DELEGATION_CONSENTS_MIGRATION]


async def test_a_link_too_long_names_the_audiences_when_it_fits_without_them(
    link_op: dict[str, Any],
) -> None:
    from server.identity.app import delegation

    groups = [f"group:{c * 128}" for c in "abcdefgh"]
    link_op["groups"] = set(groups)
    fields = {"platform_user_hint": "ada@example.com", "return_url": RETURN}
    asked = DelegationConsentLinkInput(
        **fields, code_challenge=CHALLENGE, client_state="s" * 512, audiences=groups
    )
    with acting_as(principal(subject="sa:helpdesk", org=ORG)):
        with pytest.raises(ValidationError) as refused:
            await delegation.handle_consent_link(asked)
        assert refused.value.extra == {"field": "audiences", "reason": "link_too_long"}
        assert (
            await delegation.handle_consent_link(asked.model_copy(update={"audiences": []}))
        ).url


def test_a_link_asks_for_at_most_eight_audiences() -> None:
    fields = {"platform_user_hint": "ada", "return_url": RETURN, "code_challenge": CHALLENGE}
    DelegationConsentLinkInput(**fields, audiences=[f"group:g{i}" for i in range(8)])
    for audiences in ([f"group:g{i}" for i in range(9)], [""]):
        with pytest.raises(pydantic.ValidationError):
            DelegationConsentLinkInput(**fields, audiences=audiences)


async def test_unreadable_groups_refuse_the_link_for_a_retry(
    link_op: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    unread = AsyncMock(side_effect=RuntimeError("down"))
    monkeypatch.setattr(sharing, "groups_with_members", unread)
    with pytest.raises(consent.ConsentUnavailable) as refused:
        await _link("group:eng")
    assert refused.value.status_code == 503 and refused.value.extra["retryable"] is True
    assert link_op["fleet"] == [consent.DELEGATION_CONSENTS_MIGRATION]
    unread.reset_mock()
    await _link("everyone")
    unread.assert_not_awaited()


# -- coverage.delegation ---------------------------------------------------------------------

_ADA = reach.Audience("user", name="ada", sent="user:ada")
_ENG = reach.Audience("group", name="eng", sent="group:eng")


def _reach(**over: Any) -> reach.Reach:
    return reach.Reach(**{"org": ORG, "bot": "helpdesk", "audience": _ADA, **over})


@pytest.fixture
def bots(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    flags = bot_flags.BotFlags(delegation="consented")
    read = AsyncMock(
        side_effect=lambda org, name: flags if name == "helpdesk" else bot_flags.NO_FLAGS
    )
    monkeypatch.setattr(bot_flags, "for_subject", read)
    return read


async def test_a_consented_bots_own_read_for_a_person_says_the_consent_is_absent(
    bots: AsyncMock,
) -> None:
    caller = principal("viewer", subject="sa:helpdesk", org=ORG)
    assert await consent.delegation_state(caller, _reach()) == "absent"
    bots.assert_awaited_once_with(ORG, "helpdesk")
    assert await consent.delegation_state(caller, _reach(bot="other")) is None


@pytest.mark.parametrize(
    "r",
    [
        _reach(delegation_id="c" * 32, mode="delegated"),
        _reach(audience=_ENG),
        _reach(audience=reach.SELF),
        _reach(bot=""),
        None,
    ],
)
async def test_any_other_read_says_nothing_and_reads_no_bot(
    bots: AsyncMock, r: reach.Reach | None
) -> None:
    caller = principal("viewer", subject="sa:helpdesk", org=ORG)
    assert await consent.delegation_state(caller, r) is None
    assert await consent.delegation_state(None, _reach()) is None
    bots.assert_not_awaited()


async def test_an_unreadable_bot_row_refuses_the_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.auth import authz

    monkeypatch.setattr(machines, "get", AsyncMock(side_effect=RuntimeError("store down")))
    monkeypatch.setattr(authz, "remembered", lambda key, read: read(key[-1]))
    caller = principal("viewer", subject="sa:helpdesk", org=ORG)
    with pytest.raises(BackendUnavailableError):
        await consent.delegation_state(caller, _reach())


async def test_a_bot_saved_here_without_delegation_says_nothing_on_its_next_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bot's row is kept per process until a save here drops it (`forget_ended`): the
    next read after its delegation is cleared says nothing, with the same token."""
    from server.auth import authz

    row = {"name": "helpdesk", "org": ORG, "delegation": "consented"}
    reads: list[str] = []

    async def get(name: str, **_: Any) -> dict[str, Any]:
        reads.append(name)
        return dict(row)

    monkeypatch.setattr(machines, "get", get)
    caller = principal("viewer", subject="sa:helpdesk", org=ORG)
    assert await consent.delegation_state(caller, _reach()) == "absent"
    row["delegation"] = ""
    assert await consent.delegation_state(caller, _reach()) == "absent"
    authz.forget_ended("bot", "helpdesk")
    assert await consent.delegation_state(caller, _reach()) is None
    assert reads == ["helpdesk", "helpdesk"]


def test_the_audience_phase_answers_the_delegation_state_of_a_bots_read(
    monkeypatch: pytest.MonkeyPatch, bots: AsyncMock
) -> None:
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    async def owner(org: str, name: str) -> str | None:
        return name if name == "ada" else None

    monkeypatch.setattr(aliases, "verified_owner", owner)
    monkeypatch.setattr(aliases, "canonical_subject", AsyncMock(side_effect=lambda o, s: s))
    monkeypatch.setattr(instances, "fleet_at_cached", AsyncMock(return_value=True))
    op = OPERATIONS_BY_NAME["search.query"]
    caller = principal("viewer", subject="sa:helpdesk", org=ORG)
    payload = SimpleNamespace(org=ORG, audience="user:ada")
    r, delegation = asyncio.run(gates.audience(op, caller, payload, None, transport="http"))
    assert (r.audience.wire(), delegation) == ("user:ada", "absent")
    bots.side_effect = BackendUnavailableError("cannot read the bot's flags")
    with pytest.raises(BackendUnavailableError):
        asyncio.run(gates.audience(op, caller, payload, None, transport="http"))


def test_the_reply_coverage_says_the_delegation_state_and_the_handlers_answer_stays() -> None:
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    op = OPERATIONS_BY_NAME["search.query"]
    held = Coverage(complete=True, summary="all")
    answer = {"hits": [], "coverage": held}
    with reach.bound(_reach(), delegation="absent"):
        assert reach.coverage_delegation() == "absent"
        echoed = gates.echoed(op, answer)
        plain = gates.echoed(op, {"hits": [], "coverage": {"complete": True}})
        bare = gates.echoed(op, {"hits": []})
    assert echoed["audience"] == "user:ada" and echoed["coverage"].delegation == "absent"
    assert held.delegation is None and answer == {"hits": [], "coverage": held}
    assert plain["coverage"] == {"complete": True, "delegation": "absent"}
    assert bare == {"hits": [], "audience": "user:ada"}
    with reach.bound(_reach()):
        assert gates.echoed(op, answer)["coverage"] is held
    assert reach.coverage_delegation() is None

"""`/v1/whoami?delegation=true`: a bot's own token learns whether the bot may ask for
consent links (`delegation.consent_link`): whether the deployment can issue them (its
setting and its public address) and whether the bot's active row registers it, with the
row's redirect URIs when it does. Any other caller, and a call without the flag, gets no
`delegation` key. Characterized on a bare app with the auth routes, the bot row stubbed
(`bot_flags.for_subject`) and whoami's fleet reads answered here."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

import server.auth.revocation as rev
from server.auth import agents, authz, bot_flags, consent, namespace_labels, routes, sharing
from server.auth.bot_flags import NO_FLAGS, BotFlags
from server.auth.jwt import AuthInfo, mint_token
from server.core.errors import BackendUnavailableError
from server.operations.base import Role
from server.settings import settings
from tests.unit.delegation_tokens import delegation_token

ORG, BOT = "acme", "desk"
RETURN = "https://chat.example.com/delegation/callback"
CONSENTED = BotFlags(delegation="consented", redirect_uris=(RETURN,))


@pytest.fixture
def row(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The bot's row as `bot_flags.for_subject` reads it, registered for consented
    delegation, on a deployment that turns delegation on and names its public address;
    whoami's other reads answered."""
    read = AsyncMock(return_value=CONSENTED)
    monkeypatch.setattr(bot_flags, "for_subject", read)
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(settings, "oauth_issuer", "")
    monkeypatch.setattr(settings, "org_host_suffix", "")
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example.com")
    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(bot_flags, "state", AsyncMock(return_value="enforced"))
    monkeypatch.setattr(bot_flags, "is_public_client", AsyncMock(return_value=False))
    monkeypatch.setattr(namespace_labels, "capability", AsyncMock(return_value="enforced"))
    monkeypatch.setattr(namespace_labels, "declassifies", AsyncMock(return_value=False))
    available = {"available": True, "why": "", "fix": ""}
    monkeypatch.setattr(routes, "_private_notes_check", AsyncMock(return_value=available))
    return read


def _whoami(token: str, query: str = "?delegation=true", **headers: str) -> dict[str, Any]:
    app = FastAPI()
    routes.attach(app)
    r = TestClient(app).get(
        f"/v1/whoami{query}", headers={"Authorization": f"Bearer {token}", **headers}
    )
    assert r.status_code == 200, r.text
    return r.json()


def _bot_token(subject: str = f"sa:{BOT}") -> str:
    return mint_token(subject=subject, org=ORG, namespaces=["support"], roles=["viewer"])


def test_a_registered_bot_learns_it_with_its_redirect_uris(row: AsyncMock) -> None:
    """Fails when a bot whose row says `delegation: consented`, on a deployment with
    delegation on, is not told so, or not told its redirect URIs, or the row read is not
    the bot's own in its own org."""
    assert _whoami(_bot_token())["delegation"] == {
        "registered": True,
        "deployment_enabled": True,
        "redirect_uris": [RETURN],
        "unread": False,
    }
    row.assert_awaited_once_with(ORG, BOT)


@pytest.mark.parametrize(
    ("enabled", "address", "flags"),
    [
        (False, "https://loom.example.com", CONSENTED),
        (True, "", CONSENTED),
        (True, "https://loom.example.com", NO_FLAGS),
        (True, "https://loom.example.com", BotFlags(redirect_uris=(RETURN,))),
    ],
    ids=["deployment_off", "no_public_address", "no_active_row", "not_consented"],
)
def test_a_bot_that_may_not_ask_for_consent_links_is_told_why(
    row: AsyncMock, monkeypatch: pytest.MonkeyPatch, enabled: bool, address: str, flags: BotFlags
) -> None:
    """Fails when a bot is answered registered, or told a redirect URI, while the
    deployment turns delegation off or names no address a consent link could open
    (`delegation.consent_link` then refuses `no_public_address`), no active bot holds its
    name, or its row does not say `delegation: consented`; when either deployment cause
    is not answered as the deployment's (`deployment_enabled`), so the operator is sent to
    register a bot instead; or when the row is read while the deployment allows no link."""
    monkeypatch.setattr(settings, "auth_delegation_enabled", enabled)
    monkeypatch.setattr(settings, "public_base_url", address)
    row.return_value = flags
    deployment = enabled and bool(address)
    assert _whoami(_bot_token())["delegation"] == {
        "registered": False,
        "deployment_enabled": deployment,
        "redirect_uris": [],
        "unread": False,
    }
    assert row.await_count == int(deployment)


def test_no_caller_but_a_bots_own_token_gets_the_registration(
    row: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a person's token, a delegation token that reads as a person for the bot,
    or the bot's own token acting for a person is told any bot's registration."""
    monkeypatch.setattr(authz, "bot_ended", AsyncMock(return_value=False))
    monkeypatch.setattr(consent, "creator_account_active", AsyncMock(return_value=True))
    monkeypatch.setattr(settings, "trusted_callers", f"sa:{BOT}")
    monkeypatch.setattr(sharing, "holds_own_grant", AsyncMock(return_value=False))
    monkeypatch.setattr(routes, "_acted_for_active", AsyncMock(return_value=True))
    person = mint_token(
        subject="ada@example.com",
        org=ORG,
        namespaces=["support"],
        roles=["viewer"],
        is_service_account=False,
    )
    acting = _whoami(_bot_token(), **{"X-Loom-On-Behalf-Of": "ada@example.com"})
    assert acting["effective_subject"] == "ada@example.com"
    for body in (_whoami(person), _whoami(delegation_token(org=ORG)), acting):
        assert "delegation" not in body
    row.assert_not_awaited()


@pytest.mark.parametrize("query", ["", "?delegation=false"])
def test_without_the_flag_a_bot_gets_no_registration(row: AsyncMock, query: str) -> None:
    """Fails when whoami answers `delegation`, or reads the bot's row, for a bot that did
    not ask: every other whoami answer stays as it was."""
    assert "delegation" not in _whoami(_bot_token(), query)
    row.assert_not_awaited()


def test_an_unread_row_answers_unread_and_never_registered(
    row: AsyncMock, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when whoami fails, or answers registered, while the bot's row cannot be read,
    or leaves the server log silent about it."""
    row.side_effect = BackendUnavailableError("cannot read the bot's row")
    with caplog.at_level(logging.WARNING, logger="server.auth.routes"):
        body = _whoami(_bot_token())
    assert body["delegation"] == {
        "registered": False,
        "deployment_enabled": True,
        "redirect_uris": [],
        "unread": True,
    }
    assert "delegation registration was not read (BackendUnavailableError)" in caplog.text


def _auth(**claims: Any) -> AuthInfo:
    base: dict[str, Any] = {
        "subject": f"sa:{BOT}",
        "org": ORG,
        "namespaces": ("support",),
        "roles": (Role.VIEWER,),
        "is_service_account": True,
    }
    return AuthInfo(**(base | claims))


@pytest.mark.parametrize(
    "claims",
    [
        {"subject": "ada@example.com", "is_service_account": False},
        {"is_service_account": False},
        {"creator": f"sa:{BOT}"},
        {"parents": ("t-1",)},
        {"subject": "ada@example.com", "impersonated_by": f"sa:{BOT}"},
        {"subject": f"sa:{BOT}:runner"},
    ],
    ids=["person", "not_a_service_account", "minted_from", "child", "acting_for", "agent"],
)
def test_only_a_bots_own_token_is_a_root_bot(claims: dict[str, Any]) -> None:
    """Fails when a token a person or the bot minted from the bot's, a call acting for a
    person, an agent of a workload trust or a person's token reads as the bot's own."""
    assert agents.root_bot(_auth()) == BOT
    assert agents.root_bot(_auth(**claims)) == ""
    assert agents.root_bot(None) == ""

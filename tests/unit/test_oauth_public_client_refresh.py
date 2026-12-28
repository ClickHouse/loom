# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A public client's session on a person's device: the code it redeems also answers a
refresh token, which the client rotates with its client id alone, no key and no prompt,
while the very consent the person approved is live. A lapsed, revoked or replaced
consent and a client the person's org no longer registers ask the client to sign in
again (`delegation_required`); a spent token presented again, or a logout, ends the
session and the access tokens it minted."""

from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import jwt as pyjwt
import pytest
from fastapi.testclient import TestClient

from server.auth import machines, oauth, revocation
from server.auth.jwt import TokenError, verify_token
from server.core import instances
from server.settings import settings
from tests.unit.test_consent import Store, revoked, store  # noqa: F401 — the fixtures
from tests.unit.test_oauth_public_client import (  # noqa: F401 — the fixture
    URL,
    Site,
    _approved,
    _bot,
    _client,
    _redeem,
    site,
)

pytestmark = pytest.mark.usefixtures("revoked", "auth_attempts")

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"


def _signed_in(client: TestClient, who: str = "ada") -> dict[str, Any]:
    """The token answer of a client the person approved."""
    r = _redeem(client, _approved(client, who))
    assert r.status_code == 200, r.text
    return r.json()


def _refresh(client: TestClient, token: str, **over: str) -> Any:
    form = {"grant_type": "refresh_token", "client_id": URL, "refresh_token": token, **over}
    return client.post("/oauth/token", data=form)


def _grant(token: str) -> Any:
    return oauth.store.refresh[oauth.token_id(token)]  # type: ignore[attr-defined]


def _refused(token: str) -> str:
    """The reason the access token `token` is refused."""
    with pytest.raises(TokenError) as e:
        verify_token(token)
    return e.value.reason


@pytest.fixture
def ending(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The sessions ended, each revoked in this process at once, as a written row is."""
    ended: list[str] = []

    async def revoke(token_id: str, **_: Any) -> dict[str, Any]:
        ended.append(token_id)
        revocation._apply_locally(token_id, None)
        return {}

    monkeypatch.setattr(revocation, "revoke", revoke)
    return ended


def test_the_code_answers_a_refresh_token_of_a_session_of_the_consent(
    site: Site, store: Store
) -> None:
    body = _signed_in(_client())
    [row] = store._final()
    grant = _grant(body["refresh_token"])
    assert (grant["kind"], grant["consent_id"]) == ("delegation", row["consent_id"])
    assert (grant["subject"], grant["org"], grant["client_id"]) == ("ada", "acme", URL)
    assert (grant["generation"], grant["upstream_refresh"], grant["roles"]) == (0, "", [])
    assert abs(grant["exp"] - oauth._REFRESH_TTL - time.time()) < 5
    claims = pyjwt.decode(body["access_token"], options={"verify_signature": False})
    # The session ends the token through its parents; a `sid` would read as ada's own.
    assert grant["family"] in claims["parents"] and "sid" not in claims


def test_until_every_replica_finds_its_refresh_tokens_the_code_answers_none(
    site: Site, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a public client gets a refresh token a replica before it cannot find: a
    logout or a replay there would end nothing, and the session would go on refreshing."""
    behind = oauth.PUBLIC_REFRESH_MIGRATION
    monkeypatch.setattr(instances, "fleet_at_cached", AsyncMock(side_effect=lambda m: m != behind))
    body = _signed_in(_client())
    assert "refresh_token" not in body
    assert oauth.store.refresh == {}  # type: ignore[attr-defined]
    claims = pyjwt.decode(body["access_token"], options={"verify_signature": False})
    assert claims["parents"] == [store._final()[0]["consent_id"]]  # no session to end it
    assert (MIGRATIONS / f"{behind}_oauth_state_consent.sql").is_file()


def test_the_client_refreshes_with_its_client_id_alone_and_the_token_rotates(
    site: Site, store: Store
) -> None:
    client = _client()
    first = _signed_in(client)
    family = _grant(first["refresh_token"])["family"]
    r = _refresh(client, first["refresh_token"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["refresh_token"] != first["refresh_token"]
    grant = _grant(body["refresh_token"])
    assert (grant["family"], grant["generation"], grant["kind"]) == (family, 1, "delegation")
    auth = verify_token(body["access_token"])
    assert (auth.subject, auth.act, auth.org) == ("ada", "sa:notes", "acme")
    assert (auth.credential_kind, auth.session_id) == ("public_client", "")
    assert auth.delegation_id == store._final()[0]["consent_id"]
    assert family in auth.parents
    assert dict(auth.ns_roles) == {"support": "writer", "faq": "viewer"}
    again = _refresh(client, body["refresh_token"])
    assert again.status_code == 200 and _grant(again.json()["refresh_token"])["generation"] == 2
    assert site.fetches == 1  # no refresh fetches the client's document


def test_a_refresh_past_the_access_tokens_lifetime_needs_no_prompt(
    site: Site, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client()
    token = _signed_in(client)["refresh_token"]
    later = int(time.time()) + settings.auth_delegation_token_ttl_s + 1
    monkeypatch.setattr(time, "time", lambda: later)
    r = _refresh(client, token)
    assert r.status_code == 200, r.text
    # Unverified: a verify would refuse an iat past the real clock first.
    claims = pyjwt.decode(r.json()["access_token"], options={"verify_signature": False})
    assert (claims["act"], claims["iat"]) == ({"sub": "sa:notes"}, later)
    assert claims["delegation_id"] == store._final()[0]["consent_id"]
    assert _grant(r.json()["refresh_token"])["generation"] == 1


@pytest.mark.parametrize("lapse", ["expired", "revoked", "replaced"])
def test_a_lapsed_consent_asks_the_client_to_sign_in_again(
    site: Site, store: Store, lapse: str
) -> None:
    """Fails when a refresh mints under a consent other than the one the device was
    approved under: one revoked and approved again continues no older session."""
    client = _client()
    token = _signed_in(client)["refresh_token"]
    [row] = store._final()
    if lapse == "expired":
        row["expires_at"] = datetime(2020, 1, 1)
    else:
        row["revoked"] = 1
    if lapse == "replaced":
        _signed_in(_client())  # ada approves the client again: a consent of its own
        assert len(store._final()) == 2
    r = _refresh(client, token)
    answer = r.json()
    assert (r.status_code, answer["error"]) == (400, "invalid_grant")
    assert answer["reason"] == "delegation_required"
    assert "sign in through the client again" in answer["error_description"]
    assert _refresh(client, token).status_code == 400  # retired: refused for good


@pytest.mark.parametrize("change", ["disabled", "moved"])
def test_a_client_its_org_no_longer_registers_signs_in_again(site: Site, change: str) -> None:
    """Fails when the refresh finds the URL through another org (globex registers it to
    `scribe`), or reads under a bot the person never approved."""
    client = _client()
    token = _signed_in(client)["refresh_token"]
    if change == "disabled":
        del site.registered["acme"]
    else:
        site.registered["acme"] = _bot("notes2", "acme", [("support", "writer")])
    r = _refresh(client, token)
    assert (r.status_code, r.json()["reason"]) == (400, "delegation_required")


@pytest.mark.parametrize("ended", ["account", "sa:notes", "ada"])
def test_a_bot_or_person_ended_since_the_last_refresh_gets_nothing(
    site: Site, revoked: dict[str, Any], ended: str
) -> None:
    client = _client()
    token = _signed_in(client)["refresh_token"]
    if ended == "account":
        site.inactive.add("ada")
    else:
        revoked["cutoffs"][ended] = int(time.time()) + 5  # revoked after this token's issue
    r = _refresh(client, token)
    assert (r.status_code, r.json()["error"]) == (400, "invalid_grant")
    assert "reason" not in r.json()


def test_a_spent_refresh_token_presented_again_ends_the_session_and_its_tokens(
    site: Site, ending: list[str]
) -> None:
    client = _client()
    first = _signed_in(client)
    family = _grant(first["refresh_token"])["family"]
    second = _refresh(client, first["refresh_token"]).json()
    replay = _refresh(client, first["refresh_token"])
    assert replay.status_code == 400
    assert "presented again" in replay.json()["error_description"]
    assert ending == [family]
    assert _refused(first["access_token"]) == _refused(second["access_token"]) == "revoked"
    assert _refresh(client, second["refresh_token"]).status_code == 400


def test_a_logout_with_the_refresh_token_ends_the_session(site: Site, ending: list[str]) -> None:
    client = _client()
    body = _signed_in(client)
    r = client.post("/oauth/revoke", data={"token": body["refresh_token"], "client_id": URL})
    assert r.status_code == 200
    assert ending == [_grant(body["refresh_token"])["family"]]
    assert _refused(body["access_token"]) == "revoked"
    assert _refresh(client, body["refresh_token"]).status_code == 400


@pytest.mark.parametrize("unread", ["consents", "registry"])
def test_an_unread_store_answers_503_and_puts_the_token_back(
    site: Site, store: Store, unread: str
) -> None:
    client = _client()
    token = _signed_in(client)["refresh_token"]
    store.fail_reads, site.registry_fails = unread == "consents", unread == "registry"
    assert _refresh(client, token).status_code == 503
    store.fail_reads = site.registry_fails = False
    assert _refresh(client, token).status_code == 200


def test_a_refresh_token_refreshes_for_its_own_client_alone(site: Site) -> None:
    client = _client()
    token = _signed_in(client)["refresh_token"]
    other = _refresh(client, token, client_id="https://elsewhere.example.com/client.json")
    assert (other.status_code, other.json()["error"]) == (400, "invalid_grant")
    assert _refresh(client, token).status_code == 200  # the refusal spent nothing


@pytest.mark.parametrize(
    ("state", "status", "error"),
    [
        ("off", 400, "unauthorized_client"),
        ("rolling", 503, "temporarily_unavailable"),
        ("rolled back", 503, "temporarily_unavailable"),
    ],
)
def test_a_refresh_while_delegation_is_not_served_spends_nothing(
    site: Site, monkeypatch: pytest.MonkeyPatch, state: str, status: int, error: str
) -> None:
    """A rolled-back replica cannot find the grant, so a logout or a replay there would
    end nothing: fails when the refresh goes on while one serves."""
    client = _client()
    token = _signed_in(client)["refresh_token"]
    behind = oauth.PUBLIC_REFRESH_MIGRATION
    with monkeypatch.context() as m:
        if state == "off":
            m.setattr(settings, "auth_delegation_enabled", False)
        elif state == "rolling":
            m.setattr(instances, "fleet_at_cached", AsyncMock(return_value=False))
        else:  # delegation is checked everywhere, the grant is not found everywhere
            at = AsyncMock(side_effect=lambda migration: migration != behind)
            m.setattr(instances, "fleet_at_cached", at)
        r = _refresh(client, token)
    assert (r.status_code, r.json()["error"]) == (status, error)
    if status == 503:
        assert r.headers["Retry-After"] == "30"
    assert _refresh(client, token).status_code == 200


def test_a_first_refresh_token_that_cannot_be_saved_leaves_the_access_token_alone(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the spent code's access token is thrown away, or the client is told to
    retry a code that would be refused as used."""
    client = _client()
    code = _approved(client)
    failing = AsyncMock(side_effect=RuntimeError("store away"))
    monkeypatch.setattr(oauth.store, "save_refresh", failing)
    r = _redeem(client, code)
    assert r.status_code == 200, r.text
    assert r.json()["access_token"] and "refresh_token" not in r.json()
    failing.assert_awaited_once()


def test_a_public_client_has_no_client_credentials_grant(site: Site) -> None:
    form = {
        "grant_type": "client_credentials",
        "client_id": URL,
        "client_assertion_type": machines.ASSERTION_TYPE,
        "client_assertion": "a.b.c",
    }
    r = _client().post("/oauth/token", data=form)
    assert (r.status_code, r.json()["error"]) == (401, "invalid_client")
    assert "authorization code" in r.json()["error_description"]

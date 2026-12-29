"""A password sign-in to the dashboard starts the sign-in session the identity provider's
sign-in starts: a session family whose access token lives `oauth_access_token_ttl_seconds`,
is first-party and carries the dashboard's mark, which the dashboard refreshes with the
session's refresh token, which ends at sign-out and with a revocation of its person, and
which leaves an `auth.password_signin` row. Its token is the person's own session, the one
connected accounts and their own coding agent hang off. Against the in-memory store."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from server.auth import login, oauth, org_connections, revocation, scim, sign_in_client
from server.auth.jwt import TokenError, mint_token, verify_token
from server.auth.reader_identity import reader_subject, signed_in_subject
from server.auth.sessions import is_primary_session
from server.core import pg
from server.core.errors import register_exception_handler
from tests.unit.oauth_store_fake import MemoryOAuthStore, oauth_app

pytestmark = pytest.mark.usefixtures("auth_attempts")

_PERSON = ("ana@example.com", "acme", ["ana"], ["writer"])


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The OAuth store in memory, a loaded revocation list whose writes land here, a
    recorded audit trail, an org every sign-in is admitted to, and one password account."""
    store = MemoryOAuthStore()
    monkeypatch.setattr(oauth, "store", store)
    monkeypatch.setattr(oauth.settings, "oauth_login_provider", "password")
    monkeypatch.setattr(revocation, "_loaded", True)
    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset())
    monkeypatch.setattr(revocation, "_revoked_before", {})
    revoked: list[str] = []

    async def revoke(token_id: str, **kw: Any) -> dict[str, Any]:
        revoked.append(token_id)
        before = kw.get("issued_before")
        revocation._apply_locally(token_id, int(before.timestamp()) + 1 if before else None)
        return {}

    async def subjects_revoked(subjects: list[str], *, issued_at: int, org: str = "") -> bool:
        return any(revocation.is_revoked(s, issued_at=issued_at) for s in subjects)

    async def not_refused(*_a: Any, **_k: Any) -> bool:
        return False

    async def admitted(org: str) -> None:
        return None

    events: list[tuple[str, dict[str, Any]]] = []

    async def emit(event_type: str, **kw: Any) -> str:
        events.append((event_type, kw))
        return ""

    async def credentials(identifier: str, password: str, **_kw: Any) -> Any:
        return _PERSON if (identifier, password) == ("ana@example.com", "pw") else None

    async def still_active(subject: str, org: str, roles: list[str]) -> list[str]:
        return roles

    monkeypatch.setattr(revocation, "revoke", revoke)
    monkeypatch.setattr(revocation, "subjects_revoked", subjects_revoked)
    monkeypatch.setattr(scim, "refuses_subject", not_refused)
    monkeypatch.setattr(login, "refuse_unadmitted_org", admitted)
    monkeypatch.setattr(oauth.audit, "emit", emit)
    monkeypatch.setattr(login, "resolve_user_credentials", credentials)
    monkeypatch.setattr(login, "refreshed_roles", still_active)
    return {"store": store, "revoked": revoked, "events": events}


def _client() -> TestClient:
    app = oauth_app()
    register_exception_handler(app)
    app.include_router(login.router)
    return TestClient(app)


def _sign_in(c: TestClient) -> httpx.Response:
    return c.post("/v1/auth/login", json={"identifier": "ana@example.com", "password": "pw"})


def _signed_in(c: TestClient) -> dict[str, Any]:
    r = _sign_in(c)
    assert r.status_code == 200, r.text
    return dict(r.json())


def _refresh(
    c: TestClient, token: str, client_id: str = sign_in_client.CLIENT_ID
) -> httpx.Response:
    return c.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": token, "client_id": client_id},
    )


def test_a_password_sign_in_starts_a_dashboard_sign_in_session(world: dict[str, Any]) -> None:
    out = _signed_in(_client())
    auth = verify_token(out["token"])
    assert auth.subject == "ana@example.com" and auth.namespaces == ("ana",)
    assert auth.session_id and auth.first_party and not auth.is_service_account
    assert (auth.sign_in_client, auth.credential_kind) == ("dashboard", "person")
    assert auth.issued_at is not None and auth.expires_at is not None
    assert auth.expires_at - auth.issued_at == oauth.settings.oauth_access_token_ttl_seconds
    assert (
        out["expires_at"]
        == datetime.fromtimestamp(auth.expires_at, UTC).replace(tzinfo=None).isoformat()
    )
    # The session's refresh token, for the dashboard's client, kept only as its hash.
    [grant] = world["store"].refresh.values()
    assert (grant["client_id"], grant["family"]) == (sign_in_client.CLIENT_ID, auth.session_id)
    assert (grant["subject"], grant["org"], grant["roles"]) == (
        "ana@example.com",
        "acme",
        ["writer"],
    )
    assert out["refresh_token"] and out["refresh_token"] not in str(world["store"].refresh)
    [(event, row)] = world["events"]
    assert event == "auth.password_signin"
    assert (row["org"], row["namespace"], row["actor"]) == ("acme", "-", "ana@example.com")
    assert row["subject"] == {
        "client": "dashboard",
        "family": auth.session_id,
        "namespaces": ["ana"],
        "roles": ["writer"],
    }


def test_its_token_is_the_persons_own_sign_in_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a password sign-in's token is refused where the identity provider's is
    admitted: connected accounts and the person's own coding agent hang off it."""
    out = _signed_in(_client())
    monkeypatch.setattr(type(oauth.settings), "auth_actually_required", lambda _self: True)
    auth = verify_token(out["token"])
    assert is_primary_session(auth)
    assert signed_in_subject(auth) == reader_subject(auth) == "ana@example.com"
    # A dashboard token minted with no session names none, whatever its mark says.
    sessionless = mint_token(
        "ana@example.com",
        "acme",
        ["ana"],
        ["writer"],
        ttl_seconds=365 * 86400,
        is_service_account=False,
        sign_in_client=sign_in_client.DASHBOARD,
        credential_kind="person",
    )
    held = verify_token(sessionless)
    assert not is_primary_session(held) and signed_in_subject(held) == ""


def test_the_dashboard_refreshes_it_as_the_same_first_party_session(
    world: dict[str, Any],
) -> None:
    c = _client()
    out = _signed_in(c)
    first = verify_token(out["token"])
    # Refreshed only for the client it was issued to; another's presentation spends nothing.
    assert (
        _refresh(c, out["refresh_token"], client_id="loom-cli").json()["error"] == "invalid_grant"
    )
    r = _refresh(c, out["refresh_token"])
    assert r.status_code == 200, r.text
    body = r.json()
    after = verify_token(body["access_token"])
    assert after.session_id == first.session_id and after.first_party
    assert (after.sign_in_client, after.credential_kind) == ("dashboard", "person")
    assert body["expires_in"] == oauth.settings.oauth_access_token_ttl_seconds
    assert body["refresh_token"] != out["refresh_token"]
    # The spent refresh token presented again: a copy is in other hands, so the session ends.
    replay = _refresh(c, out["refresh_token"])
    assert replay.json()["error"] == "invalid_grant"
    assert first.session_id in world["revoked"]
    with pytest.raises(TokenError):
        verify_token(body["access_token"])


def test_a_revoked_person_gets_no_session(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revocation check runs before the mint, as at every sign-in: a revoked person is
    told why, and nothing is issued or saved."""
    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset({"ana@example.com"}))
    r = _sign_in(_client())
    assert r.status_code == 401, r.text
    detail = r.json()["detail"]
    assert (detail["code"], detail["message"]) == (
        "AUTH_INVALID",
        "this account's tokens are revoked",
    )
    assert world["store"].refresh == {} and world["events"] == []


def test_a_revocation_of_the_person_ends_the_session(world: dict[str, Any]) -> None:
    c = _client()
    out = _signed_in(c)
    # An operator revokes the person's tokens issued until now (`loom revoke-token --sub`).
    revocation._apply_locally("ana@example.com", int(time.time()) + 1)
    with pytest.raises(TokenError):
        verify_token(out["token"])
    r = _refresh(c, out["refresh_token"])
    assert r.json()["error"] == "invalid_grant"
    assert "revoked" in r.json()["error_description"]


@pytest.mark.parametrize("sent", ["refresh_token", "token"])
def test_signing_out_ends_the_session(world: dict[str, Any], sent: str) -> None:
    """The dashboard signs out with the refresh token it holds, which ends the session even
    after the access token ran out; the access token alone ends it too."""
    c = _client()
    out = _signed_in(c)
    family = verify_token(out["token"]).session_id
    r = c.post("/oauth/revoke", data={"token": out[sent], "client_id": sign_in_client.CLIENT_ID})
    assert r.status_code == 200, r.text
    assert family in world["revoked"]
    with pytest.raises(TokenError):
        verify_token(out["token"])
    assert _refresh(c, out["refresh_token"]).json()["error"] == "invalid_grant"
    ended = [kw["subject"] for n, kw in world["events"] if n == "auth.session_revoked"]
    assert [e["family"] for e in ended] == [family]


def test_a_session_that_cannot_be_issued_answers_503_to_retry(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unsaved(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("the store is away")

    monkeypatch.setattr(world["store"], "save_refresh", unsaved)
    r = _sign_in(_client())
    assert r.status_code == 503 and r.headers["retry-after"] == "5"
    assert r.json()["detail"]["code"] == "AUTH_UNAVAILABLE"
    assert world["events"] == []


def test_it_stops_refreshing_once_the_deployment_signs_in_through_its_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if a password session outlives the switch to single sign-on: a local password
    skips the provider's MFA and outlives a deactivation there."""
    c = _client()
    out = _signed_in(c)
    monkeypatch.setattr(oauth.settings, "oauth_login_provider", "oidc")
    r = _refresh(c, out["refresh_token"])
    assert (r.status_code, r.json()["error"]) == (400, "invalid_grant")


def test_it_stops_refreshing_once_its_org_signs_in_through_its_own_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if a password session of an org that now signs in through its own identity
    provider refreshes on: the org's people sign in through it."""
    c = _client()
    out = _signed_in(c)

    async def closed() -> frozenset[str]:
        return frozenset({"acme"})

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(org_connections, "closed_orgs", closed)
    r = _refresh(c, out["refresh_token"])
    assert (r.status_code, r.json()["error"]) == (400, "invalid_grant")
    assert "identity provider" in r.json()["error_description"]

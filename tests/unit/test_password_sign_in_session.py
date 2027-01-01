"""A password sign-in to the dashboard starts the sign-in session the identity provider's
sign-in starts: a session family whose access token lives `oauth_access_token_ttl_seconds`,
is first-party and carries the dashboard's mark, which the dashboard refreshes with the
session's refresh token, which ends at sign-out and with a revocation of its person, and
which leaves an `auth.password_signin` row. Its token is the person's own session, the one
connected accounts and their own coding agent hang off. Self sign-up starts the same session
for the account it creates. Against the in-memory store."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from functools import partial
from typing import Any, NamedTuple

import httpx
import pytest
from fastapi.responses import Response
from fastapi.testclient import TestClient

from server.auth import (
    device,
    login,
    oauth,
    org_connections,
    revocation,
    scim,
    self_signup,
    sign_in_client,
)
from server.auth.attempts import Attempts, Busy
from server.auth.jwt import TokenError, mint_token, verify_token
from server.auth.reader_identity import reader_subject, signed_in_subject
from server.auth.sessions import is_primary_session
from server.core import pg
from server.core.errors import OrgSuspendedError, register_exception_handler
from server.operations.base import Role
from tests.unit.oauth_store_fake import oauth_app, password_sessions

pytestmark = pytest.mark.usefixtures("auth_attempts")

_PEOPLE = {
    email: (email, "acme", [email.split("@")[0]], ["writer"])
    for email in ("ana@example.com", "bo@example.com", "cy@example.com")
}


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Sign-in sessions in memory (`password_sessions`) and one password account."""
    sessions = password_sessions(monkeypatch)
    monkeypatch.setattr(oauth.settings, "oauth_login_provider", "password")

    async def credentials(identifier: str, password: str, **_kw: Any) -> Any:
        return _PEOPLE.get(identifier) if password == "pw" else None

    async def still_active(subject: str, org: str, roles: list[str]) -> list[str]:
        return roles

    monkeypatch.setattr(login, "resolve_user_credentials", credentials)
    monkeypatch.setattr(login, "refreshed_roles", still_active)
    return {"store": sessions.store, "revoked": sessions.revoked, "events": sessions.events}


def _client() -> TestClient:
    app = oauth_app()
    register_exception_handler(app)
    app.include_router(login.router)
    app.include_router(self_signup.router)
    return TestClient(app)


def _sign_in(c: TestClient, who: str = "ana@example.com", password: str = "pw") -> httpx.Response:
    return c.post("/v1/auth/login", json={"identifier": who, "password": password})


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
    told why, nothing is issued or saved, and the refusal is audited as the identity
    provider's sign-in audits one, with no credential in it."""
    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset({"ana@example.com"}))
    r = _sign_in(_client())
    assert r.status_code == 401, r.text
    detail = r.json()["detail"]
    assert (detail["code"], detail["message"]) == (
        "AUTH_INVALID",
        "this account's tokens are revoked",
    )
    assert world["store"].refresh == {}
    [(event, row)] = world["events"]
    assert event == "auth.signin_denied"
    assert (row["org"], row["namespace"], row["actor"]) == ("-", "-", "ana@example.com")
    assert row["subject"] == {"provider": "password", "reason": "this account's tokens are revoked"}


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


# ---- self sign-up starts the same session ----


class _NoAccountsYet:
    """The registry reads of a sign-up, with every name and address free; the tables written."""

    def __init__(self) -> None:
        self.inserts: list[str] = []

    async def query_one(self, sql: str, params: Any = None) -> Any:
        return {"n": 0} if "count()" in sql else None

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        assert "loom.move_partitions" in sql  # `absorbs_here.unlanded`: no absorb here
        return []

    async def insert(self, table: str, *a: Any, **k: Any) -> None:
        self.inserts.append(table)


@pytest.fixture()
def signups(monkeypatch: pytest.MonkeyPatch) -> _NoAccountsYet:
    from tests.unit.claims_fake import memory_claims

    monkeypatch.setattr(oauth.settings, "self_signup", "open")
    monkeypatch.setattr(oauth.settings, "self_signup_org", "dev")
    fake = _NoAccountsYet()
    monkeypatch.setattr(self_signup, "get_client", lambda: fake)
    memory_claims(monkeypatch)
    return fake


def _sign_up(c: TestClient, **extra: Any) -> httpx.Response:
    body = {"namespace": "eve", "email": "eve@example.com", "password": "a long passphrase"}
    return c.post("/v1/auth/self-signup", json=body | extra)


def test_a_sign_up_starts_the_session_a_password_sign_in_starts(
    world: dict[str, Any], signups: _NoAccountsYet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a new account has to sign out and in again before it can connect an
    account: the sign-up's token is that session's, refreshed and ended the same way."""
    c = _client()
    r = _sign_up(c)
    assert r.status_code == 200, r.text
    out = r.json()
    assert "loom.namespaces" in signups.inserts
    auth = verify_token(out["token"])
    assert (auth.subject, auth.org, auth.namespaces, auth.roles) == (
        "eve",
        "dev",
        ("eve",),
        (Role.WRITER,),
    )
    assert auth.session_id and auth.first_party and not auth.is_service_account
    assert (auth.sign_in_client, auth.credential_kind) == ("dashboard", "person")
    assert auth.issued_at is not None and auth.expires_at is not None
    assert auth.expires_at - auth.issued_at == oauth.settings.oauth_access_token_ttl_seconds
    assert (
        out["expires_at"]
        == datetime.fromtimestamp(auth.expires_at, UTC).replace(tzinfo=None).isoformat()
    )
    assert out["ignored_args"] == []
    monkeypatch.setattr(type(oauth.settings), "auth_actually_required", lambda _self: True)
    assert is_primary_session(auth) and signed_in_subject(auth) == "eve"
    [grant] = world["store"].refresh.values()
    assert (grant["client_id"], grant["family"]) == (sign_in_client.CLIENT_ID, auth.session_id)
    [row] = [kw for n, kw in world["events"] if n == "auth.password_signin"]
    assert (row["org"], row["actor"]) == ("dev", "eve")
    assert row["subject"]["family"] == auth.session_id
    refreshed = _refresh(c, out["refresh_token"])
    assert refreshed.status_code == 200, refreshed.text
    assert verify_token(refreshed.json()["access_token"]).session_id == auth.session_id
    gone = c.post(
        "/oauth/revoke",
        data={"token": refreshed.json()["refresh_token"], "client_id": sign_in_client.CLIENT_ID},
    )
    assert gone.status_code == 200 and auth.session_id in world["revoked"]


def test_a_sign_ups_ttl_days_is_served_and_ignored(
    world: dict[str, Any], signups: _NoAccountsYet
) -> None:
    r = _sign_up(_client(), ttl_days=3650)
    assert r.status_code == 200, r.text
    auth = verify_token(r.json()["token"])
    assert auth.expires_at is not None and auth.issued_at is not None
    assert auth.expires_at - auth.issued_at == oauth.settings.oauth_access_token_ttl_seconds
    assert r.json()["ignored_args"] == ["ttl_days"]


def test_a_sign_up_whose_session_is_not_issued_says_the_account_exists(
    world: dict[str, Any], signups: _NoAccountsYet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The account is written before its session is issued: a failed issue answers 503 and
    sends the person to sign in, since a retried sign-up finds the name claimed."""

    async def unsaved(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("the store is away")

    monkeypatch.setattr(world["store"], "save_refresh", unsaved)
    r = _sign_up(_client())
    assert r.status_code == 503 and "retry-after" not in r.headers
    detail = r.json()["detail"]
    assert (detail["code"], detail["retryable"]) == ("AUTH_UNAVAILABLE", False)
    assert detail["message"] == (
        "the account was created, but its sign-in did not finish; sign in with your email and"
        " password"
    )
    assert "loom.namespaces" in signups.inserts
    assert [n for n, _ in world["events"] if n == "auth.password_signin"] == []


# ---- the session limits, the gates a sign-up's session passes and their audit ----


def _limits(monkeypatch: pytest.MonkeyPatch, *, account: int = 20, address: int = 100) -> None:
    monkeypatch.setattr(
        oauth, "_password_sessions_by_account", Attempts("signin.session.account", account, 3600)
    )
    monkeypatch.setattr(
        oauth, "_password_sessions_by_address", Attempts("signin.session.address", address, 3600)
    )


_SIGN_UP_LATER = (
    "the account was created, but its sign-in did not finish; sign in with your email and"
    " password later"
)


def _throttled(r: httpx.Response, retry_after: str = "3600") -> dict[str, Any]:
    assert r.status_code == 429, r.text
    assert r.headers["retry-after"] == retry_after
    detail = dict(r.json()["detail"])
    assert detail["code"] == "RATE_LIMITED"
    return detail


@pytest.fixture()
def refusals_logged(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> Any:
    """The refusal warnings, each kind logged afresh."""
    monkeypatch.setattr(oauth, "_refused_logged_at", {})
    caplog.set_level(logging.WARNING, logger=oauth.log.name)
    return lambda: [r.getMessage() for r in caplog.records if "too many sign-in" in r.getMessage()]


def test_an_account_starts_a_bounded_number_of_sessions_an_hour(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, refusals_logged: Any
) -> None:
    """Fails when a loop of good sign-ins of one account starts a session each: every
    session holds a sign-in state key for 30 days, and the store holds a bounded number."""
    _limits(monkeypatch, account=2)
    c = _client()
    assert _sign_in(c).status_code == 200 and _sign_in(c).status_code == 200
    message = _throttled(_sign_in(c))["message"]
    assert message == "Too many sign-ins for this account or from this address; try again later."
    assert len(world["store"].refresh) == 2
    assert [n for n, _ in world["events"]] == ["auth.password_signin"] * 2
    assert refusals_logged() == [
        "oauth: too many sign-in sessions for ana@example.com in org acme; refused"
    ]
    # Another account from the same address is under its own limit.
    assert _sign_in(c, "bo@example.com").status_code == 200


def test_an_address_starts_a_bounded_number_of_sessions_an_hour(
    world: dict[str, Any],
    signups: _NoAccountsYet,
    monkeypatch: pytest.MonkeyPatch,
    refusals_logged: Any,
) -> None:
    """Fails when an address that signs in to many accounts, or signs many up, starts a
    session each. A sign-up past it keeps its account and is told to sign in later, not to
    send the sign-up again, which finds the name claimed."""
    _limits(monkeypatch, address=2)
    c = _client()
    assert _sign_in(c).status_code == 200
    assert _sign_in(c, "bo@example.com").status_code == 200
    assert _throttled(_sign_in(c, "cy@example.com"))["retryable"] is True
    assert refusals_logged() == ["oauth: too many sign-in sessions from testclient; refused"]
    detail = _throttled(_sign_up(c))
    assert (detail["message"], detail["retryable"]) == (_SIGN_UP_LATER, False)
    assert "loom.namespaces" in signups.inserts
    assert len(world["store"].refresh) == 2


async def _busy(*_a: Any, **_k: Any) -> bool:
    raise Busy


async def _unread(*_a: Any, **_k: Any) -> bool:
    raise RuntimeError("auth_attempts is away")


def test_a_busy_process_asks_a_sign_in_to_wait_a_second(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(oauth, "allow_all_or_busy", _busy)
    detail = _throttled(_sign_in(_client()), retry_after="1")
    assert detail["message"] == "Too many sign-ins at once; try again in a second."
    assert world["store"].refresh == {} and world["events"] == []


def test_a_sign_up_a_busy_process_cannot_count_keeps_its_account_and_signs_in_later(
    world: dict[str, Any], signups: _NoAccountsYet, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(oauth, "allow_all_or_busy", _busy)
    detail = _throttled(_sign_up(_client()), retry_after="1")
    assert (detail["message"], detail["retryable"]) == (_SIGN_UP_LATER, False)
    assert "loom.namespaces" in signups.inserts
    assert world["store"].refresh == {}


def test_a_refused_password_or_sign_up_spends_no_session(
    world: dict[str, Any], signups: _NoAccountsYet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sign-in and sign-up limits count those refusals; the session limits count only
    the sessions about to be issued."""
    _limits(monkeypatch, account=1, address=1)
    c = _client()
    for _ in range(3):
        assert _sign_in(c, password="wrong").status_code == 401
    assert _sign_up(c, email="not an address").status_code == 400
    assert _sign_in(c).status_code == 200


def test_unread_session_limits_issue_no_session(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(oauth, "allow_all_or_busy", _unread)
    r = _sign_in(_client())
    assert r.status_code == 503 and r.json()["detail"]["code"] == "AUTH_UNAVAILABLE"
    assert world["store"].refresh == {} and world["events"] == []


def test_a_sign_up_whose_session_limits_are_unread_keeps_its_account_and_gets_no_session(
    world: dict[str, Any], signups: _NoAccountsYet, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(oauth, "allow_all_or_busy", _unread)
    r = _sign_up(_client())
    assert r.status_code == 503 and "retry-after" not in r.headers
    detail = r.json()["detail"]
    assert (detail["code"], detail["retryable"]) == ("AUTH_UNAVAILABLE", False)
    assert detail["message"].endswith("sign in with your email and password")
    assert "loom.namespaces" in signups.inserts
    assert world["store"].refresh == {} and world["events"] == []


# ---- the authorize form and the device page count the same sessions ----

_REDIRECT = "http://127.0.0.1:9999/cb"


def _authorize(
    c: TestClient, who: str = "ana@example.com", password: str = "pw", *, client_id: str = ""
) -> httpx.Response:
    """The authorize form's password sign-in of `who` for `client_id`, or for a client
    registered just now."""
    if not client_id:
        answer = c.post("/oauth/register", json={"redirect_uris": [_REDIRECT]})
        client_id = answer.json()["client_id"]
    return c.post(
        "/oauth/authorize",
        data={
            "client_id": client_id,
            "redirect_uri": _REDIRECT,
            "code_challenge": "c" * 43,
            "code_challenge_method": "S256",
            "identifier": who,
            "password": password,
        },
        follow_redirects=False,
    )


def test_the_authorize_form_starts_a_bounded_number_of_sessions_an_hour(
    world: dict[str, Any],
) -> None:
    """Fails when a loop of the authorize form and the code's exchange, with a client anyone
    may register, starts a session each: the 21st sign-in of one account in an hour gets no
    code."""
    c = _client()
    for _ in range(20):
        assert _authorize(c).status_code == 302
    r = _authorize(c)
    assert (r.status_code, r.headers["retry-after"]) == (429, "3600")
    assert r.json()["error"] == "temporarily_unavailable"
    assert len(world["store"].records("code")) == 20


def test_the_authorize_form_with_its_session_limits_unread_issues_no_code(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(oauth, "allow_all_or_busy", _unread)
    r = _authorize(_client())
    assert (r.status_code, r.json()["error"]) == (503, "temporarily_unavailable")
    assert world["store"].records("code") == {}


def _device_sign_in(
    c: TestClient, who: str = "ana@example.com", password: str = "pw"
) -> httpx.Response:
    """The device page's password sign-in of `who` on a device grant started just now, as
    `loom login` has the person sign in."""
    grant = c.post("/oauth/device_authorization", data={"client_id": device.DEVICE_CLIENT_ID})
    user_code = grant.json()["user_code"]
    return c.post(
        "/oauth/device",
        data={"user_code": user_code, "identifier": who, "password": password},
    )


def _signed_in_devices(world: dict[str, Any]) -> int:
    return sum(bool(d["subject"]) for d in world["store"].records("device").values())


def test_the_device_page_starts_a_bounded_number_of_sessions_an_hour(
    world: dict[str, Any],
) -> None:
    """Fails when device grants signed in with one account's password start a session
    each: the 21st sign-in of one account in an hour signs no grant in."""
    c = _client()
    for _ in range(20):
        assert "Approve sign-in?" in _device_sign_in(c).text
    r = _device_sign_in(c)
    assert (r.status_code, r.headers["retry-after"]) == (429, "3600")
    assert "Too many sign-ins for this account or from this address" in r.text
    assert len(world["store"].records("device")) == 21
    assert _signed_in_devices(world) == 20


def test_the_device_page_with_its_session_limits_unread_signs_no_grant_in(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(oauth, "allow_all_or_busy", _unread)
    r = _device_sign_in(_client())
    assert (r.status_code, r.headers["retry-after"]) == (503, "5")
    assert "Sign-in is unavailable right now" in r.text
    assert _signed_in_devices(world) == 0


def test_every_path_spends_the_one_hourly_session_count_of_its_account(
    world: dict[str, Any], signups: _NoAccountsYet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a path counts its sessions apart from the others, so that one account starts
    the limit's number of sessions an hour on each: a sign-up, the dashboard's sign-ins, the
    authorize form's and the device page's spend one allowance, past it every path refuses,
    and another account from the same address still signs in."""
    eve = ("eve", "dev", ["eve"], ["writer"])

    async def credentials(identifier: str, password: str, **_kw: Any) -> Any:
        if password != "pw":
            return None
        return eve if identifier == "eve@example.com" else _PEOPLE.get(identifier)

    monkeypatch.setattr(login, "resolve_user_credentials", credentials)
    c = _client()
    assert _sign_up(c).status_code == 200
    paths: list[Callable[[], bool]] = [
        lambda: _sign_in(c, "eve@example.com").status_code == 200,
        lambda: _authorize(c, "eve@example.com").status_code == 302,
        lambda: "Approve sign-in?" in _device_sign_in(c, "eve@example.com").text,
    ]
    started = [0, 0, 0]
    for i in range(oauth._password_sessions_by_account.limit - 1):
        assert paths[i % 3](), f"sign-in {i} on path {i % 3} was refused"
        started[i % 3] += 1
    message = _throttled(_sign_in(c, "eve@example.com"))["message"]
    assert message == "Too many sign-ins for this account or from this address; try again later."
    for r in (_authorize(c, "eve@example.com"), _device_sign_in(c, "eve@example.com")):
        assert (r.status_code, r.headers["retry-after"]) == (429, "3600")
    # The sign-up's and the sign-ins' sessions, the form's codes and the grants signed in.
    assert len(world["store"].refresh) == 1 + started[0]
    assert len(world["store"].records("code")) == started[1]
    assert _signed_in_devices(world) == started[2]
    assert _sign_in(c).status_code == 200


@pytest.mark.parametrize(
    ("path", "started"),
    [(_authorize, 302), (_device_sign_in, 200)],
    ids=["authorize_form", "device_page"],
)
def test_a_wrong_password_on_the_authorize_form_or_the_device_page_spends_no_session(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    path: Callable[..., httpx.Response],
    started: int,
) -> None:
    """Fails when the form counts a password it refuses against the session limits: the
    sign-in limits count those (`login.throttled`), the session limits only the sessions
    about to start."""
    _limits(monkeypatch, account=1, address=1)
    c = _client()
    for _ in range(3):
        assert path(c, password="wrong").status_code == 401
    assert path(c).status_code == started
    assert path(c).status_code == 429


_PUBLIC_CLIENT = "https://notes.example.com/oauth/client.json"


@pytest.fixture()
def public_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """The authorize form admits `_PUBLIC_CLIENT`, whose page (`delegation_page`) the person
    approves before any code: here a page that only names it."""
    from server.auth import delegation_page

    async def admitted(client_id: str, redirect_uri: str, *, iss: str) -> dict[str, Any]:
        return {"client_id": client_id, "redirect_uris": [redirect_uri]}

    async def page(pending: dict[str, Any], identity: Any, email: str) -> Response:
        return oauth.html_page("Connect Loom", f"<h2>Approve {pending['client_id']}?</h2>")

    monkeypatch.setattr(oauth, "_public_client", admitted)
    monkeypatch.setattr(delegation_page, "public_client_page", page)


@pytest.fixture()
def provisioning(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`scim.refuses_subject` answering `answer`, or failing as an unread identity check
    does while it is None."""
    state: dict[str, Any] = {"answer": None}

    async def refuses(subject: str, **_kw: Any) -> bool:
        if state["answer"] is None:
            raise login.SignInUnavailable("the identity check failed (ConnectionError)")
        return bool(state["answer"])

    monkeypatch.setattr(scim, "refuses_subject", refuses)
    return state


class _Form(NamedTuple):
    sign_in: Callable[[TestClient], httpx.Response]
    started: int  # the answer of a sign-in that starts its session
    refused: int  # the answer to a person the provisioning policy refuses


@pytest.fixture(params=["dashboard", "authorize_code", "authorize_consent", "device_page"])
def form(request: pytest.FixtureRequest) -> _Form:
    """Each password sign-in: the dashboard's, the authorize form's for a registered client
    (its code) and for a public client (its consent page), and the device page's."""
    if request.param == "authorize_consent":
        request.getfixturevalue("public_client")
    forms = {
        "dashboard": _Form(_sign_in, 200, 401),
        "authorize_code": _Form(_authorize, 302, 400),
        "authorize_consent": _Form(partial(_authorize, client_id=_PUBLIC_CLIENT), 200, 403),
        "device_page": _Form(_device_sign_in, 200, 403),
    }
    return forms[request.param]


def _nothing_started(world: dict[str, Any]) -> bool:
    """No dashboard session, no code and no device grant signed in."""
    store = world["store"]
    return not store.refresh and not store.records("code") and _signed_in_devices(world) == 0


def test_a_sign_in_whose_provisioning_read_fails_spends_no_session(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    provisioning: dict[str, Any],
    form: _Form,
) -> None:
    """Fails when a password sign-in whose provisioning read failed is counted: it started
    no session, and each retry would spend one more. Once the read answers, the account's
    two sessions start and a third is refused."""
    _limits(monkeypatch, account=2)
    c = _client()
    for _ in range(2):
        assert form.sign_in(c).status_code == 503
    assert _nothing_started(world)
    provisioning["answer"] = False
    assert [form.sign_in(c).status_code for _ in range(3)] == [form.started] * 2 + [429]


def test_a_person_provisioning_refuses_is_counted_so_their_refusals_are_bounded(
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    provisioning: dict[str, Any],
    form: _Form,
) -> None:
    """Fails when a password sign-in the provisioning policy refuses is not counted: a good
    password releases its sign-in attempt (`login.throttled`), so nothing else bounds the
    audit rows a loop of them writes. Each refusal is audited as a password sign-in."""
    _limits(monkeypatch, account=2)
    provisioning["answer"] = True
    c = _client()
    assert [form.sign_in(c).status_code for _ in range(3)] == [form.refused] * 2 + [429]
    assert _nothing_started(world)
    denied = [kw for n, kw in world["events"] if n == "auth.signin_denied"]
    assert [(row["actor"], row["subject"]["provider"]) for row in denied] == [
        ("ana@example.com", "password")
    ] * 2


@pytest.fixture(params=["no_cell", "enforcing_cell"])
def policy_reads(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[list[str]]:
    """The provisioning policy's reads, logged, with a fresh memo of the person checks: with
    no cell each address's SCIM read, and under a cell that enforces provisioning its
    person decision."""
    from server.auth import authz, scim_people

    reads: list[str] = []

    async def deactivated(email: str, *, org: str) -> bool:
        reads.append(email)
        return False

    async def decided(decision: Any, roots: tuple[str, ...]) -> bool:
        reads.append(decision.primary)
        return False

    monkeypatch.setattr(scim, "refuses_subject", scim_people.refuses_subject)
    monkeypatch.setattr(scim, "deactivated", deactivated)
    if request.param == "enforcing_cell":
        monkeypatch.setattr(scim_people, "requires_provisioning", lambda: True)
        monkeypatch.setattr(scim_people._Decision, "refuses", decided)
    authz._ENDED.clear()
    yield reads
    authz._ENDED.clear()


def test_a_password_sign_in_reads_the_provisioning_policy_once(
    world: dict[str, Any], policy_reads: list[str], form: _Form
) -> None:
    """Fails when the read that comes before the count adds a statement: the sign-in's own
    check reads the same memo key, so one sign-in reads the policy once."""
    assert form.sign_in(_client()).status_code == form.started
    assert policy_reads == ["ana@example.com"]


async def _suspended(org: str) -> None:
    raise OrgSuspendedError(org, "suspended")


async def _refused(*_a: Any, **_k: Any) -> bool:
    return True


@pytest.mark.parametrize(
    ("gate", "reason"),
    [
        ((revocation, "_revoked_jtis", frozenset({"eve"})), "this account's tokens are revoked"),
        (
            (scim, "refuses_subject", _refused),
            "this person cannot sign in under the cell's provisioning policy",
        ),
        ((login, "refuse_unadmitted_org", _suspended), "org 'dev' is suspended"),
    ],
    ids=["revoked", "provisioning_policy", "org_not_admitted"],
)
def test_a_sign_up_a_sign_in_gate_refuses_keeps_its_account_and_gets_no_session(
    world: dict[str, Any],
    signups: _NoAccountsYet,
    monkeypatch: pytest.MonkeyPatch,
    gate: tuple[Any, str, Any],
    reason: str,
) -> None:
    """A sign-up's session passes the gates every sign-in's does, after the account is
    written: refused, it answers why, saves no refresh grant and audits the refusal."""
    monkeypatch.setattr(*gate)
    r = _sign_up(_client())
    assert r.status_code == 401, r.text
    detail = r.json()["detail"]
    assert (detail["code"], detail["message"]) == ("AUTH_INVALID", reason)
    assert "loom.namespaces" in signups.inserts
    assert world["store"].refresh == {}
    [row] = [kw for n, kw in world["events"] if n == "auth.signin_denied"]
    assert row["actor"] == "eve"
    assert row["subject"] == {"provider": "password", "reason": reason}
    assert "a long passphrase" not in str(world["events"])

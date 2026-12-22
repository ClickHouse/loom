"""Signing out of a token with no sign-in session (`POST /v1/auth/logout`, the dashboard's
**Sign out** of a password sign-in): the token is refused until its own `exp`, on every
process that reads the store, and nothing else is: not the person's other sign-ins, not
another person's token, and not the tokens made from it. A sign-out this process cannot
judge or record answers 503, never as if it had landed."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt as pyjwt
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from server.auth import delegation, login, oauth, pg_revocation, revocation
from server.auth.jwt import TokenError, mint_token, verify_token
from server.core import pg
from tests.unit.claims_fake import memory_claims
from tests.unit.oauth_store_fake import MemoryOAuthStore, oauth_app
from tests.unit.revocation_fakes import revocation_read

_ALICE = ("alice@example.com", "acme", ["alice"], ["writer"])
# Taken before tests/unit/conftest.py stubs it out for the fakes that have no store.
_REFUSE_A_REVOKED_PARENT = delegation._refuse_a_revoked_parent


class _Store:
    """`loom.revoked_tokens` as the revocation module reads and writes it: the newest row
    per key, the unexpired ones read back. `failing` makes each insert raise."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.failing = False

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        return revocation_read(self.rows, sql, params)

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        if self.failing:
            raise RuntimeError("clickhouse unavailable")
        by_key = {r["jti"]: r for r in self.rows}
        by_key.update({r["jti"]: r for r in rows})
        self.rows = list(by_key.values())

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        now = datetime.now(UTC).replace(tzinfo=None)
        keys = (params or {}).get("keys")
        return [
            r for r in self.rows if r["expires_at"] > now and (keys is None or r["jti"] in keys)
        ]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    """A loaded, empty revocation snapshot over `_Store`, one password account, and the
    OAuth and password sign-in routes."""
    memory_claims(monkeypatch)
    ch = _Store()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(revocation, "_loaded", True)
    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset())
    monkeypatch.setattr(revocation, "_revoked_folded", frozenset())
    monkeypatch.setattr(revocation, "_revoked_before", {})
    monkeypatch.setattr(revocation, "_cut_off", {})
    monkeypatch.setattr(revocation, "_recent", [])
    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(oauth.settings, "oauth_login_provider", "password")

    async def credentials(identifier: str, password: str, **_: Any) -> Any:
        return _ALICE if (identifier, password) == ("alice@example.com", "pw") else None

    monkeypatch.setattr(login, "resolve_user_credentials", credentials)

    async def emit(event_type: str, **_: Any) -> str:
        return ""

    monkeypatch.setattr(oauth.audit, "emit", emit)
    return ch


def _client() -> TestClient:
    app = oauth_app()
    app.include_router(login.router)
    return TestClient(app)


def _signed_in(c: TestClient) -> str:
    r = c.post("/v1/auth/login", json={"identifier": "alice@example.com", "password": "pw"})
    assert r.status_code == 200, r.text
    return str(r.json()["token"])


def _claims(token: str) -> dict[str, Any]:
    return pyjwt.decode(token, options={"verify_signature": False})


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _forget_this_process() -> None:
    """Drop this process's snapshot, as another process holds before it reads the store."""
    revocation._revoked_jtis = frozenset()
    revocation._revoked_folded = frozenset()
    revocation._recent.clear()


def test_a_signed_out_password_sign_in_is_refused_until_its_own_expiry(store: _Store) -> None:
    c = _client()
    token = _signed_in(c)
    claims = _claims(token)
    # A year-long dashboard token with no sign-in session to end.
    assert "sid" not in claims and claims["cl"] == "dashboard"
    assert claims["exp"] - claims["iat"] == 365 * 86400
    assert verify_token(token).token_id == claims["jti"]

    before = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    assert c.post("/v1/auth/logout", headers=_bearer(token)).status_code == 204

    (row,) = store.rows
    assert set(row) == {
        "jti",
        "revoked_at",
        "expires_at",
        "reason",
        "revoked_by",
        "issued_before",
        "version",
    }
    assert row["jti"] == revocation.sign_out_key(claims["jti"])
    # The row lasts as long as the token, not a session's day.
    assert row["expires_at"] == datetime.fromtimestamp(claims["exp"], UTC).replace(tzinfo=None)
    assert (row["reason"], row["revoked_by"], row["issued_before"]) == (
        "logout",
        "alice@example.com",
        None,
    )
    assert before <= row["revoked_at"] <= before + timedelta(seconds=5)
    assert isinstance(row["version"], int) and row["version"] > 0
    with pytest.raises(TokenError, match="this token was signed out") as refused:
        verify_token(token)
    assert refused.value.reason == "revoked"

    # Every other process refuses it once it reads the store.
    _forget_this_process()
    verify_token(token)  # not read yet
    asyncio.run(revocation.refresh())
    with pytest.raises(TokenError, match="signed out"):
        verify_token(token)

    # Signed out already: refused as everywhere, and nothing more is written.
    assert c.post("/v1/auth/logout", headers=_bearer(token)).status_code == 401
    assert len(store.rows) == 1
    (listed,) = asyncio.run(revocation.list_active())
    assert (listed["jti"], listed["kind"]) == (claims["jti"], "sign_out")


def test_the_tokens_made_from_a_signed_out_token_keep_working(store: _Store) -> None:
    """Fails when a sign-out ends the tokens a person made from the signed-out one, as
    revoking its `jti` does: they serve agents and CI, as those made from a sign-in session
    outlive its logout."""
    c = _client()
    parent = _signed_in(c)
    p = _claims(parent)
    child = mint_token(
        subject="sa:alice-ci-1a2b3c",
        org="acme",
        namespaces=["alice"],
        roles=["writer"],
        ttl_seconds=3600,
        parents=[p["jti"]],
        parent_subjects=[p["sub"]],
        parent_iats=[p["iat"]],
        creator=p["sub"],
    )
    assert c.post("/v1/auth/logout", headers=_bearer(parent)).status_code == 204
    with pytest.raises(TokenError, match="signed out"):
        verify_token(parent)
    assert verify_token(child).subject == "sa:alice-ci-1a2b3c"
    # The jti's own row is left as it was: an operator's revocation of it ends both.
    assert not revocation.is_revoked(p["jti"])
    asyncio.run(revocation.revoke(p["jti"], reason="leaked"))
    with pytest.raises(TokenError, match="a parent of this token is revoked"):
        verify_token(child)


def test_a_sign_out_ends_the_bearers_own_token_alone(store: _Store) -> None:
    """Fails when a caller signs out a token other than the one it presents: the person's
    sign-in on another device, another person's token, or one a forged token names."""
    c = _client()
    laptop, phone = _signed_in(c), _signed_in(c)
    bob = mint_token(subject="bob", org="acme", namespaces=["bob"], roles=["writer"])
    # A body naming another token is not read: the route ends its bearer.
    r = c.post("/v1/auth/logout", headers=_bearer(laptop), data={"token": bob})
    assert r.status_code == 204
    with pytest.raises(TokenError, match="signed out"):
        verify_token(laptop)
    assert verify_token(phone).subject == "alice@example.com"
    assert verify_token(bob).subject == "bob"

    # A token naming bob's jti that this deployment did not sign ends nothing.
    forged = mint_token(
        subject="bob",
        org="acme",
        namespaces=["bob"],
        roles=["writer"],
        jti=_claims(bob)["jti"],
        secret="not-this-deployment-s-key-0123456789abcdef",
    )
    assert c.post("/v1/auth/logout", headers=_bearer(forged)).status_code == 401
    assert [r["jti"] for r in store.rows] == [revocation.sign_out_key(_claims(laptop)["jti"])]
    assert verify_token(bob).subject == "bob"


def test_no_bearer_or_a_refused_one_signs_nothing_out(store: _Store) -> None:
    c = _client()
    assert c.post("/v1/auth/logout").status_code == 401
    assert c.post("/v1/auth/logout", headers=_bearer("not-a-token")).status_code == 401
    assert store.rows == []


def test_a_token_without_a_jti_is_not_told_it_signed_out(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a token with no `jti` claim and no session, which no row can end (its
    `token_id` is a digest verification never reads), is answered 204 as if signed out."""
    from server.auth import jwt

    monkeypatch.setattr(jwt, "new_jti", lambda: "")
    token = mint_token(subject="bob", org="acme", namespaces=["bob"], roles=["writer"])
    assert "jti" not in _claims(token) or not _claims(token)["jti"]
    r = _client().post("/v1/auth/logout", headers=_bearer(token))
    assert r.status_code == 409 and r.json()["detail"]["code"] == "PRECONDITION_FAILED"
    assert store.rows == []


def test_a_sign_out_this_process_cannot_judge_answers_503(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the sign-out answers as if the token ended while this process holds no
    revocation list to judge it by."""
    c = _client()
    token = _signed_in(c)
    monkeypatch.setattr(revocation, "_loaded", False)
    r = c.post("/v1/auth/logout", headers=_bearer(token))
    assert r.status_code == 503 and r.headers.get("Retry-After")
    assert store.rows == []


def test_a_sign_out_that_did_not_land_answers_503_and_a_retry_lands(store: _Store) -> None:
    """Fails when a sign-out whose row was not written is answered as done."""
    c = _client()
    token = _signed_in(c)
    store.failing = True
    r = c.post("/v1/auth/logout", headers=_bearer(token))
    assert r.status_code == 503 and r.json()["error"] == "temporarily_unavailable"
    assert verify_token(token).token_id == _claims(token)["jti"]  # still live: retry
    store.failing = False
    assert c.post("/v1/auth/logout", headers=_bearer(token)).status_code == 204
    with pytest.raises(TokenError, match="signed out"):
        verify_token(token)


def test_a_sign_in_session_s_token_ends_its_session_as_at_oauth_revoke(store: _Store) -> None:
    c = _client()
    token = mint_token(
        subject="alice@example.com",
        org="acme",
        namespaces=["alice"],
        roles=["writer"],
        ttl_seconds=3600,
        session_id="s1",
        first_party=True,
    )
    assert c.post("/v1/auth/logout", headers=_bearer(token)).status_code == 204
    assert [r["jti"] for r in store.rows] == ["s1"]
    with pytest.raises(TokenError, match="sign-in session of this token has ended"):
        verify_token(token)


def test_oauth_revoke_answers_503_while_it_cannot_judge_the_token(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `/oauth/revoke` answers 200 for a token this process could not judge,
    which revoked nothing: the client believes the token ended."""
    token = mint_token(subject="bob", org="acme", namespaces=["bob"], roles=["writer"])
    monkeypatch.setattr(revocation, "_loaded", False)
    r = _client().post("/oauth/revoke", data={"token": token, "client_id": "loom-cli"})
    assert r.status_code == 503 and r.json()["error"] == "temporarily_unavailable"
    assert store.rows == []


def test_a_signed_out_token_mints_nothing_before_this_process_reads_the_sign_out(
    store: _Store,
) -> None:
    """Fails when a token signed out on another process mints a child here while this
    process's snapshot still admits it: the child would outlive the sign-out."""
    token = _signed_in(_client())
    info = verify_token(token)
    assert info.issued_at is not None
    asyncio.run(_REFUSE_A_REVOKED_PARENT(info, info.issued_at, [info.token_id]))
    asyncio.run(
        revocation.sign_out(info.token_id, expires_at=None, reason="logout", revoked_by="x")
    )
    _forget_this_process()
    assert verify_token(token).token_id == info.token_id  # this process has not read it
    with pytest.raises(HTTPException) as refused:
        asyncio.run(_REFUSE_A_REVOKED_PARENT(info, info.issued_at, [info.token_id]))
    assert refused.value.status_code == 401


def test_postgres_keeps_a_sign_out_in_the_bare_key() -> None:
    """A build that does not know the prefix reads it as a key no token carries: under
    Postgres as under ClickHouse, and with no new kind for its CHECK."""
    key = revocation.sign_out_key("0123abcd")
    assert pg_revocation.split(key) == (pg_revocation.BARE, pg.escape_text(key))
    assert pg_revocation.joined(*pg_revocation.split(key)) == key
    with pytest.raises(ValueError, match="NUL"):
        asyncio.run(revocation.sign_out("a\x00b", expires_at=None, reason="", revoked_by=""))

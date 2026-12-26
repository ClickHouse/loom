"""A grant ends at its expiry in every read, over real HTTP against a server that requires
auth, on whichever store the run's authority names: a grant 3 s from its expiry admits a
read and then refuses the same token with no write between; `grants.list` shows the expiry
and the reason, and `namespace.list_mine` drops a namespace once its only grant ends; an
expired grant on a restricted repository leaves `code.repos` listing it unreadable and
`code.search` refused; and a request for more, approved, keeps the grant's expiry."""

from __future__ import annotations

import secrets
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt as pyjwt
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org
from tests.integration._spawn import loom_server

_SECRET = secrets.token_urlsafe(48)
_KID = "default"  # the root secret signs as `default`
_ISS, _AUD = "it-grant-expiry-issuer", "it-grant-expiry-audience"
ORG = unique_org("grant-expiry")


@pytest.fixture(scope="module")
def base(control_plane_url: str) -> Iterator[str]:
    env = {
        "LOOM_AUTH_REQUIRED": "true",
        "LOOM_JWT_SECRET": _SECRET,
        "LOOM_JWT_ISSUER": _ISS,
        "LOOM_JWT_AUDIENCE": _AUD,
        "LOOM_JWT_PUBLIC_KEYS_JSON": "",
        "LOOM_JWT_TRUSTED_ISSUERS": "",
        # A repository another instance indexes: added with no remote read.
        "LOOM_CODE_PATHS_APPLY_ENABLED": "true",
    }
    with loom_server("grant-expiry", env) as url:
        yield url


def _token(sub: str, namespaces: list[str], **claims: Any) -> str:
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": sub,
        "org": ORG,
        "namespaces": namespaces,
        "roles": ["writer"],
        "iss": _ISS,
        "aud": _AUD,
        "iat": now,
        "exp": now + 600,
        "jti": uuid.uuid4().hex,
        **claims,
    }
    return pyjwt.encode(payload, _SECRET, algorithm="HS256", headers={"kid": _KID})


def _admin(*named: str) -> str:
    """An org admin's token; a restricted namespace is reached only where it is named."""
    return _token("boss", ["*", *named], roles=["org_admin"])


def _call(base: str, op: str, token: str, **body: Any) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{op}",
        json={"org": ORG, **body},
        headers={"Authorization": f"Bearer {token}"},
        timeout=15.0,
    )


def _ok(base: str, op: str, token: str, **body: Any) -> dict[str, Any]:
    out = _call(base, op, token, **body)
    assert out.status_code == 200, out.text
    answer: dict[str, Any] = out.json()
    return answer


def _in(seconds: int) -> datetime:
    """A whole second at least `seconds` from now: the stores keep whole seconds."""
    return (datetime.now(UTC) + timedelta(seconds=seconds + 1)).replace(microsecond=0)


def _wire(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


def _utc(text: str) -> datetime:
    at = datetime.fromisoformat(text)
    return at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)


def _namespace(base: str, join_policy: str = "open") -> str:
    ns = f"ge-{uuid.uuid4().hex[:8]}"
    _ok(
        base,
        "namespace.register",
        _admin(),
        namespace=ns,
        owner_email="boss",
        visibility="public",
        join_policy=join_policy,
    )
    return ns


def _grant(base: str, ns: str, role: str, ends: datetime, reason: str = "") -> None:
    _ok(
        base,
        "grants.create",
        _admin(ns),
        namespace=ns,
        subject="alice",
        role=role,
        expires_at=_wire(ends),
        reason=reason,
    )


def _alices(base: str, ns: str) -> dict[str, Any]:
    rows = _ok(base, "grants.list", _admin(), namespace=ns)["rows"]
    (row,) = [r for r in rows if r["subject"] == "alice"]
    return dict(row)


def _ended(ends: datetime, refused: Any) -> None:
    """Waits for `refused()` to hold, which it must not before `ends`."""
    wait_until(refused, max_wait=(ends - datetime.now(UTC)).total_seconds() + 15)
    assert datetime.now(UTC) >= ends


def test_a_grant_admits_until_its_expiry_and_refuses_after_with_no_write_between(
    base: str,
) -> None:
    ns, ends = _namespace(base), _in(3)
    _grant(base, ns, "writer", ends)
    alice = _token("alice", [ns])
    key = {"namespace": ns, "agent": "a", "memory_key": "t/fact/1"}
    assert _call(base, "memory.set", alice, **key, value="x").status_code == 200
    assert _call(base, "memory.get", alice, **key).status_code == 200
    _ended(ends, lambda: _call(base, "memory.get", alice, **key).status_code == 403)


def test_the_listing_shows_the_expiry_and_reason_and_list_mine_drops_the_namespace(
    base: str,
) -> None:
    ns, ends = _namespace(base), _in(3)
    _grant(base, ns, "viewer", ends, reason="covers the on-call week")
    row = _alices(base, ns)
    assert (_utc(row["expires_at"]), row["reason"]) == (ends, "covers the on-call week")
    alice = _token("alice", [ns], roles=["viewer"])

    def mine() -> set[str]:
        return {r["namespace"] for r in _ok(base, "namespace.list_mine", alice)["rows"]}

    assert ns in mine()
    _ended(ends, lambda: ns not in mine())


def test_an_expired_grant_on_a_restricted_repository_reads_nothing(base: str) -> None:
    name = f"ge{uuid.uuid4().hex[:8]}"
    added = _ok(
        base,
        "code.repo.add",
        _admin(),
        repo=f"it/{name}",
        branch="main",
        classification="restricted",
        indexer="external",
    )
    ns, ends = added["namespace"], _in(3)
    _grant(base, ns, "viewer", ends)
    alice = _token("alice", [ns], roles=["viewer"])

    def listed() -> dict[str, Any]:
        (entry,) = [r for r in _ok(base, "code.repos", alice)["repos"] if r["namespace"] == ns]
        return dict(entry)

    def searched() -> int:
        return _call(base, "code.search", alice, namespace=ns, query="main").status_code

    assert listed()["readable"]
    assert searched() != 403
    _ended(ends, lambda: not listed()["readable"])
    assert searched() == 403


def test_an_approved_request_for_more_keeps_the_grants_expiry(base: str) -> None:
    ns, ends = _namespace(base, "approval"), _in(10)
    _grant(base, ns, "viewer", ends, reason="audit")
    alice = _token("alice", [ns])
    asked = _ok(base, "namespace.join", alice, namespace=ns, role="writer")
    assert asked["requested_role"] == "writer", asked
    assert _utc(_alices(base, ns)["expires_at"]) == ends
    _ok(base, "grants.approve", _admin(), namespace=ns, subject="alice", decision="approve")
    row = _alices(base, ns)
    assert (row["role"], _utc(row["expires_at"]), row["reason"]) == ("writer", ends, "audit")
    key = {"namespace": ns, "agent": "a", "memory_key": "t/fact/1"}
    assert _call(base, "memory.set", alice, **key, value="x").status_code == 200
    _ended(ends, lambda: _call(base, "memory.get", alice, **key).status_code == 403)

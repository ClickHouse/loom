"""Unit coverage for OIDC-brokered login (LOOM_OAUTH_LOGIN_PROVIDER=oidc).

CH-free + IdP-free: the id_token verification runs against a locally generated
RSA keypair (the IdP signing key is injected), the email→identity mapping runs
against a fake CH, and the authorize redirect runs against the in-memory store.
The full browser round-trip is covered by tests/integration/test_oidc_flow.py
against an in-process fake IdP.
"""

from __future__ import annotations

import io
import json
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.unit.claims_fake import memory_claims
from tests.unit.oauth_store_fake import MemoryOAuthStore, oauth_app

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from server.auth import jit, login, oauth, oidc, revocation, self_signup, sso_links  # noqa: E402
from server.auth.jwt import verify_token  # noqa: E402
from server.core import org_admins  # noqa: E402
from server.core.secrets_at_rest import unseal  # noqa: E402
from server.settings import settings  # noqa: E402

pytestmark = pytest.mark.usefixtures("subjects_not_revoked", "auth_attempts")

_ISS = "https://idp.example.com"
_CLIENT_ID = "loom-oidc-client"
# verify_id_token raises ValueError (nonce) or a PyJWT error (sig/aud/exp).
_VERIFY_ERRORS = (pyjwt.PyJWTError, ValueError)


@pytest.fixture(autouse=True)
def _no_password_accounts(monkeypatch: pytest.MonkeyPatch) -> None:
    """No password account names the signed-in email unless a test says so."""

    async def none(email: str) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(sso_links, "unlinked_accounts", none)

    async def no_links(email: str) -> list[tuple[str, str]]:
        return []

    monkeypatch.setattr(sso_links, "reaching", no_links)


@pytest.fixture
def _signing_key():
    """A throwaway RSA keypair; inject the public key as the IdP signing key."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key, key.public_key()


@pytest.fixture(autouse=True)
def _claims_in_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """A JIT sign-up's email claim, without a lock table in the fake."""
    memory_claims(monkeypatch)


@pytest.fixture(autouse=True)
def _oidc_settings(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    monkeypatch.setattr(settings, "oauth_issuer", "https://loom.example")
    monkeypatch.setattr(settings, "oidc_issuer", _ISS)
    monkeypatch.setattr(settings, "oidc_client_id", _CLIENT_ID)
    monkeypatch.setattr(settings, "oidc_client_secret", "shh")


def _id_token(priv: Any, **overrides: Any) -> str:
    claims = {
        "iss": _ISS,
        "aud": _CLIENT_ID,
        "iat": int(time.time()),
        "exp": int(time.time()) + 300,
        "email": "user@example.com",
        "email_verified": True,
        "nonce": "the-nonce",
    }
    claims.update(overrides)
    return pyjwt.encode({k: v for k, v in claims.items() if v is not None}, priv, algorithm="RS256")


def _inject(monkeypatch: pytest.MonkeyPatch, pub: Any) -> None:
    async def fake_discover() -> dict[str, Any]:
        return {
            "issuer": _ISS,
            "jwks_uri": f"{_ISS}/jwks",
            "authorization_endpoint": f"{_ISS}/authorize",
            "token_endpoint": f"{_ISS}/token",
        }

    monkeypatch.setattr(oidc, "_discover", fake_discover)
    monkeypatch.setattr(oidc, "signing_key", lambda jwks_uri, token, **_: pub)


# ── id_token verification (the security-critical bit) ──────────────────────
async def test_verify_id_token_happy_path(_signing_key, monkeypatch) -> None:
    priv, pub = _signing_key
    _inject(monkeypatch, pub)
    claims = await oidc.verify_id_token(_id_token(priv), nonce="the-nonce")
    assert claims["email"] == "user@example.com" and claims["email_verified"] is True


async def test_verify_id_token_rejects_nonce_mismatch(_signing_key, monkeypatch) -> None:
    priv, pub = _signing_key
    _inject(monkeypatch, pub)
    with pytest.raises(_VERIFY_ERRORS):
        await oidc.verify_id_token(_id_token(priv, nonce="attacker"), nonce="the-nonce")


async def test_verify_id_token_rejects_wrong_audience(_signing_key, monkeypatch) -> None:
    priv, pub = _signing_key
    _inject(monkeypatch, pub)
    with pytest.raises(_VERIFY_ERRORS):
        await oidc.verify_id_token(_id_token(priv, aud="someone-else"), nonce="the-nonce")


async def test_verify_id_token_allows_the_providers_clock_a_little_ahead(
    _signing_key, monkeypatch
) -> None:
    priv, pub = _signing_key
    _inject(monkeypatch, pub)
    ahead = _id_token(priv, iat=int(time.time()) + 10)
    assert (await oidc.verify_id_token(ahead, nonce="the-nonce"))["email"] == "user@example.com"


async def test_verify_id_token_rejects_expired(_signing_key, monkeypatch) -> None:
    priv, pub = _signing_key
    _inject(monkeypatch, pub)
    stale = _id_token(priv, exp=int(time.time()) - settings.jwt_leeway_seconds - 10)
    with pytest.raises(_VERIFY_ERRORS):
        await oidc.verify_id_token(stale, nonce="the-nonce")


async def test_verify_id_token_rejects_wrong_signer(_signing_key, monkeypatch) -> None:
    """A token signed by a different key fails signature verification."""
    priv, pub = _signing_key
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    _inject(monkeypatch, pub)  # IdP advertises `pub`...
    with pytest.raises(_VERIFY_ERRORS):
        await oidc.verify_id_token(
            _id_token(other), nonce="the-nonce"
        )  # ...token signed by `other`


@pytest.mark.parametrize(
    ("overrides", "when", "accepted"),
    [
        ({}, "now", True),  # a refresh's ID token may carry no nonce
        ({"aud": "someone-else"}, "now", False),
        ({"iss": "https://other.example"}, "now", False),
        ({}, "expired", False),  # past the leeway
        ({}, "ahead", True),  # the provider's clock a little ahead of Loom's
        ({}, "too_far_ahead", False),
    ],
)
async def test_a_refreshed_id_token_is_verified_but_for_the_nonce(
    _signing_key, monkeypatch, overrides: dict[str, Any], when: str, accepted: bool
) -> None:
    priv, pub = _signing_key
    _inject(monkeypatch, pub)
    leeway = settings.jwt_leeway_seconds
    iat, exp = {  # seconds from now, taken when the test runs rather than at collection
        "now": (0, 300),
        "expired": (-600, -leeway - 10),
        "ahead": (10, 300),
        "too_far_ahead": (leeway + 10, 300),
    }[when]
    now = int(time.time())
    token = _id_token(priv, nonce=None, iat=now + iat, exp=now + exp, **overrides)
    if accepted:
        assert (await oidc.verify_id_token_without_nonce(token))["email"] == "user@example.com"
    else:
        with pytest.raises(pyjwt.PyJWTError):
            await oidc.verify_id_token_without_nonce(token)


@pytest.mark.parametrize("sign_in", [True, False])
def test_a_rotated_in_key_is_fetched_at_once_at_sign_in_while_a_bot_trust_keeps_the_cooldown(
    monkeypatch, sign_in: bool
) -> None:
    # Sign-in's ID tokens come from Loom's own token request, so no caller picks their key
    # id. A bot trust's tokens come from the caller: that client keeps PyJWT's cooldown.
    from jwt.algorithms import RSAAlgorithm

    first, rotated = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2)
    )
    published = {"k1": first}

    class _Endpoint:  # the provider's JWKS endpoint, under PyJWT's own fetch and cache
        def __init__(self, *_handlers: Any) -> None:
            pass

        def open(self, _request: Any, timeout: float) -> io.BytesIO:
            keys = [
                {**RSAAlgorithm.to_jwk(k.public_key(), as_dict=True), "kid": kid, "use": "sig"}
                for kid, k in published.items()
            ]
            return io.BytesIO(json.dumps({"keys": keys}).encode())

    def token(key: Any, kid: str) -> str:
        return pyjwt.encode({"sub": "s"}, key, algorithm="RS256", headers={"kid": kid})

    monkeypatch.setattr(oidc, "_jwk_clients", {})
    monkeypatch.setattr(urllib.request, "build_opener", _Endpoint)
    oidc.signing_key(f"{_ISS}/jwks", token(first, "k1"), sign_in=sign_in)
    published["k2"] = rotated
    if sign_in:
        key = oidc.signing_key(f"{_ISS}/jwks", token(rotated, "k2"), sign_in=True)
        assert key.public_numbers() == rotated.public_key().public_numbers()
    else:
        with pytest.raises(pyjwt.PyJWKClientError):
            oidc.signing_key(f"{_ISS}/jwks", token(rotated, "k2"))


@pytest.mark.parametrize("sign_in", [True, False])  # False: a bot trust's keys
@pytest.mark.parametrize("body", [b"<html>bad gateway</html>", "<html>é</html>".encode("latin-1")])
def test_a_key_set_that_is_not_json_is_an_outage(monkeypatch, body: bytes, sign_in: bool) -> None:
    # A body cut short, or a proxy's page: PyJWT does not wrap the parse or decode error.
    class _Endpoint:
        def __init__(self, *_handlers: Any) -> None:
            pass

        def open(self, _request: Any, timeout: float) -> io.BytesIO:
            return io.BytesIO(body)

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = pyjwt.encode({"sub": "s"}, key, algorithm="RS256", headers={"kid": "k1"})
    monkeypatch.setattr(oidc, "_jwk_clients", {})
    monkeypatch.setattr(urllib.request, "build_opener", _Endpoint)
    with pytest.raises(pyjwt.PyJWKClientConnectionError):
        oidc.signing_key(f"{_ISS}/jwks", token, sign_in=sign_in)


@pytest.mark.parametrize(
    ("group", "listed", "asked"),
    [
        ("loom-admins", ["openid", "groups"], True),
        ("loom-admins", ["openid"], False),  # a provider may refuse a scope it does not list
        ("", ["openid", "groups"], False),
    ],
)
async def test_the_groups_scope_is_asked_only_for_a_group_the_provider_lists(
    monkeypatch, group: str, listed: list[str], asked: bool
) -> None:
    from urllib.parse import parse_qs, urlsplit

    async def doc() -> dict[str, Any]:
        return {"authorization_endpoint": f"{_ISS}/authorize", "scopes_supported": listed}

    monkeypatch.setattr(oidc, "_discover", doc)
    monkeypatch.setattr(settings, "oidc_platform_admin_group", group)
    url = await oidc.build_authorize_url(
        redirect_uri="https://loom.example/oauth/callback",
        state="s",
        nonce="n",
        code_challenge="c",
        offline=False,
    )
    assert ("groups" in parse_qs(urlsplit(url).query)["scope"][0].split()) is asked


# ── email → loom identity mapping ──────────────────────────────────────────
async def test_resolve_identity_for_email_maps_rows(monkeypatch) -> None:
    rows = [
        {
            "namespace": "alice",
            "owner_email": "alice",
            "org": "dev",
            "password_hash": "",
            "contact_email": "alice@example.com",
        },
        {
            "namespace": "team",
            "owner_email": "alice",
            "org": "dev",
            "password_hash": "",
            "contact_email": "alice@example.com",
        },
    ]

    class FakeCH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return rows

    monkeypatch.setattr(login, "get_client", lambda: FakeCH())
    out = await login.resolve_identity_for_email("Alice@Example.com")
    assert out is not None
    subject, org, namespaces, roles = out
    assert subject == "alice" and org == "dev"
    assert namespaces == ["alice", "team"]  # SSO-only (no password_hash) still resolves
    assert roles == ["writer"]


async def test_resolve_identity_for_email_no_account(monkeypatch) -> None:
    class FakeCH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return []

    monkeypatch.setattr(login, "get_client", lambda: FakeCH())
    assert await login.resolve_identity_for_email("nobody@example.com") is None


async def test_resolve_identity_rejects_accounts_of_two_owners(monkeypatch) -> None:
    """An email naming two people's accounts (a squatter's linked beside the
    owner's) signs in to neither: the first row's subject would win."""
    rows = [
        {"namespace": "u-carol-1", "owner_email": "u-carol-1", "org": "o", "password_hash": ""},
        {"namespace": "aa-sq", "owner_email": "squat", "org": "o", "password_hash": "x"},
    ]

    class FakeCH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return [{**r, "contact_email": "carol@corp.example"} for r in rows]

    monkeypatch.setattr(login, "get_client", lambda: FakeCH())
    assert await login.resolve_identity_for_email("carol@corp.example") is None


async def test_resolve_identity_rejects_cross_org_ambiguity(monkeypatch) -> None:
    """Same email in two orgs → fail closed (can't safely pick the tenant)."""
    rows = [
        {
            "namespace": "a",
            "owner_email": "x",
            "org": "org-a",
            "password_hash": "",
            "contact_email": "x@example.com",
        },
        {
            "namespace": "b",
            "owner_email": "x",
            "org": "org-b",
            "password_hash": "",
            "contact_email": "x@example.com",
        },
    ]

    class FakeCH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return rows

    monkeypatch.setattr(login, "get_client", lambda: FakeCH())
    assert await login.resolve_identity_for_email("x@example.com") is None


# ── JIT provisioning ───────────────────────────────────────────────────────
async def test_jit_off_returns_none(monkeypatch) -> None:
    monkeypatch.setattr(settings, "oidc_jit_provision", False)
    assert await jit.jit_provision_for_email("x@acme.com") is None


async def test_jit_provisions_when_enabled(monkeypatch) -> None:
    monkeypatch.setattr(settings, "oidc_jit_provision", True)
    monkeypatch.setattr(settings, "oidc_jit_org", "acme")
    monkeypatch.setattr(settings, "oidc_jit_email_domains", "")  # any domain
    calls: dict[str, Any] = {}

    async def fake_provision(**kw: Any) -> None:
        calls.update(kw)

    async def fake_resolve(email: str) -> login.Identity:
        return ("u-bob-xxxx", "acme", ["u-bob-xxxx"], ["writer"])

    async def none_registered(org: str, namespace: str) -> None:
        return None

    monkeypatch.setattr(self_signup, "provision_account", fake_provision)
    monkeypatch.setattr(login, "resolve_identity_for_email", fake_resolve)
    monkeypatch.setattr(jit, "_registry_row", none_registered)

    async def no_accounts(org: str, ident: str) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(jit, "_accounts_naming", no_accounts)
    monkeypatch.setattr(org_admins, "is_admin", _no_admin_rows)

    out = await jit.jit_provision_for_email("Bob@Acme.com")
    assert out == ("u-bob-xxxx", "acme", ["u-bob-xxxx"], ["writer"])
    assert calls["org"] == "acme"
    assert calls["contact_email"] == "bob@acme.com"  # normalized
    assert calls["namespace"].startswith("u-bob-") and calls["password_hash"] == ""


def _jit_on(monkeypatch) -> dict[str, Any]:
    monkeypatch.setattr(settings, "oidc_jit_provision", True)
    monkeypatch.setattr(settings, "oidc_jit_org", "acme")
    monkeypatch.setattr(settings, "oidc_jit_email_domains", "")
    provisioned: dict[str, Any] = {}

    async def fake_provision(**kw: Any) -> None:
        provisioned.update(kw)

    async def fake_resolve(email: str) -> login.Identity:
        return ("someone", "acme", ["someone"], ["admin"])

    async def no_accounts(org: str, ident: str) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(self_signup, "provision_account", fake_provision)
    monkeypatch.setattr(login, "resolve_identity_for_email", fake_resolve)
    monkeypatch.setattr(jit, "_accounts_naming", no_accounts)
    monkeypatch.setattr(org_admins, "is_admin", _no_admin_rows)
    return provisioned


async def _no_admin_rows(org: str, subject: str) -> bool:
    return False


@pytest.mark.parametrize(
    "taken",
    [
        {"active": False, "contact_email": ""},  # released: claim-release clears the contact
        {"active": False, "contact_email": "bob@acme.com"},  # deleted, by its owner perhaps
        {"active": True, "sso": True, "contact_email": "mallory@acme.com"},  # another's
    ],
)
async def test_jit_never_rebuilds_a_taken_name_and_takes_the_next(
    monkeypatch, taken: dict[str, Any]
) -> None:
    # Rebuilding a released or deleted account would hand back its data and an
    # admin grant; one another account registered is theirs.
    provisioned = _jit_on(monkeypatch)
    rows: dict[str, dict[str, Any]] = {}

    async def registry_row(org: str, namespace: str) -> dict[str, Any] | None:
        if not rows:
            rows[namespace] = taken  # the first name tried
        return rows.get(namespace)

    monkeypatch.setattr(jit, "_registry_row", registry_row)
    assert await jit.jit_provision_for_email("bob@acme.com") is not None
    (first,) = rows
    assert provisioned["namespace"] == f"{first}-2"


async def test_jit_refuses_a_person_whose_account_was_revoked(monkeypatch) -> None:
    # Offboarding is a revoke-token of the subject: a fresh name would be a
    # new subject past it. Every inactive account naming the email counts,
    # whatever its name, in one read.
    provisioned = _jit_on(monkeypatch)
    asked: list[list[str]] = []

    async def accounts(org: str, ident: str) -> list[dict[str, Any]]:
        return [
            {
                "namespace": "u-bob-1234abcd-9f3e",
                "owner": "u-bob-1234abcd-9f3e",
                "active": False,
                "sso": True,
            },
            {"namespace": "bob", "owner": "bob", "active": False, "sso": True},
        ]

    async def revoked(subjects: list[str], *, issued_at: int) -> bool:
        asked.append(sorted(set(subjects)))
        return "bob" in subjects

    monkeypatch.setattr(jit, "_accounts_naming", accounts)
    monkeypatch.setattr(revocation, "subjects_revoked", revoked)
    assert await jit.jit_provision_for_email("bob@acme.com") is None
    assert provisioned == {}
    assert asked == [["bob", "u-bob-1234abcd-9f3e"]]


async def test_a_revoked_password_account_naming_the_email_blocks_jit(monkeypatch) -> None:
    # It may be this person, offboarded: a fresh name would be a new subject
    # past the revoke. A squatter's account is released instead, which clears
    # its email, so it no longer names the address.
    provisioned = _jit_on(monkeypatch)

    async def accounts(org: str, ident: str) -> list[dict[str, Any]]:
        return [{"namespace": "eve", "owner": "eve", "active": False, "sso": False}]

    async def revoked(subjects: list[str], *, issued_at: int) -> bool:
        return "eve" in subjects

    monkeypatch.setattr(jit, "_accounts_naming", accounts)
    monkeypatch.setattr(revocation, "subjects_revoked", revoked)
    assert await jit.jit_provision_for_email("eve@acme.com") is None
    assert provisioned == {}


async def test_an_active_password_account_naming_the_email_blocks_jit(monkeypatch) -> None:
    # A second active account naming the address would be tied to every grant
    # made to it; the address is freed by releasing the password account.
    provisioned = _jit_on(monkeypatch)

    async def accounts(org: str, ident: str) -> list[dict[str, Any]]:
        return [{"namespace": "mallory", "owner": "mallory", "active": True, "sso": False}]

    async def not_revoked(subjects: list[str], *, issued_at: int) -> bool:
        return False

    monkeypatch.setattr(jit, "_accounts_naming", accounts)
    monkeypatch.setattr(revocation, "subjects_revoked", not_revoked)
    assert await jit.jit_provision_for_email("bob@acme.com") is None
    assert provisioned == {}


async def test_a_deleted_account_alone_is_no_offboarding(monkeypatch) -> None:
    # Its owner may have deleted it: the person gets a fresh name.
    provisioned = _jit_on(monkeypatch)

    async def accounts(org: str, ident: str) -> list[dict[str, Any]]:
        return [
            {"namespace": "u-bob-1234abcd", "owner": "u-bob-1234abcd", "active": False, "sso": True}
        ]

    async def not_revoked(subjects: list[str], *, issued_at: int) -> bool:
        return False

    async def registry_row(org: str, namespace: str) -> dict[str, Any] | None:
        return (
            {"active": False, "contact_email": "bob@acme.com"}
            if namespace.count("-") == 2
            else None
        )

    monkeypatch.setattr(jit, "_accounts_naming", accounts)
    monkeypatch.setattr(revocation, "subjects_revoked", not_revoked)
    monkeypatch.setattr(jit, "_registry_row", registry_row)
    assert await jit.jit_provision_for_email("bob@acme.com") is not None
    assert provisioned["namespace"].endswith("-2")


async def test_jit_takes_a_random_name_once_the_predictable_ones_are_taken(
    monkeypatch,
) -> None:
    # Someone registered every name a sign-up would try: a random one cannot
    # be registered ahead of it, so the person is not locked out.
    provisioned = _jit_on(monkeypatch)
    tried: list[str] = []

    async def registry_row(org: str, namespace: str) -> dict[str, Any] | None:
        tried.append(namespace)
        if len(tried) <= jit._JIT_SUFFIX_TRIES + 2:  # the predictable ones, then one random
            return {"active": True, "sso": True, "contact_email": "mallory@acme.com"}
        return None

    monkeypatch.setattr(jit, "_registry_row", registry_row)
    assert await jit.jit_provision_for_email("bob@acme.com") is not None
    name = provisioned["namespace"]
    assert name == tried[-1], "the random name is checked before it is used"
    assert name.startswith(tried[0] + "-") and name not in tried[:-1]


@pytest.mark.parametrize("resolves", [True, False])
async def test_an_active_account_of_the_person_is_resolved_never_provisioned_again(
    monkeypatch, resolves: bool
) -> None:
    # Whatever its name (a random suffix, one a concurrent first sign-in just
    # wrote): a sign-in that still does not resolve (the cross-org guard)
    # fails rather than write another account on every attempt.
    provisioned = _jit_on(monkeypatch)

    async def accounts(org: str, ident: str) -> list[dict[str, Any]]:
        return [
            {
                "namespace": "u-bob-1234abcd-9f3e",
                "owner": "u-bob-1234abcd-9f3e",
                "active": True,
                "sso": True,
                "tags": [],
            }
        ]

    async def resolve(email: str) -> login.Identity | None:
        return (
            ("u-bob-1234abcd-9f3e", "acme", ["u-bob-1234abcd-9f3e"], ["admin"])
            if resolves
            else None
        )

    monkeypatch.setattr(jit, "_accounts_naming", accounts)
    monkeypatch.setattr(login, "resolve_identity_for_email", resolve)
    out = await jit.jit_provision_for_email("Bob@acme.com")
    assert (out is not None) is resolves
    assert provisioned == {}


async def test_jit_signs_in_to_its_own_account_another_process_just_wrote(monkeypatch) -> None:
    # The account read found nothing; by the walk, a first sign-in elsewhere
    # wrote the base name for this email: sign in to it, provision nothing.
    provisioned = _jit_on(monkeypatch)

    async def registry_row(org: str, namespace: str) -> dict[str, Any] | None:
        return {"active": True, "sso": True, "contact_email": "bob@acme.com"}

    monkeypatch.setattr(jit, "_registry_row", registry_row)
    assert await jit.jit_provision_for_email("bob@acme.com") is not None
    assert provisioned == {}


async def test_two_first_sign_ins_in_one_process_make_one_account(monkeypatch) -> None:
    import asyncio

    _jit_on(monkeypatch)
    written: dict[str, dict[str, Any]] = {}
    made: list[str] = []

    async def registry_row(org: str, namespace: str) -> dict[str, Any] | None:
        return written.get(namespace)

    async def accounts(org: str, ident: str) -> list[dict[str, Any]]:
        return [{**r, "namespace": ns, "owner": ns, "tags": []} for ns, r in written.items()]

    async def provision(**kw: Any) -> None:
        await asyncio.sleep(0.01)  # the insert takes a moment
        made.append(kw["namespace"])
        written[kw["namespace"]] = {
            "active": True,
            "sso": True,
            "contact_email": kw["contact_email"],
        }

    monkeypatch.setattr(jit, "_registry_row", registry_row)
    monkeypatch.setattr(jit, "_accounts_naming", accounts)
    monkeypatch.setattr(self_signup, "provision_account", provision)
    await asyncio.gather(*(jit.jit_provision_for_email("bob@acme.com") for _ in range(2)))
    assert len(made) == 1


async def test_jit_rejects_disallowed_domain(monkeypatch) -> None:
    monkeypatch.setattr(settings, "oidc_jit_provision", True)
    monkeypatch.setattr(settings, "oidc_jit_org", "acme")
    monkeypatch.setattr(settings, "oidc_jit_email_domains", "acme.com")
    called = {"n": 0}

    async def fake_provision(**kw: Any) -> None:
        called["n"] += 1

    monkeypatch.setattr(self_signup, "provision_account", fake_provision)
    assert await jit.jit_provision_for_email("eve@evil.com") is None
    assert called["n"] == 0  # never provisioned


def test_validate_config_jit_requires_org(monkeypatch) -> None:
    monkeypatch.setattr(settings, "oidc_jit_provision", True)
    monkeypatch.setattr(settings, "oidc_jit_org", "")
    with pytest.raises(RuntimeError):
        oidc.validate_config()


def test_self_signup_disabled_under_oidc(monkeypatch) -> None:
    """One way in: provider=oidc closes password self-signup even if
    LOOM_SELF_SIGNUP=open — no SSO bypass."""
    monkeypatch.setattr(settings, "self_signup", "open")  # would be open...
    app = FastAPI()  # ...but the autouse fixture sets provider=oidc, which wins.
    app.include_router(self_signup.router)
    r = TestClient(app).post(
        "/v1/auth/self-signup",
        json={
            "namespace": "x",
            "email": "x@y.com",
            "password": "hunter2-pw",
        },
    )
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "SELF_SIGNUP_SSO"


# ── boot validation ────────────────────────────────────────────────────────
def test_validate_config_requires_idp_settings(monkeypatch) -> None:
    monkeypatch.setattr(settings, "oidc_client_id", "")
    with pytest.raises(RuntimeError):
        oidc.validate_config()


def test_validate_config_requires_oauth_issuer(monkeypatch) -> None:
    """OIDC callback URL must come from config, so oauth_issuer is required."""
    monkeypatch.setattr(settings, "oauth_issuer", "")
    with pytest.raises(RuntimeError):
        oidc.validate_config()


def test_validate_config_ok_when_complete() -> None:
    oidc.validate_config()  # autouse fixture sets a complete oidc config


def test_validate_config_password_provider_is_noop(monkeypatch) -> None:
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    monkeypatch.setattr(settings, "oidc_issuer", "")
    oidc.validate_config()  # no raise


# ── authorize redirects to the IdP under provider=oidc ─────────────────────
async def test_authorize_redirects_to_idp(monkeypatch) -> None:
    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())

    captured: dict[str, Any] = {}

    async def fake_build(
        *, redirect_uri: str, state: str, nonce: str, code_challenge: str, offline: bool
    ) -> str:
        captured.update(redirect_uri=redirect_uri, state=state, nonce=nonce, pkce=code_challenge)
        return f"{_ISS}/authorize?state={state}&nonce={nonce}"

    monkeypatch.setattr(oidc, "build_authorize_url", fake_build)

    app = oauth_app()
    c = TestClient(app)
    reg = c.post(
        "/oauth/register",
        json={
            "redirect_uris": ["http://127.0.0.1:9999/cb"],
            "client_name": "T",
        },
    )
    cid = reg.json()["client_id"]

    r = c.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": cid,
            "redirect_uri": "http://127.0.0.1:9999/cb",
            "code_challenge": "abc",
            "code_challenge_method": "S256",
            "state": "mcp-state",
        },
        follow_redirects=False,
    )
    assert r.status_code == 307 or r.status_code == 302, r.text
    assert r.headers["location"].startswith(f"{_ISS}/authorize")
    # The browser's sealed cookie carries the MCP client's params and the nonce.
    sealed = r.cookies[oauth._state_cookie(captured["state"])]
    pend = json.loads(unseal(oauth._PENDING_PURPOSE, sealed))
    assert pend["client_id"] == cid and pend["mcp_state"] == "mcp-state"
    assert pend["nonce"] == captured["nonce"]
    # PKCE on the IdP leg: the challenge sent is the S256 of the kept verifier.
    assert oauth.verify_pkce_s256(pend["code_verifier"], captured["pkce"])


async def test_a_jit_read_that_fails_is_a_retryable_sign_in_failure(monkeypatch) -> None:
    _jit_on(monkeypatch)

    async def down(org: str, ident: str) -> list[dict[str, Any]]:
        raise RuntimeError("replica away")

    monkeypatch.setattr(jit, "_accounts_naming", down)
    with pytest.raises(login.SignInUnavailable):
        await jit.jit_provision_for_email("bob@acme.com")


@pytest.mark.parametrize("granted_before", [False, True])
async def test_signing_in_finishes_a_jit_account_whose_owner_grant_never_landed(
    monkeypatch, granted_before: bool
) -> None:
    # Provisioning wrote the namespace row, then failed on the grant. The next
    # OIDC sign-in resolves that row as the person's account, so the callback
    # finishes it first. A grant revoked or lowered since leaves a row, and
    # is never given back.
    from tests.unit.oauth_store_fake import MemoryOAuthStore

    _jit_on(monkeypatch)
    granted: list[tuple[str, str]] = []
    store = MemoryOAuthStore()
    pending = {"kind": "dashboard", "nonce": "n", "code_verifier": "v", "state": "s"}

    async def accounts(org: str, ident: str) -> list[dict[str, Any]]:
        return [
            {
                "namespace": "u-bob",
                "owner": "u-bob",
                "active": True,
                "sso": True,
                "tags": [jit.JIT_TAG],
            }
        ]

    async def ever_granted(org: str, account: dict[str, Any]) -> bool:
        return granted_before

    async def grant(org: str, namespace: str, subject: str, **_k: Any) -> None:
        granted.append((namespace, subject))

    async def exchange(**_k: Any) -> dict[str, str]:
        return {"id_token": "t", "access_token": "a", "token_type": "Bearer"}

    async def claims(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"email": "bob@acme.com", "email_verified": True}

    class _Req:
        client = None
        query_params = {"code": "c", "state": "s"}
        cookies = {
            oauth._state_cookie("s"): oauth.seal_pending(pending | {"exp": int(time.time()) + 600})
        }

    monkeypatch.setattr(oauth, "store", store)
    monkeypatch.setattr(oidc, "exchange_code", exchange)
    monkeypatch.setattr(oidc, "verify_id_token", claims)
    monkeypatch.setattr(oidc, "verified_email", lambda c: "bob@acme.com")
    monkeypatch.setattr(jit, "_accounts_naming", accounts)
    monkeypatch.setattr(jit, "_ever_granted", ever_granted)
    monkeypatch.setattr(self_signup, "insert_owner_grant", grant)
    from unittest.mock import AsyncMock

    attested = AsyncMock()
    monkeypatch.setattr(oauth.sso_links, "attest_domain", attested)
    assert (await oauth.oidc_callback(_Req())).status_code == 302  # type: ignore[arg-type]
    assert granted == ([] if granted_before else [("u-bob", "u-bob")])
    attested.assert_awaited_once_with(
        "bob@acme.com",
        settings.oidc_jit_org,
        "someone",  # the identity resolver's owner, not the JIT account name
        {"email": "bob@acme.com", "email_verified": True},
    )


@pytest.mark.parametrize("kind", ["dashboard", "mcp"])
@pytest.mark.parametrize(
    ("groups", "carried", "want"),
    [
        (["eng", "loom-admins"], False, ["platform_admin"]),
        (["eng"], False, ["writer"]),
        ("loom-admins", False, ["writer"]),  # a groups claim that is no list lists nothing
        (["loom-admins-old"], False, ["writer"]),  # an exact entry, never a prefix
        (["eng"], True, ["writer"]),  # the verified ID token decides, not the sealed cookie
    ],
)
async def test_the_platform_admin_group_signs_its_members_in_as_platform_admin(
    monkeypatch, groups: Any, carried: bool, want: list[str], kind: str
) -> None:
    from unittest.mock import AsyncMock

    from fastapi import Response

    monkeypatch.setattr(settings, "oidc_platform_admin_group", "loom-admins")
    pending = {"kind": kind, "nonce": "n", "code_verifier": "v", "state": "s"}
    if carried:
        pending["matched_admin_group"] = "loom-admins"  # type: ignore[assignment]
    signed_in: dict[str, Any] = {}

    async def exchange(**_k: Any) -> dict[str, str]:
        return {"id_token": "t", "access_token": "a", "token_type": "Bearer"}

    async def claims(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"email": "bob@acme.com", "email_verified": True, "groups": groups}

    async def account(*_a: Any) -> login.Identity:
        return ("bob", "acme", ["bob"], ["writer"])

    async def connect(_p: Any, identity: login.Identity, *_a: Any, **_k: Any) -> Response:
        signed_in["roles"] = identity[3]  # the identity the consent page stores for the code
        return Response(status_code=302)

    class _Req:
        client = None
        query_params = {"code": "c", "state": "s"}
        cookies = {
            oauth._state_cookie("s"): oauth.seal_pending(pending | {"exp": int(time.time()) + 600})
        }

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(oidc, "exchange_code", exchange)
    monkeypatch.setattr(oidc, "verify_id_token", claims)
    monkeypatch.setattr(oauth, "_account_for", account)
    monkeypatch.setattr(oauth, "_connect_consent", connect)
    monkeypatch.setattr(oauth.scim, "refuses_subject", AsyncMock(return_value=False))
    monkeypatch.setattr(oauth.sso_links, "attest_domain", AsyncMock())
    monkeypatch.setattr(oauth.audit, "emit", AsyncMock())
    resp = await oauth.oidc_callback(_Req())  # type: ignore[arg-type]
    assert resp.status_code == 302
    if kind == "dashboard":  # the token delivered at /me
        token = verify_token(resp.headers["location"].split("#token=")[1])
        signed_in["roles"] = [r.name.lower() for r in token.roles]
    assert signed_in["roles"] == want


def test_no_group_is_the_platform_admin_group_when_none_is_set(monkeypatch) -> None:
    monkeypatch.setattr(settings, "oidc_platform_admin_group", "")
    assert not oidc.in_platform_admin_group({"groups": [""]})

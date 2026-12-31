"""The token-introspection routes: the JWKS an RS256 verifier reads and
`/v1/whoami`. Characterized on a bare app with only these routes and Loom's error handler
attached."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import jwt as pyjwt
import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

import server.auth.revocation as rev
from server.auth import keyring, routes
from server.auth.jwt import AuthUnavailable, RevocationUnavailable, mint_token
from server.core.errors import register_exception_handler
from server.settings import settings
from tests import end_user_issuer
from tests.unit.delegation_tokens import CONSENT, delegation_token


def _client() -> TestClient:
    app = FastAPI()
    register_exception_handler(app)
    routes.attach(app)
    return TestClient(app)


def _rsa_pem() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )


def _ec_pem() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    return (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )


def _keyring(monkeypatch: pytest.MonkeyPatch, keys: dict[str, tuple[str, str]]) -> None:
    """kid → (algorithm, public PEM) as the keyring loaded them."""
    loaded = {
        k: keyring.SigningKey(k, alg, "private", pem, datetime.min)
        for k, (alg, pem) in keys.items()
    }
    monkeypatch.setattr(keyring, "_view", keyring._View(loaded=True, keys=loaded))


def test_jwks_is_empty_under_hs256(monkeypatch: pytest.MonkeyPatch) -> None:
    """HS256 keys have no public half, and a gateway's keys are not Loom's to publish."""
    _keyring(monkeypatch, {"h1": ("HS256", "")})
    monkeypatch.setattr(settings, "jwt_public_keys_json", json.dumps({"gw": _rsa_pem()}))
    assert _client().get("/v1/.well-known/jwks.json").json() == {"keys": []}


def test_jwks_lists_one_rsa_key_per_kid_and_skips_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _keyring(
        monkeypatch,
        {
            "k1": ("RS256", _rsa_pem()),
            "k2": ("RS256", _rsa_pem()),
            "ec": ("RS256", _ec_pem()),
            "bad": ("RS256", "not a pem"),
            "h1": ("HS256", ""),
        },
    )
    body = _client().get("/v1/.well-known/jwks.json").json()
    assert [k["kid"] for k in body["keys"]] == ["k1", "k2"]
    for k in body["keys"]:
        assert {k["kty"], k["use"], k["alg"]} == {"RSA", "sig", "RS256"}
        assert k["e"] == "AQAB" and "=" not in k["n"]


def test_whoami_without_a_bearer_is_unauthenticated() -> None:
    assert _client().get("/v1/whoami").json() == {"authenticated": False}
    # A credential Loom cannot read is answered like a bad token: with the reason.
    r = _client().get("/v1/whoami", headers={"Authorization": "Basic x"})
    assert r.status_code == 200 and r.json()["authenticated"] is False and r.json()["reason"]


def test_an_op_call_with_no_token_is_told_the_header_and_where_a_token_comes_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a call that sends no token where one is required is answered
    `missing bearer token` alone, with no word of the header or where a token comes from."""
    from server.transport import http as http_mod

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    r = TestClient(app).post("/v1/memory.get", json={"memory_key": "k"})
    assert r.status_code == 401
    assert r.json()["detail"] == {
        "code": "AUTH_INVALID",
        "message": "missing bearer token: send `Authorization: Bearer <token>`; `loom login` "
        "signs a terminal in, and the dashboard's Settings → Tokens makes a token",
        "reason": "missing",
    }


def test_whoami_with_a_bad_token_is_a_200_with_the_reason() -> None:
    r = _client().get("/v1/whoami", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 200
    body = r.json()
    assert body["authenticated"] is False and body["reason"]


@pytest.mark.parametrize(
    "wait",
    [
        RevocationUnavailable("revocation list not loaded"),
        AuthUnavailable("provisioning cannot be checked yet"),
    ],
    ids=["revocation", "provisioning"],
)
def test_whoami_while_the_token_cannot_be_judged_yet_is_a_retryable_503(
    monkeypatch: pytest.MonkeyPatch, wait: AuthUnavailable
) -> None:
    """Fails when a wait other than a bot's unenforced flags is not retried after 5 s, or
    names a reason the wire gives only `bot_flags_pending`."""
    monkeypatch.setattr(routes, "authenticate_token", AsyncMock(side_effect=wait))
    r = _client().get("/v1/whoami", headers={"Authorization": "Bearer t"})
    assert r.status_code == 503
    assert r.headers["Retry-After"] == "5"
    detail = r.json()["detail"]
    assert detail["code"] == "AUTH_UNAVAILABLE" and "reason" not in detail


def test_whoami_with_a_valid_token_returns_its_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rev, "_loaded", True)
    token = mint_token(subject="alice", org="o", namespaces=["n"], roles=["writer"])
    body = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
    assert body["authenticated"] is True
    assert (body["subject"], body["org"], body["namespaces"]) == ("alice", "o", ["n"])
    assert body["roles"] == ["WRITER"] and body["is_service_account"] is True
    assert body["wielded_roles"] == ["WRITER"] and body["delegated"] is False
    assert body["reads_org"] is False and body["org_reach"] is False
    assert isinstance(body["iat"], int)
    assert set(body) == _WHOAMI_KEYS and body["sender_constrained"] is False
    # No acting-for header: the bearer's own subject, acting for no one.
    assert (body["effective_subject"], body["impersonated_by"]) == ("alice", "")
    assert (body["act"], body["acting_for_mode"]) == ("", "own")
    assert body["audience"] is None


def test_whoami_echoes_an_exp_and_an_iat_that_are_not_whole_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when whoami answers 500 for a token the verifier accepts with an `exp` and an
    `iat` that are not whole seconds: the verifier takes any JSON number for both."""
    monkeypatch.setattr(rev, "_loaded", True)
    minted = mint_token(
        subject="alice", org="o", namespaces=["n"], roles=["writer"], ttl_seconds=3600
    )
    claims = pyjwt.decode(minted, options={"verify_signature": False})
    claims["iat"] -= 0.5
    claims["exp"] += 0.5
    key = keyring.signing_key()
    token = pyjwt.encode(claims, key.secret, algorithm=key.algorithm, headers={"kid": key.kid})
    r = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    assert (r.json()["iat"], r.json()["exp"]) == (claims["iat"], claims["exp"])


def test_whoami_echoes_the_audience_a_content_read_would_answer_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when whoami does not echo the audience header as a content op echoes it, or
    lets the header replace the audience a token is bound to."""
    monkeypatch.setattr(rev, "_loaded", True)
    token = mint_token(subject="alice", org="o", namespaces=["n"], roles=["viewer"])
    headers = {"Authorization": f"Bearer {token}", "X-Loom-Audience": " Group:Finance "}
    body = _client().get("/v1/whoami", headers=headers).json()
    assert body["audience"] == "group:finance"
    bound = mint_token(
        subject="alice", org="o", namespaces=["n"], roles=["viewer"], aud_principal="group:ops"
    )
    for sent in ({}, {"X-Loom-Audience": "group:finance"}):
        headers = {"Authorization": f"Bearer {bound}", **sent}
        assert _client().get("/v1/whoami", headers=headers).json()["audience"] == "group:ops"


_WHOAMI_KEYS = {
    "authenticated",
    "subject",
    "org",
    "namespaces",
    "roles",
    "wielded_roles",
    "is_service_account",
    "delegated",
    "reads_org",
    "org_reach",
    "kid",
    "exp",
    "iat",
    "effective_subject",
    "impersonated_by",
    "act",
    "acting_for_mode",
    "bot_flags",
    "sender_constrained",
    "audience",
    "write_labels",
    "declassifies",
    "publication_requests",
    "private_notes",
}


def test_whoami_reports_the_fleets_bot_flags_and_a_bot_tokens_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when whoami echoes the token's claim as `bot_flags`, which is always the
    fleet's state, or lists a bot token's flags in another shape than `bots.list`."""
    from server.auth import bot_flags

    async def pending() -> str:
        return "pending"

    monkeypatch.setattr(bot_flags, "state", pending)
    monkeypatch.setattr(rev, "_loaded", True)
    person = mint_token(subject="alice", org="o", namespaces=["n"], roles=["writer"])
    body = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {person}"}).json()
    assert body["bot_flags"] == "pending" and "flags" not in body
    # No build labels a write yet, and an org whose label state cannot be read has nothing
    # to review.
    assert body["write_labels"] == "pending" and body["declassifies"] is False
    claim = {"grants_only": True, "grants_only_max_role": "writer"}
    for flags in (None, claim):
        token = mint_token(
            subject="sa:triage", org="o", namespaces=["n"], roles=["admin"], bot_flags=flags
        )
        headers = {"Authorization": f"Bearer {token}"}
        body = _client().get("/v1/whoami", headers=headers).json()
        assert body["bot_flags"] == "pending"
        assert body["flags"] == bot_flags.flags_out(bot_flags.from_claim(flags), row=False)
        assert "delegation" not in body["flags"]
    assert body["flags"]["grants_only"] is True
    assert body["flags"]["grants_only_max_role"] == "writer"
    # A flat token carries no namespace roles: no `ceiling` that would read as unbounded.
    assert set(body) == _WHOAMI_KEYS | {"flags"}


@pytest.mark.parametrize("claim", [{"later": True}, {"read_only": True, "reads_as": ["support"]}])
def test_whoami_refuses_a_bot_token_whose_flags_this_server_does_not_enforce(
    monkeypatch: pytest.MonkeyPatch, claim: dict[str, object]
) -> None:
    """Fails when a bot token carrying a flag this build cannot enforce is answered as a
    good token, or refused in a way the client would drop it for."""
    monkeypatch.setattr(rev, "_loaded", True)
    token = mint_token(
        subject="sa:triage", org="o", namespaces=["n"], roles=["viewer"], bot_flags=claim
    )
    r = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 503 and r.headers["Retry-After"] == "30"
    detail = r.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("AUTH_UNAVAILABLE", "bot_flags_pending")
    assert detail["retry_after_s"] == 30  # the wait, for the reason's step


class _Counter:
    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    def add(self, _n: int, attributes: dict[str, str]) -> None:
        self.calls.append(attributes)


def _whoami_as(subject: str, acting_for: str) -> dict[str, object]:
    token = mint_token(subject=subject, org="o", namespaces=["n"], roles=["viewer"])
    headers = {"Authorization": f"Bearer {token}", "X-Loom-On-Behalf-Of": acting_for}
    r = _client().get("/v1/whoami", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_whoami_reports_the_subject_a_trusted_caller_acts_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when whoami ignores the acting-for header a trusted caller sends, or reports
    the acted-for subject's roles in place of the bearer's."""
    from server.auth import sharing

    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "trusted_callers", "gateway")
    monkeypatch.setattr(sharing, "holds_own_grant", AsyncMock(return_value=False))
    body = _whoami_as("gateway", "x")
    assert (body["effective_subject"], body["impersonated_by"]) == ("x", "gateway")
    assert body["subject"] == "gateway" and body["roles"] == ["VIEWER"]
    assert (body["act"], body["acting_for_mode"]) == ("gateway", "attribution")
    assert set(body) == _WHOAMI_KEYS | {"holds_own_grant", "acted_for_active"}


def test_whoami_says_whether_the_token_holds_an_org_admins_own_reach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `org_reach` is not `authz.org_reach` for the call the request makes: the
    dashboard offers the org admin's own controls by it, which the server refuses to a
    third-party client's session, a call acting for a subject, a platform admin and a
    token of `*`."""
    from server.auth import sharing

    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "trusted_callers", "gateway")
    monkeypatch.setattr(sharing, "holds_own_grant", AsyncMock(return_value=False))

    def reach(
        subject: str = "ann",
        org: str = "o",
        roles: tuple[str, ...] = ("org_admin",),
        session_id: str | None = None,
        first_party: bool = False,
        acting_for: str = "",
    ) -> object:
        token = mint_token(
            subject=subject,
            org=org,
            namespaces=["*"],
            roles=list(roles),
            session_id=session_id,
            first_party=first_party,
        )
        headers = {"Authorization": f"Bearer {token}", "X-Loom-On-Behalf-Of": acting_for}
        r = _client().get("/v1/whoami", headers=headers)
        assert r.status_code == 200, r.text
        return r.json()["org_reach"]

    assert reach() is True
    assert reach(session_id="s1", first_party=True) is True
    # A third-party client's session keeps org_admin for the org's other ops, not this.
    assert reach(session_id="s1") is False
    assert reach(subject="gateway", acting_for="x") is False
    assert reach(roles=("writer", "platform_admin")) is False
    assert reach(org="*") is False


def test_whoami_asks_the_memory_plane_whether_a_note_can_be_kept_private(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the check `server.wiring.wire` hands in is not the memory plane's, or a
    check that fails or was never handed in answers anything but null."""
    from server.memory.app import private_notes

    monkeypatch.setattr(rev, "_loaded", True)
    ready = AsyncMock(return_value=False)
    monkeypatch.setattr(private_notes, "ready", ready)
    answer = _whoami_as("alice", "")["private_notes"]
    assert isinstance(answer, dict)
    assert (answer["available"], answer["why"]) == (False, "rollout") and answer["fix"]
    ready.side_effect = OSError("no route")
    with caplog.at_level(logging.WARNING, logger="server.auth.routes"):
        assert _whoami_as("alice", "")["private_notes"] is None
        assert "private notes were not judged (OSError)" in caplog.text
        monkeypatch.setattr(routes, "_private_notes_check", None)
        assert _whoami_as("alice", "")["private_notes"] is None
        assert "the private notes check is not wired" in caplog.text


def test_whoami_judges_private_notes_for_the_subject_acted_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the bearer's own notes are judged for a call that acts for a person."""
    from server.auth import sharing

    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "trusted_callers", "gateway")
    monkeypatch.setattr(sharing, "holds_own_grant", AsyncMock(return_value=False))
    check = AsyncMock(return_value={"available": True, "why": "", "fix": ""})
    monkeypatch.setattr(routes, "_private_notes_check", check)
    assert _whoami_as("gateway", "x")["private_notes"] == check.return_value
    (auth, org), _ = check.await_args
    assert (auth.subject, org) == ("x", "o")


def test_whoami_describes_a_strict_bots_call_for_a_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when whoami describes the bearer alone rather than the identity a strict
    bot's call for a person runs as, which the op endpoint serves, or lists any role or
    group of the person."""
    from server.auth import sharing

    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "trusted_callers", "sa:chat")
    monkeypatch.setattr(sharing, "holds_own_grant", AsyncMock(return_value=False))
    token = mint_token(
        subject="sa:chat",
        org="o",
        namespaces=["a", "r"],
        roles=[],
        ns_roles={"a": "viewer", "r": "writer"},
        bot_flags={"acting_for": "strict"},
    )
    headers = {"Authorization": f"Bearer {token}", "X-Loom-On-Behalf-Of": "alice@example.com"}
    body = _client().get("/v1/whoami", headers=headers).json()
    assert (body["effective_subject"], body["impersonated_by"]) == ("alice@example.com", "sa:chat")
    assert (body["act"], body["acting_for_mode"]) == ("sa:chat", "strict")
    # The bearer's own roles, and nothing read of the person's.
    assert body["roles"] == [] and body["ns_roles"] == {"a": "viewer", "r": "writer"}
    assert set(body) == _WHOAMI_KEYS | {
        "flags",
        "ceiling",
        "ns_roles",
        "holds_own_grant",
        "acted_for_active",
    }
    assert body["ceiling"] == [
        {"namespace": "a", "role": "viewer"},
        {"namespace": "r", "role": "writer"},
    ]
    # Without the header the bot reads as itself: its roles bound it, and it acts for nobody.
    alone = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
    assert (alone["act"], alone["acting_for_mode"]) == ("", "own")
    assert alone["ceiling"] == body["ceiling"]


def test_whoami_names_a_delegation_tokens_bot_and_consent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when whoami leaves out the bot a delegation token reads as the person for, the
    consent it reads under or the kind of client the bot's row says it is, or reports the
    bot as acting for the person under the header's field."""
    from server.auth import authz, bot_flags, consent
    from server.core.errors import BackendUnavailableError

    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(authz, "bot_ended", AsyncMock(return_value=False))
    monkeypatch.setattr(consent, "creator_account_active", AsyncMock(return_value=True))
    row = AsyncMock(return_value=bot_flags.NO_FLAGS)
    monkeypatch.setattr(bot_flags, "for_subject", row)
    token = delegation_token(org="o", ns_roles={"n": "viewer"})
    body = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
    assert (body["subject"], body["act"], body["delegation_id"]) == ("ada", "sa:helpdesk", CONSENT)
    assert body["client_kind"] == "confidential"
    assert body["acting_for_mode"] == "delegated"
    assert (body["effective_subject"], body["impersonated_by"]) == ("ada", "")
    assert body["ceiling"] == [{"namespace": "n", "role": "viewer"}]
    # A token minted with no consent end answers none, and no renewal link.
    assert body["consent_expires_at"] is None and "renewal_link" not in body
    row.assert_awaited_with("o", "helpdesk")
    row.return_value = bot_flags.BotFlags(
        public_client=True, client_id_url="https://notes.example.com/client.json"
    )
    public = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    assert public.json()["client_kind"] == "public"
    # An unread row answers the read's own 503, as a content read under an audience does.
    row.side_effect = BackendUnavailableError("registry away", operation="bots")
    unread = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    assert unread.status_code == 503, unread.text
    assert unread.json()["detail"]["code"] == "BACKEND_UNAVAILABLE"
    person = mint_token(subject="ada", org="o", namespaces=["n"], roles=["viewer"])
    alone = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {person}"}).json()
    assert (alone["act"], alone["acting_for_mode"]) == ("", "own")
    assert "delegation_id" not in alone and "client_kind" not in alone
    assert "consent_expires_at" not in alone


@pytest.mark.parametrize(("left_days", "renewal"), [(40, False), (3, True)])
def test_whoami_says_when_a_delegation_tokens_consent_ends_and_offers_renewal_in_the_notice(
    monkeypatch: pytest.MonkeyPatch, left_days: int, renewal: bool
) -> None:
    """Fails when whoami does not answer the consent's end from the token's claim, or
    offers no renewal link within the notice, or one outside it."""
    import time
    from urllib.parse import parse_qs, urlsplit

    from server.auth import authz, bot_flags, consent
    from server.core.datetimes import iso_utc_ms

    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(settings, "oauth_issuer", "https://loom.example.com")
    monkeypatch.setattr(authz, "bot_ended", AsyncMock(return_value=False))
    monkeypatch.setattr(bot_flags, "for_subject", AsyncMock(return_value=bot_flags.NO_FLAGS))
    monkeypatch.setattr(consent, "creator_account_active", AsyncMock(return_value=True))
    cid, now = "e" * 32, int(time.time())
    ends = now + left_days * 86400
    token = mint_token(
        subject="ada",
        org="o",
        namespaces=["n"],
        roles=[],
        ns_roles={"n": "viewer"},
        is_service_account=False,
        issued_at=now,
        parents=[cid],
        parent_subjects=["sa:helpdesk"],
        parent_iats=[now],
        creator="ada",
        reads_as_creator=True,
        ceiling_bound=True,
        act="sa:helpdesk",
        delegation_id=cid,
        consent_exp=ends,
    )
    body = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
    assert body["consent_expires_at"] == iso_utc_ms(datetime.fromtimestamp(ends, UTC))
    assert ("renewal_link" in body) is renewal
    if renewal:
        state = parse_qs(urlsplit(body["renewal_link"]).query)["state"][0]
        link = consent.read_link(state, now=datetime.now(UTC))
        assert (link.renew_of, link.hint, link.bot) == (cid, "ada", "helpdesk")


def test_whoami_from_an_untrusted_bearer_ignores_the_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "trusted_callers", "gateway")
    body = _whoami_as("sa:bot", "x")
    assert (body["subject"], body["effective_subject"], body["impersonated_by"]) == (
        "sa:bot",
        "sa:bot",
        "",
    )
    assert (body["act"], body["acting_for_mode"]) == ("", "own")


@pytest.mark.parametrize(("acted_for", "active"), [("bob", False), ("nobody@example.com", True)])
def test_whoami_says_whether_the_acted_for_subject_is_active(
    monkeypatch: pytest.MonkeyPatch, acted_for: str, active: bool
) -> None:
    """Fails when `acted_for_active` answers other than the acted-for check an op's gate
    runs, or when whoami refuses the subject that check refuses: a subject revoked outright
    (`bob`) is reported as sent with `acted_for_active` false, and one unknown to Loom as
    active, and the answer says nothing of its grants, roles or existence. The real check
    runs, over the revocations set here."""
    from server.auth import sharing

    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(rev, "_revoked_jtis", frozenset({"bob"}))
    monkeypatch.setattr(rev, "_revoked_folded", frozenset({"bob"}))
    monkeypatch.setattr(settings, "trusted_callers", "gateway")
    monkeypatch.setattr(sharing, "holds_own_grant", AsyncMock(return_value=False))
    body = _whoami_as("gateway", acted_for)
    assert body["effective_subject"] == acted_for
    assert body["acted_for_active"] is active
    assert set(body) == _WHOAMI_KEYS | {"holds_own_grant", "acted_for_active"}


def test_whoami_answers_503_when_the_acted_for_check_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when an acted-for check that cannot be read answers `acted_for_active` true or
    false rather than a retryable 503, or leaves the server log silent about it."""
    from server.auth import authz, sharing

    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "trusted_callers", "gateway")
    monkeypatch.setattr(authz, "check_acted_for", AsyncMock(side_effect=OSError("down")))
    monkeypatch.setattr(sharing, "holds_own_grant", AsyncMock(return_value=False))
    token = mint_token(subject="gateway", org="o", namespaces=["n"], roles=["viewer"])
    headers = {"Authorization": f"Bearer {token}", "X-Loom-On-Behalf-Of": "x"}
    with caplog.at_level(logging.WARNING, logger="server.auth.routes"):
        r = _client().get("/v1/whoami", headers=headers)
    assert r.status_code == 503 and r.headers["Retry-After"]
    assert r.json()["detail"]["code"] == "AUTH_UNAVAILABLE"
    assert "the acted-for check was not read (OSError)" in caplog.text


def test_whoami_runs_no_acted_for_check_without_a_trusted_callers_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when whoami runs the acted-for check, or answers `acted_for_active`, for a
    bearer that is not a trusted caller or that sends no header."""
    from server.auth import authz

    check = AsyncMock()
    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "trusted_callers", "gateway")
    monkeypatch.setattr(authz, "check_acted_for", check)
    assert "acted_for_active" not in _whoami_as("sa:bot", "x")
    token = mint_token(subject="gateway", org="o", namespaces=["n"], roles=["viewer"])
    body = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
    assert "acted_for_active" not in body
    check.assert_not_awaited()


def test_whoami_from_an_end_user_token_names_the_service_that_signed_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An end user runs for the issuer that signed its token, as its ledger rows record:
    `impersonated_by` names that issuer, with or without an acting-for header, which an
    end user's token may not send."""
    private, public = end_user_issuer.new_key()
    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(
        settings, "jwt_end_user_issuers_json", end_user_issuer.issuers_setting(public)
    )
    token = end_user_issuer.mint("acme", "u-1", private_pem=private)
    for acting_for in ({}, {"X-Loom-On-Behalf-Of": "x"}):
        headers = {"Authorization": f"Bearer {token}", **acting_for}
        r = _client().get("/v1/whoami", headers=headers)
        assert r.status_code == 200, r.text
        body = r.json()
        assert (body["subject"], body["effective_subject"], body["impersonated_by"]) == (
            "user:u-1",
            "user:u-1",
            end_user_issuer.ISSUER,
        )
        assert (body["act"], body["acting_for_mode"]) == (end_user_issuer.ISSUER, "attribution")


def test_whoami_refuses_a_subject_no_trusted_caller_may_act_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grant principal is refused as the op transports refuse it, and counted."""
    from server.observability import metrics

    counter = _Counter()
    monkeypatch.setattr(metrics, "_auth_refusals", counter)
    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "trusted_callers", "gateway")
    token = mint_token(subject="gateway", org="o", namespaces=["n"], roles=["viewer"])
    headers = {"Authorization": f"Bearer {token}", "X-Loom-On-Behalf-Of": "group:staff"}
    r = _client().get("/v1/whoami", headers=headers)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert [c["loom.transport"] for c in counter.calls] == ["http"]


@pytest.mark.parametrize(
    ("scope", "user", "expected"),
    [
        (None, "pinned", "own_user"),
        ("namespace", "pinned", "own_user"),
        ("own_user", None, "own_user"),
        ("own_session", "pinned", "own_session"),
        ("own_session", None, "own_session"),
    ],
)
def test_whoami_reports_read_requirements_without_the_user_id(
    monkeypatch: pytest.MonkeyPatch, scope: str | None, user: str | None, expected: str
) -> None:
    monkeypatch.setattr(rev, "_loaded", True)
    token = mint_token(
        subject="alice",
        org="o",
        namespaces=["n"],
        roles=["viewer"],
        read_scope=scope,
        read_user_id=user,
    )
    body = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
    assert body["read_scope"] == expected
    assert body["read_user_pinned"] is bool(user)
    assert "read_user_id" not in body


@pytest.mark.parametrize(
    ("claims", "wielded"),
    [
        pytest.param({}, ["PLATFORM_ADMIN"], id="own token"),
        pytest.param(
            {"session_id": "s1", "first_party": True}, ["PLATFORM_ADMIN"], id="first-party session"
        ),
        pytest.param({"ns_roles": {"n": "admin"}}, [], id="scoped token"),
        pytest.param(
            {
                "creator": "alice",
                "parents": ["parent-jti"],
                "parent_subjects": ["alice"],
                "parent_iats": [1],
            },
            [],
            id="delegated token",
        ),
        pytest.param({"session_id": "s1"}, [], id="third-party session"),
    ],
)
def test_whoami_lists_the_roles_the_checks_count_beside_the_minted_ones(
    monkeypatch: pytest.MonkeyPatch, claims: dict[str, object], wielded: list[str]
) -> None:
    """A `platform_admin` the token does not wield counts as nothing (`wielded_roles`), what
    `require_admin` and every other platform check read; `roles` stays the claim as
    minted."""
    monkeypatch.setattr(rev, "_loaded", True)
    token = mint_token(
        subject="alice",
        org="o",
        namespaces=["n"],
        roles=["platform_admin"],
        is_service_account=False,
        ttl_seconds=3600,
        **claims,  # type: ignore[arg-type]
    )
    body = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
    assert body["authenticated"] is True, body
    assert body["roles"] == ["PLATFORM_ADMIN"]
    assert body["wielded_roles"] == wielded
    assert body["delegated"] is ("creator" in claims)


def test_whoami_counts_a_call_acting_for_a_subject_as_the_checks_do(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when whoami reads the bearer's own token for `wielded_roles` rather than the
    identity a call sent with the header runs as: acting for a subject, a platform admin's
    token wields no platform role. Neither reaches past its claim: platform_admin reads no
    namespace."""
    from server.auth import sharing

    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "trusted_callers", "sa:ops")
    monkeypatch.setattr(sharing, "holds_own_grant", AsyncMock(return_value=False))
    token = mint_token(subject="sa:ops", org="o", namespaces=["n"], roles=["platform_admin"])
    own = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
    assert own["wielded_roles"] == ["PLATFORM_ADMIN"] and own["reads_org"] is False
    headers = {"Authorization": f"Bearer {token}", "X-Loom-On-Behalf-Of": "alice"}
    body = _client().get("/v1/whoami", headers=headers).json()
    assert (body["effective_subject"], body["impersonated_by"]) == ("alice", "sa:ops")
    assert body["roles"] == ["PLATFORM_ADMIN"]
    assert body["wielded_roles"] == []
    assert body["reads_org"] is False


def test_whoami_lists_a_scoped_tokens_namespace_roles_and_where_it_saves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token scoped per namespace acts by its `ns_roles`, not its empty `roles`: the answer
    lists them, and the namespace a call that names none saves to."""
    monkeypatch.setattr(rev, "_loaded", True)
    token = mint_token(
        subject="ben",
        org="o",
        namespaces=["gated", "notes"],
        roles=[],
        ns_roles={"gated": "admin", "notes": "viewer"},
        saves_to="gated",
        is_service_account=False,
    )
    body = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
    assert body["roles"] == [] and body["wielded_roles"] == []
    assert body["ns_roles"] == {"gated": "admin", "notes": "viewer"}
    assert body["saves_to"] == "gated"


_DELEGATED = {
    "creator": "alice",
    "parents": ["parent-jti"],
    "parent_subjects": ["alice"],
    "parent_iats": [1],
}


@pytest.mark.parametrize(
    ("org", "namespaces", "roles", "claims", "reads"),
    [
        pytest.param("o", ["personal-alice"], ["org_admin"], {}, True, id="org admin"),
        pytest.param(
            "o",
            ["personal-alice"],
            ["org_admin"],
            {"session_id": "s1", "first_party": True},
            True,
            id="org admin's dashboard session",
        ),
        pytest.param("o", ["n"], ["platform_admin"], {}, False, id="platform admin"),
        pytest.param("o", ["*"], ["admin"], {}, True, id="star claim"),
        pytest.param("o", ["*"], ["viewer"], {}, True, id="star claim viewer"),
        pytest.param("o", ["n"], ["admin"], {}, False, id="named claim"),
        pytest.param("*", ["*"], ["org_admin"], {}, False, id="token of every org"),
        pytest.param("o", ["*"], ["admin"], _DELEGATED, False, id="delegated star claim"),
        pytest.param(
            "o", ["personal-alice"], ["org_admin"], {"session_id": "s1"}, False, id="third party"
        ),
        pytest.param("o", ["*"], ["admin"], {"ns_roles": {"n": "admin"}}, False, id="scoped"),
    ],
)
def test_whoami_says_whether_the_token_reads_past_its_claims(
    monkeypatch: pytest.MonkeyPatch,
    org: str,
    namespaces: list[str],
    roles: list[str],
    claims: dict[str, object],
    reads: bool,
) -> None:
    """`reads_org`: the gate admits the token in its own org past the namespaces its claim
    names (`context.reads_past_claims`), so the dashboard opens a link to one of them."""
    monkeypatch.setattr(rev, "_loaded", True)
    token = mint_token(
        subject="alice",
        org=org,
        namespaces=namespaces,
        roles=roles,
        is_service_account=False,
        ttl_seconds=3600,
        **claims,  # type: ignore[arg-type]
    )
    body = _client().get("/v1/whoami", headers={"Authorization": f"Bearer {token}"}).json()
    assert body["authenticated"] is True, body
    assert body["reads_org"] is reads


def test_the_app_serves_the_routes() -> None:
    from server.main import app

    paths = app.openapi()["paths"]
    assert set(paths["/v1/.well-known/jwks.json"]) == {"get"}
    assert set(paths["/v1/whoami"]) == {"get"}

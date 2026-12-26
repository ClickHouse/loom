"""/oauth/token binds a bot's token to the key of the DPoP proof sent with the request
(`cnf.jkt`, `token_type: DPoP`) while `auth_sender_constrained_tokens` is on and every live
process checks bound tokens; a person's sign-in, and every request while binding is not open,
gets a bearer token whatever DPoP header it sends."""

from __future__ import annotations

import time
from typing import Any

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from jwt.algorithms import ECAlgorithm

from server.auth import dpop, machines, oauth
from server.core import instances
from server.settings import settings
from tests.unit.oauth_store_fake import oauth_app
from tests.unit.test_consent_exchange import RETURN, VERIFIER, Bed
from tests.unit.test_consent_exchange import _assertion as _bed_assertion
from tests.unit.test_consent_exchange import bed as bed  # the fixture
from tests.unit.test_machines import _assertion, _ci_token
from tests.unit.test_machines import bots as bots  # the fixture

ENDPOINT = "http://testserver/oauth/token"
KEY = ec.generate_private_key(ec.SECP256R1())
JWK = ECAlgorithm.to_jwk(KEY.public_key(), as_dict=True)


def _proof(**over: Any) -> str:
    claims = {"jti": "j-1", "htm": "POST", "htu": ENDPOINT, "iat": int(time.time()), **over}
    return pyjwt.encode(claims, KEY, algorithm="ES256", headers={"typ": "dpop+jwt", "jwk": JWK})


def _binding(monkeypatch: pytest.MonkeyPatch, *, setting: str = "on", fleet: bool = True) -> None:
    async def fleet_at_cached(migration: int) -> bool:
        return fleet or migration != dpop.SENDER_CONSTRAINED_MIGRATION

    monkeypatch.setattr(settings, "auth_sender_constrained_tokens", setting)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)


def _post(form: dict[str, str], *proofs: str) -> Any:
    headers = [("DPoP", p) for p in proofs]
    return TestClient(oauth_app()).post("/oauth/token", data=form, headers=headers)


def _with_key(assertion: str) -> dict[str, str]:
    return {
        "grant_type": "client_credentials",
        "client_id": "triage",
        "client_assertion_type": machines.ASSERTION_TYPE,
        "client_assertion": assertion,
    }


def _claims(r: Any) -> dict[str, Any]:
    assert r.status_code == 200, r.text
    return pyjwt.decode(r.json()["access_token"], options={"verify_signature": False})


def test_a_bot_key_grant_with_a_proof_is_bound_to_the_proofs_key(bots, monkeypatch) -> None:
    _binding(monkeypatch)
    audited: list[dict[str, Any]] = []

    async def emit(event_type: str, **kw: Any) -> str:
        audited.append(kw["subject"])
        return ""

    monkeypatch.setattr(oauth.audit, "emit", emit)
    r = _post(_with_key(_assertion(bots["key"])), _proof())
    assert _claims(r)["cnf"] == {"jkt": dpop.thumbprint(JWK)}
    assert r.json()["token_type"] == "DPoP"
    assert audited[-1]["bound"] is True
    # Without a proof, the same bot gets a bearer token, audited without the mark.
    r = _post(_with_key(_assertion(bots["key"])))
    assert "cnf" not in _claims(r) and r.json()["token_type"] == "Bearer"
    assert "bound" not in audited[-1]


def test_a_workload_exchange_with_a_proof_is_bound(bots, monkeypatch) -> None:
    _binding(monkeypatch)
    form = {
        "grant_type": machines.TOKEN_EXCHANGE,
        "client_id": "deploy",
        "subject_token": _ci_token(bots),
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
    }
    r = _post(form, _proof())
    assert _claims(r)["cnf"] == {"jkt": dpop.thumbprint(JWK)}
    assert r.json()["token_type"] == "DPoP"


@pytest.mark.parametrize(("setting", "fleet"), [("off", True), ("on", False)])
def test_until_binding_is_open_a_proof_is_ignored(
    bots, monkeypatch, setting: str, fleet: bool
) -> None:
    """With the setting off, or a live process that would serve a bound token as a bearer
    one, the token is a bearer token, and even a proof that would be refused is not read."""
    _binding(monkeypatch, setting=setting, fleet=fleet)
    for proof in (_proof(), "not-a-proof"):
        r = _post(_with_key(_assertion(bots["key"])), proof)
        assert "cnf" not in _claims(r) and r.json()["token_type"] == "Bearer"


def test_a_refused_proof_spends_nothing(bots, monkeypatch) -> None:
    _binding(monkeypatch)
    assertion = _assertion(bots["key"])
    for proofs in (
        (_proof(htm="GET"),),
        (_proof(htu="http://elsewhere.example/oauth/token"),),
        (_proof(iat=int(time.time()) - 600),),
        ("not-a-proof",),
        (_proof(), _proof()),
    ):
        r = _post(_with_key(assertion), *proofs)
        assert (r.status_code, r.json()["error"]) == (400, "invalid_dpop_proof"), r.text
        assert "access_token" not in r.json()
    # The assertion was never spent: it still gets its token.
    assert _claims(_post(_with_key(assertion), _proof()))["cnf"]["jkt"] == dpop.thumbprint(JWK)


@pytest.mark.parametrize(
    "form",
    [
        {"grant_type": "authorization_code", "code": "unknown", "client_id": "app"},
        {"grant_type": "refresh_token", "refresh_token": "unknown", "client_id": "app"},
    ],
    ids=["sign-in code", "refresh"],
)
def test_a_persons_sign_in_grants_never_read_a_proof(
    bots, monkeypatch, form: dict[str, str]
) -> None:
    _binding(monkeypatch)
    r = _post(form, "not-a-proof")
    assert r.json()["error"] != "invalid_dpop_proof", r.text


def test_a_delegation_code_and_its_refresh_grant_are_bound(bed: Bed, monkeypatch) -> None:
    _binding(monkeypatch)
    code = {
        "grant_type": "authorization_code",
        "client_id": "helpdesk",
        "code": bed.code(),
        "redirect_uri": RETURN,
        "code_verifier": VERIFIER,
        "client_assertion_type": machines.ASSERTION_TYPE,
        "client_assertion": _bed_assertion(bed.key),
    }
    r = _post(code, _proof())
    assert _claims(r)["cnf"] == {"jkt": dpop.thumbprint(JWK)}
    assert r.json()["token_type"] == "DPoP"
    assert bed.audit[-1][1]["subject"]["bound"] is True
    exchange = {
        "grant_type": machines.TOKEN_EXCHANGE,
        "client_id": "helpdesk",
        "subject_token": r.json()["refresh_token"],
        "subject_token_type": machines.REFRESH_TOKEN_TYPE,
        "actor_token": _bed_assertion(bed.key),
        "actor_token_type": machines.JWT_TOKEN_TYPE,
    }
    r = _post(exchange, _proof())
    assert _claims(r)["cnf"] == {"jkt": dpop.thumbprint(JWK)}
    assert r.json()["token_type"] == "DPoP"
    # The refresh grant without a proof answers a bearer token.
    exchange["actor_token"] = _bed_assertion(bed.key)
    r = _post(exchange)
    assert "cnf" not in _claims(r) and r.json()["token_type"] == "Bearer"


@pytest.mark.parametrize(("setting", "listed"), [("on", True), ("off", False)])
def test_the_metadata_names_the_proof_algorithms_while_the_setting_is_on(
    monkeypatch, setting: str, listed: bool
) -> None:
    """Without reading the fleet: until every replica binds, a proof gets a bearer token."""

    async def unread(migration: int) -> bool:
        raise AssertionError("the public metadata reads no store")

    monkeypatch.setattr(settings, "auth_sender_constrained_tokens", setting)
    monkeypatch.setattr(instances, "fleet_at_cached", unread)
    meta = TestClient(oauth_app()).get("/.well-known/oauth-authorization-server").json()
    if listed:
        assert meta["dpop_signing_alg_values_supported"] == ["ES256", "EdDSA", "RS256", "PS256"]
    else:
        assert "dpop_signing_alg_values_supported" not in meta

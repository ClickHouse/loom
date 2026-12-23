"""A token bound to a proof key (`cnf.jkt`) is served only with `Authorization: DPoP` and a
proof of that key for the request, on every transport and whatever the setting says; an
unbound token keeps its bearer scheme, and a refusal names the DPoP challenge."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI
from jwt.algorithms import ECAlgorithm
from starlette.testclient import TestClient

import server.auth.revocation as rev
from server.auth import bearer, dpop, routes
from server.auth.jwt import TokenError, authenticate_token, mint_token
from server.settings import settings
from server.transport.proof_context import ProofContextMiddleware
from tests import end_user_issuer

ORIGIN = "https://loom.example"
WHOAMI = f"{ORIGIN}/v1/whoami"


def _key() -> tuple[Any, dict[str, Any]]:
    key = ec.generate_private_key(ec.SECP256R1())
    return key, ECAlgorithm.to_jwk(key.public_key(), as_dict=True)


KEY, JWK = _key()
OTHER_KEY, OTHER_JWK = _key()


def _proof(
    token: str | None,
    *,
    method: str = "GET",
    url: str = WHOAMI,
    key: Any = KEY,
    jwk: dict[str, Any] = JWK,
) -> str:
    claims: dict[str, Any] = {"jti": "j-1", "htm": method, "htu": url, "iat": int(time.time())}
    if token is not None:
        claims["ath"] = dpop.ath_of(token)
    return pyjwt.encode(claims, key, algorithm="ES256", headers={"typ": "dpop+jwt", "jwk": jwk})


def _bound() -> str:
    return mint_token(
        subject="sa:build-bot",
        org="acme",
        namespaces=["n"],
        roles=["writer"],
        cnf_jkt=dpop.thumbprint(JWK),
    )


def _with_cnf(cnf: Any) -> str:
    """A bot token whose `cnf` claim is `cnf`, signed as the server signs."""
    from server.auth import keyring

    claims = pyjwt.decode(_bound(), options={"verify_signature": False})
    claims["cnf"] = cnf
    key = keyring.signing_key()
    return pyjwt.encode(claims, key.secret, algorithm=key.algorithm, headers={"kid": key.kid})


@pytest.fixture(autouse=True)
def _served(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "oauth_issuer", ORIGIN)
    yield


def _client() -> TestClient:
    app = FastAPI()
    routes.attach(app)
    app.add_middleware(ProofContextMiddleware)
    return TestClient(app, base_url=ORIGIN)


def _whoami(headers: dict[str, str]) -> dict[str, Any]:
    r = _client().get("/v1/whoami", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_a_bound_token_with_its_proof_is_served_and_says_it_is_bound() -> None:
    token = _bound()
    body = _whoami({"Authorization": f"DPoP {token}", "DPoP": _proof(token)})
    assert body["authenticated"] is True, body
    assert body["sender_constrained"] is True
    # The scheme is case-insensitive, as `Bearer` is.
    body = _whoami({"Authorization": f"dpop {token}", "DPoP": _proof(token)})
    assert body["authenticated"] is True, body


def test_an_unbound_token_is_served_as_bearer_and_not_under_the_dpop_scheme() -> None:
    token = mint_token(subject="sa:build-bot", org="acme", namespaces=["n"], roles=["writer"])
    body = _whoami({"Authorization": f"Bearer {token}"})
    assert body["authenticated"] is True and body["sender_constrained"] is False
    body = _whoami({"Authorization": f"DPoP {token}", "DPoP": _proof(token)})
    assert body["authenticated"] is False
    assert "not bound to a proof key" in body["reason"]


def _refusal(headers: dict[str, str]) -> str:
    body = _whoami(headers)
    assert body["authenticated"] is False, body
    return str(body["reason"])


def test_a_bound_token_without_the_dpop_scheme_or_a_proof_is_refused() -> None:
    token = _bound()
    for headers in (
        {"Authorization": f"Bearer {token}"},
        {"Authorization": f"Bearer {token}", "DPoP": _proof(token)},
        {"Authorization": f"DPoP {token}"},
    ):
        assert "bound to a proof key" in _refusal(headers)


@pytest.mark.parametrize(
    ("proof", "said"),
    [
        (lambda t: _proof(t, key=OTHER_KEY, jwk=OTHER_JWK), "signed by another key"),
        (lambda t: _proof(None), "ath"),
        (lambda t: _proof("another.token.value"), "ath"),
        (lambda t: _proof(t, method="POST"), "not 'GET'"),
        (lambda t: _proof(t, url="https://elsewhere.example/v1/whoami"), "htu"),
        (lambda t: _proof(t, url=f"{ORIGIN}/v1/memory.search"), "htu"),
    ],
    ids=["another key", "no ath", "another token", "method", "host", "path"],
)
def test_a_proof_that_does_not_prove_the_bound_token_for_this_request_is_refused(
    proof: Any, said: str
) -> None:
    token = _bound()
    reason = _refusal({"Authorization": f"DPoP {token}", "DPoP": proof(token)})
    assert said in reason, reason


def test_two_proofs_are_refused() -> None:
    token = _bound()
    r = _client().get(
        "/v1/whoami",
        headers=[
            ("Authorization", f"DPoP {token}"),
            ("DPoP", _proof(token)),
            ("DPoP", _proof(token)),
        ],
    )
    assert r.json()["reason"] == "send one DPoP proof"


async def test_a_bound_token_is_held_to_its_proof_with_the_setting_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The setting decides only whether new tokens are bound; one already bound is served
    only with its proof, and outside a request (no proof context) not at all."""
    monkeypatch.setattr(settings, "auth_sender_constrained_tokens", "off")
    token = _bound()
    with pytest.raises(TokenError) as e:
        await authenticate_token(token)
    assert e.value.reason == "dpop_proof_required"
    body = _whoami({"Authorization": f"DPoP {token}", "DPoP": _proof(token)})
    assert body["authenticated"] is True, body


@pytest.mark.parametrize(
    ("cnf", "bound"),
    [
        ({"x5t#S256": "bwcK0esc3ACC3DB2Y5_lESsXE8o9ltc05O89jdN-dg2"}, False),
        ("not-an-object", False),
        ({"jkt": dpop.thumbprint(JWK), "x5t#S256": "x"}, True),
    ],
    ids=["certificate only", "not an object", "jkt beside another member"],
)
async def test_only_a_jkt_member_binds_a_token(cnf: Any, bound: bool) -> None:
    token = _with_cnf(cnf)
    if bound:
        with pytest.raises(TokenError, match="bound to a proof key"):
            await authenticate_token(token)
    else:
        assert (await authenticate_token(token)).bound_key == ""


@pytest.mark.parametrize("jkt", ["", "short", 7, "x" * 42 + "!"])
async def test_a_jkt_that_is_no_thumbprint_is_refused(jkt: Any) -> None:
    token = _with_cnf({"jkt": jkt})
    with pytest.raises(TokenError, match="malformed cnf claim"):
        await authenticate_token(token)


def test_an_end_user_token_with_a_jkt_is_held_to_its_proof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private, public = end_user_issuer.new_key()
    monkeypatch.setattr(
        settings, "jwt_end_user_issuers_json", end_user_issuer.issuers_setting(public)
    )
    token = end_user_issuer.mint(
        "acme", "u-1", private_pem=private, cnf={"jkt": dpop.thumbprint(JWK)}
    )
    assert "bound to a proof key" in _refusal({"Authorization": f"Bearer {token}"})
    body = _whoami({"Authorization": f"DPoP {token}", "DPoP": _proof(token)})
    assert body["authenticated"] is True and body["sender_constrained"] is True, body


def test_a_proof_refusal_names_the_dpop_challenge_and_others_do_not() -> None:
    for reason in sorted(dpop.PROOF_REASONS):
        refused = bearer.refused_token(TokenError("x", reason=reason))
        assert refused.headers == {"WWW-Authenticate": dpop.CHALLENGE}
        assert refused.detail["reason"] == reason  # type: ignore[index]
    assert bearer.refused_token(TokenError("x", reason="expired")).headers is None
    assert dpop.CHALLENGE == 'DPoP error="invalid_token", algs="ES256 EdDSA RS256 PS256"'


def _mcp(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from server.transport import mcp as mcp_mod

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "mcp_auth_mode", "required")
    monkeypatch.setattr(settings, "oauth_enabled", False)
    app = FastAPI()
    mcp_mod.attach(app)
    app.add_middleware(ProofContextMiddleware)
    return TestClient(app, base_url=ORIGIN)


INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}


def test_an_mcp_call_with_a_bound_token_and_no_proof_is_challenged_for_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r = _mcp(monkeypatch).post(
        "/mcp", json=INITIALIZE, headers={"Authorization": f"Bearer {_bound()}"}
    )
    assert r.status_code == 401, r.text
    challenge = r.headers["WWW-Authenticate"]
    assert challenge.startswith('Bearer realm="loom"') and challenge.endswith(dpop.CHALLENGE)
    assert r.json()["error"]["data"]["reason"] == "dpop_proof_required"


def test_an_mcp_call_with_a_bound_token_and_its_proof_is_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = _bound()
    proof = _proof(token, method="POST", url=f"{ORIGIN}/mcp")
    r = _mcp(monkeypatch).post(
        "/mcp", json=INITIALIZE, headers={"Authorization": f"DPoP {token}", "DPoP": proof}
    )
    assert r.status_code == 200, r.text
    assert "result" in r.json(), r.json()


def test_a_requests_proof_is_verified_once_however_often_its_token_is_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tenancy gate and the route each authenticate the token of one request."""
    from server.auth.jwt import verify_token
    from server.transport.proof_context import proof_request

    verified: list[str] = []
    real = dpop.verify_proof

    def counted(proof: str, **kw: Any) -> str:
        verified.append(proof)
        return real(proof, **kw)

    monkeypatch.setattr(dpop, "verify_proof", counted)
    token = _bound()
    scope = {
        "type": "http",
        "method": "GET",
        "scheme": "https",
        "server": ("loom.example", 443),
        "path": "/v1/whoami",
        "headers": [
            (b"host", b"loom.example"),
            (b"authorization", f"DPoP {token}".encode()),
            (b"dpop", _proof(token).encode()),
        ],
    }
    auth = verify_token(token)
    bound = dpop.bind_request(proof_request(scope))
    try:
        dpop.enforce(auth, token)
        dpop.enforce(auth, token)
    finally:
        dpop.unbind_request(bound)
    assert len(verified) == 1


def test_the_proof_context_wraps_the_tenancy_check() -> None:
    from server.main import app
    from server.transport.tenancy_gate import TenancyMiddleware

    classes = [m.cls for m in app.user_middleware]
    assert classes.index(ProofContextMiddleware) < classes.index(TenancyMiddleware)

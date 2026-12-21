"""A bot's token bound to its proof key (RFC 9449, DPoP) on the stores a server uses,
through the real routes in this process: with `auth_sender_constrained_tokens` on, a keyed
bot that sends a proof to /oauth/token gets a DPoP token. The token reads with a proof of
its key over HTTP and MCP, is refused as a bearer token on both with the DPoP challenge,
and with a proof made for another path, and reaches no other org's namespace."""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import jwt as pyjwt
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric import ec
from jwt.algorithms import ECAlgorithm

from server.core.ch import set_query_tag
from tests.integration import _in_process
from tests.integration._resources import unique_org
from tests.integration.test_delegation_consent import World, _op
from tests.integration.test_delegation_consent import world as world  # the fixture

pytestmark = pytest.mark.asyncio

ISSUER = "https://loom.example.com"
PROOF_KEY = ec.generate_private_key(ec.SECP256R1())
PROOF_JWK = ECAlgorithm.to_jwk(PROOF_KEY.public_key(), as_dict=True)


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    """The consent tests' server with `/v1/whoami`, `/mcp`, the security event receiver, a
    fixed issuer and each request's proof context, binding bot tokens."""
    from fastapi import FastAPI

    from server.auth import oauth, revocation, routes, security_events
    from server.auth.context import set_current_auth
    from server.identity.app.admin_account_routes import router as admin_router
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport import mcp
    from server.transport.proof_context import ProofContextMiddleware

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    monkeypatch.setattr(settings, "oauth_issuer", ISSUER)
    monkeypatch.setattr(settings, "mcp_auth_mode", "required")
    monkeypatch.setattr(settings, "auth_sender_constrained_tokens", "on")
    set_query_tag("test.sender_constrained")
    async with _in_process.stores() as ch:
        await revocation.refresh()
        app = FastAPI()
        app.include_router(http_transport.build_router())
        app.include_router(admin_router)
        mcp.attach(app)
        routes.attach(app)
        oauth.attach(app)
        security_events.attach(app)
        app.add_middleware(ProofContextMiddleware)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=ISSUER, timeout=60.0) as client:
            yield ch, client
    set_current_auth(None)


def _proof(method: str, path: str, token: str | None = None) -> str:
    from server.auth import dpop

    claims: dict[str, Any] = {
        "jti": uuid.uuid4().hex,
        "htm": method,
        "htu": f"{ISSUER}{path}",
        "iat": int(time.time()),
    }
    if token is not None:
        claims["ath"] = dpop.ath_of(token)
    headers = {"typ": "dpop+jwt", "jwk": PROOF_JWK}
    return pyjwt.encode(claims, PROOF_KEY, algorithm="ES256", headers=headers)


async def _bound_token(w: World) -> str:
    """A token for a new keyed bot, viewer on the ordinary namespace, bound to PROOF_KEY."""
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    from server.auth import dpop

    operator = w.mint(
        org="*",
        namespaces=["*"],
        roles=["platform_admin"],
        subject="operator@example.com",
        is_service_account=False,
    )
    bot = f"bound{uuid.uuid4().hex[:6]}x"
    body = {
        "name": bot,
        "org": w.org,
        "namespace_roles": [f"{w.ordinary}=viewer"],
        "generate_key": True,
    }
    made = await w.client.post(
        "/v1/admin/bots.create", json=body, headers={"Authorization": f"Bearer {operator}"}
    )
    assert made.status_code == 200, made.text[:400]
    key = load_pem_private_key(str(made.json()["private_key_pem"]).encode(), password=None)
    now = int(time.time())
    assertion = {
        "iss": bot,
        "sub": bot,
        "aud": f"{ISSUER}/oauth/token",
        "iat": now,
        "exp": now + 60,
        "jti": uuid.uuid4().hex,
    }
    form = {
        "grant_type": "client_credentials",
        "client_id": bot,
        "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
        "client_assertion": pyjwt.encode(assertion, key, algorithm="ES256"),
    }
    r = await w.client.post(
        "/oauth/token", data=form, headers={"DPoP": _proof("POST", "/oauth/token")}
    )
    assert r.status_code == 200, r.text[:400]
    assert r.json()["token_type"] == "DPoP"
    token = str(r.json()["access_token"])
    claims = pyjwt.decode(token, options={"verify_signature": False})
    assert claims["cnf"] == {"jkt": dpop.thumbprint(PROOF_JWK)}
    return token


async def _search(w: World, token: str, *, org: str = "", proof_path: str = "") -> httpx.Response:
    path = "/v1/memory.search"
    body = {"org": org or w.org, "namespace": w.ordinary, "query": "refund"}
    headers = {
        "Authorization": f"DPoP {token}",
        "DPoP": _proof("POST", proof_path or path, token),
    }
    return await w.client.post(path, json=body, headers=headers)


async def test_a_bound_token_reads_only_with_a_proof_of_its_key(world: World) -> None:
    w = world
    token = await _bound_token(w)
    assert (await _search(w, token)).status_code == 200
    who = await w.client.get(
        "/v1/whoami",
        headers={"Authorization": f"DPoP {token}", "DPoP": _proof("GET", "/v1/whoami", token)},
    )
    assert who.json()["sender_constrained"] is True, who.text[:300]

    # As a bearer token, the same token is refused and told the scheme it needs.
    bearer = await _op(
        w, token, "memory.search", {"org": w.org, "namespace": w.ordinary, "query": "x"}
    )
    assert bearer.status_code == 401, bearer.text[:300]
    assert bearer.json()["detail"]["reason"] == "dpop_proof_required"
    assert bearer.headers["WWW-Authenticate"].startswith("DPoP ")

    # A proof made for another path does not prove this request.
    elsewhere = await _search(w, token, proof_path="/v1/memory.get")
    assert elsewhere.status_code == 401, elsewhere.text[:300]
    assert elsewhere.json()["detail"]["reason"] == "dpop_proof_invalid"


async def _over_mcp(w: World, token: str, scheme: str) -> httpx.Response:
    """A `tools/call` of `memory.search` on the ordinary namespace, with `token` under
    `scheme`, and a proof for /mcp under DPoP."""
    search = {"org": w.org, "namespace": w.ordinary, "query": "refund"}
    call = {"name": "loom_op", "arguments": {"op": "memory.search", "arguments": search}}
    headers = {"Authorization": f"{scheme} {token}"}
    if scheme == "DPoP":
        headers["DPoP"] = _proof("POST", "/mcp", token)
    return await w.client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
        headers=headers,
    )


async def test_on_mcp_a_bound_token_reads_with_its_proof_and_is_challenged_without(
    world: World,
) -> None:
    from server.auth import dpop

    w = world
    token = await _bound_token(w)
    served = await _over_mcp(w, token, "DPoP")
    assert served.status_code == 200, served.text[:400]
    assert served.json()["result"].get("isError") is not True, served.text[:400]

    bearer = await _over_mcp(w, token, "Bearer")
    assert bearer.status_code == 401, bearer.text[:300]
    assert bearer.json()["error"]["data"]["reason"] == "dpop_proof_required"
    assert bearer.headers["WWW-Authenticate"].endswith(dpop.CHALLENGE)


async def test_a_bound_token_with_its_proof_reads_nothing_of_another_org(world: World) -> None:
    w = world
    token = await _bound_token(w)
    other = await _search(w, token, org=unique_org("dpop-other"))
    assert other.status_code != 200, other.text[:300]
    # Refused by what the token may reach, never by its proof.
    assert other.json()["detail"].get("reason") not in ("dpop_proof_required", "dpop_proof_invalid")

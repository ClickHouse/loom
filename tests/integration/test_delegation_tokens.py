"""A consented bot's tokens on the stores a server uses, through the real routes in this
process: the person approves on the page, the bot redeems the code with a proof of its key
for a token that reads as the person and a refresh grant, and exchanges the grant for the
next token. The token reaches a namespace the person approved and holds a grant on, at the
bot's role, and answers every other as missing; `/v1/whoami` names the bot and the consent.
Revoking the consent, disabling the bot or turning delegation off ends it on the next
request, and the next exchange is refused; another bot cannot exchange the person's grant."""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import jwt as pyjwt
import pytest
import pytest_asyncio

from server.core.ch import set_query_tag
from tests.integration import _in_process
from tests.integration._resources import grant_rows
from tests.integration.test_delegation_consent import (
    RETURN,
    World,
    _decide,
    _link,
    _now,
    _op,
    _query,
    _signed_in,
)
from tests.integration.test_delegation_consent import world as world

pytestmark = pytest.mark.asyncio

ISSUER = "https://loom.example.com"
VERIFIER = "a-verifier"  # the consent tests' link carries its S256 challenge
FRONT_DOOR = "front-door-service"


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    """The consent tests' server, with `/v1/whoami` and a fixed issuer, so a key's client
    assertion names this token endpoint."""
    from fastapi import FastAPI

    from server.auth import oauth, revocation, routes
    from server.auth.context import set_current_auth
    from server.identity.app.admin_account_routes import router as admin_router
    from server.settings import settings
    from server.transport import http as http_transport

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    monkeypatch.setattr(settings, "oauth_issuer", ISSUER)
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(settings, "trusted_callers", FRONT_DOOR)
    set_query_tag("test.delegation_tokens")
    async with _in_process.stores() as ch:
        await revocation.refresh()
        app = FastAPI()
        app.include_router(http_transport.build_router())
        app.include_router(admin_router)
        routes.attach(app)
        oauth.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=ISSUER, timeout=60.0) as client:
            yield ch, client
    set_current_auth(None)


def _operator(w: World) -> str:
    return str(
        w.mint(
            org="*",
            namespaces=["*"],
            roles=["platform_admin"],
            subject="operator@example.com",
            is_service_account=False,
        )
    )


async def _keyed_bot(w: World, name: str) -> bytes:
    """A consented bot of the world's org, viewer on both namespaces; its private key."""
    body = {
        "name": name,
        "org": w.org,
        "namespace_roles": [f"{w.ordinary}=viewer", f"{w.restricted}=viewer"],
        "generate_key": True,
        "delegation": "consented",
        "redirect_uris": [RETURN],
    }
    r = await w.client.post(
        "/v1/admin/bots.create", json=body, headers={"Authorization": f"Bearer {_operator(w)}"}
    )
    assert r.status_code == 200, r.text[:400]
    return str(r.json()["private_key_pem"]).encode()


def _assertion(bot: str, key: bytes) -> str:
    from cryptography.hazmat.primitives.serialization import load_pem_private_key

    now = int(time.time())
    claims = {
        "iss": bot,
        "sub": bot,
        "aud": f"{ISSUER}/oauth/token",
        "iat": now,
        "exp": now + 60,
        "jti": uuid.uuid4().hex,
    }
    return pyjwt.encode(claims, load_pem_private_key(key, password=None), algorithm="ES256")


async def _approved_code(w: World, bot: str) -> str:
    """The code ada's approval of `bot` sends back to it."""
    w.bot, kept = bot, w.bot
    try:
        page = await _signed_in(w, await _link(w), w.ada)
    finally:
        w.bot = kept
    approved = await _decide(w, page, "approve")
    assert approved.status_code == 303, approved.text[:400]
    return _query(approved.headers["location"])["code"][0]


async def _redeem(w: World, bot: str, key: bytes, code: str) -> httpx.Response:
    form = {
        "grant_type": "authorization_code",
        "client_id": bot,
        "code": code,
        "redirect_uri": RETURN,
        "code_verifier": VERIFIER,
        "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
        "client_assertion": _assertion(bot, key),
    }
    return await w.client.post("/oauth/token", data=form)


async def _exchange(w: World, bot: str, key: bytes, grant: str) -> httpx.Response:
    form = {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "client_id": bot,
        "subject_token": grant,
        "subject_token_type": "urn:ietf:params:oauth:token-type:refresh_token",
        "actor_token": _assertion(bot, key),
        "actor_token_type": "urn:ietf:params:oauth:token-type:jwt",
    }
    return await w.client.post("/oauth/token", data=form)


async def _grant_ada(w: World, ns: str) -> None:
    row = {
        "org": w.org,
        "namespace": ns,
        "subject": w.ada,
        "role": "writer",
        "granted_at": _now(),
        "granted_by": "owner@example.com",
        "revoked_at": None,
        "version": 1,
        "status": "active",
    }
    await grant_rows(w.ch, [row])


async def _search(w: World, token: str, ns: str) -> httpx.Response:
    return await _op(w, token, "memory.search", {"org": w.org, "namespace": ns, "query": "refund"})


async def _tokens(w: World, bot: str, key: bytes) -> tuple[str, str]:
    r = await _redeem(w, bot, key, await _approved_code(w, bot))
    assert r.status_code == 200, r.text[:400]
    return str(r.json()["access_token"]), str(r.json()["refresh_token"])


async def test_a_consented_bot_reads_as_the_person_within_its_roles(world: World) -> None:
    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    code = await _approved_code(w, bot)
    r = await _redeem(w, bot, key, code)
    assert r.status_code == 200, r.text[:400]
    token, grant = r.json()["access_token"], r.json()["refresh_token"]
    claims = pyjwt.decode(token, options={"verify_signature": False})
    assert (claims["sub"], claims["act"]) == (w.ada, {"sub": f"sa:{bot}"})
    # ada can read the ordinary namespace alone: the page offered nothing else.
    assert claims["ns_roles"] == {w.ordinary: "viewer"}

    who = await w.client.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    body = who.json()
    assert (body["subject"], body["act"]) == (w.ada, f"sa:{bot}"), body
    assert body["delegation_id"] == claims["delegation_id"] and body["impersonated_by"] == ""

    assert (await _search(w, token, w.ordinary)).status_code == 200
    restricted, missing = (
        await _search(w, token, w.restricted),
        await _search(w, token, f"nope-{uuid.uuid4().hex[:6]}"),
    )
    assert restricted.status_code == missing.status_code != 200, restricted.text[:300]
    assert restricted.json()["detail"]["code"] == missing.json()["detail"]["code"]

    nxt = await _exchange(w, bot, key, grant)
    assert nxt.status_code == 200, nxt.text[:400]
    exchanged = pyjwt.decode(nxt.json()["access_token"], options={"verify_signature": False})
    assert exchanged["delegation_id"] == claims["delegation_id"]
    spent = await _redeem(w, bot, key, code)
    assert (spent.status_code, spent.json()["error"]) == (400, "invalid_grant")


async def test_a_namespace_the_person_holds_no_grant_on_answers_as_missing(
    world: World,
) -> None:
    """The consent names the ordinary namespace and the bot is viewer there, but ada holds
    no grant on it: the token reads it as a namespace that does not exist."""
    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    token, _ = await _tokens(w, bot, await _keyed_bot(w, bot))
    refused = await _search(w, token, w.ordinary)
    missing = await _search(w, token, f"nope-{uuid.uuid4().hex[:6]}")
    assert refused.status_code == missing.status_code != 200, refused.text[:300]
    assert refused.json()["detail"]["code"] == missing.json()["detail"]["code"]


@pytest.mark.parametrize("ending", ["revoke", "disable", "setting"])
async def test_an_ended_consent_bot_or_setting_refuses_the_next_request_and_exchange(
    world: World, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    from server.auth import consent, revocation
    from server.settings import settings

    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    token, grant = await _tokens(w, bot, key)
    assert (await _search(w, token, w.ordinary)).status_code == 200
    if ending == "revoke":
        cid = pyjwt.decode(token, options={"verify_signature": False})["delegation_id"]
        await consent.revoke(w.org, cid, by=w.ada, reason="test")
    elif ending == "disable":
        r = await w.client.post(
            "/v1/admin/bots.disable",
            json={"name": bot},
            headers={"Authorization": f"Bearer {_operator(w)}"},
        )
        assert r.status_code == 200, r.text[:300]
    else:
        monkeypatch.setattr(settings, "auth_delegation_enabled", False)
    await revocation.refresh()
    r = await _search(w, token, w.ordinary)
    assert r.status_code == 401, r.text[:300]
    # A disable's cutoff may fall in the token's own second: the bot's row refuses it then.
    reasons = {
        "revoke": {"revoked"},
        "disable": {"revoked", "delegation_inactive"},
        "setting": {"delegation_inactive"},
    }
    assert r.json()["detail"]["reason"] in reasons[ending], r.text[:300]
    again = await _exchange(w, bot, key, grant)
    assert again.status_code in (400, 401) and "access_token" not in again.json(), again.text


async def test_another_bot_cannot_exchange_the_persons_refresh_grant(world: World) -> None:
    w = world
    bot, other = f"desk{uuid.uuid4().hex[:6]}x", f"desk{uuid.uuid4().hex[:6]}y"
    _, grant = await _tokens(w, bot, await _keyed_bot(w, bot))
    r = await _exchange(w, other, await _keyed_bot(w, other), grant)
    assert (r.status_code, r.json()["error"]) == (400, "invalid_grant"), r.text[:300]
    assert "access_token" not in r.json()

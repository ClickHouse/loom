"""A person's consent to a bot, set up on the stores a server uses for the delegation
integration tests: an org with two people who sign in with a password, two standard
namespaces and a restricted one, a bot registered with `delegation: consented` (`world`),
and the steps of the consent flow (`consent_link`, `signed_in`, `decide`). A module that
uses `world` defines the `served` fixture it runs on, at `ORIGIN`. `delegation_token`
mints the token a consent's exchange gives a bot, without the flow."""

from __future__ import annotations

import base64
import hashlib
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt as pyjwt
import pytest_asyncio

from server.auth import consent, machines
from tests.integration._resources import grant_rows, register_rows, unique_org

# The origin the in-process server answers under (its ASGI transport opens no socket),
# https so the sign-in's secure cookies are kept, and the issuer a key's assertion names.
ORIGIN = "https://loom.example.com"
RETURN = "https://helper.example.com/back"
# The PKCE verifier the bot redeems a code with, and the S256 challenge its links carry.
VERIFIER = "a-verifier"
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)
PASSWORD = f"pw-{uuid.uuid4().hex}"
FRONT_DOOR = "front-door-service"


@dataclass
class World:
    """An org with two people, ada and bob, who sign in with a password, each with a home
    namespace of their own (`homes`); an ordinary namespace `ordinary` ada holds a viewer
    grant on, another `unread` and a restricted one `restricted` neither holds a grant on;
    and the bot `bot`, registered with `delegation: consented` on all three. `keys` holds
    each bot's private key."""

    ch: Any
    client: httpx.AsyncClient
    mint: Any
    org: str
    ada: str
    bob: str
    ordinary: str
    unread: str
    restricted: str
    bot: str
    keys: dict[str, str] = field(default_factory=dict)
    homes: dict[str, str] = field(default_factory=dict)

    async def bot_token(self, bot: str = "") -> str:
        """The bot's own token, as the token endpoint mints it for a proof signed with the
        bot's key: namespace roles and no org role."""
        name = bot or self.bot
        form = {
            "grant_type": "client_credentials",
            "client_id": name,
            "client_assertion_type": machines.ASSERTION_TYPE,
            "client_assertion": key_proof(name, self.keys[name]),
        }
        r = await self.client.post("/oauth/token", data=form)
        assert r.status_code == 200, r.text[:400]
        return str(r.json()["access_token"])

    def session(self, person: str, org: str = "") -> str:
        """A person's own primary sign-in session, whose claim names their home namespace
        as a sign-in's does: what else they read, their grants decide."""
        return str(
            self.mint(
                org=org or self.org,
                namespaces=[self.homes.get(person, "-")],
                roles=["writer"],
                subject=person,
                is_service_account=False,
                session_id=f"s-{uuid.uuid4().hex[:8]}",
                first_party=True,
            )
        )


def key_proof(bot: str, key: str) -> str:
    """A proof of `bot`'s key, its PEM private `key`, for this server's token endpoint."""
    now = int(time.time())
    claims = {"iss": bot, "sub": bot, "aud": f"{ORIGIN}/oauth/token", "iat": now}
    claims |= {"exp": now + 60, "jti": uuid.uuid4().hex}
    return pyjwt.encode(claims, key, algorithm="ES256")


def stored_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


async def add_account(ch: Any, org: str, email: str) -> str:
    """A password account whose sign-in is `email`, with a home namespace of its own, which
    it returns."""
    from server.auth.passwords import hash_password_off_loop

    now = stored_now()
    home = f"home-{uuid.uuid4().hex[:6]}"
    row = {
        "org": org,
        "namespace": home,
        "owner_email": email,
        "contact_email": email,
        "password_hash": await hash_password_off_loop(PASSWORD),
        "description": "",
        "tags": [],
        "active": True,
        "visibility": "private",
        "created_at": now,
        "updated_at": now,
    }
    await register_rows(ch, [row])
    return home


async def add_grant(ch: Any, org: str, ns: str, subject: str, role: str) -> None:
    grant = {
        "org": org,
        "namespace": ns,
        "subject": subject,
        "role": role,
        "granted_at": stored_now(),
        "granted_by": "owner@example.com",
        "revoked_at": None,
        "version": 1,
        "status": "active",
    }
    await grant_rows(ch, [grant])


async def add_namespace(ch: Any, org: str, ns: str, *, classification: str) -> None:
    now = stored_now()
    row = {
        "org": org,
        "namespace": ns,
        "owner_email": "owner@example.com",
        "description": "",
        "active": True,
        "visibility": "private",
        "classification": classification,
        "created_at": now,
        "updated_at": now,
    }
    await register_rows(ch, [row])
    if classification == "restricted":  # its one grant its owner's
        await add_grant(ch, org, ns, "owner@example.com", "admin")


async def add_bot(w: World, name: str, *, delegation: str = "consented") -> None:
    operator = w.mint(
        org="*",
        namespaces=["*"],
        roles=["platform_admin"],
        subject="operator@example.com",
        is_service_account=False,
    )
    body: dict[str, Any] = {
        "name": name,
        "org": w.org,
        "namespace_roles": [f"{ns}=viewer" for ns in (w.ordinary, w.unread, w.restricted)],
        "generate_key": True,
    }
    if delegation:
        body |= {"delegation": delegation, "redirect_uris": [RETURN]}
    r = await w.client.post(
        "/v1/admin/bots.create", json=body, headers={"Authorization": f"Bearer {operator}"}
    )
    assert r.status_code == 200, r.text[:400]
    w.keys[name] = r.json()["private_key_pem"]


@pytest_asyncio.fixture
async def world(served: tuple[Any, httpx.AsyncClient], mint_test_token: Any) -> World:
    ch, client = served
    org, domain = unique_org("delegation"), f"{uuid.uuid4().hex[:8]}.example.com"
    tag = uuid.uuid4().hex[:6]
    w = World(
        ch=ch,
        client=client,
        mint=mint_test_token,
        org=org,
        ada=f"ada@{domain}",
        bob=f"bob@{domain}",
        ordinary=f"support-{tag}",
        unread=f"sales-{tag}",
        restricted=f"payroll-{tag}",
        bot=f"helper{tag}",  # a name ending in -<6 hex> is a service account's
    )
    for person in (w.ada, w.bob):
        w.homes[person] = await add_account(ch, org, person)
    await add_namespace(ch, org, w.ordinary, classification="standard")
    await add_namespace(ch, org, w.unread, classification="standard")
    await add_namespace(ch, org, w.restricted, classification="restricted")
    await add_grant(ch, org, w.ordinary, w.ada, "viewer")
    await add_bot(w, w.bot)
    return w


def delegation_token(org: str, person: str, bot: str, ns_roles: dict[str, str]) -> str:
    """A token that reads as `person` for bot `bot` under a new consent, with the claims
    the token exchange mints (`consent.token_claims`)."""
    from server.auth.jwt import mint_token

    since = int(time.time())
    claims = consent.token_claims(
        person, f"sa:{bot}", uuid.uuid4().hex, ns_roles, since=since, ttl=300
    )
    return mint_token(person, org, list(ns_roles), [], **claims)


async def call_op(
    w: World, bearer: str, op: str, body: dict[str, Any], **headers: str
) -> httpx.Response:
    return await w.client.post(
        f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}", **headers}
    )


def link_body(hint: str, client_state: str = "") -> dict[str, Any]:
    return {
        "platform_user_hint": hint,
        "return_url": RETURN,
        "client_state": client_state,
        "code_challenge": CHALLENGE,
    }


async def consent_link(w: World, *, hint: str = "", client_state: str = "") -> str:
    """The state of a consent link the bot asks for, for `hint` (ada by default)."""
    r = await call_op(
        w, await w.bot_token(), "delegation.consent_link", link_body(hint or w.ada, client_state)
    )
    assert r.status_code == 200, r.text[:400]
    url = urlsplit(r.json()["url"])
    assert url.path == consent.PAGE_PATH, r.json()
    return str(parse_qs(url.query)["state"][0])


async def signed_in(w: World, state: str, email: str) -> httpx.Response:
    """The page the link opens once `email` signs in with the password form, to the org the
    link names."""
    form = await w.client.get(consent.PAGE_PATH, params={"state": state})
    assert form.status_code == 200 and 'name="password"' in form.text, form.text[:400]
    return await w.client.post(
        consent.PAGE_PATH, data={"state": state, "identifier": email, "password": PASSWORD}
    )


def ticket_of(page: httpx.Response) -> str:
    found = re.search(r'name="ticket" value="([^"]+)"', page.text)
    assert page.status_code == 200 and found, page.text[:600]
    return found.group(1)


async def decide(w: World, page: httpx.Response, decision: str) -> httpx.Response:
    return await w.client.post(
        f"{consent.PAGE_PATH}/decide", data={"ticket": ticket_of(page), "decision": decision}
    )


def returned_query(location: str) -> dict[str, list[str]]:
    assert location.startswith(f"{RETURN}?"), location
    return parse_qs(urlsplit(location).query)

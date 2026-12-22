"""A person lets a bot read Loom as them, on the stores a server uses, through the real
routes in this process: the bot asks `delegation.consent_link` for a link, the person signs
in with a password on the page it opens, sees the bot's namespaces they read themself,
and approves (one consent row) or denies (no row); `delegation.grant` approves from the
person's own session. Another person, a person of another org, a spent or stale link, the
bot itself and a trusted caller acting for the person are refused and record nothing. On
MCP the op is hidden, and the refusal names where the person approves instead."""

from __future__ import annotations

import base64
import hashlib
import re
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt as pyjwt
import pytest
import pytest_asyncio

from server.auth import consent, machines
from server.core.ch import sequential_reads, set_query_tag
from tests.integration import _in_process
from tests.integration._resources import grant_rows, register_rows, unique_org

pytestmark = pytest.mark.asyncio

BASE = "https://loom.example.com"
RETURN = "https://helper.example.com/back"
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(b"a-verifier").digest()).rstrip(b"=").decode()
PASSWORD = f"pw-{uuid.uuid4().hex}"
FRONT_DOOR = "front-door-service"


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    """The store client and the real operations, admin routes, sign-in pages and token
    endpoint on a server at `BASE` that requires a token, signs people in with a password
    and has delegation on."""
    from fastapi import FastAPI

    from server.auth import oauth, revocation
    from server.auth.context import set_current_auth
    from server.identity.app.admin_account_routes import router as admin_router
    from server.settings import settings
    from server.transport import http as http_transport

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "public_base_url", BASE)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(settings, "trusted_callers", FRONT_DOOR)
    set_query_tag("test.delegation_consent")
    async with _in_process.stores() as ch:
        await revocation.refresh()
        app = FastAPI()
        app.include_router(http_transport.build_router())
        app.include_router(admin_router)
        oauth.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE, timeout=60.0) as client:
            yield ch, client
    set_current_auth(None)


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
        name, now = bot or self.bot, int(time.time())
        proof = {"iss": name, "sub": name, "aud": f"{BASE}/oauth/token", "iat": now}
        proof |= {"exp": now + 120, "jti": uuid.uuid4().hex}
        form = {
            "grant_type": "client_credentials",
            "client_id": name,
            "client_assertion_type": machines.ASSERTION_TYPE,
            "client_assertion": pyjwt.encode(proof, self.keys[name], algorithm="ES256"),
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


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


async def _account(ch: Any, org: str, email: str) -> str:
    """A password account whose sign-in is `email`, with a home namespace of its own, which
    it returns."""
    from server.auth.passwords import hash_password_off_loop

    now = _now()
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


async def _grant(ch: Any, org: str, ns: str, subject: str, role: str) -> None:
    now = _now()
    grant = {
        "org": org,
        "namespace": ns,
        "subject": subject,
        "role": role,
        "granted_at": now,
        "granted_by": "owner@example.com",
        "revoked_at": None,
        "version": 1,
        "status": "active",
    }
    await grant_rows(ch, [grant])


async def _namespace(ch: Any, org: str, ns: str, *, classification: str) -> None:
    now = _now()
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
        await _grant(ch, org, ns, "owner@example.com", "admin")


async def _bot(w: World, name: str, *, delegation: str = "consented") -> None:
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
        w.homes[person] = await _account(ch, org, person)
    await _namespace(ch, org, w.ordinary, classification="standard")
    await _namespace(ch, org, w.unread, classification="standard")
    await _namespace(ch, org, w.restricted, classification="restricted")
    await _grant(ch, org, w.ordinary, w.ada, "viewer")
    await _bot(w, w.bot)
    return w


async def _op(
    w: World, bearer: str, op: str, body: dict[str, Any], **headers: str
) -> httpx.Response:
    return await w.client.post(
        f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}", **headers}
    )


def _link_body(hint: str, client_state: str = "") -> dict[str, Any]:
    return {
        "platform_user_hint": hint,
        "return_url": RETURN,
        "client_state": client_state,
        "code_challenge": CHALLENGE,
    }


async def _link(w: World, *, hint: str = "", client_state: str = "") -> str:
    """The state of a consent link the bot asks for, for `hint` (ada by default)."""
    r = await _op(
        w, await w.bot_token(), "delegation.consent_link", _link_body(hint or w.ada, client_state)
    )
    assert r.status_code == 200, r.text[:400]
    url = urlsplit(r.json()["url"])
    assert url.path == consent.PAGE_PATH, r.json()
    return str(parse_qs(url.query)["state"][0])


async def _signed_in(w: World, state: str, email: str) -> httpx.Response:
    """The page the link opens once `email` signs in with the password form, to the org the
    link names."""
    form = await w.client.get(consent.PAGE_PATH, params={"state": state})
    assert form.status_code == 200 and 'name="password"' in form.text, form.text[:400]
    return await w.client.post(
        consent.PAGE_PATH, data={"state": state, "identifier": email, "password": PASSWORD}
    )


def _ticket(page: httpx.Response) -> str:
    found = re.search(r'name="ticket" value="([^"]+)"', page.text)
    assert page.status_code == 200 and found, page.text[:600]
    return found.group(1)


async def _decide(w: World, page: httpx.Response, decision: str) -> httpx.Response:
    return await w.client.post(
        f"{consent.PAGE_PATH}/decide", data={"ticket": _ticket(page), "decision": decision}
    )


async def _rows(w: World, bot: str = "") -> list[dict[str, Any]]:
    """Every stored version of the bot's consents in the org, oldest first."""
    with sequential_reads():
        rows = await w.ch.query_all(
            "SELECT consent_id, person_id, ns_roles, audiences, revoked, version"
            " FROM loom.delegation_consents"
            " WHERE org = {org:String} AND bot_id = {bot:String} ORDER BY version",
            params={"org": w.org, "bot": bot or w.bot},
        )
    return [dict(r) for r in rows]


def _query(location: str) -> dict[str, list[str]]:
    assert location.startswith(f"{RETURN}?"), location
    return parse_qs(urlsplit(location).query)


async def test_a_person_approves_on_the_page_and_one_consent_is_recorded(world: World) -> None:
    """Deny records nothing and sends `access_denied` with the bot's state; the page names
    the bot, the namespace ada holds a grant on alone, the audiences and the expiry; Approve
    records one consent on exactly what the page showed and sends a code with the bot's
    state."""
    from server.settings import settings

    w = world
    page = await _signed_in(w, await _link(w, client_state="cs-0"), w.ada)
    denied = await _decide(w, page, "deny")
    assert denied.status_code == 303, denied.text[:400]
    assert _query(denied.headers["location"]) == {"error": ["access_denied"], "state": ["cs-0"]}
    assert await _rows(w) == []

    page = await _signed_in(w, await _link(w, client_state="cs-1"), w.ada)
    assert page.status_code == 200, page.text[:600]
    days = settings.auth_delegation_max_days
    until = (datetime.now(UTC) + timedelta(days=days)).strftime("%Y-%m-%d")
    for shown in (w.bot, w.ordinary, "Audiences: only you", f"Until: {until}", w.ada):
        assert shown in page.text, (shown, page.text[:1200])
    # The namespaces ada holds no grant on are named nowhere, nor counted: the restricted
    # one, and the ordinary one an org-wide view of the org would show.
    assert w.restricted not in page.text and w.unread not in page.text
    assert page.text.count("<tr><td>") == 1, page.text[:1200]

    approved = await _decide(w, page, "approve")
    assert approved.status_code == 303, approved.text[:400]
    back = _query(approved.headers["location"])
    assert back["state"] == ["cs-1"] and back["code"][0], back
    rows = await _rows(w)
    assert len(rows) == 1, rows
    roles = [tuple(pair) for pair in rows[0]["ns_roles"]]
    assert (rows[0]["person_id"], roles) == (w.ada, [(w.ordinary, "viewer")])
    assert (list(rows[0]["audiences"]), rows[0]["revoked"]) == ([], 0)


async def test_another_person_opening_the_link_is_refused_and_nothing_is_recorded(
    world: World,
) -> None:
    """Bob signing in with ada's link gets the refusal page, which names none of the bot's
    namespaces and records no consent."""
    w = world
    bob = await _signed_in(w, await _link(w), w.bob)
    assert bob.status_code == 403 and "This link is for someone else" in bob.text, bob.text
    assert 'name="ticket"' not in bob.text and w.ordinary not in bob.text
    assert await _rows(w) == []


async def test_consent_link_answers_only_a_consented_bot_for_a_registered_return_url(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    w = world
    person = await _op(w, w.session(w.ada), "delegation.consent_link", _link_body(w.ada))
    assert person.status_code == 403, person.text[:400]
    assert person.json()["detail"]["code"] == "AUTH_INSUFFICIENT"

    elsewhere = {**_link_body(w.ada), "return_url": "https://elsewhere.example.com/back"}
    unregistered = await _op(w, await w.bot_token(), "delegation.consent_link", elsewhere)
    assert unregistered.status_code == 422, unregistered.text[:400]

    plain = f"plain{uuid.uuid4().hex[:6]}"
    await _bot(w, plain, delegation="")
    plain_token = await w.bot_token(plain)
    refused = await _op(w, plain_token, "delegation.consent_link", _link_body(w.ada))
    assert refused.status_code == 403, refused.text[:400]
    assert refused.json()["detail"]["reason"] == "delegation_not_registered"

    monkeypatch.setattr(settings, "auth_delegation_enabled", False)
    off = await _op(w, await w.bot_token(), "delegation.consent_link", _link_body(w.ada))
    assert off.status_code == 403, off.text[:400]
    assert off.json()["detail"]["reason"] == "delegation_disabled"


async def test_delegation_grant_approves_once_from_the_persons_own_session(
    world: World,
) -> None:
    """The person's session approves what the page would show, the namespace the person
    holds a grant on alone; the same link again is spent, a stale one expired, and neither the bot nor a
    trusted caller acting for the person approves. Only the one approval writes a row."""
    w = world
    state = await _link(w, client_state="cs-2")
    for refused in (
        await _op(w, await w.bot_token(), "delegation.grant", {"state": state}),
        await _op(
            w,
            w.mint(org=w.org, namespaces=["*"], roles=["writer"], subject=FRONT_DOOR),
            "delegation.grant",
            {"state": state},
            **{"X-Loom-On-Behalf-Of": w.ada},
        ),
    ):
        assert refused.status_code == 403, refused.text[:400]
    assert await _rows(w) == []

    session = w.session(w.ada)
    r = await _op(w, session, "delegation.grant", {"state": state})
    assert r.status_code == 200, r.text[:400]
    answer = r.json()
    assert answer["namespaces"] == [w.ordinary], answer
    back = _query(answer["redirect_url"])
    assert back["state"] == ["cs-2"] and back["code"][0], back
    rows = await _rows(w)
    assert [(row["consent_id"], [pair[0] for pair in row["ns_roles"]]) for row in rows] == [
        (answer["consent_id"], [w.ordinary])
    ]

    again = await _op(w, session, "delegation.grant", {"state": state})
    assert again.status_code == 409, again.text[:400]
    assert again.json()["detail"]["code"] == "PRECONDITION_FAILED"
    assert again.json()["detail"]["reason"] == "link_spent"

    stale, _ = consent.link(
        w.org,
        w.bot,
        hint=w.ada,
        return_url=RETURN,
        client_state="",
        code_challenge=CHALLENGE,
        now=datetime.now(UTC) - timedelta(hours=2),
    )
    expired = await _op(w, session, "delegation.grant", {"state": stale})
    assert expired.status_code == 409, expired.text[:400]
    assert expired.json()["detail"]["reason"] == "link_expired"
    assert len(await _rows(w)) == 1


async def test_delegation_grant_out_of_reach_answers_as_missing(world: World) -> None:
    """Bob approving ada's link is answered as a link made for nobody of the org is, and a
    person of another org as for a link of an org nobody uses; nothing is recorded. Ada's
    own session approves the same link."""
    w = world
    state = await _link(w)
    nobody = await _link(w, hint=f"nobody-{uuid.uuid4().hex[:6]}@example.com")
    bob = w.session(w.bob)
    theirs = await _op(w, bob, "delegation.grant", {"state": state})
    absent = await _op(w, bob, "delegation.grant", {"state": nobody})
    assert theirs.status_code == absent.status_code == 403, theirs.text[:400]
    assert theirs.json()["detail"] == absent.json()["detail"]

    other, unused = unique_org("delegation-other"), unique_org("delegation-nobody")
    elsewhere = w.session(w.ada, org=other)
    unused_link, _ = consent.link(
        unused,
        w.bot,
        hint=w.ada,
        return_url=RETURN,
        client_state="",
        code_challenge=CHALLENGE,
        now=datetime.now(UTC),
    )
    theirs = await _op(w, elsewhere, "delegation.grant", {"state": state})
    absent = await _op(w, elsewhere, "delegation.grant", {"state": unused_link})
    assert theirs.status_code == absent.status_code == 403, theirs.text[:400]
    assert theirs.json()["detail"] == absent.json()["detail"]
    assert await _rows(w) == []

    own = await _op(w, w.session(w.ada), "delegation.grant", {"state": state})
    assert own.status_code == 200 and own.json()["namespaces"] == [w.ordinary], own.text[:400]


async def test_on_mcp_delegation_grant_is_hidden_and_says_where_the_person_approves(
    control_plane_url: str, mint_test_token: Any
) -> None:
    from server.transport.mcp_op import _TELL_THE_USER, PERSON_DECISION, hidden_refusal

    org = unique_org("delegation-mcp")
    token = mint_test_token(
        org=org,
        namespaces=["*"],
        roles=["writer"],
        subject="ada@example.com",
        is_service_account=False,
        session_id="s-1",
        first_party=True,
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "Mcp-Session-Id": uuid.uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }

    async def mcp(client: httpx.AsyncClient, method: str, params: dict[str, Any]) -> Any:
        r = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers=headers,
        )
        assert r.status_code == 200, r.text[:400]
        return r.json()["result"]

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:
        listed = await mcp(client, "tools/list", {})
        assert "loom_delegation_grant" not in {t["name"] for t in listed["tools"]}
        refused = await mcp(
            client,
            "tools/call",
            {
                "name": "loom_op",
                "arguments": {"op": "delegation.grant", "arguments": {"state": "a-link"}},
            },
        )
    assert refused.get("isError") is True, refused
    body = refused["structuredContent"]
    expected = hidden_refusal("delegation.grant", None)
    assert expected is not None and body["code"] == "OP_NOT_ON_MCP", body
    assert body["instead"] == expected["instead"], body
    assert body["instead"].startswith(f"{PERSON_DECISION}: "), body
    assert body["instead"].endswith(f". {_TELL_THE_USER}"), body

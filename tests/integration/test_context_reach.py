"""What a bot's search reads, on the stores a server uses, through the real HTTP routes and
the MCP endpoint in this process: the bot's roles name two namespaces, each holding one
document the search finds, and ada holds a grant on the first alone. The bot's default
search, as `search.query` and as `loom_search` on `?toolset=context`, reads both. With
ada's delegation it reads the first alone, and names and counts nothing of the second.
With `namespaces` it reads only those, and counts a name it cannot read as it counts one
that does not exist."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.core.ch import set_query_tag
from tests.integration import _in_process
from tests.integration.test_delegation_consent import RETURN, World, _namespace, _op
from tests.integration.test_delegation_consent import world as world
from tests.integration.test_delegation_tokens import (
    FRONT_DOOR,
    ISSUER,
    _grant_ada,
    _operator,
    _tokens,
)

pytestmark = pytest.mark.asyncio

# What both documents are embedded as, and what every search here asks.
TEXT = "the on-call rota for the acme storefront"


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    """The delegation tests' server, with the MCP endpoint beside the HTTP routes. This
    process sends no heartbeat, so every fleet gate reads the fleet as current."""
    from fastapi import FastAPI

    from server.auth import machines, oauth, revocation, routes
    from server.auth.context import set_current_auth
    from server.core.request_tail import RequestTailMiddleware
    from server.identity.app.admin_account_routes import router as admin_router
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport import mcp as mcp_transport

    async def current(*_: Any) -> bool:
        return True

    for gate in ("fleet_at", "fleet_at_cached", "fleet_state"):
        monkeypatch.setattr(machines, gate, current)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    monkeypatch.setattr(settings, "oauth_issuer", ISSUER)
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(settings, "trusted_callers", FRONT_DOOR)
    set_query_tag("test.context_reach")
    async with _in_process.stores() as ch:
        await revocation.refresh()
        app = FastAPI()
        app.include_router(http_transport.build_router())
        app.include_router(admin_router)
        routes.attach(app)
        oauth.attach(app)
        mcp_transport.attach(app)
        app.add_middleware(RequestTailMiddleware)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=ISSUER, timeout=60.0) as client:
            yield ch, client
    set_current_auth(None)


@dataclass(frozen=True)
class Reach:
    second: str  # the namespace ada holds no grant on
    own: str  # the bot's own token
    delegated: str  # the bot's token for ada
    uris: dict[str, str]  # the document of each namespace


async def _reach(w: World) -> Reach:
    from tests.integration._mirrored_copy import document

    second = f"desk-{uuid.uuid4().hex[:6]}"
    await _namespace(w.ch, w.org, second, classification="standard")
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    body = {
        "name": bot,
        "org": w.org,
        "namespace_roles": [f"{w.ordinary}=viewer", f"{second}=viewer"],
        "generate_key": True,
        "delegation": "consented",
        "redirect_uris": [RETURN],
    }
    r = await _op(w, _operator(w), "admin/bots.create", body)
    assert r.status_code == 200, r.text[:400]
    await _grant_ada(w, w.ordinary)
    delegated, _ = await _tokens(w, bot, str(r.json()["private_key_pem"]).encode())
    own = w.mint(org=w.org, namespaces=[w.ordinary, second], roles=["viewer"], subject=f"sa:{bot}")
    uris = {w.ordinary: "kb://rota-first.md", second: "kb://rota-second.md"}
    for i, (ns, uri) in enumerate(uris.items()):
        await document(w.org, ns, uri, f"{TEXT}, desk {i}", title="Rota", embed=TEXT)
    return Reach(second=second, own=str(own), delegated=delegated, uris=uris)


async def _search(w: World, token: str, **extra: Any) -> httpx.Response:
    body = {
        "org": w.org,
        "namespace": w.ordinary,
        "query": TEXT,
        "sections": ["knowledge"],
        "search_mode": "semantic",
        "min_similarity": 0,
        "coverage": "full",
        **extra,
    }
    r = await _op(w, token, "search.query", body)
    assert r.status_code == 200, r.text[:400]
    return r


def _served(r: httpx.Response) -> set[str]:
    return {h["source_uri"] for h in (r.json().get("knowledge") or {}).get("results") or []}


async def _loom_search(w: World, token: str) -> str:
    """The `loom_search` answer on `?toolset=context`, as its JSON text."""
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_search", "arguments": {"namespace": w.ordinary, "query": TEXT}},
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "Mcp-Session-Id": uuid.uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }
    r = await w.client.post("/mcp?toolset=context", json=body, headers=headers)
    assert r.status_code == 200 and r.json()["result"]["isError"] is False, r.text[:400]
    return json.dumps(r.json()["result"])


async def test_a_bots_default_search_reads_every_namespace_its_roles_name(
    world: World,
) -> None:
    w = world
    reach = await _reach(w)
    assert _served(await _search(w, reach.own)) == set(reach.uris.values())
    answer = await _loom_search(w, reach.own)
    assert all(uri in answer for uri in reach.uris.values()), answer[:600]


async def test_a_delegated_search_reads_only_what_the_person_also_reads(world: World) -> None:
    w = world
    reach = await _reach(w)
    r = await _search(w, reach.delegated)
    assert _served(r) == {reach.uris[w.ordinary]}
    assert reach.second not in r.text and reach.uris[reach.second] not in r.text
    assert r.json()["namespaces_unread_count"] == 0
    answer = await _loom_search(w, reach.delegated)
    assert reach.uris[w.ordinary] in answer, answer[:600]
    assert reach.second not in answer and reach.uris[reach.second] not in answer


async def test_a_named_set_reads_only_its_names_and_counts_an_unreadable_one_as_missing(
    world: World,
) -> None:
    w = world
    reach = await _reach(w)
    first = await _search(w, reach.own, namespaces=[w.ordinary])
    assert _served(first) == {reach.uris[w.ordinary]}
    assert first.json()["namespaces_unread_count"] == 0

    def answer(r: httpx.Response) -> dict[str, Any]:
        assert reach.second not in r.text and reach.uris[reach.second] not in r.text
        out = dict(r.json())
        assert out["namespaces_unread_count"] == 1
        for leg in out["coverage"]["legs"]:
            leg.pop("ms", None)
        return out

    named = await _search(w, reach.delegated, namespaces=[w.ordinary, reach.second])
    assert _served(named) == {reach.uris[w.ordinary]}
    missing = f"nope-{uuid.uuid4().hex[:6]}"
    gone = await _search(w, reach.delegated, namespaces=[w.ordinary, missing])
    assert answer(named) == answer(gone)

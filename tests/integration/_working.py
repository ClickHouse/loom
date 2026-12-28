"""A bot's working namespace, set up on the stores a server uses for the working-namespace
integration tests: the server they run on (`served`), an org where ada holds two of three
namespaces and two consented bots hold roles on all three (`world`), and the steps a test
takes there (`World`, `group`, `person`, `note`)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.core import instances
from server.core.ch import set_query_tag
from tests.integration import _in_process
from tests.integration._delegation import (
    ORIGIN,
    RETURN,
    add_account,
    add_grant,
    add_namespace,
    approved_code,
    exchange,
    redeem,
    stored_now,
)
from tests.integration._resources import register_rows, unique_org
from tests.integration.label_world import boot_label_loader

OWNER = "owner@example.com"  # the owner `add_namespace` registers each namespace under


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    """The real operations over HTTP and MCP, the admin routes and the sign-in pages, on a
    server that requires a token, signs people in with a password, has delegation on and
    applies default labels; every replica runs this build."""
    from server.auth import oauth, revocation
    from server.auth.context import set_current_auth
    from server.identity.app.admin_account_routes import router as admin_router
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport import mcp as mcp_transport
    from server.transport.request_scope import HTTPApplication

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    monkeypatch.setattr(settings, "oauth_issuer", ORIGIN)
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(instances, "fleet_state", every_replica_current)
    boot_label_loader(monkeypatch)
    instances._fleet.clear()
    set_query_tag("test.working_namespace")
    async with _in_process.stores() as ch:
        await revocation.refresh()
        app = HTTPApplication()
        http_transport.attach(app)
        mcp_transport.attach(app)
        app.include_router(admin_router)
        oauth.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=ORIGIN, timeout=60.0) as client:
            yield ch, client
    instances._fleet.clear()
    set_current_auth(None)


@dataclass
class World:
    """An org where ada signs in with a password and bob and carol, persons of it, are
    audiences; `w`, the working namespace, `k`, its default label, and `r`, three standard
    namespaces; ada holds `k` (writer) and `r` (viewer), bob holds `r`, carol holds `k`
    (viewer); bots x and y, consented,
    viewer on `k` and `r` and writer on `w`, each with its key and the refresh grant of
    ada's consent. `bot` is the bot whose link the consent helpers ask for."""

    ch: Any
    client: httpx.AsyncClient
    mint: Any
    org: str
    ada: str
    bob: str
    carol: str
    w: str
    k: str
    r: str
    x: str
    y: str
    keys: dict[str, bytes] = field(default_factory=dict)
    grants: dict[str, str] = field(default_factory=dict)
    bot: str = ""

    async def bot_token(self, bot: str = "", role: str = "viewer") -> str:
        """Bot `bot`'s own token, claiming `w`, `k` and `r` at `role`."""
        return str(
            self.mint(
                org=self.org,
                namespaces=[self.w, self.k, self.r],
                roles=[role],
                subject=f"sa:{bot or self.bot}",
            )
        )

    def admin(self) -> str:
        """An org admin's token."""
        return str(
            self.mint(
                org=self.org,
                namespaces=["*"],
                roles=["org_admin", "admin"],
                subject="ops@example.com",
                is_service_account=False,
            )
        )

    def own(self, person: str, *namespaces: str) -> str:
        """A person's own sign-in token, claiming `namespaces`, as a sign-in claims the
        namespaces the person holds."""
        return str(
            self.mint(
                org=self.org,
                namespaces=list(namespaces),
                roles=["writer"],
                subject=person,
                is_service_account=False,
            )
        )

    async def op(self, token: str, op: str, body: dict[str, Any], **headers: str) -> Any:
        sent = {"Authorization": f"Bearer {token}", **headers}
        return await self.client.post(f"/v1/{op}", json={"org": self.org, **body}, headers=sent)

    async def ok(self, token: str, op: str, body: dict[str, Any], **headers: str) -> Any:
        r = await self.op(token, op, body, **headers)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return r.json()

    async def mcp_result(self, token: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """The `result` of an MCP `tools/call` of `tool`, an error or not."""
        params = {"name": tool, "arguments": arguments}
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        headers = {
            "Authorization": f"Bearer {token}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
        }
        r = await self.client.post("/mcp", json=rpc, headers=headers)
        assert r.status_code == 200, r.text[:400]
        return dict(r.json()["result"])

    async def mcp(self, token: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """The structured answer of an MCP `tools/call` of `tool`, which is no error."""
        result = await self.mcp_result(token, tool, arguments)
        assert result.get("isError") is not True, result
        return dict(result["structuredContent"])

    async def label(self, **settings: Any) -> dict[str, Any]:
        """Set `w`'s label settings as the org admin: the dry run, then its confirm; the
        dry run's `label_preview`."""
        body = {"namespace": self.w, "owner_email": OWNER, **settings}
        admin = self.admin()
        preview = (await self.ok(admin, "namespace.register", {**body, "dry_run": True}))[
            "label_preview"
        ]
        await self.ok(
            admin, "namespace.register", {**body, "preview_sha256": preview["preview_sha256"]}
        )
        return dict(preview)

    async def approve(self, bot: str) -> None:
        """Ada approves bot `bot` on the page; it redeems the code for its refresh grant."""
        r = await redeem(self, bot, self.keys[bot], await approved_code(self, bot))
        assert r.status_code == 200, r.text[:400]
        self.grants[bot] = str(r.json()["refresh_token"])

    async def delegated(self, bot: str) -> str:
        """Bot `bot`'s next access token, exchanged from its refresh grant."""
        r = await exchange(self, bot, self.keys[bot], self.grants[bot])
        assert r.status_code == 200, r.text[:400]
        self.grants[bot] = str(r.json().get("refresh_token") or self.grants[bot])
        return str(r.json()["access_token"])


async def _bot(w: World, name: str) -> bytes:
    """Register bot `name`, consented, viewer on `k` and `r` and writer on `w`; its key."""
    operator = w.mint(
        org="*",
        namespaces=["*"],
        roles=["platform_admin"],
        subject="operator@example.com",
        is_service_account=False,
    )
    body = {
        "name": name,
        "org": w.org,
        "namespace_roles": [f"{w.w}=writer", f"{w.k}=viewer", f"{w.r}=viewer"],
        "generate_key": True,
        "delegation": "consented",
        "redirect_uris": [RETURN],
    }
    r = await w.client.post(
        "/v1/admin/bots.create", json=body, headers={"Authorization": f"Bearer {operator}"}
    )
    assert r.status_code == 200, r.text[:400]
    return str(r.json()["private_key_pem"]).encode()


@pytest_asyncio.fixture
async def world(served: tuple[Any, httpx.AsyncClient], mint_test_token: Any) -> World:
    ch, client = served
    org, domain = unique_org("working"), f"{uuid.uuid4().hex[:8]}.example.com"
    tag = uuid.uuid4().hex[:6]
    w = World(
        ch=ch,
        client=client,
        mint=mint_test_token,
        org=org,
        ada=f"ada@{domain}",
        bob=f"bob-{tag}",
        carol=f"carol-{tag}",
        w=f"desk-{tag}",
        k=f"team-{tag}",
        r=f"ref-{tag}",
        # A name ending in -<6 hex> is a service account's.
        x=f"helper{tag}",
        y=f"other{tag}",
    )
    await add_account(ch, org, w.ada)
    await person(ch, org, w.bob)
    await person(ch, org, w.carol)
    for ns in (w.k, w.r):
        await add_namespace(ch, org, ns, classification="standard")
    at = stored_now()
    await _working_namespace(ch, org, w.w, active=True, at=at)
    await add_grant(ch, org, w.k, w.ada, "writer")
    await add_grant(ch, org, w.r, w.ada, "viewer")
    await add_grant(ch, org, w.r, w.bob, "viewer")
    await add_grant(ch, org, w.k, w.carol, "viewer")
    for bot in (w.x, w.y):
        w.keys[bot] = await _bot(w, bot)
    # `w` is inactive while ada approves: a bot's role on an inactive namespace is not
    # offered, so her consents leave it out.
    await _working_namespace(ch, org, w.w, active=False, at=at + timedelta(seconds=1))
    for bot in (w.x, w.y):
        await w.approve(bot)
    await _working_namespace(ch, org, w.w, active=True, at=at + timedelta(seconds=2))
    return w


async def group(w: World, *members: str) -> str:
    """A group of the world's org with `members`, so `group:<id>` names an audience; its
    id."""
    from server.core import pg, pg_groups
    from server.identity.app.scim_groups import group_row

    gid = f"team{uuid.uuid4().hex[:6]}"
    row = group_row(w.org, gid, display_name=gid, external_id="", members=list(members))
    if pg.enabled():
        await pg_groups.write_group(row)
    else:
        insert = {"async_insert": 0, "wait_for_async_insert": 1}
        await w.ch.insert("loom.principal_groups", [row], settings=insert)
    return gid


async def person(ch: Any, org: str, handle: str) -> None:
    """An account whose handle is `handle`, with a verified email, so `user:<handle>` names
    a person of the org as an audience."""
    now = stored_now()
    row: dict[str, Any] = {"org": org, "namespace": f"home-{handle}", "owner_email": handle}
    row |= {"contact_email": f"{handle}@example.com", "password_hash": "", "active": True}
    row |= {"description": "", "visibility": "private", "created_at": now, "updated_at": now}
    await register_rows(ch, [row])


async def _working_namespace(ch: Any, org: str, ns: str, *, active: bool, at: datetime) -> None:
    row: dict[str, Any] = {"org": org, "namespace": ns, "owner_email": OWNER, "description": ""}
    row |= {"active": active, "visibility": "private", "classification": "standard"}
    await register_rows(ch, [{**row, "created_at": at, "updated_at": at}])


def note(w: World, key: str = "plan") -> dict[str, Any]:
    return {"namespace": w.w, "agent": "desk", "memory_key": key}

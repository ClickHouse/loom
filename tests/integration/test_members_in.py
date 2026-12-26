"""A bot registered with audience groups asks `identity.members_in` whether everyone in a
list is a member of the one it names, on the stores a server uses, through the real routes
in this process, with a token shaped as the bot exchange mints one. The answer is one
boolean and how many persons named no identity, not who is in or out, and the call's one
ledger row is the bot's own. A bot that may also read as people with their consent checks
with its own token alike. A group the bot is not registered for answers as a group nobody
created, and a bot with no groups and a person's token get that same refusal. Past the
bot's per-minute budget the check is told to wait."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.core.ch import get_client, set_query_tag
from tests.integration import _in_process
from tests.integration._resources import register_rows, unique_org

pytestmark = pytest.mark.asyncio

OP = "identity.members_in"
# Where a person who answers a consenting bot's link is sent back.
RETURN = "https://helper.example.com/back"


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """The real operations and admin routes on a server that requires a token."""
    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.identity.app.admin_account_routes import router as admin_router
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport.request_scope import HTTPApplication

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    set_query_tag("test.members_in")
    async with _in_process.stores():
        await revocation.refresh()
        app = HTTPApplication()
        app.include_router(http_transport.build_router())
        app.include_router(admin_router)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=60.0
        ) as client:
            yield client
    set_current_auth(None)


@dataclass
class World:
    """An org with three people who sign in by single sign-on: ada and bob in the group
    `eng`, cy in `sales`; a namespace `support`; and the bot `bot`, registered with the
    audience group `eng` alone."""

    client: httpx.AsyncClient
    mint: Any
    org: str
    tag: str
    ada: str
    bob: str
    cy: str
    support: str
    bot: str

    @property
    def eng(self) -> str:
        return f"group:eng{self.tag}"

    @property
    def sales(self) -> str:
        return f"group:sales{self.tag}"

    def bot_token(self, bot: str = "", org: str = "", namespace: str = "") -> str:
        """A token as the bot exchange mints one for a bot registered `<namespace>=viewer`:
        its namespace roles and no other, which the gate must admit with no namespace named."""
        from server.auth.jwt import mint_token

        namespace = namespace or self.support
        return mint_token(
            subject=f"sa:{bot or self.bot}",
            org=org or self.org,
            namespaces=[namespace],
            roles=[],
            ns_roles={namespace: "viewer"},
            ttl_seconds=600,
            is_service_account=True,
        )

    def person_token(self, person: str) -> str:
        return str(
            self.mint(
                org=self.org,
                namespaces=["*"],
                roles=["writer"],
                subject=person,
                is_service_account=False,
            )
        )

    async def ask(
        self, bearer: str, group: str, persons: list[str], **extra: str
    ) -> httpx.Response:
        return await self.client.post(
            f"/v1/{OP}",
            json={"group": group, "persons": persons, **extra},
            headers={"Authorization": f"Bearer {bearer}"},
        )


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


def _user(email: str) -> str:
    """The provisioned user id an email's account signs in as."""
    return "user:" + email.split("@")[0].replace(".", "")


async def _account(org: str, email: str) -> None:
    """A single sign-on account: its handle the user id, its verified email `email`."""
    now = _now()
    row = {
        "org": org,
        "namespace": f"home-{uuid.uuid4().hex[:6]}",
        "owner_email": _user(email),
        "contact_email": email,
        "password_hash": "",
        "description": "",
        "tags": [],
        "active": True,
        "visibility": "private",
        "created_at": now,
        "updated_at": now,
    }
    await register_rows(get_client(), [row])


async def _namespace(org: str, ns: str) -> None:
    now = _now()
    row = {
        "org": org,
        "namespace": ns,
        "owner_email": "owner@example.com",
        "description": "",
        "active": True,
        "visibility": "private",
        "created_at": now,
        "updated_at": now,
    }
    await register_rows(get_client(), [row])


async def _group(org: str, group: str, members: list[str]) -> None:
    from server.identity.app import scim_groups

    row = scim_groups.group_row(
        org,
        group.removeprefix("group:"),
        display_name=group,
        external_id="",
        members=[_user(m) for m in members],
    )
    await scim_groups._write(row, event="scim.group.create", actor="scim")


async def _bot(
    w: World, name: str, org: str, namespace: str, groups: list[str], *, delegation: str = ""
) -> None:
    operator = w.mint(
        org="*",
        namespaces=["*"],
        roles=["platform_admin"],
        subject="operator@example.com",
        is_service_account=False,
    )
    body: dict[str, Any] = {
        "name": name,
        "org": org,
        "namespace_roles": [f"{namespace}=viewer"],
        "generate_key": True,
        "audience_groups": groups,
    }
    if delegation:
        body |= {"delegation": delegation, "redirect_uris": [RETURN]}
    r = await w.client.post(
        "/v1/admin/bots.create", json=body, headers={"Authorization": f"Bearer {operator}"}
    )
    assert r.status_code == 200, r.text[:400]


@pytest_asyncio.fixture
async def world(served: httpx.AsyncClient, mint_test_token: Any) -> World:
    org, domain = unique_org("members-in"), f"{uuid.uuid4().hex[:8]}.example.com"
    tag = uuid.uuid4().hex[:6]
    w = World(
        client=served,
        mint=mint_test_token,
        org=org,
        tag=tag,
        ada=f"ada@{domain}",
        bob=f"bob@{domain}",
        cy=f"cy@{domain}",
        support=f"support-{tag}",
        bot=f"chat{tag}",  # a name ending in -<6 hex> is a service account's
    )
    for person in (w.ada, w.bob, w.cy):
        await _account(org, person)
    await _namespace(org, w.support)
    await _group(org, w.eng, [w.ada, w.bob])
    await _group(org, w.sales, [w.cy])
    await _bot(w, w.bot, org, w.support, [w.eng])
    return w


def _answer(r: httpx.Response) -> tuple[bool, int]:
    assert r.status_code == 200, r.text[:400]
    body = r.json()
    assert set(body) == {"all_members", "unresolved"}, body
    return body["all_members"], body["unresolved"]


async def _ledger(org: str, r: httpx.Response) -> list[dict[str, Any]]:
    """The ledger rows of the call `r` answered, once one has landed or 30 s have passed."""
    from server.observability import events

    sql = (
        "SELECT subject, impersonated_by FROM loom.agent_events"
        " WHERE org = {org:String} AND operation = {op:String} AND request_id = {rid:String}"
    )
    params = {"org": org, "op": OP, "rid": r.headers["x-request-id"]}
    deadline = time.monotonic() + 30
    while True:
        await events.get_emitter().flush_now()
        rows: list[dict[str, Any]] = await get_client().query_all(sql, params=params)
        if rows or time.monotonic() > deadline:
            return rows
        await asyncio.sleep(0.5)


async def test_a_bot_learns_whether_everyone_is_in_its_group_and_nothing_more(
    world: World,
) -> None:
    w = world
    token = w.bot_token()
    assert _answer(await w.ask(token, w.eng, [w.ada, w.bob])) == (True, 0)
    # A provisioned user id is its own spelling; an email in another case is the same person.
    assert _answer(await w.ask(token, w.eng, [_user(w.ada), w.bob.upper()])) == (True, 0)

    outsider = await w.ask(token, w.eng, [w.ada, w.cy])
    assert _answer(outsider) == (False, 0)
    assert w.cy not in outsider.text and w.ada not in outsider.text
    # One row for the call, the bot's own: it acted for no one.
    assert await _ledger(w.org, outsider) == [{"subject": f"sa:{w.bot}", "impersonated_by": ""}]

    nobody = f"nobody-{w.tag}@example.com"
    assert _answer(await w.ask(token, w.eng, [w.ada, nobody, nobody])) == (False, 1)


async def test_identity_members_in_out_of_reach_answers_as_missing(world: World) -> None:
    """A group the bot is not registered for, though it exists and holds the persons, is
    refused as a group nobody created is; a bot of another org registered under the same
    group id finds none of this org's people."""
    w = world
    token = w.bot_token()
    theirs = await w.ask(token, w.sales, [w.cy])
    absent = await w.ask(token, f"group:ghost{w.tag}", [w.cy])
    assert theirs.status_code == absent.status_code == 403, theirs.text[:400]
    assert theirs.json()["detail"] == absent.json()["detail"]
    assert theirs.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert w.cy not in theirs.text

    other = unique_org("members-in-other")
    elsewhere, ns = f"chat{uuid.uuid4().hex[:6]}", f"support-{uuid.uuid4().hex[:6]}"
    await _namespace(other, ns)
    await _bot(w, elsewhere, other, ns, [w.eng])
    assert _answer(await w.ask(w.bot_token(elsewhere, other, ns), w.eng, [w.ada, w.bob])) == (
        False,
        2,
    )


async def test_every_caller_that_may_not_check_gets_the_same_refusal(world: World) -> None:
    w = world
    unregistered = await w.ask(w.bot_token(), w.sales, [w.cy])
    assert unregistered.status_code == 403, unregistered.text[:400]

    plain = f"plain{uuid.uuid4().hex[:6]}"
    await _bot(w, plain, w.org, w.support, [])
    refusals = [
        await w.ask(w.bot_token(plain), w.eng, [w.ada]),
        await w.ask(w.person_token(w.ada), w.eng, [w.ada]),
    ]
    for r in refusals:
        assert r.status_code == 403, r.text[:400]
        assert r.json()["detail"] == unregistered.json()["detail"]

    # A request naming another org stops at the token's org, before any group is read.
    named = await w.ask(w.bot_token(), w.eng, [w.ada], org=unique_org("members-in-named"))
    assert named.status_code == 403 and w.eng not in named.text, named.text[:400]


async def test_a_bot_that_reads_as_people_by_consent_checks_with_its_own_token_alike(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    w = world
    consenting = f"consent{uuid.uuid4().hex[:6]}"
    await _bot(w, consenting, w.org, w.support, [w.eng], delegation="consented")
    monkeypatch.setattr(settings, "identity_members_in_per_minute", 2)
    token = w.bot_token(consenting)
    assert _answer(await w.ask(token, w.eng, [w.ada, w.bob])) == (True, 0)
    checked = await w.ask(token, w.eng, [w.ada, w.cy])
    assert _answer(checked) == (False, 0)
    assert await _ledger(w.org, checked) == [{"subject": f"sa:{consenting}", "impersonated_by": ""}]
    waited = await w.ask(token, w.eng, [w.ada])
    assert waited.status_code == 429, waited.text[:400]


async def test_past_its_budget_a_bot_is_told_to_wait(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    w = world
    monkeypatch.setattr(settings, "identity_members_in_per_minute", 2)
    token = w.bot_token()
    for _ in range(2):
        assert _answer(await w.ask(token, w.eng, [w.ada])) == (True, 0)
    waited = await w.ask(token, w.eng, [w.ada])
    assert waited.status_code == 429, waited.text[:400]
    assert waited.json()["detail"]["code"] == "RATE_LIMITED"
    assert int(waited.headers["retry-after"]) >= 1

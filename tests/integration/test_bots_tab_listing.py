"""The Bots tab's listing on the stores a server uses, through the real routes in this
process. The org has a restricted namespace R and an ordinary one N; an org admin holds no
grant on R; the bot holds a role on both, declares the identity label `support`, which a
source in each namespace maps, and has made requests in both; ada consented for it on both.

The org admin's `bots.list` and `delegation.list` show the bot as an org in which it holds
nothing in R would: its role, mapping, use and consent in N alone, and a consent bob gives
on both namespaces lists N alone. Both answers stay the same, field by field, after the bot
works more in R, a second source there maps its label and cara consents on R alone. A
platform admin reads both roles and every org's bots; only a platform admin disables a
bot; a namespace viewer lists nothing; and a consent an org admin listed and revoked ends
the bot's token for it."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx
import jwt as pyjwt
import pytest

from server.observability import events
from tests.integration._delegation import (
    RETURN,
    World,
    add_account,
    add_grant,
    add_namespace,
    call_op,
    consent_link,
    decide,
    returned_query,
    signed_in,
)
from tests.integration._delegation import world as world  # the fixture
from tests.integration._resources import unique_org
from tests.integration.test_delegation_consent import _rows
from tests.integration.test_delegation_tokens import (
    _grant_ada,
    _operator,
    _redeem,
    _search,
    _tokens,
)
from tests.integration.test_delegation_tokens import served as served

pytestmark = pytest.mark.asyncio

LABEL = "support"


@pytest.fixture(autouse=True)
def _ledger_holds_what_each_case_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """This process queues no event of its own requests, so the bot's use is the ledger rows
    a case writes."""
    monkeypatch.setattr(events.get_emitter(), "emit", lambda event: None)


def _org_admin(w: World) -> str:
    """An org admin of the world's org with no grant on the restricted namespace."""
    return str(
        w.mint(
            org=w.org,
            namespaces=["*"],
            roles=["org_admin"],
            subject="lead@example.com",
            is_service_account=False,
        )
    )


async def _admin_post(w: World, bearer: str, route: str, body: dict[str, Any]) -> httpx.Response:
    return await w.client.post(
        f"/v1/admin/{route}", json=body, headers={"Authorization": f"Bearer {bearer}"}
    )


async def _listed_bot(w: World, name: str) -> str:
    """A consented bot of the world's org, viewer on the ordinary and the restricted
    namespace, that declares `support`; its private key, which `w.keys` holds too."""
    body = {
        "name": name,
        "org": w.org,
        "namespace_roles": [f"{w.ordinary}=viewer", f"{w.restricted}=viewer"],
        "generate_key": True,
        "delegation": "consented",
        "redirect_uris": [RETURN],
        "reads_as": [LABEL],
    }
    r = await _admin_post(w, _operator(w), "bots.create", body)
    assert r.status_code == 200, r.text[:400]
    w.keys[name] = str(r.json()["private_key_pem"])
    return w.keys[name]


async def _mapped_source(w: World, namespace: str, name: str) -> None:
    """An active source `name` in `namespace` that maps `support`."""
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources

    await sources.insert_source(
        KnowledgeSource(
            org=w.org,
            namespace=namespace,
            name=name,
            kind="gdrive",
            source_id=str(uuid.uuid4()),
            created_at=datetime.now(UTC).replace(microsecond=0),
            items=[{"type": "file", "id": "synthetic-file"}],
            access="mirrored",
            active=True,
            reads_as={LABEL: ("user:svc-desk@example.com",)},
        )
    )


async def _requests(w: World, bot: str, namespace: str, n: int) -> None:
    """`n` ledger rows of the bot's requests in `namespace`, a quarter of a dollar each."""
    now = datetime.now(UTC).replace(tzinfo=None)
    rows = [
        {
            "ts": now,
            "org": w.org,
            "namespace": namespace,
            "agent": "-",
            "user_id": "-",
            "session_id": "-",
            "operation": "memory.search",
            "kind": "request",
            "request_id": uuid.uuid4().hex,
            "latency_ms": 10,
            "success": True,
            "transport": "http",
            "status_class": "ok",
            "bot": bot,
            "upstream_cost_usd": Decimal("0.25"),
        }
        for _ in range(n)
    ]
    await w.ch.insert("loom.agent_events", rows)


async def _consents(w: World, person: str, bot: str, key: str) -> None:
    """`person`'s approval of `bot` on what the page offers them, redeemed by the bot."""
    w.bot, kept = bot, w.bot
    try:
        page = await signed_in(w, await consent_link(w, hint=person), person)
    finally:
        w.bot = kept
    approved = await decide(w, page, "approve")
    assert approved.status_code == 303, approved.text[:400]
    code = returned_query(approved.headers["location"])["code"][0]
    redeemed = await _redeem(w, bot, key, code)
    assert redeemed.status_code == 200, redeemed.text[:400]


async def _bot_row(w: World, bearer: str, bot: str, **body: Any) -> dict[str, Any]:
    listed = await _admin_post(w, bearer, "bots.list", body)
    assert listed.status_code == 200, listed.text[:400]
    [row] = [b for b in listed.json()["bots"] if b["name"] == bot]
    return dict(row)


async def _consent_rows(w: World, bearer: str, bot: str) -> list[dict[str, Any]]:
    body = {"org": w.org, "scope": "org", "bot": bot}
    listed = await call_op(w, bearer, "delegation.list", body)
    assert listed.status_code == 200, listed.text[:400]
    return list(listed.json()["delegations"])


async def test_an_org_admin_reads_the_bot_as_if_it_held_nothing_in_the_restricted_namespace(
    world: World,
) -> None:
    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _listed_bot(w, bot)
    await _mapped_source(w, w.ordinary, "handbook")
    await _mapped_source(w, w.restricted, "payslips")
    await _requests(w, bot, w.ordinary, 2)
    await _requests(w, bot, w.restricted, 3)
    await _grant_ada(w, w.ordinary)
    await _grant_ada(w, w.restricted)
    token, _ = await _tokens(w, bot, key)
    cid = pyjwt.decode(token, options={"verify_signature": False})["delegation_id"]
    admin = _org_admin(w)

    row = await _bot_row(w, admin, bot)
    assert row["namespace_roles"] == [f"{w.ordinary}=viewer"]
    assert row["reads_as"] == [
        {"label": LABEL, "sources": [{"namespace": w.ordinary, "name": "handbook"}]}
    ]
    assert row["use"] == {"requests": 2, "cost_usd": 0.5}
    [consented] = await _consent_rows(w, admin, bot)
    assert (consented["consent_id"], consented["namespaces"]) == (cid, [w.ordinary])
    # As stored, ada's consent names R too: the listing cuts it.
    assert [{ns for ns, _ in stored["ns_roles"]} for stored in await _rows(w, bot)] == [
        {w.ordinary, w.restricted}
    ]

    # bob, who holds a grant on N and on R, consents on both namespaces: his consent lists
    # N alone.
    await add_grant(w.ch, w.org, w.ordinary, w.bob, "viewer")
    await add_grant(w.ch, w.org, w.restricted, w.bob, "writer")
    await _consents(w, w.bob, bot, key)
    consents = await _consent_rows(w, admin, bot)
    listed = {c["person"]: c for c in consents}
    assert listed.keys() == {w.ada, w.bob} and listed[w.ada] == consented
    assert listed[w.bob]["namespaces"] == [w.ordinary]

    # The bot works more in R, a second source there maps its label, and cara, who holds a
    # grant on R alone, consents on it: none of it reaches the org admin's answers.
    await _requests(w, bot, w.restricted, 10)
    await _mapped_source(w, w.restricted, "contracts")
    cara = f"cara@{w.ada.partition('@')[2]}"
    w.homes[cara] = await add_account(w.ch, w.org, cara)
    await add_grant(w.ch, w.org, w.restricted, cara, "viewer")
    await _consents(w, cara, bot, key)
    stored = {c["person_id"]: {ns for ns, _ in c["ns_roles"]} for c in await _rows(w, bot)}
    assert stored[cara] == {w.restricted}
    assert await _bot_row(w, admin, bot) == row
    assert await _consent_rows(w, admin, bot) == consents

    operator = await _bot_row(w, _operator(w), bot, org=w.org)
    assert operator["namespace_roles"] == [f"{w.ordinary}=viewer", f"{w.restricted}=viewer"]


async def test_an_org_admin_lists_only_its_own_org_and_a_platform_admin_every_org(
    world: World,
) -> None:
    """The org admin's listing holds the org's bots with their roles, quota and flags, and
    no other org's; naming another org is refused, as is a disable. A namespace viewer
    lists nothing."""
    w = world
    other, ns = unique_org("bots-tab"), f"desk-{uuid.uuid4().hex[:6]}"
    await add_namespace(w.ch, other, ns, classification="standard")
    theirs = f"other{uuid.uuid4().hex[:6]}x"
    body = {
        "name": theirs,
        "org": other,
        "namespace_roles": [f"{ns}=viewer"],
        "generate_key": True,
    }
    made = await _admin_post(w, _operator(w), "bots.create", body)
    assert made.status_code == 200, made.text[:400]
    admin = _org_admin(w)

    listed = await _admin_post(w, admin, "bots.list", {})
    assert listed.status_code == 200, listed.text[:400]
    rows = listed.json()["bots"]
    assert {r["org"] for r in rows} == {w.org}
    [row] = [r for r in rows if r["name"] == w.bot]
    assert row["namespace_roles"] == [f"{w.ordinary}=viewer", f"{w.unread}=viewer"]
    assert row["quota"]["own"] is False and row["flags"]["delegation"] == "consented"
    named = await _admin_post(w, admin, "bots.list", {"org": other})
    assert named.status_code == 403, named.text[:300]
    disable = await _admin_post(w, admin, "bots.disable", {"name": w.bot})
    assert disable.status_code == 403, disable.text[:300]

    everyone = await _admin_post(w, _operator(w), "bots.list", {})
    assert {w.org, other} <= {r["org"] for r in everyone.json()["bots"]}
    viewer = w.mint(org=w.org, namespaces=[w.ordinary], roles=["viewer"], subject="vi@example.com")
    assert (await _admin_post(w, str(viewer), "bots.list", {})).status_code == 403


async def test_a_listed_consent_revoked_and_a_disabled_bot_end_its_tokens(world: World) -> None:
    """An org admin revokes the consent its listing names, and the bot's token for it is
    refused; a platform admin disables the bot, whose next token is refused and whose row
    reads inactive."""
    from server.auth import revocation

    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _listed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    token, _ = await _tokens(w, bot, key)
    admin = _org_admin(w)
    [consented] = await _consent_rows(w, admin, bot)
    body = {"org": w.org, "consent_id": consented["consent_id"]}
    revoked = await call_op(w, admin, "delegation.revoke", body)
    assert (revoked.status_code, revoked.json()["revoked"]) == (200, True), revoked.text[:300]
    await revocation.refresh()
    assert (await _search(w, token, w.ordinary)).status_code == 401

    fresh, _ = await _tokens(w, bot, key)
    assert (await _search(w, fresh, w.ordinary)).status_code == 200
    disabled = await _admin_post(w, _operator(w), "bots.disable", {"name": bot})
    assert (disabled.status_code, disabled.json()) == (200, {"disabled": True}), disabled.text
    await revocation.refresh()
    assert (await _search(w, fresh, w.ordinary)).status_code == 401
    assert (await _bot_row(w, admin, bot))["active"] is False

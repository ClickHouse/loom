"""Naming a bot in a namespace's `working_for`, through the real routes in this process, on
a real ClickHouse (docs/architecture/labels.md#setting-it).

`w` holds two memory rows ada wrote and one bot x wrote. An org admin's dry run of
`working_for: [x]` answers the namespace's rows, those x did not write, and x's delegators
who hold no grant on `w`, with a `preview_sha256` that a new consent leaves as it was; the
confirm stores it and its audit row carries the counts. A namespace admin who is no org
admin is refused, and MCP refuses the field, naming the dashboard and `loom call`.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

import pytest

from server.auth import consent
from tests.integration._delegation import add_grant
from tests.integration._working import OWNER, World, note
from tests.integration._working import served as served  # the fixture
from tests.integration._working import world as world  # the fixture

pytestmark = pytest.mark.asyncio


def _register(w: World, **fields: Any) -> dict[str, Any]:
    return {"namespace": w.w, "owner_email": OWNER, **fields}


async def _rows(w: World) -> None:
    """Two rows by ada on `w`, through a grant she holds there, and one by bot x."""
    ada = w.own(w.ada, w.w)
    await add_grant(w.ch, w.org, w.w, w.ada, "writer")
    for key in ("rota", "leave"):
        await w.ok(ada, "memory.set", {**note(w, key), "value": f"The {key} moves to Monday."})
    x = w.mint(org=w.org, namespaces=[w.w], roles=["writer"], subject=f"sa:{w.x}")
    # The bot has read nothing: its draft is content from outside Loom.
    draft = {**note(w, "draft"), "value": "A draft of the rota.", "labels": []}
    await w.ok(x, "memory.set", draft)


async def _consent(w: World, person: str) -> None:
    """`person`'s live consent to bot x on `r`, as an approval records it."""
    seen = consent.Seen()
    await consent.record(w.org, w.x, person, roles=[(w.r, "viewer")], days=1, seen=seen)
    assert seen.landed


async def _audit(w: World) -> list[dict[str, Any]]:
    await w.ch.execute("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
    for _ in range(20):
        rows = await w.ch.query_all(
            "SELECT subject FROM loom.audit_log WHERE org = {org:String}"
            " AND event_type = 'namespace.label_settings'",
            {"org": w.org},
        )
        if rows:
            return [json.loads(r["subject"]) for r in rows]
        await asyncio.sleep(0.5)
    return []


async def test_an_org_admins_dry_run_counts_what_the_bots_read_and_the_confirm_stores_it(
    world: World,
) -> None:
    w = world
    await _rows(w)
    # Bob holds a live consent for x and no grant on `w`; ada holds one there.
    for person in (w.ada, w.bob):
        await _consent(w, person)
    admin = w.admin()
    change = _register(w, working_for=[w.x], default_label=[w.k])
    dry = await w.ok(admin, "namespace.register", {**change, "dry_run": True})
    preview = dry["label_preview"]
    assert {k: v for k, v in preview.items() if k.startswith("working_for")} == {
        "working_for_rows": 3,
        "working_for_rows_not_by_named_bots": 2,
        "working_for_delegators_without_grant": 1,
        "working_for_delegators_capped": False,
    }
    assert preview["preview_sha256"], preview

    # A new consent moves a count, never the value that confirms.
    await _consent(w, f"cy-{uuid.uuid4().hex[:6]}@example.com")
    again = (await w.ok(admin, "namespace.register", {**change, "dry_run": True}))["label_preview"]
    assert again["preview_sha256"] == preview["preview_sha256"]
    assert again["working_for_delegators_without_grant"] == 2

    done = await w.ok(
        admin, "namespace.register", {**change, "preview_sha256": preview["preview_sha256"]}
    )
    assert done["label_settings"]["working_for"] == [w.x], done["label_settings"]
    audited = await _audit(w)
    assert len(audited) == 1, audited
    assert audited[0]["to"]["working_for"] == [w.x]
    assert audited[0]["counts"]["working_for_rows"] == 3


async def test_a_namespace_admin_who_is_no_org_admin_is_refused(world: World) -> None:
    w = world
    admin = w.mint(
        org=w.org,
        namespaces=[w.w],
        roles=["admin"],
        subject="lead@example.com",
        is_service_account=False,
    )
    change = _register(w, working_for=[w.x], default_label=[w.k], dry_run=True)
    refused = await w.op(admin, "namespace.register", change)
    assert refused.status_code == 403, refused.text[:300]


async def test_mcp_refuses_working_for_and_names_where_to_set_it(world: World) -> None:
    w = world
    arguments = {"org": w.org, **_register(w, working_for=[w.x], dry_run=True)}
    call = {"op": "namespace.register", "arguments": arguments}
    refused = await w.mcp_result(w.admin(), "loom_op", call)
    assert refused.get("isError") is True, refused
    body = refused["structuredContent"]
    assert body["code"] == "OP_NOT_ON_MCP" and body["fields"] == ["working_for"], body
    assert "Namespace settings → Governance" in body["instead"]
    assert "loom call collection.settings_set" in body["instead"]

"""Who read and for whom, on the stores a server uses, through the real routes in this
process: ada reads a memory with her own session, a bot with its own token, the bot with
ada's delegation for the audience `user:<ada>`, and a trusted caller acting for ada. Each
read's receipt names the bot behind it, the person it was made for and the audience its
answer was addressed to, and the request's ledger row names the same bot and audience.
Ada's user erasure then takes every receipt that names her, the delegated read's
included, and keeps the bot's own."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from server.core.ch import set_query_tag
from tests.integration._eventually import eventually
from tests.integration._resources import register_rows
from tests.integration.test_delegation_consent import World, _now, _op
from tests.integration.test_delegation_consent import world as world
from tests.integration.test_delegation_tokens import FRONT_DOOR, _grant_ada, _keyed_bot, _tokens
from tests.integration.test_delegation_tokens import served as served

pytestmark = pytest.mark.asyncio

KEY = "refund_window"


@pytest.fixture(autouse=True)
def one_process_fleet(monkeypatch: pytest.MonkeyPatch) -> None:
    """This process sends no heartbeat: every fleet gate reads the fleet as current, and
    the receipt gate reads every replica at the receipt tables' migration."""
    from server.auth import machines
    from server.core import instances
    from server.memory.store import read_receipts as store
    from server.settings import settings

    async def current(*_: Any) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at", current)
    monkeypatch.setattr(machines, "fleet_at_cached", current)
    monkeypatch.setattr(instances, "live_rows", lambda: [{"schema_version": store.MIGRATION_V2}])
    monkeypatch.setattr(settings, "read_receipts_enabled", True)


async def _addressable(w: World) -> None:
    """A row of ada's whose address needs no sign-in link to count as hers, so the
    audience `user:<ada>` names her: her password account's address is hers only once a
    single sign-on link verifies it."""
    now = _now()
    row = {
        "org": w.org,
        "namespace": f"ada-notes-{uuid.uuid4().hex[:6]}",
        "owner_email": w.ada,
        "contact_email": w.ada,
        "password_hash": "",
        "active": True,
        "created_at": now,
        "updated_at": now,
    }
    await register_rows(w.ch, [row])


async def _read(w: World, token: str, rid: str, audience: str = "", **headers: str) -> None:
    """`memory.get` of the memory under the request id `rid`, for `audience` when given."""
    body: dict[str, Any] = {"org": w.org, "namespace": w.ordinary, "agent": "w", "memory_key": KEY}
    if audience:
        body["audience"] = audience
    r = await _op(w, token, "memory.get", body, **{"X-Request-Id": rid, **headers})
    assert r.status_code == 200 and r.json()["found"], r.text[:400]


async def _rows(
    w: World, table: str, columns: list[str], rids: list[str], where: str = ""
) -> dict[str, tuple[Any, ...]]:
    """`columns` of each row of `table` under one of `rids`, by request id."""
    rows = await w.ch.query_all(
        f"SELECT request_id, {', '.join(columns)} FROM {table}"
        f" WHERE org = {{org:String}} AND request_id IN {{rids:Array(String)}}{where}",
        params={"org": w.org, "rids": rids},
    )
    return {str(row["request_id"]): tuple(row[c] for c in columns) for row in rows}


async def test_each_receipt_names_the_bot_the_person_and_the_audience(world: World) -> None:
    from server.erasure.app import saga_steps
    from server.observability.events import get_emitter

    set_query_tag("test.receipt_identity")
    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    delegated, _ = await _tokens(w, bot, key)
    await _addressable(w)
    ada = w.session(w.ada)
    stored = {"org": w.org, "namespace": w.ordinary, "agent": "w", "memory_key": KEY}
    r = await _op(w, ada, "memory.set", {**stored, "value": "refunds close after 30 days"})
    assert r.status_code == 200, r.text[:400]
    trusted = w.mint(org=w.org, namespaces=[w.ordinary], roles=["viewer"], subject=FRONT_DOOR)

    tag = uuid.uuid4().hex[:8]
    rid = {kind: f"ri-{kind}-{tag}" for kind in ("person", "bot", "delegated", "acting_for")}
    await _read(w, ada, rid["person"])
    await _read(w, w.bot_token(bot), rid["bot"])
    await _read(w, delegated, rid["delegated"], f"user:{w.ada}")
    await _read(w, trusted, rid["acting_for"], **{"X-Loom-On-Behalf-Of": w.ada})

    # (actor, bot, person, audience) of each read; ada's handle is her address
    expected = {
        rid["person"]: (w.ada, "", w.ada, ""),
        rid["bot"]: (f"sa:{bot}", bot, "", ""),
        rid["delegated"]: (w.ada, bot, w.ada, f"user:{w.ada}"),
        rid["acting_for"]: (w.ada, "", w.ada, ""),
    }
    ids = list(rid.values())

    async def receipts() -> dict[str, tuple[Any, ...]]:
        found = await _rows(w, "loom.read_receipts", ["actor", "bot", "person", "audience"], ids)
        return found if len(found) == len(ids) else {}

    landed = await eventually(receipts, max_wait=30, description="each read's receipt")
    assert {k: (*v[:3], list(v[3])) for k, v in landed.items()} == {
        k: (*v[:3], [v[3]] if v[3] else []) for k, v in expected.items()
    }

    await get_emitter().flush_now()
    ledger = await _rows(w, "loom.agent_events", ["bot", "audience"], ids, " AND kind = 'request'")
    assert ledger == {k: (v[1], v[3]) for k, v in expected.items()}

    await saga_steps._step_delete_read_receipts_by_user(w.org, w.ada)
    assert set(await _rows(w, "loom.read_receipts", ["actor"], ids)) == {rid["bot"]}

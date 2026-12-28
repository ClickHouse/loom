"""Who read and for whom, on the stores a server uses, through the real routes in this
process: ada reads a memory with her own session, a bot with its own token, the bot with
ada's delegation for the audience `user:<her address>`, and a trusted caller acting for
ada; ada and the delegated bot also read a source's mirrored copy. Each read's receipt
names the bot behind it, the person it was made for and the audience its answer was
addressed to, a mirrored copy's in the private store, and the request's ledger row names
the same bot and audience. Ada's login handle is not her address: the delegated reads name
her by the handle in `person` and the audience, and by the address in `actor`. Another account
stores that address too, so her user erasure by the handle takes the receipts that name her
by the handle, one by the address takes the rest, and the bot's own is kept."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from server.core.ch import set_query_tag
from tests.integration._delegation import FRONT_DOOR, World, call_op, stored_now
from tests.integration._delegation import world as world  # the fixture
from tests.integration._eventually import eventually
from tests.integration._resources import register_rows
from tests.integration.test_delegation_tokens import _grant_ada, _keyed_bot, _tokens
from tests.integration.test_delegation_tokens import served as served

pytestmark = pytest.mark.asyncio

KEY = "refund_window"
COPY = "the refund desk closes at noon on Fridays"


@pytest.fixture(autouse=True)
def one_process_fleet(monkeypatch: pytest.MonkeyPatch) -> None:
    """This process sends no heartbeat: every fleet gate, the receipts' and the labels'
    among them, reads the fleet as current."""
    from server.auth import machines
    from server.core import instances
    from server.settings import settings

    async def current(*_: Any) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at", current)
    monkeypatch.setattr(instances, "fleet_at_cached", current)
    monkeypatch.setattr(instances, "live_rows", lambda: [{"schema_version": 10**6}])
    monkeypatch.setattr(settings, "read_receipts_enabled", True)


async def _handle(w: World) -> str:
    """Ada's login handle, apart from her address: an account under the handle whose
    address is hers and needs no sign-in link to count as hers, so the audience
    `user:<her address>` names her by the handle. Her password account's address is hers
    only once a single sign-on link verifies it."""
    now = stored_now()
    handle = f"ada-{uuid.uuid4().hex[:6]}"
    row = {
        "org": w.org,
        "namespace": f"ada-notes-{uuid.uuid4().hex[:6]}",
        "owner_email": handle,
        "contact_email": w.ada,
        "password_hash": "",
        "active": True,
        "created_at": now,
        "updated_at": now,
    }
    await register_rows(w.ch, [row])
    return handle


async def _read(
    w: World, token: str, rid: str, item: dict[str, str], audience: str = "", **headers: str
) -> None:
    """A read of `item` under the request id `rid`, for `audience` when given: the memory
    by `memory.get`, the mirrored copy by `knowledge.get`."""
    op = "knowledge.get" if "source_uri" in item else "memory.get"
    body: dict[str, Any] = {"org": w.org, "namespace": w.ordinary, **item}
    if audience:
        body["audience"] = audience
    r = await call_op(w, token, op, body, **{"X-Request-Id": rid, **headers})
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
    from server.knowledge.domain.access_list import AccessList
    from server.observability.events import get_emitter
    from tests.integration import _mirrored_copy

    set_query_tag("test.receipt_identity")
    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    delegated, _ = await _tokens(w, bot, key)
    handle = await _handle(w)
    ada = w.session(w.ada)
    memory = {"agent": "w", "memory_key": KEY}
    stored = {"org": w.org, "namespace": w.ordinary, **memory}
    r = await call_op(w, ada, "memory.set", {**stored, "value": "refunds close after 30 days"})
    assert r.status_code == 200, r.text[:400]
    copy = await _mirrored_copy.install(w.org, w.ordinary, COPY, AccessList(emails=(w.ada,)))
    mirrored = {"source_uri": copy.public_uri}
    trusted = w.mint(org=w.org, namespaces=[w.ordinary], roles=["viewer"], subject=FRONT_DOOR)

    tag = uuid.uuid4().hex[:8]
    kinds = ("person", "bot", "delegated", "acting_for", "copy_person", "copy_delegated")
    rid = {kind: f"ri-{kind}-{tag}" for kind in kinds}
    for item, prefix in ((memory, ""), (mirrored, "copy_")):
        await _read(w, ada, rid[f"{prefix}person"], item)
        await _read(w, delegated, rid[f"{prefix}delegated"], item, f"user:{w.ada}")
    await _read(w, await w.bot_token(bot), rid["bot"], memory)
    await _read(w, trusted, rid["acting_for"], memory, **{"X-Loom-On-Behalf-Of": w.ada})

    # (actor, bot, person, audience) of each read: a delegated read for a person audience
    # names the person by login handle, and its token's subject keeps her address
    own = (w.ada, "", w.ada, "")
    for_her = (w.ada, bot, handle, f"user:{handle}")
    shared = {
        rid["person"]: own,
        rid["bot"]: (f"sa:{bot}", bot, "", ""),
        rid["delegated"]: for_her,
        rid["acting_for"]: own,
    }
    private = {rid["copy_person"]: own, rid["copy_delegated"]: for_her}
    ids = list(rid.values())
    columns = ["actor", "bot", "person", "audience"]

    async def receipts() -> dict[str, tuple[Any, ...]]:
        found = await _rows(w, "loom.read_receipts", columns, ids)
        found |= await _rows(w, "loom.read_receipts_private", columns, ids)
        return found if len(found) == len(ids) else {}

    landed = await eventually(receipts, max_wait=30, description="each read's receipt")
    assert {k: (*v[:3], list(v[3])) for k, v in landed.items()} == {
        k: (*v[:3], [v[3]] if v[3] else []) for k, v in (shared | private).items()
    }
    assert set(await _rows(w, "loom.read_receipts_private", columns, ids)) == set(private)

    # a request that read a mirror files its ledger row in the private stream too
    await get_emitter().flush_now()
    for table, reads in (("loom.agent_events", shared), ("loom.agent_events_private", private)):
        ledger = await _rows(w, table, ["bot", "audience"], ids, " AND kind = 'request'")
        assert ledger == {k: (v[1], v[3]) for k, v in reads.items()}, table

    # Two accounts store her address, so an erasure under the handle leaves the rows that
    # name her by the address to one under the address.
    await saga_steps._step_delete_read_receipts_by_user(w.org, handle)
    left = {rid[kind] for kind in ("person", "bot", "acting_for")}
    assert set(await _rows(w, "loom.read_receipts", ["actor"], ids)) == left
    await saga_steps._step_delete_read_receipts_by_user(w.org, w.ada)
    assert set(await _rows(w, "loom.read_receipts", ["actor"], ids)) == {rid["bot"]}
    assert await _rows(w, "loom.read_receipts_private", ["actor"], ids) == {}


async def test_a_label_scopes_nothing(world: World) -> None:
    """Fails when a search that declares the conversation of another caller's session
    answers with other memories than the same search without the label, or is credited as
    one that names the session is; or when the ledger row or a receipt of an MCP search
    that declares it is not filed under that conversation."""
    from server.observability.events import get_emitter

    set_query_tag("test.receipt_identity")
    w = world
    await _grant_ada(w, w.ordinary)
    tag = uuid.uuid4().hex[:8]
    session, word = f"conv-{tag}", f"zqlabel{tag}"
    writer = w.mint(org=w.org, namespaces=[w.ordinary], roles=["writer"], subject=w.bob)
    place = {"org": w.org, "namespace": w.ordinary}
    held = {"in_the_session": {"session_id": session}, "in_no_session": {}}
    text = {key: f"the {word} desk {key} closes at noon" for key in held}
    for key, scope in held.items():
        note = {"agent": "w", "memory_key": key, "value": text[key], "labels": []}
        note["wait_for_verdict"] = True  # the searches below read it
        r = await call_op(w, writer, "memory.set", {**place, **scope, **note})
        assert r.status_code == 200, r.text[:400]

    ada = w.session(w.ada)
    asked = {**place, "query": word, "consumer": f"probe-{tag}"}
    label = {"X-Loom-Conversation-Id": session}

    async def search(body: dict[str, Any], **headers: str) -> tuple[set[str], str]:
        r = await call_op(w, ada, "memory.search", body, **headers)
        assert r.status_code == 200, r.text[:400]
        found = r.json()
        return {hit["memory_key"] for hit in found["results"]}, found["reinforcement"]

    unlabelled = await search(asked)
    assert unlabelled[0] == set(held)
    assert unlabelled[1].startswith("not_credited")
    assert await search(asked, **label) == unlabelled
    named = await search({**asked, "session_id": session})
    assert named == ({"in_the_session"}, "credited")

    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_search", "arguments": {"query": text["in_no_session"]}},
    }
    r = await w.client.post("/mcp", json=call, headers={"Authorization": f"Bearer {ada}", **label})
    assert not r.json()["result"]["isError"], r.text[:400]
    await get_emitter().flush_now()
    [row] = await w.ch.query_all(
        "SELECT request_id, session_id FROM loom.agent_events"
        " WHERE org = {org:String} AND operation = 'search.query' AND transport = 'mcp'",
        params={"org": w.org},
    )
    assert row["session_id"] == session

    async def receipts() -> set[tuple[str, str]]:
        rows = await w.ch.query_all(
            "SELECT session_id, actor FROM loom.read_receipts"
            " WHERE org = {org:String} AND request_id = {rid:String}",
            params={"org": w.org, "rid": row["request_id"]},
        )
        return {(r["session_id"], r["actor"]) for r in rows}

    landed = await eventually(receipts, max_wait=30, description="the search's receipts")
    assert landed == {(session, w.ada)}

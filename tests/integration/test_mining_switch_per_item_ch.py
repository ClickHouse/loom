"""Decision mining's switch on a per-item source, in this process over HTTP on a server that
requires a token (`_item_decisions`), with the fake model and every fleet gate open.

The world's mirrored source is a Drive source that holds a terms attestation, so it is not
rolling and may mine, and its two copies are the sync worker's; an observed wiki source of
`eng` sits beside it. Both are stored with no switch in their controls, and the mirrored
one's registration row holds the switch on: each reads off, and a mining pass mines
nothing. A namespace admin turns each on with `knowledge.source.update`, and `list` and
`inspect` then read it on with no reason it is not mined. One mining pass then mines the
two copies into the mirror, one decision per list origin, each governed by its copy and
read by the person that copy's list names. A writer of the namespace is refused, and so is
an admin for a person's connected account kept in the mirror. A tracker source whose
private team is kept for its members, added with no switch sent, stores its origin's
default in its controls.

A defect these fail on: a per-item source an admin cannot turn mining on for, or a writer
can; a connected account an admin can turn mining on for; a switch read from the
registration row; a view that names a reason the source is not mined; a pass that mines a
per-item source's copies before its switch is on, or leaves them unmined after; and an add
that stores its default anywhere but its controls. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from tests.fixtures.mining_sources import mine
from tests.integration import _in_process
from tests.integration._item_decisions import (  # noqa: F401 — fixture reuse
    ATTESTED,
    CA,
    CB,
    SOURCE,
    ItemDecisions,
    installed,
    served,
)
from tests.integration._resources import mirrored_sources_on, unique_org
from tests.integration.per_item_world import ENG

pytestmark = pytest.mark.asyncio

# The observed source beside the mirrored one.
WIKI = "team-wiki"
# A person's connected account in `eng`, whose copies its mirror keeps.
CONNECTED = "dana-drive"
TRACKER_KEY = "lin_api_integration-test-key"


@pytest_asyncio.fixture
async def world(
    served: tuple[Any, httpx.AsyncClient],  # noqa: F811
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> ItemDecisions:
    """The world, unmined, its mirrored source attested and its copies the sync worker's,
    and an observed wiki source of `eng`."""
    from server.knowledge.domain.sources import OBSERVED_ACCESS, KnowledgeSource
    from server.knowledge.store import sources
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mining_quiet_period_seconds", 0)
    w = await installed(
        served, mint_test_token, monkeypatch, kind_options=ATTESTED, actor=SYNC_WORKER_ACTOR
    )
    await sources.insert_source(
        KnowledgeSource(
            org=w.org,
            namespace=ENG,
            name=WIKI,
            kind="notion",
            source_id=str(uuid.uuid4()),
            access=OBSERVED_ACCESS,
        )
    )
    return w


async def _switch_on(w: ItemDecisions, name: str) -> None:
    body = {"namespace": ENG, "name": name, "mine_decisions": True}
    await w.call("admin", "knowledge.source.update", body)


async def _read(w: ItemDecisions, name: str) -> tuple[bool, dict[str, Any]]:
    """`name`'s switch as `knowledge.source.list` reads it, and its `inspect` mining view."""
    listed = await w.call("admin", "knowledge.source.list", {"namespace": ENG})
    (entry,) = [s for s in listed["sources"] if s["name"] == name]
    inspected = await w.call("admin", "knowledge.source.inspect", {"namespace": ENG, "name": name})
    return bool(entry["mine_decisions"]), dict(inspected["mining"])


@pytest.mark.parametrize("name", [SOURCE, WIKI], ids=["mirrored", "observed"])
async def test_an_admin_turns_a_per_item_source_s_mining_on(
    world: ItemDecisions, name: str
) -> None:
    """Fails when a mirrored or observed source reads on before a namespace admin turns its
    switch on (the mirrored one's registration row holds it on), when the admin cannot,
    or when its view names a reason it is not mined."""
    for on in (False, True):
        if on:
            await _switch_on(world, name)
        listed, view = await _read(world, name)
        assert (listed, view["mine_decisions"]) == (on, on), view
        assert "not_mined" not in view, view


async def test_a_mining_pass_mines_the_copies_once_the_switch_is_on(
    world: ItemDecisions,
) -> None:
    """Fails when a pass mines a per-item source's copies before its switch is on, or
    leaves them unmined after; or when a decision it mines is not kept in the mirror under
    its copy's list origin, governed by that copy and read by that list's person alone."""
    from server.auth.context import set_current_auth

    # The pass runs as the worker does, for no caller: a request's caller reads no mirror.
    set_current_auth(None)
    assert (await mine(world.org, only=SOURCE)).mined == 0
    assert await world.decisions() == {}
    await _switch_on(world, SOURCE)
    set_current_auth(None)
    mined = await mine(world.org, only=SOURCE)
    assert (mined.mined, mined.failed, mined.errors) == (2, 0, [])
    held = {r["scope"]: (key, r) for key, r in (await world.decisions()).items()}
    assert sorted(held) == sorted([CA, CB])
    assert held[CA][1]["origin_item"] == world.a.uri
    assert held[CB][1]["origin_item"] == world.b["source_uri"]
    for who, scope in (("x", CA), ("l", CB)):
        precedents = (await world.precedents(who))["precedents"]
        rows = [(p["memory_key"], p["access"]) for p in precedents]
        assert rows == [(held[scope][0], "per_item")], (who, precedents)


async def test_a_writer_cannot_turn_a_per_item_source_s_mining_on(world: ItemDecisions) -> None:
    """Fails when a writer of the namespace, who administers none of it, turns a mirrored
    source's mining on, or the refusal stores the switch."""
    refused = await world.http.post(
        "/v1/knowledge.source.update",
        json={"org": world.org, "namespace": ENG, "name": SOURCE, "mine_decisions": True},
        headers={"Authorization": f"Bearer {world.tokens['writer']}"},
    )
    assert refused.status_code == 403, refused.text[:300]
    assert refused.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    listed, view = await _read(world, SOURCE)
    assert (listed, view["mine_decisions"]) == (False, False)


async def test_a_connected_account_is_refused_mining(world: ItemDecisions) -> None:
    """Fails when a namespace admin may turn mining on for a person's connected account,
    whose copies the mirror keeps as a per-item source's are, or the refusal does not say
    why."""
    from server.knowledge.domain import mining
    from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
    from server.knowledge.store import sources

    await sources.insert_source(
        KnowledgeSource(
            org=world.org,
            namespace=ENG,
            name=CONNECTED,
            kind="gdrive",
            source_id=str(uuid.uuid4()),
            config={"folder_ids": ["folder-1"]},
            access=MIRRORED_ACCESS,
            credential_mode="connected",
        )
    )
    refused = await world.http.post(
        "/v1/knowledge.source.update",
        json={"org": world.org, "namespace": ENG, "name": CONNECTED, "mine_decisions": True},
        headers={"Authorization": f"Bearer {world.tokens['admin']}"},
    )
    assert refused.status_code == 422, refused.text[:300]
    detail = refused.json()["detail"]
    assert (detail["code"], detail["message"]) == ("BAD_CONFIG", mining.CONNECTED_NOT_MINED)


async def test_a_per_item_source_added_with_no_switch_stores_its_default_in_its_controls(
    mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a tracker source whose private team is kept for its members, added with
    no switch sent, stores its origin's default anywhere but its controls' mining options,
    where its switch is read."""
    from server.clients import linear
    from server.core import instances
    from server.knowledge.domain import mining_defaults
    from server.knowledge.domain.source_controls import mining_json_of
    from server.knowledge.store import source_controls, sources
    from server.settings import settings
    from tests.unit.linear_fake import FakeTracker

    async def every_live_build(migration: int) -> bool:
        return True  # this process sends no heartbeat

    async def no_pause(seconds: float) -> None:
        return None

    tracker = FakeTracker().install(monkeypatch)
    monkeypatch.setattr(linear, "pause", no_pause)
    monkeypatch.setattr(instances, "fleet_at_cached", every_live_build)
    # The tracker's origin is listed: its default is on.
    monkeypatch.setattr(settings, "knowledge_mine_decisions_default_origins", "issue")
    team = tracker.team(2, "SEC", visibility="private")
    org, namespace = unique_org("item-switch-add"), "tracker-docs"
    async with _in_process.served(monkeypatch) as client:
        mirrored_sources_on(monkeypatch)
        admin = str(mint_test_token(org=org, namespaces=[namespace], roles=["admin", "writer"]))
        body = {
            "org": org,
            "namespace": namespace,
            "name": "tracker",
            "kind": "linear",
            "items": [{"type": "team", "id": team}],
            "credential": TRACKER_KEY,
            "kind_options": {"private_teams": {"access": "members"}},
        }
        added = await client.post(
            "/v1/knowledge.source.add",
            json=body,
            headers={"Authorization": f"Bearer {admin}"},
            timeout=60.0,
        )
        assert added.status_code == 200, added.text[:400]
        answer = added.json()
        applied = [
            (a["served"], a["reason"])
            for a in answer.get("applied") or ()
            if a["field"] == "mine_decisions"
        ]
        assert (applied, answer["mining_origin"]) == ([(True, "default")], "issue")
        src = await sources.latest_source(org, namespace, "tracker")
        assert src is not None and src.access == "mirrored", src
        rows = await source_controls.read_controls(org, namespace, ["tracker"])
        stored = mining_json_of(rows.get("tracker"), kind=src.kind, source_id=src.source_id)
        assert json.loads(stored) == {
            "mine_decisions": True,
            mining_defaults.REASON_KEY: mining_defaults.ORIGIN_LISTED,
        }

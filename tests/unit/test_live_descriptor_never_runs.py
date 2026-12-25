"""The live call an entity record's kind binds is a value an answer carries, never a call
a read makes: a search hit's expanded links, a links walk two hops deep and a fetch of
the entity without `fresh` all serve it, and none runs a live leg, audits one or records
one on the request."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import request_work
from server.identity.domain import relations
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput
from server.knowledge.api.models_links import ExpandLinks
from server.knowledge.app import document_reads, item_labels, item_links_read
from server.live.app import broker
from server.memory.app import entity_read
from server.memory.app.entity_read import RecordView, Resolution
from server.memory.domain.entity_kinds import LiveCall
from tests.fixtures.links.link_world import ORG, LinkWorld

ADDRESS = "entity:instance/abc"
CALL = LiveCall("inventory", "instance_by_id", {"id": "abc"})
LIVE = {"registration": "inventory", "operation": "instance_by_id", "params": {"id": "abc"}}
AT = datetime(2026, 3, 1, tzinfo=UTC)


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """What the broker was asked to run or audit, read inside a request whose record of
    live legs is checked at the end."""
    calls: list[str] = []

    async def run(*_: Any, **__: Any) -> list[Any]:
        calls.append("run")
        return []

    async def audit(*_: Any, **__: Any) -> None:
        calls.append("audit")

    monkeypatch.setattr(broker, "_run", run)
    monkeypatch.setattr(broker, "_audit", audit)
    with request_work.bind(request_work.RequestWork()):
        yield calls
        assert broker.request_legs() == ()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinkWorld:
    w = LinkWorld(reach={"pub", "cat"})
    w.install(monkeypatch)
    w.entities[ADDRESS] = Resolution((ADDRESS,), "strong", "exact")
    w.records[ADDRESS] = "cat"
    w.live[ADDRESS] = CALL
    return w


async def test_an_expanded_hit_serves_the_call_and_runs_nothing(
    world: LinkWorld, ran: list[str]
) -> None:
    world.doc("docs/hit.md")
    world.link("docs/hit.md", "docs/hit.md", ADDRESS, relation="mentions")
    scope = await item_links_read.scope_for(ORG, "pub")
    follows = {"pub": item_links_read.Following(relations.index(()))}

    [expansion] = await item_links_read.expand(
        scope, [item_links_read.HitAt("pub", "docs/hit.md")], ExpandLinks(), 10, follows
    )

    [linked] = expansion.linked
    assert linked.node.live is not None and linked.node.live.model_dump() == LIVE
    assert ran == []


async def test_a_walk_two_hops_deep_serves_the_call_and_runs_nothing(
    world: LinkWorld, ran: list[str]
) -> None:
    world.doc("docs/seed.md")
    world.doc("docs/mid.md")
    world.link("docs/seed.md", "docs/seed.md", "docs/mid.md")
    world.link("docs/mid.md", "docs/mid.md", ADDRESS, relation="mentions")

    graph = await world.get("docs/seed.md", depth=2)

    [node] = [n for n in graph["nodes"] if n["address"] == ADDRESS]
    assert (node["hop"], node["live"]) == (2, LIVE)
    assert ran == []


async def test_a_fetch_of_the_entity_without_fresh_runs_nothing(
    world: LinkWorld, ran: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    view = RecordView(
        address=ADDRESS,
        kind="instance",
        key="abc",
        namespace="cat",
        names=("abc-01",),
        partition="",
        attributes={},
        state="live",
        retired_at=None,
        origin="catalog:inventory/instances",
        joined=(),
        first_seen=AT,
        last_seen=AT,
        live=CALL,
    )

    async def describe(org: str, address: str, **_: Any) -> RecordView | None:
        return view if address == ADDRESS else None

    async def label(org: str, out: KnowledgeGetOutput, stored: str) -> None:
        return None

    monkeypatch.setattr(entity_read, "describe", describe)
    monkeypatch.setattr(item_labels, "label_answer", label)
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=ADDRESS)

    out = await document_reads.handle_knowledge_get(inp)

    assert out.entity is not None and out.entity.live is not None
    assert out.entity.live.model_dump() == LIVE and out.fresh_unavailable is None
    assert ran == []

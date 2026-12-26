"""The live call an entity record's kind binds is a value an answer carries, never a call
a read makes: a `search.query` hit's expanded links, a links walk two hops deep and a
fetch of the entity without `fresh` all serve it, and none runs a live leg, audits one or
records one on the request."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import fanout as auth_fanout
from server.auth.fanout import Fanout
from server.core import request_work
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput
from server.knowledge.app import document_reads, item_labels, knowledge_search, links_expand
from server.live.app import broker
from server.memory.app import entity_read
from server.memory.app.entity_read import RecordView, Resolution, Served
from server.memory.domain.entity_kinds import LiveCall
from tests.fixtures.links.link_world import ORG, LinkWorld
from tests.unit.test_entity_read import _record
from tests.unit.test_links_expand import _query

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


@pytest.fixture
def searched(world: LinkWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """`search.query`'s knowledge section and its expansion over `world`, the namespaces
    the reader reads its fan-out (`test_links_expand`)."""

    async def every_replica(_migration: int) -> bool:
        return True

    async def fanned(org: str, namespace_scope: str | None, **_: Any) -> Fanout | None:
        if namespace_scope != "all_mine":
            return None
        return Fanout(org=org, namespaces=tuple(sorted(world.reach)), cap=len(world.reach))

    async def named(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace, *(ns for ns in names if ns != namespace)]

    monkeypatch.setattr(links_expand, "fleet_at_cached", every_replica)
    monkeypatch.setattr(links_expand, "load_relations", world.load_relations)
    monkeypatch.setattr(links_expand, "load_relations_of", world.load_relations_of)
    monkeypatch.setattr(auth_fanout, "fanout_to_search", fanned)
    monkeypatch.setattr(knowledge_search, "readable_namespaces", named)


@pytest.mark.usefixtures("searched")
async def test_a_search_hits_expanded_links_serve_the_call_and_run_nothing(
    world: LinkWorld, ran: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    world.doc("docs/hit.md")
    world.link("docs/hit.md", "docs/hit.md", ADDRESS, relation="mentions")
    hits = [{"namespace": "pub", "source_uri": "docs/hit.md", "score": 0.6}]

    answer = await _query(monkeypatch, hits, expand={"links": {}})

    [hit] = answer["knowledge"]["results"]
    [linked] = hit["linked"]
    assert (linked["node"]["address"], linked["node"]["live"]) == (ADDRESS, LIVE)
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

    async def served_records(org: str, addresses: Any) -> dict[str, Served]:
        stored = _record("cat", "abc", kind="instance")
        return {a: Served(stored, CALL) for a in addresses if a == ADDRESS}

    async def describe_served(org: str, served: Served) -> RecordView:
        return view

    async def label(org: str, out: KnowledgeGetOutput, stored: str) -> None:
        return None

    monkeypatch.setattr(entity_read, "served_records", served_records)
    monkeypatch.setattr(entity_read, "describe_served", describe_served)
    monkeypatch.setattr(item_labels, "label_answer", label)
    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=ADDRESS)

    out = await document_reads.handle_knowledge_get(inp)

    assert out.entity_record is not None and out.entity_record.live is not None
    assert out.entity_record.live.model_dump() == LIVE and out.fresh_unavailable is None
    assert ran == []

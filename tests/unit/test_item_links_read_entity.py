"""A links read resolves each link to an entity address as the item of the node that lists
it mentions it, in one `entity_read.resolve_links` call per answer, however many hops or
hits it serves: the edge carries the resolution, an edge to an item carries none, an
entity node's state comes from one rule (`entity_read.node_state`), and a node one record
answers carries the live call its kind binds, read in one `entity_read.live_calls` call."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.domain import relations
from server.knowledge.api.models_links import ExpandLinks
from server.knowledge.app import item_links_read
from server.memory.app import entity_read
from server.memory.app.entity_read import Resolution
from server.memory.domain.entity_kinds import LiveCall
from tests.fixtures.links.link_world import ORG, LinkWorld

SEED = "docs/seed.md"
SERVICE = "entity:service/billing"

OUTCOMES = {
    "exact key": Resolution(("entity:service/billing",), "strong", "exact"),
    "declared alias": Resolution(("entity:service/payments",), "strong", "exact"),
    "verified": Resolution(
        ("entity:service/billing-a", "entity:service/billing-b"), "strong", "verified"
    ),
    "tie broken": Resolution(("entity:service/billing-eu",), "strong", "exact", "context:region"),
    "tied": Resolution(("entity:service/billing-eu", "entity:service/billing-us"), "lead", "tied"),
    "suggested": entity_read.SUGGESTED,
    "unresolved": entity_read.UNRESOLVED,
}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinkWorld:
    w = LinkWorld()
    w.doc(SEED, title="Seed")
    w.install(monkeypatch)
    return w


def _edges(graph: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {e["to"]: e for e in graph["edges"]}


async def test_an_entity_edge_carries_its_resolution_and_an_item_edge_none(
    world: LinkWorld,
) -> None:
    world.doc("docs/other.md")
    world.link(SEED, SEED, SERVICE, relation="mentions")
    world.link(SEED, SEED, "docs/other.md")
    world.entities[SERVICE] = OUTCOMES["tie broken"]

    edges = _edges(await world.get(SEED))

    assert edges[SERVICE]["entity"] == {
        "targets": ["entity:service/billing-eu"],
        "strength": "strong",
        "outcome": "exact",
        "rule": "context:region",
    }
    assert "entity" not in edges["docs/other.md"]
    [call] = world.entity_calls
    assert call == [entity_read.MentionRef(SERVICE, "pub", SEED)]


async def test_an_unresolved_entity_edge_leaves_out_what_it_lacks(world: LinkWorld) -> None:
    world.link(SEED, SEED, SERVICE, relation="mentions")
    assert _edges(await world.get(SEED))[SERVICE]["entity"] == {
        "targets": [],
        "outcome": "unresolved",
    }


async def test_one_resolution_call_per_answer(world: LinkWorld) -> None:
    for i in range(5):
        world.link(SEED, SEED, f"entity:service/s{i}", relation="mentions")
    await world.get(SEED)
    assert len(world.entity_calls) == 1 and len(world.entity_calls[0]) == 5


async def test_a_walk_resolves_every_hop_in_one_call(world: LinkWorld) -> None:
    world.doc("docs/mid.md")
    world.link(SEED, SEED, "docs/mid.md")
    world.link(SEED, SEED, "entity:service/direct", relation="mentions")
    world.link("docs/mid.md", "docs/mid.md", SERVICE, relation="mentions")
    world.entities[SERVICE] = OUTCOMES["exact key"]

    graph = await world.get(SEED, depth=2)

    [call] = world.entity_calls
    assert sorted(call, key=lambda m: m.address) == [
        entity_read.MentionRef("entity:service/billing", "pub", "docs/mid.md"),
        entity_read.MentionRef("entity:service/direct", "pub", SEED),
    ]
    assert _edges(graph)[SERVICE]["entity"]["outcome"] == "exact"
    states = {n["address"]: n["state"] for n in graph["nodes"]}
    assert states[SERVICE] == "live" and states["entity:service/direct"] == "unresolved"


async def test_every_expanded_hit_resolves_in_one_call(world: LinkWorld) -> None:
    hits = []
    for i in range(3):
        uri = f"docs/h{i}.md"
        world.doc(uri)
        world.link(uri, uri, SERVICE, relation="mentions")
        hits.append(item_links_read.HitAt("pub", uri))
    world.entities[SERVICE] = OUTCOMES["exact key"]
    scope = await item_links_read.scope_for(ORG, "pub")

    follows = {"pub": item_links_read.Following(relations.index(()))}
    got = await item_links_read.expand(scope, hits, ExpandLinks(), 10, follows)

    [call] = world.entity_calls
    assert sorted(m.owner_uri for m in call) == ["docs/h0.md", "docs/h1.md", "docs/h2.md"]
    for expansion in got:
        [linked] = expansion.linked
        assert linked.edge.entity is not None and linked.edge.entity.outcome == "exact"
        assert linked.node.state == "live"


@pytest.mark.parametrize("name", sorted(OUTCOMES))
async def test_a_node_shows_one_state_per_outcome(world: LinkWorld, name: str) -> None:
    res = OUTCOMES[name]
    world.entities[SERVICE] = res
    world.link(SEED, SEED, SERVICE, relation="mentions")

    graph = await world.get(SEED)
    [node] = [n for n in graph["nodes"] if n["address"] == SERVICE]

    assert node["state"] == entity_read.node_state(res)
    assert node["state"] == ("live" if res.strength == "strong" else "unresolved")
    assert _edges(graph)[SERVICE]["entity"]["outcome"] == res.outcome


CALL = LiveCall("inventory", "service_by_name", {"name": "billing"})


@pytest.mark.parametrize("name", sorted(OUTCOMES))
async def test_a_node_carries_a_live_call_only_when_one_record_answers_it(
    world: LinkWorld, name: str
) -> None:
    res = OUTCOMES[name]
    world.entities[SERVICE] = res
    for target in res.targets:
        world.records[target] = "cat"
        world.live[target] = CALL
    world.link(SEED, SEED, SERVICE, relation="mentions")

    [node] = [n for n in (await world.get(SEED))["nodes"] if n["address"] == SERVICE]

    one = node["state"] == "live" and len(res.targets) == 1
    assert node.get("live") == (
        {"registration": "inventory", "operation": "service_by_name", "params": {"name": "billing"}}
        if one
        else None
    )


async def test_a_record_whose_kind_binds_nothing_carries_no_call(world: LinkWorld) -> None:
    world.entities[SERVICE] = OUTCOMES["exact key"]
    world.records[SERVICE] = "cat"
    world.link(SEED, SEED, SERVICE, relation="mentions")

    [node] = [n for n in (await world.get(SEED))["nodes"] if n["address"] == SERVICE]

    assert node["state"] == "live" and "live" not in node


async def test_one_live_call_read_per_answer_over_every_hop(world: LinkWorld) -> None:
    world.doc("docs/mid.md")
    world.link(SEED, SEED, "docs/mid.md")
    for i, owner in enumerate((SEED, "docs/mid.md")):
        address = f"entity:service/s{i}"
        world.link(owner, owner, address, relation="mentions")
        world.entities[address] = Resolution((address,), "strong", "exact")

    await world.get(SEED, depth=2)

    assert world.live_reads == [["entity:service/s0", "entity:service/s1"]]

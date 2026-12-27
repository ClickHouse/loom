"""`loom entity-export` of a namespace that holds rows carrying per-item items, in this
process over HTTP (`per_item_writes`): x signs in, reads the copy `P`, whose list names x
and l, and writes two rows into `eng` that name entities and state a relation, one
labelled with `P` and one kept for x; bot w writes a row every reader of `eng` reads, with
entities and a relation of its own.

A row whose label carries an item is labelled, and a labelled row adds no entity, edge or
relation to the graph, so the export, of the live facts or of every stored one, by cluster
or by stored name, holds none of the two rows' names, pairs or relations, and holds the
plain row's as before."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.memory.app.entity_export import export_entity_graph
from tests.integration._stores import drain
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    SHADOW,
    Writes,
    kept_entries,
    labelled_reads,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio


async def _graph(world: Writes, **flags: bool) -> tuple[set[str], set[tuple[str, str, str]]]:
    """The entities, aliases included, and the relations of `eng`'s JSON-LD export."""
    doc = json.loads(
        await export_entity_graph(
            world.w.store, org=world.w.org, namespace=ENG, fmt="jsonld", **flags
        )
    )
    items: list[dict[str, Any]] = doc["@graph"]
    label = {i["@id"]: i["label"] for i in items if i["@type"] == "loom:Entity"}
    aliases = {a["label"] for i in items for a in i.get("owl:sameAs", [])}
    relations = {
        (label[i["subject"]], i["loom:relation"], label[i["object"]])
        for i in items
        if i["@type"] == "loom:Statement"
    }
    return set(label.values()) | aliases, relations


async def test_the_export_holds_nothing_from_a_row_that_drew_on_an_item(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    plain = {
        "namespace": ENG,
        "agent": AGENT,
        "memory_key": "pairing",
        "value": "Alice pairs with Bob on reviews.",
        "entities": ["alice", "bob"],
        "relations": [["alice", "pairs_with", "bob"]],
        "labels": [],
    }
    assert (await w.ok("w", "memory.set", plain))["input_namespaces"] == []
    await writes.read(w.item_p)
    await writes.ok(
        "pricing-owner",
        "Carmen owns the price list with Dana.",
        entities=["carmen", "dana"],
        relations=[["carmen", "works_with", "dana"]],
        per_item_outcome="labelled",
    )
    await writes.ok(
        "pricing-review",
        "Erin reviews the price list with Frank.",
        entities=["erin", "frank"],
        relations=[["erin", "reviews_with", "frank"]],
    )
    (labelled,) = await writes.heads("pricing-owner")
    (kept,) = await writes.heads("pricing-review")
    assert labelled["namespace"] == kept["namespace"] == SHADOW
    assert kept_entries(kept["entries"]) == ["user:x#kept"]
    assert labelled["item_set_id"] and kept["item_set_id"]
    await drain()

    drawn = {"carmen", "dana", "erin", "frank"}
    for flags in (
        {},
        {"live_only": False},
        {"stored_names": True},
        {"live_only": False, "stored_names": True},
    ):
        entities, relations = await _graph(writes, **flags)
        assert {"alice", "bob"} <= entities and not drawn & entities, flags
        # A relation is stored under its canonical verb: its ends are what the test reads.
        assert relations and {(s, o) for s, _, o in relations} == {("alice", "bob")}, flags

"""Links of labelled documents, which their target's derived shadow stores: a links read
reaches a shadow row through its target, and the reader's label scope judges the row
itself. A link a labelled document asserts, or one that ends at it, is served from either
end to a reader of its label set, and a document of a set the reader lacks changes nothing
the reader is served."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import naming
from server.knowledge.app import item_links_read, link_targets
from tests.fixtures.links.link_world import ORG, LinkWorld

SHADOW = naming.shadow_of("pub")
OPEN, HIDDEN = 7, 8  # the reader may read the first label set, not the second
SEED = "docs/seed.md"
Q = "docs/q.md"
X = "docs/x.md"  # labelled under OPEN
H = "docs/h.md"  # labelled under HIDDEN


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> LinkWorld:
    w = LinkWorld(shadows={SHADOW: (OPEN,)})
    w.doc(SEED, title="Seed")
    w.doc(Q, title="Q")
    w.doc(X, ns=SHADOW, title="X", label_set_id=OPEN)
    w.doc(H, ns=SHADOW, title="H", label_set_id=HIDDEN)
    w.install(monkeypatch)
    return w


def edges(graph: dict[str, Any]) -> list[tuple[str, str]]:
    return sorted((e["from"], e["to"]) for e in graph["edges"])


def shown(graph: dict[str, Any]) -> dict[str, str]:
    """Each node's address and the namespace it shows."""
    return {n["address"]: n["namespace"] for n in graph["nodes"]}


async def test_a_link_a_labelled_document_asserts_is_served_where_it_ends(
    world: LinkWorld,
) -> None:
    """Fails when the owner check asks for reach on the shadow, which the gate refuses
    every caller: no link a labelled document asserts is ever served. A document of a set
    the reader lacks asserts nothing it is served, so the graph is the one a world without
    it answers; and a reader who holds no set of the shadow is served none."""
    world.link(X, X, SEED, ns=SHADOW)
    without = await world.get(SEED)
    world.link(H, H, SEED, ns=SHADOW)

    graph = await world.get(SEED)

    assert edges(graph) == [(X, SEED)]
    assert shown(graph) == {SEED: "pub", X: "pub"}
    assert graph["nodes"][0]["degree"] == 1
    assert graph == without
    world.shadows[SHADOW] = ()
    assert edges(await world.get(SEED)) == []


async def test_a_labelled_document_s_read_serves_its_links_to_its_target_s_documents(
    world: LinkWorld,
) -> None:
    """Fails when a link a labelled document asserts looks for its other end in the shadow
    alone, never in the namespace the document is shown in: `knowledge.get` of it serves
    none of its links to that namespace's documents. Its link to a document of a set the
    reader lacks stays out, and a link an ordinary document asserts toward it is served."""
    world.link(X, X, Q, ns=SHADOW)
    world.link(X, X, H, ns=SHADOW, relation="mentions")
    world.link(SEED, SEED, X)

    graph = await world.get(X, stored=SHADOW)

    assert edges(graph) == [(SEED, X), (X, Q)]
    assert shown(graph) == {X: "pub", Q: "pub", SEED: "pub"}


async def test_a_link_to_a_labelled_address_ends_at_the_readable_shadow_s_document(
    world: LinkWorld,
) -> None:
    """Fails when an ordinary document's link to a labelled document's address looks for
    it in the asserting namespace alone. A link to a document of a set the reader lacks
    reads as one that names nothing."""
    world.link(SEED, SEED, X)
    world.link(SEED, SEED, "docs/none.md", relation="mentions")
    without = await world.get(SEED)
    world.link(SEED, SEED, H, relation="mentions")

    graph = await world.get(SEED)

    assert edges(graph) == [(SEED, X)]
    assert shown(graph) == {SEED: "pub", X: "pub"}
    assert graph == without


async def test_a_labelled_document_named_by_address_seeds_a_read_of_several(
    world: LinkWorld,
) -> None:
    """Fails when a read that names items by address looks for each in its namespace's own
    documents and mirrors alone: a labelled document named seeds nothing, where a
    `knowledge.get` of its address reads it. One of a set the reader lacks stays absent."""
    world.link(X, X, Q, ns=SHADOW)
    world.link(H, H, Q, ns=SHADOW, relation="mentions")

    graph = await world.get_many([X, H])

    assert [n["address"] for n in graph["nodes"] if n["hop"] == 0] == [X]
    assert edges(graph) == [(X, Q)]


async def test_a_shadow_named_to_a_scope_is_read_through_its_target_s_label_scope(
    world: LinkWorld,
) -> None:
    """Fails when a scope reads a shadow it is handed (a search hit or a record served from
    it names the shadow until the reply presents its target) as a namespace of its own,
    whose rows the label scope then keeps whatever set they carry."""
    scope = await item_links_read.scope_for(ORG, "pub", also=[SHADOW])

    assert scope.namespaces == ("pub",)
    assert SHADOW in scope.owner_namespaces()
    heads = await item_links_read.head_rows(ORG, [(SHADOW, X), (SHADOW, H)])
    assert set(await item_links_read.visible(ORG, scope, heads.values())) == {(SHADOW, X)}


async def test_the_document_link_reads_reach_no_shadow_address() -> None:
    """`link_targets.readable` answers the document link reads, which serve what it keeps
    with no label check: it refuses a shadow's address as the gate refuses every caller a
    shadow, so no labelled document's address, state or title reaches them, and a read
    that judges a labelled row by its label scope asks for its target's address."""
    assert await link_targets.readable(ORG, [(SHADOW, X)]) == set()

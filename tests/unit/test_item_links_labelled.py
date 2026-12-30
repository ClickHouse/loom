"""Links of labelled documents, which their target's derived shadow stores: a links read
reaches a shadow row through its target, and the reader's label scope judges the row
itself. A link a labelled document asserts, or one that ends at it, is served from either
end to a reader of its label set, and a document of a set the reader lacks changes nothing
the reader is served."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth.namespace_labels import ShadowSet, ShadowSets
from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.app import entity_link_reads, item_links_read, link_targets
from server.knowledge.domain.addresses import key
from server.memory.app import entity_address_decide, entity_suggestions, run_reads
from server.memory.app.entity_read import Resolution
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
    that judges a labelled row by its label scope asks for its target's address. The
    caller reads `pub`, whose address it keeps."""
    assert await link_targets.readable(ORG, [("pub", X), (SHADOW, X)]) == {("pub", X)}


# --- the run's record of the rows a links answer serves ------------------------------------

# The entries of each label set, as the label sets' store holds them.
ENTRIES = {OPEN: ("vault#2",), HIDDEN: ("vault#2", "hr#1")}


@pytest.fixture
def label_sets(monkeypatch: pytest.MonkeyPatch) -> None:
    async def shadow_sets(org: str, wanted: Any) -> dict[str, ShadowSets]:
        return {
            s: ShadowSets(tuple(ShadowSet(i, ENTRIES[i]) for i in ids)) for s, ids in wanted.items()
        }

    monkeypatch.setattr(run_reads.namespace_labels, "shadow_sets", shadow_sets)


async def _recorded(served: request_work.Served) -> set[str]:
    """What the run's record of `served` adds to a write's label beside its namespaces."""
    entries, _ = await run_reads.label_entries(ORG, served)
    return {f"{e.namespace}#{e.incarnation}" for e in entries}


@pytest.mark.usefixtures("label_sets")
async def test_a_links_answer_notes_the_labelled_rows_it_serves_for_the_next_write(
    world: LinkWorld,
) -> None:
    """Fails when a links answer notes no row it serves: a bot's `knowledge.get` of SEED
    with `links` is served X's title and the attributes of the link X asserts, the run's
    record holds only `pub`, which the read's own document noted, and the bot's next write
    into `pub` carries no label. Each row is noted with the label columns its head read
    selected: X's set, which the write then carries, and no set of a row it was not
    served."""
    world.link(X, X, SEED, ns=SHADOW, attributes={"note": "from X"})
    world.link(SEED, SEED, Q)
    world.link(H, H, SEED, ns=SHADOW)

    with request_work.collect_served() as served:
        graph = await world.get(SEED)

    assert edges(graph) == [(SEED, Q), (X, SEED)]
    assert served.label_sets == {(SHADOW, OPEN)}
    assert served.namespaces == {"pub"}
    assert not served.fallback_shadows and not served.fallback_targets
    assert await _recorded(served) == {"vault#2"}


@pytest.mark.usefixtures("label_sets")
async def test_a_links_answer_notes_only_the_rows_its_fitted_graph_serves(
    world: LinkWorld,
) -> None:
    """A graph the reply budget cuts to the items read notes none of the links it leaves
    out, and a read of a labelled document's address alone, which reads no document, notes
    that document's row as it serves its node."""
    world.link(SEED, SEED, X)
    world.link(X, X, Q, ns=SHADOW)
    cut = item_links_read.Room(0, lambda g: len(g.edges), "reply_budget")

    with request_work.collect_served() as served:
        graph = await world.get(SEED, room=cut)

    assert edges(graph) == [] and graph["cut"] is not None
    assert served.label_sets == set() and served.namespaces == set()

    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=X, links={})
    with request_work.collect_served() as served:
        walk = await item_links_read.read_links(inp, call={})
        graph = item_links_read.answer_graph(walk, None).model_dump(mode="json")

    assert edges(graph) == [(SEED, X), (X, Q)]
    assert served.label_sets == {(SHADOW, OPEN)}
    assert await _recorded(served) == {"vault#2"}


async def test_a_capped_shadow_s_row_is_judged_by_its_entries_in_a_links_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A capped shadow, whose sets the loader did not all read, judges a row by the entries
    its `input_namespaces` hold. Fails when the head read does not select them: a link
    toward a labelled document the reader may read resolves to nothing."""
    entries = ("r1#0",)
    label = label_scope.label_identity(entries, 0)
    world.doc("docs/c.md", ns=SHADOW, label_set_id=label, input_namespaces=entries)
    world.doc("docs/d.md", ns=SHADOW, label_set_id=label, input_namespaces=("r1#0", "r2#0"))
    world.link(SEED, SEED, "docs/c.md")
    world.link(SEED, SEED, "docs/d.md", relation="mentions")

    def capped(targets: Any) -> LabelScope:
        return LabelScope(
            targets=tuple(sorted(set(targets or ()))),
            capped=frozenset({SHADOW}),
            org=ORG,
            admit=label_scope.AdmitContext(frozenset(entries)),
        )

    monkeypatch.setattr(world, "label_scope", capped)

    assert edges(await world.get(SEED)) == [(SEED, "docs/c.md")]


# --- mentions of an entity address ----------------------------------------------------

ENTITY = "entity:service/billing"


def _mentioned_by(monkeypatch: pytest.MonkeyPatch, *owners: tuple[str, str]) -> list[list[str]]:
    """The mention reads answer each of `owners`' mentions of ENTITY, in order, wherever
    the read binds its namespace; the namespaces each read bound."""
    bound: list[list[str]] = []
    ends = [entity_link_reads.MentionEnd(*owner, key(ORG, ENTITY)) for owner in owners]

    def read(keys: Any, readable: Any) -> list[Any]:
        bound.append(list(readable))
        return [e for e in ends if e.namespace in readable and e.end_key in keys]

    async def mention_examples(org: str, keys: Any, readable: Any) -> dict[int, list[Any]]:
        rows = read(keys, readable)
        return {rows[0].end_key: rows[:3]} if rows else {}

    async def mention_ends(org: str, keys: Any, readable: Any, *, limit: int) -> Any:
        rows = read(keys, readable)[:limit]
        return rows, len(rows)

    monkeypatch.setattr(entity_link_reads, "mention_examples", mention_examples)
    monkeypatch.setattr(entity_link_reads, "mention_ends", mention_ends)
    return bound


async def test_an_entity_suggestion_s_example_is_a_labelled_mention_for_a_reader_of_its_set(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the example of a name-only end, the first item the caller may read that
    mentions it, is a labelled document for a reader of another set, or is shown under
    its shadow, or is served with no row on the run's record, so a write drawn from the
    page carries no label. A reader of another set is shown no example."""
    bound = _mentioned_by(monkeypatch, (SHADOW, X))

    with request_work.collect_served() as served:
        assert await entity_suggestions._examples(ORG, "pub", [ENTITY]) == {ENTITY: ("pub", X)}
    assert SHADOW in bound[-1]
    assert served.label_sets == {(SHADOW, OPEN)}
    world.shadows[SHADOW] = (HIDDEN,)
    with request_work.collect_served() as served:
        assert await entity_suggestions._examples(ORG, "pub", [ENTITY]) == {}
    assert served.label_sets == set()


def _moving(monkeypatch: pytest.MonkeyPatch) -> None:
    """A decision's dry run resolves every mention it previews differently."""
    now = Resolution(targets=(), strength=None, outcome="unresolved")
    then = Resolution(targets=("entity:service/pay",), strength="strong", outcome="exact")

    async def preview_links(org: str, links: Any, change: Any) -> list[Any]:
        return [(now, then) for _ in links]

    monkeypatch.setattr(entity_address_decide.entity_read, "preview_links", preview_links)


async def test_an_address_decision_s_dry_run_lists_a_labelled_mention_for_a_reader_of_its_set(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a decision's dry run lists a labelled document's mention it resolves
    again for a reader of another set, or counts it, or lists it under its shadow, or
    serves it with no row on the run's record. A reader of another set is listed and
    counted nothing."""
    _mentioned_by(monkeypatch, (SHADOW, X))
    _moving(monkeypatch)
    change: Any = None

    with request_work.collect_served() as served:
        listed, moved, capped = await entity_address_decide.dry_run_mentions(
            ORG, "pub", change, [ENTITY]
        )
    assert [(r.namespace, r.item, r.address) for r in listed] == [("pub", X, ENTITY)]
    assert (moved, capped) == (1, False)
    assert served.label_sets == {(SHADOW, OPEN)}
    world.shadows[SHADOW] = (HIDDEN,)
    with request_work.collect_served() as served:
        got = await entity_address_decide.dry_run_mentions(ORG, "pub", change, [ENTITY])
    assert got == ([], 0, False) and served.label_sets == set()


async def test_a_dry_run_notes_a_labelled_mention_it_counts_past_those_it_lists(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a decision's dry run notes only the mentions it lists: a labelled
    document's mention past the first RE_RESOLVED_SHOWN still moves the count the answer
    serves, and the run's record holds no label set of it, so a write drawn from the
    count is stored with no label."""
    shown = entity_address_decide.RE_RESOLVED_SHOWN
    others = [f"docs/m{i:02d}.md" for i in range(shown)]
    for uri in others:
        world.doc(uri)
    _mentioned_by(monkeypatch, *(("pub", uri) for uri in others), (SHADOW, X))
    _moving(monkeypatch)
    change: Any = None

    with request_work.collect_served() as served:
        listed, moved, _ = await entity_address_decide.dry_run_mentions(
            ORG, "pub", change, [ENTITY]
        )

    assert [r.item for r in listed] == others and moved == shown + 1
    assert served.label_sets == {(SHADOW, OPEN)}

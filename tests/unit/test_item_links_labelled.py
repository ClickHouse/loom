"""Links of labelled documents, which their target's derived shadow stores: a links read
reaches a shadow row through its target, and the reader's label scope judges the row
itself. A link a labelled document asserts, or one that ends at it, is served from either
end to a reader of its label set, and a document of a set the reader lacks changes nothing
the reader is served."""

from __future__ import annotations

import itertools
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from server.auth import authz, reach
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import ShadowSet, ShadowSets
from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.identity.domain import relations
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.api.models_links import ExpandLinks
from server.knowledge.app import item_links_read, link_targets
from server.knowledge.domain.addresses import canonical, key
from server.knowledge.domain.item_links import LinkPosition
from server.knowledge.store import item_links as link_store
from server.memory.app import entity_address_decide, entity_suggestions, run_reads
from server.memory.app.entity_read import Resolution
from server.operations.base import Role
from server.settings import settings
from tests.fixtures.links.link_world import ORG, LinkWorld, next_call
from tests.unit import item_link_rows
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.principals import acting_as

SHADOW = naming.shadow_of("pub")
OPEN, HIDDEN = 7, 8  # the reader may read the first label set, not the second
SEED = "docs/seed.md"
Q = "docs/q.md"
X = "docs/x.md"  # labelled under OPEN
H = "docs/h.md"  # labelled under HIDDEN
P = "docs/p.md"
# The reader's check of a link's ends, before a world stands in for it.
_READABLE_ROWS = link_targets.readable_rows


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


OPS = "ops"
VAULT = "vault"  # a namespace a label scope that a check takes holds


@dataclass(frozen=True)
class Reads:
    """What one read by an operator leaves: its graph, the `namespace.platform_access`
    pairs, the checks the stored answer of an idempotent call records, the namespaces
    whose withheld copies were read and those the request's audience cut."""

    graph: dict[str, Any]
    audit: list[Any]
    checks: dict[Any, Any]
    withheld_reads: list[str]
    cut: list[str]

    def notes(self) -> tuple[list[Any], dict[Any, Any], list[str]]:
        return self.audit, self.checks, self.cut


def _operator_reads(
    world: LinkWorld,
    monkeypatch: pytest.MonkeyPatch,
    *,
    cut: frozenset[str] = frozenset(),
    unverified: frozenset[str] = frozenset(),
    taken: frozenset[str] = frozenset(),
) -> Callable[[], Awaitable[Reads]]:
    """`knowledge.get` of SEED with `links` by an operator whom platform grants admit on
    `pub` and `ops`, the namespaces the reader reads, under a group audience, and what it
    leaves. The reach check is the gate's own (`check_authorized`), its decision faked:
    the audience cuts each of `cut` as the gate's audience step does, the check of each of
    `unverified` could not read a grant (one of `cut` reaches the audience step all the
    same, which refuses it unverified), and that of each of `taken` takes a label scope
    whose build a platform grant admitted on VAULT. `world.withheld` holds the documents a
    read of their namespace leaves out."""
    world.reach.add(OPS)
    world.shadows[naming.shadow_of(OPS)] = (OPEN,)
    operator = AuthInfo(
        subject="sa:operator",
        org="operators",
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=True,
    )
    audience = reach.Reach(org=ORG, audience=reach.Audience("group", name="eng", sent="group:eng"))
    withheld_reads: list[str] = []

    async def claims(auth: Any, role: Role, org: str, namespace: str, **_: Any) -> bool:
        # A platform grant admits the operator on each namespace the reader reads.
        if namespace not in world.reach:
            raise PermissionError("no grant")
        if namespace in unverified:
            request_work.note_unreadable()
            if namespace not in cut:
                raise PermissionError("no grant read")
        if namespace in taken:
            request_work.note_platform_access(org, VAULT)
        if namespace in cut:
            reach.note_withheld(namespace)
            raise reach.AudienceWithheld("cut")
        return True

    async def served(org: str, namespace: str, uris: Any, **_: Any) -> list[str]:
        withheld_reads.append(namespace)
        return [u for u in uris if (namespace, u) not in world.withheld]

    monkeypatch.setattr(link_targets, "readable_rows", _READABLE_ROWS)
    monkeypatch.setattr(authz, "_check_authorized_claims", claims)
    monkeypatch.setattr(link_targets.copy_freshness, "served", served)

    async def read() -> Reads:
        withheld_reads.clear()
        with acting_as(operator), request_work.http_owner({}), reach.bound(audience):
            request_work.begin()
            with request_work.handler_checks_noted():
                graph = await world.get(SEED)
            return Reads(
                graph,
                request_work.take_platform_access(),
                request_work.handler_checks(),
                sorted(withheld_reads),
                sorted(reach.withheld_namespaces()),
            )

    return read


def _checked(*namespaces: str) -> dict[Any, Any]:
    """The checks a stored answer records for a read admitted on `namespaces`."""
    return {(ORG, ns): ("VIEWER", int(Role.VIEWER)) for ns in namespaces}


async def test_a_row_the_label_scope_drops_asks_no_reach_of_its_namespace(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the check of a links read asks the gate for the caller's reach of a row
    the label scope drops: an operator reads `pub` and `ops` through platform grants, and
    a document of a set it lacks, in `ops`'s shadow, asserts a link to SEED. Its check
    alone runs the gate on `ops`, which keeps the pair for a `namespace.platform_access`
    audit row and the check for the stored answer of an idempotent call, and reads the
    copies withheld in `ops`. A world without that document answers the same graph with
    none of them."""
    read = _operator_reads(world, monkeypatch)
    world.link(Q, Q, SEED)
    without = await read()
    hidden = "docs/ops-hidden.md"
    world.doc(hidden, ns=naming.shadow_of(OPS), label_set_id=HIDDEN)
    world.link(hidden, hidden, SEED, ns=naming.shadow_of(OPS))

    got = await read()

    assert edges(got.graph) == [(Q, SEED)]
    # `pub` is read in the owners' round and again once their check kept the row.
    assert (got.audit, got.checks, got.withheld_reads) == (
        [(ORG, "pub")],
        _checked("pub"),
        ["pub", "pub"],
    )
    assert got == without


def _asserted(world: LinkWorld, doc: str, *, withheld: bool = False) -> str:
    """`doc` stored in `ops`, asserting a link to SEED, left out of reads of `ops` when
    `withheld`."""
    world.doc(doc, ns=OPS)
    world.link(doc, doc, SEED, ns=OPS)
    if withheld:
        world.withheld.add((OPS, doc))
    return doc


async def test_a_withheld_row_leaves_no_audit_pair_or_recorded_check_of_its_namespace(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the gate's check of a namespace whose every row the read keeps is
    withheld still notes what it admitted: an operator reads `pub` and `ops` through
    platform grants, and a document of `ops` that a read of `ops` leaves out asserts a
    link to SEED. The label scope keeps its row, so the gate runs on `ops` before the
    withheld copies are read, and its notes would leave a `namespace.platform_access` pair
    and a recorded check of `ops` that a world without that document does not leave. The
    same document, served, notes both."""
    read = _operator_reads(world, monkeypatch)
    world.link(Q, Q, SEED)
    without = await read()
    hidden = _asserted(world, "docs/ops-withheld.md", withheld=True)

    got = await read()

    assert edges(got.graph) == [(Q, SEED)]
    assert (got.graph, *got.notes()) == (without.graph, *without.notes())
    assert got.notes() == ([(ORG, "pub")], _checked("pub"), [])
    world.withheld.clear()
    served = await read()
    assert edges(served.graph) == sorted([(Q, SEED), (hidden, SEED)])
    assert served.notes() == ([(ORG, OPS), (ORG, "pub")], _checked(OPS, "pub"), [])


async def test_a_namespace_with_a_row_kept_keeps_its_notes_beside_a_withheld_row(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace that holds a row the read keeps and one withheld leaves the notes of
    a world with the kept row alone: the withheld row neither adds nor drops one."""
    read = _operator_reads(world, monkeypatch)
    world.link(Q, Q, SEED)
    kept = _asserted(world, "docs/ops-kept.md")
    alone = await read()
    _asserted(world, "docs/ops-withheld.md", withheld=True)

    got = await read()

    assert edges(got.graph) == sorted([(Q, SEED), (kept, SEED)])
    assert (got.graph, *got.notes()) == (alone.graph, *alone.notes())
    assert got.notes() == ([(ORG, OPS), (ORG, "pub")], _checked(OPS, "pub"), [])


async def test_the_pairs_a_label_scope_the_check_took_noted_follow_a_row_kept(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check of `ops` takes a label scope whose build a platform grant admitted on
    VAULT: the read notes that pair with `ops`'s own while a row of `ops` is kept, and
    neither once its every row is withheld."""
    read = _operator_reads(world, monkeypatch, taken=frozenset({OPS}))
    world.link(Q, Q, SEED)
    _asserted(world, "docs/ops-kept.md")

    served = await read()
    world.withheld.add((OPS, "docs/ops-kept.md"))
    withheld = await read()

    assert served.audit == [(ORG, OPS), (ORG, "pub"), (ORG, VAULT)]
    assert withheld.audit == [(ORG, "pub")]


async def test_an_unverified_check_of_a_namespace_whose_rows_are_withheld_notes_nothing(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check of `ops` that could not read a grant refuses its row, here one withheld,
    and leaves what a world without that row leaves: no pair, no recorded check, no cut."""
    read = _operator_reads(world, monkeypatch, unverified=frozenset({OPS}))
    world.link(Q, Q, SEED)
    without = await read()
    _asserted(world, "docs/ops-withheld.md", withheld=True)

    got = await read()

    assert edges(got.graph) == [(Q, SEED)]
    assert (got.graph, *got.notes()) == (without.graph, *without.notes())
    assert got.notes() == ([(ORG, "pub")], _checked("pub"), [])


async def test_an_unverified_check_that_noted_a_cut_notes_it_again_only_for_a_row_kept(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check of `ops` that could not read a grant and that the request's audience then
    cut is unverified and noted the cut: the read notes it again for a row of `ops` the
    withheld-copies read keeps, and not for one withheld, whose read leaves what a world
    without that row leaves."""
    read = _operator_reads(world, monkeypatch, cut=frozenset({OPS}), unverified=frozenset({OPS}))
    world.link(Q, Q, SEED)
    without = await read()
    hidden = _asserted(world, "docs/ops-withheld.md", withheld=True)

    withheld = await read()
    world.withheld.discard((OPS, hidden))
    served = await read()

    assert (withheld.graph, *withheld.notes()) == (without.graph, *without.notes())
    assert withheld.notes() == ([(ORG, "pub")], _checked("pub"), [])
    assert edges(served.graph) == [(Q, SEED)]
    assert served.notes() == ([(ORG, "pub")], _checked("pub"), [OPS])


async def test_a_withheld_row_in_a_namespace_the_audience_cuts_marks_no_cut(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace the request's audience cuts is noted as cut for a row no
    read serves: the audience cuts `ops`, which the operator reads, and a document of
    `ops` that a read of `ops` leaves out asserts a link to SEED. The gate's check of
    `ops` notes the cut, which marks the reply's coverage, while a world without that
    document marks none. The same document, served to the operator, is cut as before."""
    read = _operator_reads(world, monkeypatch, cut=frozenset({OPS}))
    world.link(Q, Q, SEED)
    without = await read()
    hidden = _asserted(world, "docs/ops-withheld.md", withheld=True)

    got = await read()

    assert edges(got.graph) == [(Q, SEED)]
    assert (got.graph, *got.notes()) == (without.graph, *without.notes())
    assert got.cut == []
    world.withheld.discard((OPS, hidden))
    served = await read()
    assert edges(served.graph) == [(Q, SEED)]
    assert served.notes() == ([(ORG, "pub")], _checked("pub"), [OPS])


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
    entries, _ = await run_reads.label_entries(ORG, served, op="knowledge.get")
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
async def test_a_links_answer_notes_the_rows_its_fitted_graph_counts_without_serving(
    world: LinkWorld,
) -> None:
    """A graph the reply budget cuts to the items read serves no link, yet SEED's degree
    counts its link to X, which a reader without X's set is served as 0: the answer notes
    the rows of that link. A read of a labelled document's address alone, which reads no
    document, notes that document's row as it serves its node."""
    world.link(SEED, SEED, X)
    world.link(X, X, Q, ns=SHADOW)
    cut = item_links_read.Room(0, lambda g: len(g.edges), "reply_budget")

    with request_work.collect_served() as served:
        graph = await world.get(SEED, room=cut)

    assert edges(graph) == [] and graph["cut"] is not None
    [node] = graph["nodes"]
    assert (node["address"], node["degree"]) == (SEED, 1)
    assert served.label_sets == {(SHADOW, OPEN)}

    inp = KnowledgeGetInput(org=ORG, namespace="pub", source_uri=X, links={})
    with request_work.collect_served() as served:
        walk = await item_links_read.read_links(inp, call={})
        graph = item_links_read.answer_graph(walk, None).model_dump(mode="json")

    assert edges(graph) == [(SEED, X), (X, Q)]
    assert served.label_sets == {(SHADOW, OPEN)}
    assert await _recorded(served) == {"vault#2"}


@pytest.mark.usefixtures("label_sets")
async def test_a_node_s_degree_and_cuts_note_the_labelled_link_they_count_and_do_not_serve(
    world: LinkWorld,
) -> None:
    """Fails when an answer notes only the links it serves: SEED's degree and its cut's
    remainder count its link to X past `limit`, Q's degree, listed at hop 1 of a deeper
    walk the reply budget cuts after Q, counts Q's link to X, and a search expansion's cut
    counts SEED's link to X past its own limit. None of them serves X, yet each answer
    moves with X's set, so the run's record holds it."""
    world.link(SEED, SEED, Q, relation="mentions")  # served first
    world.link(SEED, SEED, X)

    with request_work.collect_served() as served:
        graph = await world.get(SEED, limit=1)
    assert edges(graph) == [(SEED, Q)]
    [seed] = [n for n in graph["nodes"] if n["address"] == SEED]
    assert (seed["degree"], seed["cut"]["remaining"]) == (2, 1)
    assert served.label_sets == {(SHADOW, OPEN)}

    scope = await item_links_read.scope_for(ORG, "pub")
    follows = {"pub": item_links_read.Following(relations.index(()))}
    with request_work.collect_served() as served:
        [got] = await item_links_read.expand(
            scope, [item_links_read.HitAt("pub", SEED)], ExpandLinks(), 1, follows
        )
    assert [item.node.address for item in got.linked] == [Q]
    assert got.cut is not None and got.cut.remaining == 1
    assert served.label_sets == {(SHADOW, OPEN)}

    world.doc(P, title="P")
    world.link(P, P, Q)
    world.link(Q, Q, X)
    one = item_links_read.Room(1, lambda g: len(g.edges), "reply_budget")
    with request_work.collect_served() as served:
        graph = await world.get(P, depth=2, room=one)
    assert edges(graph) == [(P, Q)]
    [q] = [n for n in graph["nodes"] if n["address"] == Q]
    assert q["degree"] == 3
    assert served.label_sets == {(SHADOW, OPEN)}


@pytest.mark.usefixtures("label_sets")
async def test_a_replayed_page_notes_the_labelled_assertion_its_node_s_state_reads(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a node's state reads a link the page neither serves nor counts: the node
    cap stops the first page after hop 1, the second replays the walk past SEED's links
    and, cut by the reply budget to A's link, lists E as `revised` past the revision X's
    assertion of B's link names. That page lists neither B nor its link, yet E's state
    moves with X's set, so the run's record holds it."""
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 3)
    # hop 2 walks its nodes by address key: A's link to E first
    a, b = sorted(["docs/a.md", "docs/b.md"], key=lambda uri: key(ORG, uri))
    e = "docs/e.md"
    world.doc(a)
    world.doc(b)
    world.doc(e, revision=2)
    world.link(SEED, SEED, a)
    world.link(SEED, SEED, b)
    world.link(a, a, e)
    world.link(X, b, e, ns=SHADOW, attributes={"revision": "1"})

    first = await world.get(SEED, depth=2)
    assert edges(first) == sorted([(SEED, a), (SEED, b)]) and first["cut"]["reason"] == "nodes"
    one = item_links_read.Room(1, lambda g: len(g.edges), "reply_budget")
    with request_work.collect_served() as served:
        graph = await world.call(first["cut"]["next"]["arguments"], room=one)

    assert edges(graph) == [(a, e)]
    assert {n["address"]: n["state"] for n in graph["nodes"]} == {SEED: "live", e: "revised"}
    assert served.label_sets == {(SHADOW, OPEN)}


@pytest.mark.usefixtures("label_sets")
async def test_a_node_s_own_next_notes_the_labelled_link_its_degree_counts_before_its_cursor(
    world: LinkWorld,
) -> None:
    """Fails when a node's own page past a position in its sorted block notes only the
    links past the position: SEED's second page serves its link to Q with `degree: 2`,
    which counts its link to X on the first page, so a continuation sent in another run
    moves with X's set, and that run's record holds it."""
    world.link(SEED, SEED, X, relation="mentions")  # served first
    world.link(SEED, SEED, Q)
    first = await world.get(SEED, limit=1)
    assert edges(first) == [(SEED, X)]

    with request_work.collect_served() as served:
        page = await world.call(next_call(first)["arguments"])

    assert edges(page) == [(SEED, Q)]
    [seed] = [n for n in page["nodes"] if n["address"] == SEED]
    assert seed["degree"] == 2
    assert served.label_sets == {(SHADOW, OPEN)}


@pytest.mark.usefixtures("label_sets")
async def test_a_replayed_page_notes_the_labelled_link_a_hub_it_does_not_list_counts(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a page that replays the walk notes only the nodes it lists: the node
    cap stops the first page after hop 1, and on the second B, which that page does not
    list, is a hub by its link to X and walks on to none of its links, which a reader
    without X's set would be served. The page moves with X's set, so the run's record
    holds it."""
    monkeypatch.setattr(settings, "knowledge_links_traverse_max_nodes", 3)
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 2)
    a, b, c, e = "docs/a.md", "docs/b.md", "docs/c.md", "docs/e.md"
    for uri in (a, b, c, e):
        world.doc(uri)
    world.link(SEED, SEED, a)
    world.link(SEED, SEED, b)
    world.link(a, a, e)
    world.link(b, b, c)
    world.link(b, b, X)

    first = await world.get(SEED, depth=2)
    assert edges(first) == sorted([(SEED, a), (SEED, b)]) and first["cut"]["reason"] == "nodes"
    with request_work.collect_served() as served:
        page = await world.call(first["cut"]["next"]["arguments"])

    assert edges(page) == [(a, e)]
    assert served.label_sets == {(SHADOW, OPEN)}


async def test_a_dropped_row_in_a_read_s_first_page_leaves_its_node_as_it_was(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when whether a read is bounded follows how full its pages were before the
    checks dropped rows: Q, read at hop 1 for a hub check of two links, holds five
    visible ones and keeps the first three, bounded, whatever places H's mention, of a
    set the reader lacks and first in Q's rows, takes on its pages."""
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 2)
    for uri in ("docs/a.md", "docs/b.md", "docs/c.md", "docs/d.md"):
        world.doc(uri)
        world.link(Q, Q, uri)
    world.link(SEED, SEED, Q)
    without = await world.get(SEED, depth=2)
    world.link(H, H, Q, ns=SHADOW, relation="mentions")  # first in Q's rows

    graph = await world.get(SEED, depth=2)

    [q] = [n for n in graph["nodes"] if n["address"] == Q]
    assert (q["degree"], q.get("degree_bounded"), q.get("hub")) == (3, True, True)
    assert graph == without


async def test_a_bounded_read_keeps_its_links_as_they_stand_up_to_its_last(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a bounded read joins into a link it keeps a form read past the last
    link it keeps: how far past it the last page reached follows the rows the checks
    dropped. The seed links F by a lead form first and a strong one last, with three
    links between; a read of two keeps F, B and C. Alone, its second page reaches F's
    strong form and F is kept strong; behind H's mention, of a set the reader lacks and
    first in the seed's rows, the pages fall one row later and F is kept lead."""
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 2)
    lead, item = "kb/f0", "docs/f0.md"
    between = sorted((f"docs/f{i}.md" for i in (3, 8, 35)), key=lambda u: key(ORG, u))
    assert key(ORG, lead) < key(ORG, between[0]) and key(ORG, between[-1]) < key(ORG, item)
    world.alias(lead, item, reason="lookup_form")
    world.link(SEED, SEED, lead, authority="lead", basis="inferred")
    for uri in (item, *between):
        world.doc(uri)
        world.link(SEED, SEED, uri)
    scope = await item_links_read.scope_for(ORG, "pub")
    seed = item_links_read.SeedRef("pub", SEED, SEED, "pub", (key(ORG, SEED),))
    terms = item_links_read.authority_terms(scope, "all")

    async def read() -> item_links_read.NodeLinks:
        got = await item_links_read.node_links(scope, [seed], [], terms, 2, hub_degree=2, skip=())
        return got[seed]

    alone = await read()
    world.link(H, H, SEED, ns=SHADOW, relation="mentions")
    behind = await read()

    def held(nl: item_links_read.NodeLinks) -> tuple[Any, ...]:
        links = [(x.other_address, x.authority, x.owners) for x in nl.links]
        return links, nl.degree, nl.degree_bounded, nl.last_key, nl.resolved

    assert [(x.other_address, x.authority) for x in alone.links] == [
        (between[0], "strong"),
        (between[1], "strong"),
        (lead, "lead"),
    ]
    assert (alone.degree, alone.degree_bounded) == (3, True)
    assert held(behind) == held(alone)


async def test_a_read_past_a_bounded_read_finds_more_only_in_a_visible_new_link(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`holds_more` over real reads: the seed links F by two address forms, the first
    sorting first and the second last, with three links between; a read of three keeps
    F, B, C and D. Fails when the read past D finds more in F's later form alone, or in a
    row of a set the reader lacks; a link X asserts there is more. Fails too when two
    nodes read past in one read do not each start at their own last link."""
    monkeypatch.setattr(settings, "knowledge_links_hub_degree", 2)
    first, item, later = "kb/f0", "docs/f0.md", "docs/f2.md"
    between = sorted((f"docs/f{i}.md" for i in (3, 8, 35)), key=lambda u: key(ORG, u))
    assert key(ORG, first) < key(ORG, between[0])
    assert key(ORG, between[-1]) < min(key(ORG, item), key(ORG, later))
    world.alias(first, item, reason="lookup_form")
    world.link(SEED, SEED, first)
    for uri in (item, *between):
        world.doc(uri)
        world.link(SEED, SEED, uri)
    scope = await item_links_read.scope_for(ORG, "pub")
    seed = item_links_read.SeedRef("pub", SEED, SEED, "pub", (key(ORG, SEED),))
    terms = item_links_read.authority_terms(scope, "strong")

    async def more() -> item_links_read.NodeLinks | None:
        got = await item_links_read.node_links(scope, [seed], [], terms, 3, hub_degree=2, skip=())
        assert got[seed].last_key == ("references", 1, key(ORG, between[-1]))
        past = await item_links_read.holds_more(
            scope, [(seed, got[seed])], [], terms, hub_degree=2, skip=()
        )
        return past.get(seed)

    assert await more() is None
    world.doc(later)
    world.link(H, SEED, later, ns=SHADOW)
    assert await more() is None
    world.link(X, SEED, later, ns=SHADOW)
    found = await more()
    assert found is not None and later in [x.other_address for x in found.links]

    # Two nodes read past in one read, each from its own last link.
    for uri in ("docs/q1.md", "docs/q2.md", "docs/q3.md"):
        world.doc(uri)
        world.link(Q, Q, uri)
    q = item_links_read.SeedRef("pub", Q, Q, "pub", (key(ORG, Q),))
    reads = await item_links_read.node_links(scope, [seed, q], [], terms, 1, hub_degree=2, skip=())
    world.pages.clear()
    both = await item_links_read.holds_more(
        scope, list(reads.items()), [], terms, hub_degree=2, skip=()
    )
    assert set(both) == {seed, q}
    assert world.pages[0].after == {
        s.keys[0]: LinkPosition(2, 0, *last)
        for s in (seed, q)
        if (last := reads[s].last_key) is not None
    }


async def test_a_read_past_nodes_that_kept_different_counts_reads_as_far_as_the_most(
    world: LinkWorld,
) -> None:
    """Two nodes read past in one read: the seed kept six links, three of them the first
    forms of items whose later forms alone lie past them, and Q kept two with one new link
    past. Fails when the read wants as few links as the node that kept fewest: the seed's
    three later forms then fill it, and the seed reads as holding more."""
    forms = [(f"kb/g{i}", f"docs/g{i}.md") for i in (1, 2, 3)]
    plain = [f"docs/h{i}.md" for i in (1, 3, 4)]
    kept = [first for first, _ in forms] + plain
    assert max(key(ORG, u) for u in kept) < min(key(ORG, later) for _, later in forms)
    for first, later in forms:
        world.alias(first, later, reason="lookup_form")
        world.doc(later)
        world.link(SEED, SEED, first)
        world.link(SEED, SEED, later)
    for uri in plain:
        world.doc(uri)
        world.link(SEED, SEED, uri)
    qs = sorted((f"docs/q{i}.md" for i in (1, 2, 3)), key=lambda u: key(ORG, u))
    for uri in qs:
        world.doc(uri)
        world.link(Q, Q, uri)
    scope = await item_links_read.scope_for(ORG, "pub")
    terms = item_links_read.authority_terms(scope, "strong")
    seed = item_links_read.SeedRef("pub", SEED, SEED, "pub", (key(ORG, SEED),))
    q = item_links_read.SeedRef("pub", Q, Q, "pub", (key(ORG, Q),))

    async def read(ref: item_links_read.SeedRef, want: int) -> item_links_read.NodeLinks:
        got = await item_links_read.node_links(scope, [ref], [], terms, want, hub_degree=2, skip=())
        return got[ref]

    reads = [(seed, await read(seed, 5)), (q, await read(q, 1))]
    assert [len(nl.links) for _, nl in reads] == [6, 2]
    assert all(nl.degree_bounded for _, nl in reads)

    more = await item_links_read.holds_more(scope, reads, [], terms, hub_degree=2, skip=())

    assert list(more) == [q] and [x.other_address for x in more[q].links] == [qs[-1]]


async def test_a_read_past_two_nodes_of_one_address_reads_each_from_its_own_last_link(
    world: LinkWorld,
) -> None:
    """The same address under `pub` and its derived shadow, a document of each, keyed
    alike: `disjoint` puts the two nodes in separate batches, so `holds_more` reads each
    past its own last link. Fails when it reads both in one read, where the one key holds
    one position and one node is read from the other's last link. The `pub` node kept two
    of three links and holds one more; the shadow's node kept all three and holds none."""
    world.doc(SEED, ns=SHADOW, title="Seed", label_set_id=OPEN)
    ends = sorted((f"docs/e{i}.md" for i in (1, 2, 3)), key=lambda u: key(ORG, u))
    for uri in ends:
        world.doc(uri)
        world.link(SEED, SEED, uri)
    scope = await item_links_read.scope_for(ORG, "pub")
    terms = item_links_read.authority_terms(scope, "strong")
    seed = item_links_read.SeedRef("pub", SEED, SEED, "pub", (key(ORG, SEED),))
    shadowed = item_links_read.SeedRef(SHADOW, SEED, SEED, "pub", (key(ORG, SEED),))

    async def read(ref: item_links_read.SeedRef, want: int) -> item_links_read.NodeLinks:
        got = await item_links_read.node_links(scope, [ref], [], terms, want, hub_degree=2, skip=())
        return got[ref]

    reads = [(seed, await read(seed, 1)), (shadowed, await read(shadowed, 2))]
    assert [len(nl.links) for _, nl in reads] == [2, 3]
    assert item_links_read.disjoint([seed, shadowed]) == [[seed], [shadowed]]
    world.pages.clear()

    more = await item_links_read.holds_more(scope, reads, [], terms, hub_degree=2, skip=())

    assert list(more) == [seed] and [x.other_address for x in more[seed].links] == [ends[-1]]
    assert [p.after for p in world.pages] == [
        {seed.keys[0]: LinkPosition(2, 0, *last)}
        for _, nl in reads
        if (last := nl.last_key) is not None
    ]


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
Mention = Callable[..., Awaitable[None]]
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


@pytest.fixture
def mentioned(world: LinkWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mention:
    """Store a mention of ENTITY by each of the world's documents named, `(namespace,
    address)`, in a clickhouse-local link table the mention reads run on, each link with
    its owner head's label set, as a write copies it."""
    kept = item_link_rows.kept(tmp_path)
    monkeypatch.setattr(link_store, "_default_client", lambda: kept)

    async def mention(*owners: tuple[str, str]) -> None:
        rows = [
            item_link_rows.link(
                uri, ENTITY, ns=ns, label_set_id=world.heads[(ns, uri)].label_set_id
            )
            for ns, uri in owners
        ]
        for batch in itertools.batched(rows, 200):  # within one statement's size bound
            await item_link_rows.insert(kept, "loom.item_links", list(batch))

    return mention


def _sorting_before(uri: str, n: int, form: str) -> list[str]:
    """`n` addresses of `form` whose mentions the link table holds before `uri`'s, in its
    key order: by the mentioning item's address key."""
    at = key(ORG, canonical(uri))
    found = (form.format(i) for i in itertools.count())
    return list(itertools.islice((u for u in found if key(ORG, canonical(u)) < at), n))


@needs_clickhouse
async def test_an_entity_suggestion_s_example_is_a_labelled_mention_for_a_reader_of_its_set(
    world: LinkWorld, mentioned: Mention
) -> None:
    """Fails when the example of a name-only end, the first item the caller may read that
    mentions it, is a labelled document for a reader of another set, or is shown under
    its shadow, or is served with no row on the run's record, so a write drawn from the
    page carries no label. A reader of another set is shown no example."""
    await mentioned((SHADOW, X))

    with request_work.collect_served() as served:
        assert await entity_suggestions._examples(ORG, "pub", [ENTITY]) == {ENTITY: ("pub", X)}
    assert served.label_sets == {(SHADOW, OPEN)}
    world.shadows[SHADOW] = (HIDDEN,)
    with request_work.collect_served() as served:
        assert await entity_suggestions._examples(ORG, "pub", [ENTITY]) == {}
    assert served.label_sets == set()


@needs_clickhouse
async def test_mentions_of_a_set_the_reader_lacks_take_no_place_in_the_example_read(
    world: LinkWorld, mentioned: Mention
) -> None:
    """Fails when the example read takes rows of a label set the reader lacks: three
    documents of HIDDEN that sort before X fill the read's three places, the visibility
    check drops all three and the end is shown no example, where a world without them
    shows X."""
    hidden = _sorting_before(X, 3, "docs/h{}.md")
    for uri in hidden:
        world.doc(uri, ns=SHADOW, label_set_id=HIDDEN)
    await mentioned(*((SHADOW, uri) for uri in hidden), (SHADOW, X))

    assert await entity_suggestions._examples(ORG, "pub", [ENTITY]) == {ENTITY: ("pub", X)}


def _moving(monkeypatch: pytest.MonkeyPatch) -> None:
    """A decision's dry run resolves every mention it previews differently."""
    now = Resolution(targets=(), strength=None, outcome="unresolved")
    then = Resolution(targets=("entity:service/pay",), strength="strong", outcome="exact")

    async def preview_links(org: str, links: Any, change: Any) -> list[Any]:
        return [(now, then) for _ in links]

    monkeypatch.setattr(entity_address_decide.entity_read, "preview_links", preview_links)


@needs_clickhouse
async def test_an_address_decision_s_dry_run_lists_a_labelled_mention_for_a_reader_of_its_set(
    world: LinkWorld, mentioned: Mention, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a decision's dry run lists a labelled document's mention it resolves
    again for a reader of another set, or counts it, or lists it under its shadow, or
    serves it with no row on the run's record. A reader of another set is listed and
    counted nothing."""
    await mentioned((SHADOW, X))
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


@needs_clickhouse
async def test_a_dry_run_notes_a_labelled_mention_it_counts_past_those_it_lists(
    world: LinkWorld, mentioned: Mention, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a decision's dry run notes only the mentions it lists: a labelled
    document's mention past the first RE_RESOLVED_SHOWN still moves the count the answer
    serves, and the run's record holds no label set of it, so a write drawn from the
    count is stored with no label."""
    shown = entity_address_decide.RE_RESOLVED_SHOWN
    others = _sorting_before(X, shown, "docs/m{}.md")
    for uri in others:
        world.doc(uri)
    await mentioned(*(("pub", uri) for uri in others), (SHADOW, X))
    _moving(monkeypatch)
    change: Any = None

    with request_work.collect_served() as served:
        listed, moved, _ = await entity_address_decide.dry_run_mentions(
            ORG, "pub", change, [ENTITY]
        )

    assert sorted(r.item for r in listed) == sorted(others) and moved == shown + 1
    assert served.label_sets == {(SHADOW, OPEN)}


@needs_clickhouse
async def test_a_mention_of_a_set_the_reader_lacks_does_not_clear_the_dry_run_s_cap(
    world: LinkWorld, mentioned: Mention, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the dry run's read takes rows of a label set the reader lacks: H's
    mention fills one of its MENTIONS_READ places, the visibility check drops it, and a
    read full of mentions the reader may read, more of which follow, answers as one that
    is not capped, where a world without H answers capped."""
    read = entity_address_decide.MENTIONS_READ
    readable = [f"docs/r{i:04d}.md" for i in range(read)]
    for uri in readable:
        world.doc(uri)
    assert key(ORG, canonical(H)) < max(key(ORG, canonical(u)) for u in readable)
    await mentioned((SHADOW, H), *(("pub", uri) for uri in readable))
    _moving(monkeypatch)
    change: Any = None

    _, moved, capped = await entity_address_decide.dry_run_mentions(ORG, "pub", change, [ENTITY])

    assert (moved, capped) == (read - 1, True)

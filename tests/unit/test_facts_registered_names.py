"""Facts reads in a namespace that registers relation verbs: each row and edge is served
under its registered name, a fact stored under the inverse is read both ways, and a
namespace with no registered verb, or whose ontology cannot be read, is served the
verbs as stored."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.domain import relation_map
from server.identity.domain.relation_map import RelationMap
from server.identity.domain.relations import RelationDef
from tests.unit.ch_fake import identity_answers_nothing

OWNS = RelationDef("owns", inverse="owned_by", aliases=("holds",))
RENTS = RelationDef("rents")
RMAP = relation_map.build([OWNS, RENTS])
SEEN = datetime(2026, 2, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each walk is read afresh, no write is in flight, the identity joins no name, and
    the relink pass has not reached the namespace."""
    from server.memory.app import facts as facts_handlers
    from server.memory.app import graph_write_marks

    facts_handlers.reset_traverse_cache()

    async def _never_written(org: str, ns: str, *, wait_s: float) -> graph_write_marks.LastWrite:
        return graph_write_marks.LastWrite(written=None, started=datetime.now(UTC))

    async def _unsupported(org: str, ns: str) -> bool:
        return False

    monkeypatch.setattr(graph_write_marks, "last_write", _never_written)
    monkeypatch.setattr(facts_handlers, "_needs_support", _unsupported)
    identity_answers_nothing(monkeypatch)


def _registered(monkeypatch: pytest.MonkeyPatch, rmap: RelationMap | Exception) -> None:
    """The namespace's ontology snapshot holds `rmap`, or its read raises it."""
    from server.identity.app import namespace_ontology

    async def snapshot(org: str, namespace: str) -> Any:
        if isinstance(rmap, Exception):
            raise rmap
        return SimpleNamespace(relation_map=rmap)

    monkeypatch.setattr(namespace_ontology, "load_snapshot", snapshot)


class TriplesCH:
    """Answers a page of relations, a hop or a frontier with `rows`, any other read with
    none, and records every statement."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.calls.append((sql, dict(params or {})))
        read = "loom.entity_triples" in sql and ("{lim:UInt32}" in sql or "frontier" in sql)
        return [dict(r) for r in self.rows] if read else []

    def triple_reads(self) -> list[tuple[str, dict[str, Any]]]:
        return [(s, p) for s, p in self.calls if "loom.entity_triples" in s]


def _stored(subject: str, relation: str, object: str, co_occur: int = 1) -> dict[str, Any]:
    return {
        "subject": subject,
        "relation": relation,
        "object": object,
        "co_occur": co_occur,
        "last_seen": SEEN,
        "provenance_tier": "extracted",
    }


async def _list(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], **ask: Any
) -> tuple[Any, TriplesCH]:
    from server.memory.api.models_facts import FactsListInput
    from server.memory.app import facts as facts_handlers

    ch = TriplesCH(rows)
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_list(FactsListInput(org="o", namespace="n", **ask))
    return out, ch


def _served(out: Any) -> list[tuple[Any, ...]]:
    return [
        (r.subject, r.relation, r.object, r.co_occur, r.via_inverse, r.read_from) for r in out.rows
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ask",
    [
        {},
        {"subject": "bob"},
        {"subject": "bob", "object": "acme"},
        {"entity": "acme"},
        {"relation": "rents"},
        {"relation": "leases", "subject": "bob"},
    ],
)
async def test_a_read_a_registered_verb_reads_in_one_form_runs_the_unoriented_statement(
    monkeypatch: pytest.MonkeyPatch, ask: dict[str, Any]
) -> None:
    # Fails when a read that is not over a registered relation with more than one form or
    # an inverse sends a statement other than the one a namespace with no verb sends.
    _registered(monkeypatch, relation_map.IDENTITY)
    _, plain = await _list(monkeypatch, [], **ask)
    _registered(monkeypatch, RMAP)
    _, named = await _list(monkeypatch, [], **ask)
    assert named.triple_reads() == plain.triple_reads()
    assert "relation IN {fwd" not in str(named.triple_reads())


@pytest.mark.asyncio
async def test_a_side_anchored_read_serves_each_row_under_its_own_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The anchored end stays on its side.
    _registered(monkeypatch, RMAP)
    rows = [_stored("bob", "hold", "acme"), _stored("bob", "own_by", "globex")]
    out, _ = await _list(monkeypatch, rows, subject="bob")
    assert _served(out) == [
        ("bob", "owns", "acme", 1, False, None),
        ("bob", "owned_by", "globex", 1, False, None),
    ]
    assert out.rows[0].relation_stored == "hold" and out.rows[1].relation_stored is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ask", [{}, {"entity": "acme"}, {"subject": "bob", "object": "acme"}], ids=str
)
async def test_an_unsided_read_serves_an_inverse_row_swapped_and_merges_the_fact(
    monkeypatch: pytest.MonkeyPatch, ask: dict[str, Any]
) -> None:
    # `bob owns acme` and `acme owned_by bob` are one fact.
    _registered(monkeypatch, RMAP)
    rows = [_stored("bob", "own", "acme", 2), _stored("acme", "own_by", "bob", 3)]
    out, _ = await _list(monkeypatch, rows, **ask)
    assert _served(out) == [("bob", "owns", "acme", 5, True, "owned_by")]
    dumped = out.model_dump(mode="json")["rows"][0]
    assert dumped["relation_stored"] == "own_by" and "_stored" not in dumped


@pytest.mark.asyncio
async def test_a_trivial_relation_is_served_under_the_name_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One stored form reads in `list_sql`'s statement, served under the registered name.
    _registered(monkeypatch, RMAP)
    out, ch = await _list(monkeypatch, [_stored("bob", "rent", "flat")], relation="rents")
    ((sql, params),) = ch.triple_reads()
    assert "relation = {rel:String}" in sql and params["rel"] == "rent"
    assert _served(out) == [("bob", "rents", "flat", 1, False, None)]
    assert "via_inverse" not in out.model_dump()["rows"][0]


def _oriented_row(
    subject: str,
    object: str,
    *,
    via: int,
    stored: list[str],
    co_occur: int = 1,
    relation: str = "owned_by",
) -> dict[str, Any]:
    return {
        "subject": subject,
        "relation": relation,
        "object": object,
        "co_occur": co_occur,
        "last_seen": SEEN,
        "provenance_tier": "extracted",
        "via_inverse": via,
        "stored_relations": stored,
    }


@pytest.mark.asyncio
async def test_a_relation_with_an_inverse_reads_both_halves_in_the_orientation_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `owned_by` reads its own facts as stated and those of `owns` and `holds` with the
    # ends swapped, the asked side on its side in both halves.
    _registered(monkeypatch, RMAP)
    rows = [
        _oriented_row("acme", "bob", via=1, stored=["hold", "own_by"], co_occur=4),
        _oriented_row("acme", "carol", via=0, stored=["own_by"]),
    ]
    out, ch = await _list(monkeypatch, rows, relation="Owned By", subject="acme")
    ((sql, params),) = ch.triple_reads()
    assert params["fwd"] == ["own_by"] and params["bwd"] == ["hold", "own"]
    assert params["shown"] == "owned_by" and params["subj"] == ["acme"]
    assert "subject IN {subj:Array(String)}" in sql and "object IN {subj:Array(String)}" in sql
    assert "relation = {rel:String}" not in sql
    # The halves share no form, so the backward one leaves no row out.
    assert "NOT (relation IN {fwd" not in sql
    assert _served(out) == [
        ("acme", "owned_by", "bob", 4, True, "owns"),
        ("acme", "owned_by", "carol", 1, False, None),
    ]
    assert [r.relation_stored for r in out.rows] == ["hold", None]
    assert out.rows[0]._stored == ("hold", "own_by")


class SourcedCH(TriplesCH):
    """`TriplesCH` that answers the read of the memories behind stored triples with
    `sources`, and records the query tag of every statement."""

    def __init__(self, rows: list[dict[str, Any]], sources: list[dict[str, Any]]) -> None:
        super().__init__(rows)
        self.sources = sources
        self.tags: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        from server.core.ch import current_query_tag

        self.tags.append(current_query_tag())
        if "loom.entity_triple_memories" in sql:
            self.calls.append((sql, dict(params or {})))
            return [dict(r) for r in self.sources]
        return await super().query_all(sql, params)


@pytest.mark.asyncio
async def test_an_unsided_symmetric_read_lists_each_rows_own_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the sources of an unsided read of a symmetric verb are looked up in both
    # orientations: the read serves each fact once, as stated, so `ann married_to bob`
    # would also carry the memory behind `bob wed_to ann`, and the reverse.
    from server.memory.api.models_facts import FactsListInput
    from server.memory.app import facts as facts_handlers

    _registered(
        monkeypatch,
        relation_map.build([RelationDef("married_to", inverse="married_to", aliases=("wed_to",))]),
    )
    rows = [
        _oriented_row("ann", "bob", via=0, stored=["marri_to"], relation="married_to"),
        _oriented_row("bob", "ann", via=0, stored=["wed_to"], relation="married_to"),
    ]
    sources = [
        {"subject": "ann", "relation": "marri_to", "object": "bob", "source_keys": ["k-ann"]},
        {"subject": "bob", "relation": "wed_to", "object": "ann", "source_keys": ["k-bob"]},
    ]
    ch = SourcedCH(rows, sources)
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_list(
        FactsListInput(
            org="o", namespace="n", entity="ann", relation="married_to", include_sources=True
        )
    )
    page = next(p for s, p in ch.calls if "{lim:UInt32}" in s)
    assert "bwd" not in page
    assert [(r.subject, r.object, r.source_keys) for r in out.rows] == [
        ("ann", "bob", ["k-ann"]),
        ("bob", "ann", ["k-bob"]),
    ]
    read_tags = [t for (s, _), t in zip(ch.calls, ch.tags, strict=True) if "memories" in s]
    assert read_tags == ["facts.oriented"]


MARRIED = relation_map.build([RelationDef("married_to", inverse="married_to")])


@pytest.mark.asyncio
async def test_a_pair_read_of_a_symmetric_verb_reads_both_halves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a read of a verb that is its own inverse by both ends reads its facts as
    # stated only: `subject=ann object=bob` would miss `bob married_to ann`, which
    # `subject=ann` lists.
    _registered(monkeypatch, MARRIED)
    rows = [_oriented_row("ann", "bob", via=1, stored=["marri_to"], relation="married_to")]
    out, ch = await _list(monkeypatch, rows, relation="married_to", subject="ann", object="bob")
    ((sql, params),) = ch.triple_reads()
    assert params["fwd"] == params["bwd"] == ["marri_to"]
    assert "object IN {subj:Array(String)}" in sql and "subject IN {obj:Array(String)}" in sql
    # Both halves read `marri_to`: the backward one leaves out the rows the forward reads.
    assert "NOT (relation IN {fwd:Array(String)}" in sql
    assert _served(out) == [("ann", "married_to", "bob", 1, True, "married_to")]


@pytest.mark.asyncio
async def test_a_stored_triple_both_halves_match_carries_its_keys_to_the_forward_row() -> None:
    # Fails when the sources of a symmetric verb's stored triple are keyed in both
    # orientations. With `ann` and `ann smith` one entity, `subject=ann` serves each of
    # `ann married_to ann smith` and `ann smith married_to ann` from its own stored row, as
    # stated (`_oriented_halves`), so each carries its own row's memory alone.
    from server.memory.api.models_facts import FactsListInput
    from server.memory.app import facts as facts_handlers

    wed = MARRIED.forms("marri_to")
    assert wed is not None
    page = [
        _oriented_row("ann", "ann smith", via=0, stored=["marri_to"], relation="married_to"),
        _oriented_row("ann smith", "ann", via=0, stored=["marri_to"], relation="married_to"),
    ]
    sources = [
        {"subject": "ann", "relation": "marri_to", "object": "ann smith", "source_keys": ["k-1"]},
        {"subject": "ann smith", "relation": "marri_to", "object": "ann", "source_keys": ["k-2"]},
    ]
    ask = FactsListInput(org="o", namespace="n", subject="ann", relation="married_to")
    keys = await facts_handlers._oriented_source_keys(SourcedCH([], sources), ask, page, wed)
    assert keys == {
        ("ann", "married_to", "ann smith"): ["k-1"],
        ("ann smith", "married_to", "ann"): ["k-2"],
    }


@pytest.mark.asyncio
async def test_an_oriented_read_is_tagged_and_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    # Fails when the statements of a read over a relation's halves cannot be told apart in
    # `system.query_log`, or the read is not counted; a read of one form is neither.
    from server.core.ch import query_tag
    from server.memory.api.models_facts import FactsListInput
    from server.memory.app import facts as facts_handlers
    from server.observability import metrics

    counted: list[None] = []
    monkeypatch.setattr(metrics, "record_oriented_read", lambda: counted.append(None))
    _registered(monkeypatch, RMAP)

    async def read(**ask: Any) -> SourcedCH:
        ch = SourcedCH([], [])
        monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
        with query_tag("facts.list req-1"):
            await facts_handlers.handle_facts_list(FactsListInput(org="o", namespace="n", **ask))
        return ch

    def tags(ch: SourcedCH) -> list[str]:
        return [t for (s, _), t in zip(ch.calls, ch.tags, strict=True) if "{lim:UInt32}" in s]

    oriented = await read(relation="owned_by", subject="acme")
    assert tags(oriented) == ["facts.list req-1 facts.oriented"] and len(counted) == 1
    plain = await read(relation="rents")
    assert tags(plain) == ["facts.list req-1"] and len(counted) == 1


@pytest.mark.asyncio
async def test_a_failed_ontology_read_serves_the_verbs_as_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The read degrades to the stored names, and says so.
    from server.observability import degradations

    _registered(monkeypatch, RuntimeError("snapshot down"))
    rows = [_stored("acme", "own_by", "bob")]
    with degradations.unit():
        out, ch = await _list(monkeypatch, rows, relation="owned_by")
        notes = degradations.current()
    assert any(n.startswith("facts.list: ontology_unread") for n in notes)
    assert ch.triple_reads()[0][1]["rel"] == "own_by"
    assert _served(out) == [("acme", "own_by", "bob", 1, False, None)]


@pytest.mark.asyncio
async def test_a_form_two_verbs_store_as_is_served_as_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clash = relation_map.build([RelationDef("leads"), RelationDef("guides", aliases=("lead",))])
    _registered(monkeypatch, clash)
    out, _ = await _list(monkeypatch, [_stored("ann", "lead", "team")])
    assert _served(out) == [("ann", "lead", "team", 1, False, None)]


@pytest.mark.asyncio
async def test_a_value_read_the_other_way_is_never_marked_not_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Cardinality holds per stored subject: the single-valued probe reads the stored
    # form of a row, and a row read the other way is skipped.
    from server.identity.app import namespace_ontology
    from server.memory.api.models_facts import FactRow, FactsListInput
    from server.memory.app import facts as facts_handlers
    from server.memory.app.identity import EntityIdentity
    from server.memory.domain.entity_identity import Cluster

    async def declared(org: str, namespace: str) -> dict[str, str]:
        return {"own_by": "one"}

    monkeypatch.setattr(namespace_ontology, "load_relation_cardinality", declared)
    cluster = Cluster(display_name="acme", names=("acme", "acme inc"), hidden={}, same=None)
    identity = EntityIdentity(
        org="o", namespace="n", by_name={"acme": cluster, "acme inc": cluster}
    )

    def row(subject: str, object: str, *, stored: str, via: bool, day: int) -> FactRow:
        r = FactRow(
            subject=subject,
            relation="owned_by",
            object=object,
            co_occur=1,
            last_seen=datetime(2026, 1, day, tzinfo=UTC),
            via_inverse=via,
        )
        r._stored = (stored,)
        return r

    rows = [
        row("acme", "bob", stored="own_by", via=False, day=1),
        row("acme inc", "carol", stored="own_by", via=False, day=2),
        row("acme", "dan", stored="own", via=True, day=3),
    ]
    await facts_handlers._one_current_across_names(
        FactsListInput(org="o", namespace="n"), rows, identity, probe=lambda r: r._stored[0]
    )
    assert [r.current for r in rows] == [False, True, True]


@pytest.mark.asyncio
async def test_a_related_read_binds_the_inverse_forms_so_their_neighbours_swap_sides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_facts import FactsRelatedInput
    from server.memory.app import facts as facts_handlers

    async def related(rmap: RelationMap) -> tuple[str, dict[str, Any]]:
        _registered(monkeypatch, rmap)
        ch = TriplesCH([])
        monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
        await facts_handlers.handle_facts_related(
            FactsRelatedInput(org="o", namespace="n", entity="acme")
        )
        return ch.triple_reads()[0]

    plain_sql, plain_params = await related(relation_map.IDENTITY)
    sql, params = await related(RMAP)
    assert "'object' AS side" in plain_sql and not any(k.startswith("inv") for k in plain_params)
    assert params["inv"] == ["own_by"] and "'subject', 'object') AS side" in sql
    # A map with no inverse form reads as a namespace with no verb.
    assert await related(relation_map.build([RENTS])) == (plain_sql, plain_params)


def _edge(src: str, dst: str, relation: str, direction: str) -> dict[str, Any]:
    return {
        "src": src,
        "dst": dst,
        "relation": relation,
        "direction": direction,
        "pair_co_occur": 1,
        "provenance": "extracted",
        "valid_from": None,
        "valid_to": None,
    }


@pytest.mark.asyncio
async def test_a_typed_walk_reads_the_inverse_and_serves_its_edges_as_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A walk over `owned_by` reads `owns`, `holds` and `owned_by`, and serves `bob owns
    # acme` as acme's `owned_by` edge out to bob.
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    _registered(monkeypatch, RMAP)
    ch = TriplesCH([_edge("acme", "bob", "own", "in")])
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(
            org="o", namespace="n", seed_entity="acme", relations=["owned_by"], max_hops=1
        )
    )
    first_hop = ch.triple_reads()[0][1]
    assert first_hop["rels"] == ["hold", "own", "own_by"]
    (bob,) = [n for n in out.nodes if n.entity == "bob"]
    assert (bob.via_relation, bob.via_direction) == ("owned_by", "out")
    assert bob.via_inverse and bob.read_from == "owns" and bob.relation_stored == "own"


@pytest.mark.asyncio
async def test_a_labeled_walk_serves_each_verbs_name(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    _registered(monkeypatch, RMAP)
    ch = TriplesCH([_edge("acme", "bob", "own_by", "out")])
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    out = await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(org="o", namespace="n", seed_entity="acme", labeled=True, max_hops=1)
    )
    assert "rels" not in ch.triple_reads()[0][1]
    (bob,) = [n for n in out.nodes if n.entity == "bob"]
    assert (bob.via_relation, bob.via_direction, bob.read_from) == ("owns", "in", "owned_by")


@pytest.mark.asyncio
async def test_a_walk_memo_is_not_reused_once_the_map_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    walk = FactsTraverseInput(org="o", namespace="n", seed_entity="acme", relations=["owns"])
    renamed = relation_map.build([RelationDef("owns", inverse="held_by"), RENTS])
    assert facts_handlers._traverse_key(walk, follow=None, rmap=RMAP) != (
        facts_handlers._traverse_key(walk, follow=None, rmap=renamed)
    )

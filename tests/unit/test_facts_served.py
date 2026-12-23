"""`facts_served`: the rows and edges of a facts read under the namespace's registered
relation names, and the rows of one served fact merged into one."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from server.identity.domain import relation_map
from server.identity.domain.relations import RelationDef
from server.memory.api.models_facts import FactRow, FactsListInput, SourceRef
from server.memory.app.facts_served import anchor_of, asked_forms, serve_edges, serve_rows
from server.memory.store.graph_support import SOURCE_KEYS

OWNS = RelationDef("owns", inverse="owned_by", aliases=("holds",))
RMAP = relation_map.build([OWNS])
EARLY = datetime(2026, 1, 1, tzinfo=UTC)
LATE = datetime(2026, 3, 1, tzinfo=UTC)


def _row(subject: str, relation: str, object: str, **fields: Any) -> FactRow:
    row = FactRow(
        subject=subject,
        relation=relation,
        object=object,
        co_occur=fields.pop("co_occur", 1),
        last_seen=fields.pop("last_seen", EARLY),
        **fields,
    )
    row._stored = (relation,)
    return row


def test_the_anchor_is_the_entity_then_both_ends_then_one() -> None:
    def anchor(**ends: str) -> str:
        return anchor_of(FactsListInput(org="o", namespace="n", **ends))

    assert anchor(entity="acme", subject="bob") == "entity"
    assert anchor(subject="bob", object="acme") == "pair"
    assert anchor(object="acme") == anchor(subject="bob") == "side"
    assert anchor() == "none"


def test_the_relation_asked_is_read_in_its_stored_form() -> None:
    assert asked_forms(RMAP, "Owned By") == RMAP.forms("own_by")
    assert asked_forms(RMAP, "rents") is None
    assert asked_forms(RMAP, None) is None


def test_a_fact_stored_both_ways_is_one_row_under_the_name() -> None:
    rows = [
        _row("bob", "own", "acme", co_occur=2, provenance="inferred", source_keys=["k1"]),
        _row(
            "acme",
            "own_by",
            "bob",
            co_occur=3,
            last_seen=LATE,
            provenance="extracted",
            subject_type="account",
            source_keys=["k2", "k1"],
        ),
    ]
    (row,) = serve_rows(rows, RMAP, asked=None, anchor="none")
    assert (row.subject, row.relation, row.object) == ("bob", "owns", "acme")
    assert (row.co_occur, row.last_seen, row.provenance) == (5, LATE, "extracted")
    assert row.object_type == "account", "the swapped row's subject type is the object's"
    assert row.source_keys == ["k1", "k2"]
    assert row.via_inverse and row.read_from == "owned_by"
    assert row.relation_stored == "own_by"
    assert row._stored == ("own", "own_by")


def test_a_side_anchored_read_serves_the_inverse_name_with_the_ends_as_stored() -> None:
    (row,) = serve_rows([_row("acme", "own_by", "bob")], RMAP, asked=None, anchor="side")
    assert (row.subject, row.relation, row.object) == ("acme", "owned_by", "bob")
    assert not row.via_inverse and row.read_from is None and row.relation_stored is None


def test_an_alias_row_names_its_stored_form_and_a_form_outside_the_map_stays() -> None:
    held, rented = serve_rows(
        [_row("bob", "hold", "acme"), _row("bob", "rent", "flat")],
        RMAP,
        asked=None,
        anchor="none",
    )
    assert (held.relation, held.relation_stored, held.via_inverse) == ("owns", "hold", False)
    assert (rented.relation, rented.relation_stored) == ("rent", None)


def test_merged_rows_are_stale_or_not_current_only_when_both_are() -> None:
    rows = [
        _row(
            "bob",
            "own",
            "acme",
            stale=True,
            current=False,
            not_current_reason="identity: bob is the same entity as robert",
            sources=[SourceRef(memory_key="k1", status="live")],
        ),
        _row(
            "acme",
            "own_by",
            "bob",
            stale=False,
            current=True,
            sources=[
                SourceRef(memory_key="k1", status="live"),
                SourceRef(memory_key="k2", status="live"),
            ],
        ),
    ]
    (row,) = serve_rows(rows, RMAP, asked=None, anchor="pair")
    assert not row.stale and not row.current
    assert row.not_current_reason == "identity: bob is the same entity as robert"
    assert [ref.memory_key for ref in row.sources] == ["k1", "k2"]


def test_a_merged_row_keeps_as_many_sources_as_source_keys_as_a_row_read_alone() -> None:
    def keyed(subject: str, relation: str, object: str, first: int) -> FactRow:
        keys = [f"k{i}" for i in range(first, first + SOURCE_KEYS)]
        refs = [SourceRef(memory_key=k, status="active") for k in keys]
        return _row(subject, relation, object, source_keys=keys, sources=refs)

    rows = [keyed("bob", "own", "acme", 0), keyed("acme", "own_by", "bob", 5)]
    (row,) = serve_rows(rows, RMAP, asked=None, anchor="none")
    assert row.source_keys == [f"k{i}" for i in range(SOURCE_KEYS)]
    assert [ref.memory_key for ref in row.sources] == row.source_keys


def test_an_identity_map_serves_the_rows_as_read() -> None:
    rows = [_row("bob", "own", "acme"), _row("acme", "own_by", "bob")]
    assert serve_rows(rows, relation_map.IDENTITY, asked=None, anchor="none") == rows


def test_the_new_fields_are_omitted_at_their_defaults_and_the_stored_forms_never() -> None:
    plain = _row("bob", "own", "acme").model_dump()
    assert not {"via_inverse", "read_from", "relation_stored", "_stored"} & plain.keys()
    (merged,) = serve_rows([_row("acme", "own_by", "bob")], RMAP, asked=None, anchor="none")
    dumped = merged.model_dump(mode="json")
    assert dumped["via_inverse"] is True and dumped["read_from"] == "owned_by"
    assert "_stored" not in dumped and "own_by" not in str(dumped["relation"])


def _edge(src: str, dst: str, relation: str, direction: str, **fields: Any) -> dict[str, Any]:
    return {"src": src, "dst": dst, "relation": relation, "direction": direction, **fields}


def test_a_walk_asked_for_one_name_serves_its_inverse_edges_flipped_and_merged() -> None:
    asked = RMAP.forms("own_by")
    assert asked is not None
    edges = serve_edges(
        [
            _edge("acme", "bob", "own_by", "out", pair_co_occur=2, provenance="inferred"),
            _edge("acme", "bob", "hold", "in", pair_co_occur=1, provenance="extracted"),
            _edge("acme", "flat", "rent", "out", pair_co_occur=1),
        ],
        [asked],
        RMAP,
    )
    owned, rented = edges
    assert owned["relation"] == "owned_by" and owned["direction"] == "out"
    assert owned["pair_co_occur"] == 3 and owned["provenance"] == "extracted"
    assert owned["via_inverse"] is True and owned["read_from"] == "owns"
    assert owned["relation_stored"] == "hold"
    assert rented == _edge("acme", "flat", "rent", "out", pair_co_occur=1)


def test_merged_edges_keep_an_open_validity_bound_open() -> None:
    asked = RMAP.forms("own")
    assert asked is not None
    (edge,) = serve_edges(
        [
            _edge("bob", "acme", "own", "out", valid_from=EARLY, valid_to=None),
            _edge("bob", "acme", "own_by", "in", valid_from=LATE, valid_to=LATE),
        ],
        [asked],
        RMAP,
    )
    assert edge["valid_from"] == EARLY and edge["valid_to"] is None


def test_a_walk_over_every_typed_edge_serves_each_verbs_name() -> None:
    (edge,) = serve_edges([_edge("acme", "bob", "own_by", "out")], [], RMAP)
    assert (edge["relation"], edge["direction"], edge["read_from"]) == ("owns", "in", "owned_by")
    rows = [_edge("acme", "bob", "own_by", "out")]
    assert serve_edges(rows, []) == rows

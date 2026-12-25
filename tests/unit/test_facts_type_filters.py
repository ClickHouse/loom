"""Facts reads filtered by entity type: `facts.list`'s `subject_type` and `object_type`,
`facts.related`'s `neighbor_type` and `facts.traverse`'s `node_types` serve only the
entities whose label lies in the type asked or one of its subtypes, on the end each row
is served on; a filter that cannot be decided refuses, or serves the rows it labelled
and says the answer is cut, and never serves an unfiltered row."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError, ValidationError
from server.identity.domain import relation_map, type_tree
from server.identity.domain.relations import RelationDef
from server.identity.domain.type_tree import TypeEntry
from tests.unit.ch_fake import identity_answers_nothing

OWNS = RelationDef("owns", inverse="owned_by")
RMAP = relation_map.build([OWNS])
# Three levels: a microservice is a service, which is a component.
TYPES = type_tree.build(
    [
        TypeEntry("component", "accepted"),
        TypeEntry("service", "accepted", ("svc",), parent="component"),
        TypeEntry("microservice", "accepted", parent="service"),
        TypeEntry("team", "accepted"),
        TypeEntry("vendor", "pending"),
    ]
)
LABELS = {
    "checkout": "microservice",
    "ledger": "service",
    "postgres": "component",
    "payments": "team",
}
SEEN = datetime(2026, 2, 1, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each walk is read afresh, no write is in flight, the identity joins no name, the
    relink pass has not reached the namespace, and its snapshot holds `RMAP` and
    `TYPES`."""
    from server.identity.app import namespace_ontology
    from server.memory.app import facts as facts_handlers
    from server.memory.app import graph_write_marks

    facts_handlers.reset_traverse_cache()

    async def _never_written(org: str, ns: str, *, wait_s: float) -> graph_write_marks.LastWrite:
        return graph_write_marks.LastWrite(written=None, started=datetime.now(UTC))

    async def _unsupported(org: str, ns: str) -> bool:
        return False

    async def snapshot(org: str, namespace: str) -> Any:
        return SimpleNamespace(relation_map=RMAP, types=TYPES)

    monkeypatch.setattr(graph_write_marks, "last_write", _never_written)
    monkeypatch.setattr(facts_handlers, "_needs_support", _unsupported)
    monkeypatch.setattr(namespace_ontology, "load_snapshot", snapshot)
    identity_answers_nothing(monkeypatch)


class TypedCH:
    """Answers a page of relations, a neighbour list or a hop with `rows` (a page bound to
    `subj` or `obj` with the rows whose stored subject or object it binds), a vote with
    each asked name's label in `labels` among the accepted types, a type set with
    `members` or the entities `labels` gives one of its types; `fail` raises from every
    vote. Records every statement."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        *,
        members: list[str] | None = None,
        fail: Exception | None = None,
        labels: dict[str, str] = LABELS,
    ) -> None:
        self.rows = rows
        self.members = members
        self.fail = fail
        self.labels = labels
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[Any]:
        at = dict(params or {})
        self.calls.append((sql, at))
        if "WITH voting" in sql:
            if self.fail is not None:
                raise self.fail
            return [
                {"entity": n, "entity_type": self.labels[n], "rows": 1}
                for n in at["entities"]
                if n in self.labels and self.labels[n] in at["acc"]
            ]
        if "SELECT namespace, entity" in sql:
            if self.members is not None:
                return [{"namespace": "n", "entity": e} for e in self.members]
            return [
                {"namespace": "n", "entity": n} for n, t in self.labels.items() if t in at["t0"]
            ]
        read = "{frontier:" in sql or ("loom.entity_triples" in sql and "{lim:UInt32}" in sql)
        if not read:
            return []
        return [
            dict(r)
            for r in self.rows
            if r.get("subject") in at.get("subj", [r.get("subject")])
            and r.get("object") in at.get("obj", [r.get("object")])
        ]

    def reads(self, part: str) -> list[tuple[str, dict[str, Any]]]:
        return [(s, p) for s, p in self.calls if part in s]


def _stored(subject: str, relation: str, object: str) -> dict[str, Any]:
    return {
        "subject": subject,
        "relation": relation,
        "object": object,
        "co_occur": 1,
        "last_seen": SEEN,
        "provenance_tier": "extracted",
    }


async def _list(monkeypatch: pytest.MonkeyPatch, ch: TypedCH, **ask: Any) -> Any:
    from server.memory.api.models_facts import FactsListInput
    from server.memory.app import facts as facts_handlers

    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    return await facts_handlers.handle_facts_list(FactsListInput(org="o", namespace="n", **ask))


def _triples(out: Any) -> list[tuple[str, str, str]]:
    return [(r.subject, r.relation, r.object) for r in out.rows]


@pytest.fixture
def noted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from server.memory.app import type_filter

    seen: list[str] = []
    monkeypatch.setattr(
        type_filter.degradations, "partial", lambda op, effect, *_a: seen.append(effect)
    )
    return seen


@pytest.mark.asyncio
async def test_a_subject_type_tests_the_subject_each_row_is_served_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `checkout own_by payments` is served `payments owns checkout`: its subject is a team.
    # Fails when the filter tests the stored subject instead of the served one.
    rows = [
        _stored("checkout", "depend_on", "postgres"),
        _stored("payments", "depend_on", "checkout"),
        _stored("checkout", "own_by", "payments"),
    ]
    out = await _list(monkeypatch, TypedCH(rows), entity="checkout", subject_type="service")
    assert _triples(out) == [("checkout", "depend_on", "postgres")]
    assert (out.rows[0].subject_type, out.rows[0].object_type) == ("microservice", "component")
    out = await _list(monkeypatch, TypedCH(rows), entity="checkout", subject_type="team")
    assert _triples(out) == [
        ("payments", "depend_on", "checkout"),
        ("payments", "owns", "checkout"),
    ]


@pytest.mark.asyncio
async def test_a_type_names_its_subtypes_to_every_depth_and_by_its_aliases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [_stored("checkout", "depend_on", "postgres"), _stored("ledger", "depend_on", "x")]
    out = await _list(monkeypatch, TypedCH(rows), relation="depend_on", subject_type="component")
    assert {r.subject for r in out.rows} == {"checkout", "ledger"}
    out = await _list(monkeypatch, TypedCH(rows), relation="depend_on", subject_type="svc")
    assert {r.subject for r in out.rows} == {"checkout", "ledger"}
    out = await _list(monkeypatch, TypedCH(rows), relation="depend_on", subject_type="microservice")
    assert {r.subject for r in out.rows} == {"checkout"}
    # An end with no label lies in no set.
    out = await _list(monkeypatch, TypedCH(rows), relation="depend_on", object_type="component")
    assert _triples(out) == [("checkout", "depend_on", "postgres")]


@pytest.mark.asyncio
async def test_an_anchors_own_type_is_decided_once_by_its_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when an anchor of another type reads its facts, or when the filter of the
    # anchor's own side is tested again on every row.
    rows = [_stored("checkout", "depend_on", "postgres")]
    ch = TypedCH(rows)
    out = await _list(monkeypatch, ch, subject="checkout", subject_type="team")
    assert out.rows == [] and not ch.reads("loom.entity_triples")
    ch = TypedCH(rows)
    out = await _list(monkeypatch, ch, subject="checkout", subject_type="component")
    assert _triples(out) == [("checkout", "depend_on", "postgres")]
    (vote, *_) = ch.reads("WITH voting")
    assert vote[1]["entities"] == ["checkout"]


@pytest.mark.asyncio
async def test_an_anchor_stored_as_two_entities_is_labelled_name_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `repo` and `repos` are two stored entities, a service and a team, and `subject="repo"`
    # matches both. Fails when one vote over both names decides the whole page, or when
    # that vote labels the rows of either name.
    labels = {**LABELS, "repo": "service", "repos": "team"}
    rows = [_stored("repo", "depend_on", "postgres"), _stored("repos", "depend_on", "ledger")]
    for asked, kept, served in (
        ("service", ["repo"], [("repo", "depend_on", "postgres", "service")]),
        ("team", ["repos"], [("repos", "depend_on", "ledger", "team")]),
    ):
        ch = TypedCH(rows, labels=labels)
        out = await _list(monkeypatch, ch, subject="repo", subject_type=asked)
        assert [(r.subject, r.relation, r.object, r.subject_type) for r in out.rows] == served
        (_, page), *_ = ch.reads("loom.entity_triples")
        assert page["subj"] == kept
        assert not out.truncated
    # The unfiltered read labels each row the same way.
    plain = await _list(monkeypatch, TypedCH(rows, labels=labels), subject="repo")
    assert {(r.subject, r.subject_type) for r in plain.rows} == {
        ("repo", "service"),
        ("repos", "team"),
    }


@pytest.mark.asyncio
async def test_an_anchor_name_its_labels_ran_out_on_is_left_out_and_the_page_says_so(
    monkeypatch: pytest.MonkeyPatch, noted: list[str]
) -> None:
    from server.memory.app import type_filter

    monkeypatch.setattr(type_filter, "LABEL_NAMES_MAX", 1)
    labels = {**LABELS, "repo": "service", "repos": "service"}
    rows = [_stored("repo", "depend_on", "postgres"), _stored("repos", "depend_on", "ledger")]
    ch = TypedCH(rows, labels=labels)
    out = await _list(monkeypatch, ch, subject="repo", subject_type="service")
    assert _triples(out) == [("repo", "depend_on", "postgres")] and out.truncated is True
    assert noted == ["entity_types_capped"]


@pytest.mark.asyncio
async def test_a_pair_anchor_tests_each_row_on_its_served_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `checkout own_by payments` is served `payments owns checkout`, so a pair is no side
    # anchor: its subject is not on the subject side of every row. Fails when the pair is
    # decided once by the label of `checkout`, the subject asked.
    rows = [
        _stored("checkout", "depend_on", "payments"),
        _stored("checkout", "own_by", "payments"),
    ]
    ch = TypedCH(rows)
    out = await _list(monkeypatch, ch, subject="checkout", object="payments", subject_type="team")
    assert _triples(out) == [("payments", "owns", "checkout")]
    assert (out.rows[0].subject_type, out.rows[0].object_type) == ("team", "microservice")
    # One vote, for the rows read: both ends at once, no pre-read of one anchor.
    assert [p["entities"] for _, p in ch.reads("WITH voting")] == [["checkout", "payments"]]
    plain = await _list(monkeypatch, TypedCH(rows), subject="checkout", object="payments")
    served = {(r.subject, r.relation): r.subject_type for r in plain.rows}
    assert served[("payments", "owns")] == "team"


@pytest.mark.asyncio
async def test_an_unanchored_type_binds_its_entities_on_the_end_each_fact_is_served_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A fact stored under `owned_by` is served swapped, so its stored subject is the
    # served object.
    ch = TypedCH([_stored("payments", "depend_on", "checkout"), _stored("ledger", "own_by", "x")])
    out = await _list(monkeypatch, ch, object_type="service")
    (page, params), *_ = ch.reads("loom.entity_triples")
    assert (
        "((object IN {tobj:Array(String)} AND relation NOT IN {inv:Array(String)})"
        " OR (subject IN {tobj:Array(String)} AND relation IN {inv:Array(String)}))"
    ) in page
    assert params["tobj"] == ["checkout", "ledger"] and params["inv"] == ["own_by"]
    assert _triples(out) == [("payments", "depend_on", "checkout"), ("x", "owns", "ledger")]


@pytest.mark.asyncio
async def test_an_oriented_page_binds_the_set_on_each_halfs_served_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = TypedCH([])
    await _list(monkeypatch, ch, relation="owns", subject_type="team")
    (page, params), *_ = ch.reads("loom.entity_triples")
    assert "subject IN {tsubj:Array(String)}" in page and "object IN {tsubj:Array(String)}" in page
    assert params["tsubj"] == ["payments"]


@pytest.mark.asyncio
async def test_an_unanchored_type_with_no_entity_reads_no_fact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = TypedCH([_stored("a", "b", "c")], members=[])
    out = await _list(monkeypatch, ch, subject_type="team")
    assert out.rows == [] and not ch.reads("loom.entity_triples")


@pytest.mark.asyncio
async def test_an_unanchored_type_of_too_many_entities_is_refused_naming_a_subtype(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.type_filter import TYPE_SET_MAX

    ch = TypedCH([], members=[f"e{i}" for i in range(TYPE_SET_MAX + 1)])
    with pytest.raises(ValidationError) as refused:
        await _list(monkeypatch, ch, subject_type="service")
    assert refused.value.extra["reason"] == "entity_type_too_broad"
    assert str(refused.value).endswith(
        "add subject, object or entity, or name a subtype (microservice)"
    )
    assert not ch.reads("loom.entity_triples")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("spelling", "reason"),
    [("nope", "entity_type_unknown"), ("vendor", "entity_type_pending")],
)
async def test_a_type_that_is_not_accepted_is_refused_before_any_read(
    monkeypatch: pytest.MonkeyPatch, spelling: str, reason: str
) -> None:
    ch = TypedCH([_stored("a", "b", "c")])
    with pytest.raises(ValidationError) as refused:
        await _list(monkeypatch, ch, entity="a", subject_type=spelling)
    assert refused.value.extra["reason"] == reason
    assert refused.value.extra["entity_type"] == spelling
    assert ch.calls == []


@pytest.mark.asyncio
async def test_an_unread_vocabulary_refuses_a_filtered_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a filtered read falls back to the unfiltered answer.
    from server.identity.app import namespace_ontology

    async def down(org: str, namespace: str) -> Any:
        raise RuntimeError("TIMEOUT")

    monkeypatch.setattr(namespace_ontology, "load_snapshot", down)
    with pytest.raises(BackendUnavailableError) as refused:
        await _list(monkeypatch, TypedCH([_stored("a", "b", "c")]), subject_type="team")
    assert refused.value.extra["reason"] == "ontology_unread"
    assert refused.value.extra["retry_after_s"] == 10


@pytest.mark.asyncio
async def test_a_vote_past_its_row_cap_serves_no_unlabelled_row_and_says_so(
    monkeypatch: pytest.MonkeyPatch, noted: list[str]
) -> None:
    capped = RuntimeError("Code: 158. DB::Exception: Limit for rows to read exceeded")
    ch = TypedCH([_stored("checkout", "depend_on", "postgres")], fail=capped)
    out = await _list(monkeypatch, ch, entity="checkout", object_type="component")
    assert out.rows == [] and out.truncated is True
    assert noted == ["entity_types_capped"]


@pytest.mark.asyncio
async def test_any_other_failed_vote_refuses_the_read(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = TypedCH([_stored("checkout", "depend_on", "postgres")], fail=RuntimeError("TIMEOUT"))
    with pytest.raises(BackendUnavailableError) as refused:
        await _list(monkeypatch, ch, entity="checkout", object_type="component")
    assert refused.value.extra["reason"] == "entity_types_unread"


@pytest.mark.asyncio
async def test_related_serves_the_neighbours_of_the_type_each_with_its_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_facts import FactsRelatedInput
    from server.memory.app import facts as facts_handlers

    rows = [
        {"neighbor": n, "role": "object", "co_occur": 3 - i}
        for i, n in enumerate(("payments", "ledger", "postgres"))
    ]
    ch = TypedCH(rows)
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    asked = FactsRelatedInput(org="o", namespace="n", entity="checkout", neighbor_type="service")
    out = await facts_handlers.handle_facts_related(asked)
    assert [(r.entity, r.entity_type) for r in out.related] == [("ledger", "service")]
    assert out.entity_type == "microservice"
    assert "truncated" not in out.model_dump(exclude_defaults=True)
    plain = await facts_handlers.handle_facts_related(
        FactsRelatedInput(org="o", namespace="n", entity="checkout")
    )
    assert len(plain.related) == 3 and "entity_type" not in plain.model_dump()["related"][0]


@pytest.mark.asyncio
async def test_a_type_only_shown_is_read_apart_from_the_label_budget(
    monkeypatch: pytest.MonkeyPatch, noted: list[str]
) -> None:
    # The budget holds one name, which the filter of `subject="checkout"` spends. Fails when
    # the other ends' types, or the asked entity's, are read through the spent budget: they
    # come back "" and the answer notes `entity_types_capped` though no row was left out.
    from server.memory.api.models_facts import FactsRelatedInput
    from server.memory.app import facts as facts_handlers
    from server.memory.app import type_filter

    monkeypatch.setattr(type_filter, "LABEL_NAMES_MAX", 1)
    rows = [_stored("checkout", "depend_on", "postgres"), _stored("checkout", "depend_on", "x")]
    out = await _list(
        monkeypatch, TypedCH(rows), subject="checkout", subject_type="service", limit=1
    )
    assert [(r.subject_type, r.object_type) for r in out.rows] == [("microservice", "component")]
    assert out.truncated is True and noted == []  # cut by its limit alone
    ch = TypedCH([{"neighbor": "ledger", "role": "object", "co_occur": 2}])
    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    asked = FactsRelatedInput(org="o", namespace="n", entity="checkout", neighbor_type="service")
    related = await facts_handlers.handle_facts_related(asked)
    assert [(r.entity, r.entity_type) for r in related.related] == [("ledger", "service")]
    assert related.entity_type == "microservice" and noted == []


@pytest.mark.asyncio
async def test_labels_that_run_out_while_filtering_leave_the_served_ends_their_types(
    monkeypatch: pytest.MonkeyPatch, noted: list[str]
) -> None:
    # The budget labels `checkout`, the first subject tested, and runs out on `payments`,
    # whose row is left out. Fails when the kept row's object, which no filter tests, is
    # served with no type, or when the filter spends the budget labelling it.
    from server.memory.app import type_filter

    monkeypatch.setattr(type_filter, "LABEL_NAMES_MAX", 1)
    rows = [_stored("checkout", "depend_on", "postgres"), _stored("payments", "depend_on", "x")]
    ch = TypedCH(rows)
    out = await _list(monkeypatch, ch, subject_type="service")
    assert [(r.subject, r.subject_type, r.object_type) for r in out.rows] == [
        ("checkout", "microservice", "component")
    ]
    assert out.truncated is True and noted == ["entity_types_capped"]
    assert [p["entities"] for _, p in ch.reads("WITH voting")] == [["checkout"], ["postgres"]]


def _edge(src: str, dst: str, weight: int) -> dict[str, Any]:
    return {
        "src": src,
        "dst": dst,
        "pair_co_occur": weight,
        "relation": "",
        "direction": "",
        "provenance": "extracted",
        "valid_from": None,
        "valid_to": None,
    }


async def _walk(monkeypatch: pytest.MonkeyPatch, ch: TypedCH, **ask: Any) -> Any:
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    monkeypatch.setattr(facts_handlers, "get_client", lambda: ch)
    return await facts_handlers.handle_facts_traverse(
        FactsTraverseInput(org="o", namespace="n", seed_entity="checkout", **ask)
    )


@pytest.mark.asyncio
async def test_a_walk_keeps_the_nodes_of_its_types_and_reads_four_times_its_top_k(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The seed is a microservice and kept whatever it is; `payments` is a team and dropped.
    hop = [_edge("checkout", "payments", 5), _edge("checkout", "ledger", 3)]
    ch = TypedCH(hop)
    out = await _walk(monkeypatch, ch, node_types=["service"], max_hops=1, top_k_per_hop=2)
    assert [(n.entity, n.entity_type) for n in out.nodes] == [("ledger", "service")]
    (first, *_) = ch.reads("frontier")
    assert first[1]["top_k_per_hop"] == 8
    plain = await _walk(monkeypatch, TypedCH(hop), max_hops=1, top_k_per_hop=2)
    assert {n.entity for n in plain.nodes} == {"payments", "ledger"}
    assert "entity_type" not in plain.model_dump()["nodes"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rank_by", "kept"),
    [("co_occur", "ledger"), ("cosine", "postgres"), ("specificity", "postgres")],
)
async def test_a_walk_keeps_each_parents_top_k_of_its_types_in_the_hops_rank_order(
    monkeypatch: pytest.MonkeyPatch, rank_by: str, kept: str
) -> None:
    # `ledger` is co-mentioned most but is a hub, so `cosine` and `specificity` rank
    # `postgres` first and the hop returns each parent's rows in that order. Fails when the
    # walk keeps a parent's K by co-mentions instead of by the hop's order.
    ledger, postgres = _edge("checkout", "ledger", 5), _edge("checkout", "postgres", 3)
    ranked = rank_by != "co_occur"
    ch = TypedCH([postgres, ledger] if ranked else [ledger, postgres])
    out = await _walk(
        monkeypatch, ch, node_types=["component"], max_hops=1, top_k_per_hop=1, rank_by=rank_by
    )
    assert [n.entity for n in out.nodes] == [kept]
    (hop, _), *_ = ch.reads("frontier")
    assert ("rank_score DESC" in hop) is ranked


@pytest.mark.asyncio
async def test_a_walk_whose_labels_run_out_stops_and_says_so(
    monkeypatch: pytest.MonkeyPatch, noted: list[str]
) -> None:
    capped = RuntimeError("Code: 158. DB::Exception: Limit for rows to read exceeded")
    ch = TypedCH([_edge("checkout", "ledger", 5)], fail=capped)
    out = await _walk(monkeypatch, ch, node_types=["service"])
    assert out.nodes == [] and out.truncated is True
    assert noted == ["entity_types_capped"]


@pytest.mark.asyncio
async def test_a_walk_with_node_types_is_remembered_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.api.models_facts import FactsTraverseInput
    from server.memory.app import facts as facts_handlers

    walk = FactsTraverseInput(org="o", namespace="n", seed_entity="checkout")
    snap = SimpleNamespace(relation_map=RMAP, types=TYPES)
    typed = facts_handlers.NodeTypes.of(snap, "n", ["service"])  # type: ignore[arg-type]
    team = facts_handlers.NodeTypes.of(snap, "n", ["team"])  # type: ignore[arg-type]
    keys = {
        facts_handlers._traverse_key(walk, follow=None, rmap=RMAP, types=t)
        for t in (None, typed, team)
    }
    assert len(keys) == 3

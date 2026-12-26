"""`ontology_notes`: what a write is told about the verbs and types it used that the
namespace's vocabulary does not hold as written. Verbs compare in the form triples store
them, so a registered name in any inflection, an alias and an inverse are not
`unregistered`; a namespace with no accepted verb and no accepted type gets no notes."""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import pytest

from server.identity.domain import ontology_notes, relation_map, type_tree
from server.identity.domain.ontology_notes import Note
from server.identity.domain.relation_map import RelationMap
from server.identity.domain.relations import RelationDef
from server.identity.domain.type_tree import TypeEntry, TypeTree
from server.identity.domain.vocabulary_fold import key_text
from server.memory.domain import graph_quality
from server.memory.domain.graph_quality import MAX_TRIPLES_PER_ROW, lemma_relation

VERBS = [
    RelationDef("customer_of", inverse="customer", aliases=("client_of",)),
    RelationDef(
        "depends_on",
        inverse="needed_by",
        from_types=("entity:service",),
        to_types=("entity:service", "item:doc"),
    ),
    RelationDef("cites", from_types=("item:doc",), to_types=("item:doc",)),
    RelationDef("relates_to", from_types=("entity",), to_types=("entity:service",)),
    RelationDef("hosts", from_types=("entity", "entity:service"), to_types=("entity:service",)),
    RelationDef("data_source"),
]
TYPES = [
    TypeEntry("account", "accepted", ("client",)),
    TypeEntry("customer", "accepted", ("client",)),
    TypeEntry("person", "accepted"),
    TypeEntry("service", "accepted"),
    TypeEntry("team", "accepted"),
    TypeEntry("ticket", "accepted"),
    TypeEntry("vendor", "pending"),
]


@dataclass(frozen=True)
class _Snap:
    relation_map: RelationMap
    types: TypeTree
    # stored form -> state
    states: Mapping[str, Literal["pending", "retired"]] = field(default_factory=dict)

    @property
    def cold(self) -> bool:
        return not self.relation_map.defs and self.types.empty

    def relation_state(self, spelling: str, stored: str) -> Literal["pending", "retired"] | None:
        return self.states.get(stored)


SNAP = _Snap(
    relation_map.build(VERBS),
    type_tree.build(TYPES),
    {"renew_on": "pending", "own_by": "retired"},
)
TYPES_ONLY = type_tree.build([TypeEntry("person", "accepted")])


def _write(
    relations: Sequence[tuple[str, str, str]] = (),
    given: Mapping[str, str] | None = None,
    entities: Sequence[str] = (),
    snap: _Snap = SNAP,
) -> list[Note]:
    return ontology_notes.for_write(snap, relations=relations, given=given, entities=entities).notes


def test_each_reason_says_what_was_stored_and_that_nothing_needs_retrying() -> None:
    notes = _write(
        [
            ("acme", "client_of", "bob"),
            ("acme", "signs", "bob"),
            ("acme", "renews_on", "may"),
            ("acme", "owned_by", "bob"),
            ("billing api", "depends_on", "platform_team"),
        ],
        {"acme": "acount", "bob": "vendor", "may": "client", "billing_api": "service"},
        ["acme", "bob", "may", "platform_team"],
    )
    assert [(n.kind, n.name, n.reason, n.stored_as, n.suggest, n.text) for n in notes] == [
        (
            "relation_verb",
            "client_of",
            "alias",
            "customer_of",
            "",
            "client_of is an alias of customer_of; stored as customer_of. Nothing to do.",
        ),
        (
            "relation_verb",
            "signs",
            "unregistered",
            "",
            "",
            "signs is not a relation in this namespace's vocabulary; the fact was stored as "
            "written. Nothing to do.",
        ),
        (
            "relation_verb",
            "renews_on",
            "pending",
            "",
            "",
            "renews_on is pending in this namespace; the fact was stored. Nothing to do.",
        ),
        (
            "relation_verb",
            "owned_by",
            "retired",
            "",
            "",
            "owned_by is retired in this namespace; the fact was stored as written. Nothing to do.",
        ),
        (
            "entity_type",
            "acount",
            "type_unregistered",
            "",
            "account",
            "acount is not an entity type here; the memory was stored, the type was not. "
            "Accepted types include account, customer, person.",
        ),
        (
            "entity_type",
            "billing_api",
            "entity_not_named",
            "",
            "",
            "entity_types names billing_api, which this memory does not mention in entities "
            "or relations; its type was not stored. Add billing_api to entities to type it.",
        ),
        (
            "entity_type",
            "vendor",
            "type_pending",
            "",
            "",
            "vendor is pending; an admin accepts it. The memory was stored, the type was not.",
        ),
        (
            "entity_type",
            "client",
            "type_ambiguous",
            "",
            "",
            "client is an alias of both account and customer; the memory was stored, the "
            "type was not.",
        ),
    ]


def test_a_verb_the_vocabulary_holds_in_any_spelling_is_not_unregistered() -> None:
    # A registered name inflected or spaced, an inverse and an alias are the verb's.
    spellings = ["Customer Of", "customers_of", "customer", "needed by", "Depends On"]
    assert _write([("acme", v, "bob") for v in spellings]) == []
    assert [n.reason for n in _write([("acme", "client of", "bob")])] == ["alias"]


def test_an_alias_of_a_verb_whose_name_collides_is_not_said_to_be_folded() -> None:
    # `depends_on`'s own form `depend_on` is another verb's too: `requires` is stored as
    # written, so no note says it was stored as `depends_on`.
    rmap = relation_map.build(
        [RelationDef("depends_on", aliases=("requires",)), RelationDef("depend_on")]
    )
    collided = _Snap(rmap, type_tree.EMPTY)
    assert rmap.fold_for_write(lemma_relation("requires")) == lemma_relation("requires")
    assert _write([("api", "requires", "db")], snap=collided) == []


def test_a_verb_is_noted_once_per_stored_form_under_its_first_spelling() -> None:
    notes = _write([("a1", "Signs ", "b1"), ("a2", "signs", "b2"), ("a3", "sign", "b3")])
    assert [(n.name, n.reason) for n in notes] == [("Signs", "unregistered")]


def test_a_dropped_triple_draws_no_note() -> None:
    # A copula stores no verb, and a one-character subject drops the triple.
    assert _write([("acme", "is", "bob"), ("a", "signs", "bob")]) == []


def test_a_triple_past_the_ones_the_writer_keeps_draws_no_note() -> None:
    # The triple writer stores the first MAX_TRIPLES_PER_ROW triples it keeps; a dropped
    # triple takes no place among them.
    stored = [(f"acme{i}", f"verb_{chr(97 + i)}", "bob") for i in range(MAX_TRIPLES_PER_ROW)]
    past = [("acme", "signs", "bob"), ("platform_team", "depends_on", "billing api")]
    typed = {"platform_team": "team", "billing api": "service"}
    notes = _write([("acme", "is", "bob"), *stored, *past], typed)
    assert [n.name for n in notes] == [verb for _, verb, _ in stored]


def test_a_suggestion_folds_only_the_spelling(monkeypatch: pytest.MonkeyPatch) -> None:
    # The vocabulary's keys are folded when the snapshot is built, not per suggestion.
    folded: list[str] = []
    monkeypatch.setattr(
        ontology_notes, "key_text", lambda text: folded.append(text) or key_text(text)
    )
    assert ontology_notes.suggest(SNAP, "relation_verb", "custmer_of") == "customer_of"
    assert folded == ["custmer_of"]


def test_the_closest_accepted_term_is_suggested() -> None:
    def hint(kind: Literal["relation_verb", "entity_type"], spelling: str) -> str:
        return ontology_notes.suggest(SNAP, kind, spelling)

    # Folding as a name or alias does (`key_text`), where the stored forms differ.
    assert hint("relation_verb", "data_sources") == "data_source"
    # Else within two edits of a name's key: the fewest, then the shorter name.
    assert hint("relation_verb", "custmer_of") == "customer_of"
    assert hint("entity_type", "persn") == "person"
    assert hint("entity_type", "tam") == "team"
    assert hint("entity_type", "teamster") == ""
    assert hint("entity_type", "") == ""


def test_a_request_compares_each_spelling_with_the_vocabulary_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    compared: list[tuple[str, str]] = []
    closest = ontology_notes._closest

    def counted_closest(snap: Any, kind: ontology_notes.NoteKind, key: str) -> str:
        compared.append((kind, key))
        return closest(snap, kind, key)

    monkeypatch.setattr(ontology_notes, "_closest", counted_closest)
    suggested: ontology_notes.Suggested = {}
    for spelling in ("custmer_of", "Custmer Of"):
        notes = ontology_notes.for_write(
            SNAP,
            relations=[("acme", spelling, "bob")],
            given={"acme": "persn"},
            entities=["acme"],
            suggested=suggested,
        ).notes
        assert [n.suggest for n in notes] == ["customer_of", "person"]
    assert compared == [("relation_verb", "custmer_of"), ("entity_type", "persn")]


def test_a_name_whose_characters_differ_too_much_is_not_compared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two edits change at most four characters of the set (`char_mask`).
    compared: list[str] = []

    def edits(_a: str, b: str, _limit: int) -> int:
        compared.append(b)
        return 1

    monkeypatch.setattr(ontology_notes, "_edits_within", edits)
    snap = _Snap(relation_map.build([RelationDef("xyz_wq"), RelationDef("owner_of")]), TYPES_ONLY)
    assert ontology_notes.suggest(snap, "relation_verb", "owns_of") == "owner_of"
    assert compared == ["owner_of"]


def test_the_character_mask_leaves_out_no_name_within_the_edits() -> None:
    """A suggestion is a full scan's: the mask skips only names too far to suggest."""
    rng = random.Random(5)
    names = sorted({"".join(rng.choices("abcde", k=rng.randint(3, 8))) for _ in range(300)})
    rmap = relation_map.build([RelationDef(name) for name in names])
    snap = _Snap(rmap, TYPES_ONLY)
    for _ in range(200):
        spelling = "".join(rng.choices("abcdef", k=rng.randint(2, 9)))
        key = key_text(spelling)
        scan = sorted(
            (edits, len(name), name)
            for name, (theirs, _) in rmap.name_keys.items()
            if (edits := ontology_notes._edits_within(key, theirs, 2)) is not None
        )
        expected = rmap.by_key.get(key) or (scan[0][2] if scan else "")
        assert ontology_notes.suggest(snap, "relation_verb", spelling) == expected


@pytest.fixture
def stemmed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each verb `lemma_relation` stems, in order."""
    out: list[str] = []
    stem = graph_quality.lemma_relation

    def counted(raw: str) -> str:
        out.append(raw)
        return stem(raw)

    monkeypatch.setattr(graph_quality, "lemma_relation", counted)
    return out


def test_a_write_stems_each_verb_once(stemmed: list[str]) -> None:
    # The triple writer stems each verb again when it stores it; a bulk write's notes add
    # one stem per verb, not one per check, with types or without.
    notes = _write([("acme", "client_of", "bob"), ("api", "depends on", "ledger")])
    assert [n.reason for n in notes] == ["alias"]
    assert stemmed == ["client_of", "depends on"]
    stemmed.clear()
    triples = [
        ("acme", "client_of", "bob"),
        ("acme", "renews on", "bob"),
        ("acme", "signs", "bob"),
        ("platform_team", "depends on", "billing api"),
    ]
    typed = {"platform_team": "team", "billing api": "service"}
    notes = _write(triples, typed)
    assert [n.reason for n in notes] == ["alias", "pending", "unregistered", "endpoint_type"]
    assert stemmed == [verb for _, verb, _ in triples]


def test_a_write_without_types_reads_only_the_triples_the_writer_stores(
    stemmed: list[str],
) -> None:
    # A bulk entry's `relations` are unbounded; the writer stores the first
    # MAX_TRIPLES_PER_ROW triples it keeps, and a dropped one takes no place among them.
    stored = [(f"acme{i}", f"verb_{chr(97 + i)}", "bob") for i in range(MAX_TRIPLES_PER_ROW)]
    triples = [("acme", "is", "bob"), *stored, *[("acme", "signs", "bob")] * 100]
    assert len(_write(triples)) == MAX_TRIPLES_PER_ROW
    assert stemmed == ["is", *(verb for _, verb, _ in stored)]


def test_a_cold_namespace_gets_no_notes() -> None:
    cold = _Snap(relation_map.IDENTITY, type_tree.build([TypeEntry("vendor", "pending")]))
    assert cold.cold
    assert _write([("acme", "signs", "bob")], {"acme": "gizmo"}, ["acme"], snap=cold) == []
    # Types alone warm it: a verb is then unregistered.
    typed = _Snap(relation_map.IDENTITY, type_tree.build(TYPES))
    assert [n.reason for n in _write([("acme", "signs", "bob")], snap=typed)] == ["unregistered"]


def test_the_accepted_types_resolve_by_canonical_entity() -> None:
    out = ontology_notes.for_write(
        SNAP,
        relations=[("The Billing API", "depends_on", "ledger")],
        given={"the billing api": "Services", "Ledger": "SERVICE", "Maria": "person"},
        entities=["Maria"],
    )
    assert out.types == {"billing api": "service", "ledger": "service", "maria": "person"}
    assert out.notes == []


def test_two_spellings_of_one_entity_type_it_once_by_the_first() -> None:
    """One row votes once for an entity: of two spellings, the first by spelling types it."""
    out = ontology_notes.for_write(
        SNAP, relations=[], given={"pg": "service", "PG": "team"}, entities=["pg", "PG"]
    )
    assert out.types == {"pg": "team"}


def test_an_end_of_another_type_than_the_verb_expects_is_noted() -> None:
    (note,) = _write(
        [("platform_team", "depends_on", "billing api")],
        {"platform_team": "team", "billing api": "service"},
    )
    assert (note.kind, note.name, note.reason, note.stored_as) == (
        "relation_verb",
        "depends_on",
        "endpoint_type",
        "depends_on",
    )
    assert note.text == (
        "depends_on expects a service as its subject; platform_team is typed team. The fact "
        "was stored; if platform_team is not a service, check the verb. Nothing needs "
        "retrying."
    )


def test_an_inverse_reads_its_ends_from_the_other_side() -> None:
    # `x needed_by y` is `y depends_on x`: the written object is the verb's subject, and
    # the note speaks of the triple as written.
    typed = {"platform_team": "team", "billing api": "service"}
    (note,) = _write([("billing api", "needed by", "platform_team")], typed)
    # Its fact is stored under the inverse, not the relation's name.
    assert (note.name, note.stored_as) == ("needed by", "needed_by")
    assert note.text.startswith(
        "needed by expects a service as its object; platform_team is typed team."
    )
    services = {"ledger": "service", "billing api": "service"}
    assert _write([("ledger", "needed by", "billing api")], services) == []


def test_no_endpoint_note_without_an_entity_type_to_check() -> None:
    teams = {"team a": "team", "team b": "team"}
    # An item-only list, the bare `entity` class, an untyped end, an unregistered verb.
    assert _write([("team a", "cites", "team b")], teams) == []
    assert _write([("team a", "relates_to", "ledger")], {"ledger": "service"}) == []
    # `entity` beside `entity:service` admits a team too.
    assert _write([("team a", "hosts", "ledger")], {"team a": "team", "ledger": "service"}) == []
    assert _write([("team a", "depends_on", "x2")], {"x2": "service"}) == []
    assert [n.reason for n in _write([("team a", "maintains", "team b")], teams)] == [
        "unregistered"
    ]

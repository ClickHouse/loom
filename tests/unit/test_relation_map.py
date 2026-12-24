"""`relation_map`: each accepted verb's spellings in the form triples store them, the
collisions left out, and what cardinality and resolution read from it; and the forms a
register's new spelling may not take (`spelling_claims`)."""

from __future__ import annotations

import pytest

from server.identity.domain import relation_map
from server.identity.domain.relation_map import Collision, Resolved, stored_form
from server.identity.domain.relations import RelationDef
from server.identity.domain.vocabulary_fold import char_mask
from server.memory.domain.graph_quality import lemma_relation

CUSTOMER = RelationDef("customer_of", inverse="customer", aliases=("client_of",))


def test_the_stored_form_is_the_triple_writers() -> None:
    for spelling in ("founded by", "founded_by", "Depends On", "customer_of", "owns"):
        assert stored_form(spelling) == lemma_relation(spelling)
    assert stored_form("founded by") == stored_form("founded_by") == "found_by"


def test_a_verbs_name_aliases_and_inverse_resolve_to_it() -> None:
    rmap = relation_map.build([CUSTOMER])
    assert dict(rmap.by_stored) == {
        "custom_of": ("customer_of", False),
        "client_of": ("customer_of", False),
        "custom": ("customer_of", True),
    }
    assert rmap.forward == {"customer_of": frozenset({"custom_of", "client_of"})}
    assert rmap.resolve(lemma_relation("Customer Of")) == Resolved(
        "customer_of", "customer", False, "name"
    )
    assert rmap.resolve(lemma_relation("client of")) == Resolved(
        "customer_of", "customer", False, "alias"
    )
    assert rmap.resolve(lemma_relation("customers")) == Resolved(
        "customer_of", "customer", True, "inverse"
    )
    assert rmap.resolve(lemma_relation("supplier_of")) is None


def test_no_accepted_verb_builds_an_empty_map() -> None:
    rmap = relation_map.build(
        [
            RelationDef("pending_of", status="pending", cardinality="one"),
            RelationDef("retired_of", status="tombstoned", transitive=True),
        ]
    )
    assert not rmap.by_stored and not rmap.forward and not rmap.defs and not rmap.collisions
    assert rmap.cardinality() == {}
    assert rmap.resolve(lemma_relation("pending_of")) is None


def test_a_symmetric_verb_reads_as_stated() -> None:
    rmap = relation_map.build([RelationDef("married_to", inverse="married_to")])
    assert dict(rmap.by_stored) == {"marri_to": ("married_to", False)}
    assert not rmap.collisions
    assert rmap.resolve(lemma_relation("married_to")) == Resolved(
        "married_to", "married_to", False, "name"
    )


def test_a_form_two_verbs_store_as_is_left_out_for_both() -> None:
    # `depends_on` and `depend_on` both store as `depend_on`; `requires` is the first
    # verb's alone, and `blocks` is untouched.
    rmap = relation_map.build(
        [
            RelationDef("depends_on", aliases=("requires",), cardinality="one"),
            RelationDef("depend_on", cardinality="many"),
            RelationDef("blocks"),
        ]
    )
    assert rmap.collisions == {"depend_on": ("depend_on", "depends_on")}
    assert "depend_on" not in rmap.by_stored
    assert rmap.resolve(lemma_relation("depends on")) is None
    assert rmap.resolve(lemma_relation("requires")) == Resolved("depends_on", "", False, "alias")
    assert rmap.cardinality() == {"requir": "one"}
    assert rmap.resolve(lemma_relation("blocks")) == Resolved("blocks", "", False, "name")


def test_an_alias_that_stores_as_the_verbs_inverse_is_a_collision() -> None:
    # Read as stated and from the other end at once, the form has no orientation.
    rmap = relation_map.build([RelationDef("owns", inverse="owned_by", aliases=("own_by",))])
    assert rmap.collisions == {"own_by": ("owns",)}
    assert dict(rmap.by_stored) == {"own": ("owns", False)}


def test_an_alias_that_stores_as_another_verbs_inverse_is_a_collision() -> None:
    # `owned_by` and `own_by` both store as `own_by`: neither verb reads that form.
    rmap = relation_map.build(
        [
            RelationDef("owns", inverse="owned_by"),
            RelationDef("belongs_to", aliases=("own_by",), cardinality="one"),
        ]
    )
    assert rmap.collisions == {"own_by": ("belongs_to", "owns")}
    assert dict(rmap.by_stored) == {"own": ("owns", False), "belong_to": ("belongs_to", False)}
    assert rmap.cardinality() == {"belong_to": "one"}


def test_a_spelling_that_stores_as_no_verb_claims_nothing() -> None:
    # The writer keeps no verb shorter than two characters (`triple_kept`).
    assert (stored_form("is_a"), stored_form("is")) == ("a", "")
    rmap = relation_map.build([RelationDef("is_a", aliases=("is",))])
    assert not rmap.by_stored and not rmap.forward and not rmap.collisions


def test_cardinality_reads_the_stored_form_of_each_name_and_alias_not_the_inverse() -> None:
    # `founded_by` is stored `found_by`; a stem of that, `find_by`, is another verb.
    rmap = relation_map.build(
        [
            RelationDef("founded_by", cardinality="one", aliases=("started_by",)),
            RelationDef("customer_of", inverse="customer", cardinality="MANY"),
            RelationDef("mentors", cardinality=""),
            RelationDef("likes", cardinality="bogus"),
        ]
    )
    assert rmap.cardinality() == {"found_by": "one", "start_by": "one", "custom_of": "many"}


def test_the_maps_cannot_be_changed_by_a_reader() -> None:
    rmap = relation_map.build([RelationDef("founded_by", cardinality="one")])
    with pytest.raises(TypeError):
        rmap.cardinality()["found_by"] = "many"  # type: ignore[index]
    assert rmap.cardinality() == {"found_by": "one"}


def test_a_spelling_stored_as_another_verbs_form_collides_naming_its_role() -> None:
    claims = relation_map.spelling_claims(
        [RelationDef("member_of", inverse="has_member"), CUSTOMER]
    )
    assert claims.collides(RelationDef("member")) == Collision(
        "relation_spelling_taken", "member", "name", "member", "member_of", "has_member", "inverse"
    )
    assert claims.collides(
        RelationDef("buys_from", aliases=("orders_from", "clients_of"))
    ) == Collision(
        "relation_spelling_taken",
        "clients_of",
        "aliases[1]",
        "client_of",
        "customer_of",
        "client_of",
        "alias",
    )
    assert claims.collides(RelationDef("customers_of")) == Collision(
        "relation_spelling_taken",
        "customers_of",
        "name",
        "custom_of",
        "customer_of",
        "customer_of",
        "name",
    )
    assert claims.collides(RelationDef("supplier_of", inverse="supplier")) is None


def test_a_spelling_stored_as_one_character_or_none_is_unstorable() -> None:
    claims = relation_map.spelling_claims([])
    assert claims.collides(RelationDef("is_a")) == Collision(
        "relation_name_unstorable", "is_a", "name", "a"
    )
    assert claims.collides(RelationDef("kind_of", inverse="is")) == Collision(
        "relation_name_unstorable", "is", "inverse", ""
    )
    # A verb that is its own inverse spells it once, and its aliases keep their paths.
    symmetric = RelationDef("married_to", inverse="married_to", aliases=("wed_to", "a"))
    assert claims.collides(symmetric) == Collision(
        "relation_name_unstorable", "a", "aliases[1]", "a"
    )


def test_a_pending_verb_claims_its_forms_and_a_retired_one_none() -> None:
    defs = [
        RelationDef("depends_on", status="pending"),
        RelationDef("blocked_by", status="tombstoned"),
    ]
    # The pending verb reaches no read: only a register is refused its forms.
    rmap = relation_map.build(defs)
    assert not rmap.by_stored and not rmap.defs
    claims = relation_map.spelling_claims(defs)
    hit = claims.collides(RelationDef("depend_on"))
    assert hit is not None and (hit.other, hit.role) == ("depends_on", "name")
    assert claims.collides(RelationDef("blocks_by")) is None


def test_two_of_a_verbs_own_spellings_read_from_both_ends_collide() -> None:
    claims = relation_map.spelling_claims([])
    assert claims.collides(RelationDef("owns", inverse="owned_by", aliases=("own_by",))) == (
        Collision(
            "relation_spelling_taken", "owned_by", "inverse", "own_by", "owns", "own_by", "alias"
        )
    )
    # Its name and an alias stored alike read the same way: no collision.
    assert claims.collides(RelationDef("founded_by", aliases=("founded by",))) is None
    assert claims.collides(RelationDef("married_to", inverse="married_to")) is None


def test_the_verb_itself_and_the_spellings_it_already_holds_are_not_checked_again() -> None:
    # Stored before the check: `found_by` stems again to `find_by`, which `find_by` holds.
    defs = [RelationDef("find_by"), RelationDef("found_by")]
    assert relation_map.build(defs).collisions == {"find_by": ("find_by", "found_by")}
    claims = relation_map.spelling_claims(defs)
    assert claims.collides(RelationDef("find_by", cardinality="one")) is not None
    assert claims.collides(RelationDef("find_by", cardinality="one"), known={"find_by"}) is None
    # A new spelling is checked all the same.
    hit = claims.collides(RelationDef("find_by", aliases=("is",)), known={"find_by"})
    assert hit is not None and hit.reason == "relation_name_unstorable"
    # Its own forms are its own: re-registering a verb refuses nothing.
    assert relation_map.spelling_claims([CUSTOMER]).collides(CUSTOMER) is None


OWNS = RelationDef("owns", inverse="owned_by", aliases=("holds",))
MARRIED = RelationDef("married_to", inverse="married_to")


def test_a_verb_reads_its_inverse_forms_with_the_ends_swapped() -> None:
    rmap = relation_map.build([OWNS, MARRIED])
    assert rmap.backward == {
        "owns": frozenset({"own_by"}),
        "married_to": frozenset({"marri_to"}),
    }
    assert rmap.inverse_stored() == frozenset({"own_by"})
    assert not rmap.identity and relation_map.IDENTITY.identity


def test_forms_reads_the_spelling_asked_in_its_own_orientation() -> None:
    rmap = relation_map.build([OWNS])
    named = rmap.forms(stored_form("owns"))
    assert named == relation_map.Forms(
        frozenset({"own", "hold"}), frozenset({"own_by"}), "owns", "owned_by"
    )
    assert rmap.forms(stored_form("holds")) == named
    assert rmap.forms(stored_form("owned by")) == relation_map.Forms(
        frozenset({"own_by"}), frozenset({"own", "hold"}), "owned_by", "owns"
    )
    assert rmap.forms(stored_form("rents")) is None


def test_a_read_is_trivial_with_one_form_and_no_inverse_or_a_symmetric_one_and_no_end() -> None:
    lone = relation_map.build([RelationDef("rents")]).forms("rent")
    assert lone is not None and all(lone.trivial(a) for a in ("pair", "side", "entity", "none"))
    owns = relation_map.build([OWNS]).forms("own")
    assert owns is not None and not owns.trivial("none")
    married = relation_map.build([MARRIED]).forms("marri_to")
    assert married is not None and married.symmetric
    assert [married.trivial(a) for a in ("pair", "side", "entity", "none")] == [
        False,
        False,
        True,
        True,
    ]
    aliased = relation_map.build([RelationDef("rents", aliases=("leases",))]).forms("rent")
    assert aliased is not None and not aliased.trivial("pair")


def test_a_symmetric_verb_reads_the_other_way_only_from_an_end_asked() -> None:
    # Fails when a read of a symmetric verb by `entity` or no name keeps its backward
    # forms: a consumer of the forms would then read, or attribute, each fact in both
    # orientations. Fails too when a read by a pair drops them: `subject=ann object=bob`
    # would miss `bob married_to ann`, which `subject=ann` lists.
    rmap = relation_map.build(
        [RelationDef("married_to", inverse="married_to", aliases=("wed_to",))]
    )
    wed = rmap.forms("marri_to")
    assert wed is not None and wed.symmetric
    assert wed.read_by("side") is wed and wed.read_by("pair") is wed
    for anchor in ("entity", "none"):
        read = wed.read_by(anchor)
        assert (read.fwd, read.bwd, read.shown) == (wed.fwd, frozenset(), wed.shown)
    owns = relation_map.build([OWNS]).forms("own")
    assert owns is not None and owns.read_by("none") is owns


def test_display_names_a_stored_form_in_the_orientation_it_is_read() -> None:
    rmap = relation_map.build([OWNS, RelationDef("rents")])
    assert rmap.display("hold") == rmap.display("own") == "owns"
    assert rmap.display("own_by") == "owned_by"
    assert rmap.display("own_by", swapped=True) == "owns"
    assert rmap.display("own", swapped=True) == "owned_by"
    assert rmap.display("rent", swapped=True) is None
    assert rmap.display("lease") is None


def test_alias_forms_widen_a_name_or_alias_and_never_add_the_inverse() -> None:
    rmap = relation_map.build([OWNS])
    assert rmap.alias_forms("own") == rmap.alias_forms("hold") == frozenset({"own", "hold"})
    assert rmap.alias_forms("own_by") == frozenset({"own_by"})
    assert rmap.alias_forms("rent") == frozenset({"rent"})


def test_the_fingerprint_is_order_free_and_moves_with_what_is_served() -> None:
    rents = RelationDef("rents")
    assert relation_map.build([OWNS, rents]).fingerprint == (
        relation_map.build([rents, OWNS]).fingerprint
    )
    renamed = RelationDef("owns", inverse="held_by", aliases=("holds",))
    assert relation_map.build([OWNS]).fingerprint != relation_map.build([renamed]).fingerprint
    assert relation_map.build([OWNS]).fingerprint != relation_map.IDENTITY.fingerprint


@pytest.mark.parametrize(
    ("stored", "anchor", "served"),
    [
        # A name or alias row is served under the name, ends as stored, at every anchor.
        ("hold", "none", ("bob", "owns", "acme", False, None)),
        ("own", "side", ("bob", "owns", "acme", False, None)),
        # An inverse row is swapped to the name unless one end anchors the read.
        ("own_by", "none", ("acme", "owns", "bob", True, "owned_by")),
        ("own_by", "entity", ("acme", "owns", "bob", True, "owned_by")),
        ("own_by", "pair", ("acme", "owns", "bob", True, "owned_by")),
        ("own_by", "side", ("bob", "owned_by", "acme", False, None)),
        # A form outside the map is served as stored.
        ("rent", "none", ("bob", "rent", "acme", False, None)),
    ],
)
def test_serve_names_each_stored_row_per_anchor(
    stored: str, anchor: relation_map.Anchor, served: tuple[object, ...]
) -> None:
    rmap = relation_map.build([OWNS])
    assert tuple(relation_map.serve(stored, "bob", "acme", rmap, asked=None, anchor=anchor)) == (
        served
    )
    assert relation_map.swapped(stored, rmap, asked=None, anchor=anchor) is served[3]


def test_serve_names_a_trivial_relation_read_as_asked() -> None:
    rmap = relation_map.build([OWNS, RelationDef("rents")])
    asked = rmap.forms("rent")
    assert relation_map.serve("rent", "bob", "flat", rmap, asked=asked, anchor="none") == (
        relation_map.Served("bob", "rents", "flat", False, None)
    )


def test_a_symmetric_row_is_served_as_stated() -> None:
    rmap = relation_map.build([MARRIED])
    assert relation_map.serve("marri_to", "ann", "bob", rmap, asked=None, anchor="none") == (
        relation_map.Served("ann", "married_to", "bob", False, None)
    )


def test_a_walked_edge_reads_in_the_orientation_asked() -> None:
    rmap = relation_map.build([OWNS, RelationDef("rents")])
    owned_by = rmap.forms("own_by")
    assert owned_by is not None
    assert relation_map.edge_reading("own_by", rmap, [owned_by]) == ("owned_by", False, None)
    assert relation_map.edge_reading("hold", rmap, [owned_by]) == ("owned_by", True, "owns")
    assert relation_map.edge_reading("rent", rmap, [owned_by]) is None
    # A walk over every typed edge serves the verb's name.
    assert relation_map.edge_reading("own_by", rmap, []) == ("owns", True, "owned_by")
    assert relation_map.edge_reading("hold", rmap, []) == ("owns", False, None)
    assert relation_map.edge_reading("lease", rmap, []) is None


def test_a_write_folds_a_forward_alias_into_its_verbs_form() -> None:
    rmap = relation_map.build([CUSTOMER, RelationDef("owns")])
    assert rmap.fold_for_write("client_of") == "custom_of"
    # The name's own form, an inverse form and an unregistered one are stored as stated.
    assert [rmap.fold_for_write(f) for f in ("custom_of", "custom", "own", "renew_on")] == [
        "custom_of",
        "custom",
        "own",
        "renew_on",
    ]


def test_a_name_whose_form_is_a_collision_folds_nothing() -> None:
    # `depends_on`'s own form `depend_on` is another verb's too: folding `requires` into
    # it would store the facts where no verb reads them.
    rmap = relation_map.build(
        [RelationDef("depends_on", aliases=("requires",)), RelationDef("depend_on")]
    )
    assert rmap.fold_for_write("requir") == "requir"


def test_the_identity_map_folds_nothing_and_declares_nothing() -> None:
    rmap = relation_map.IDENTITY
    assert not rmap.by_stored and rmap.cardinality() == {}
    assert rmap.fold_for_write("client_of") == "client_of"
    assert rmap.alias_forms("client_of") == frozenset({"client_of"})


def test_a_verb_is_keyed_by_its_name_and_aliases_for_a_suggestion() -> None:
    # The comparison space folds case, separators and plurals; a pending verb is no key.
    rmap = relation_map.build(
        [
            RelationDef("DataSources", aliases=("feeds",)),
            RelationDef("data_source"),
            RelationDef("renews_on", status="pending"),
        ]
    )
    assert dict(rmap.by_key) == {"data_source": "DataSources", "feed": "DataSources"}
    # Each with its characters as a bit mask, which rules most names out of a suggestion.
    key = ("data_source", char_mask("data_source"))
    assert dict(rmap.name_keys) == {"DataSources": key, "data_source": key}

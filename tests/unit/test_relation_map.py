"""`relation_map`: each accepted verb's spellings in the form triples store them, the
collisions left out, and what cardinality and resolution read from it; and the forms a
register's new spelling may not take (`spelling_claims`)."""

from __future__ import annotations

import pytest

from server.identity.domain import relation_map
from server.identity.domain.relation_map import Collision, Resolved, stored_form
from server.identity.domain.relations import RelationDef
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

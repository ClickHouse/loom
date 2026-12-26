"""The pure parts of field classes: what a caller holds, which names a read hides, the
declarations of an org and the masking of served text."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.core.errors import ValidationError
from server.core.field_classes import (
    EVERY,
    FIELD_CLASSES_MIGRATION,
    MASKED,
    Cut,
    Declaration,
    Held,
    OrgClasses,
    Terms,
    check_defined,
    defined,
    facet_origin,
    hidden_names,
    origin_source,
    text_terms,
)
from server.settings import settings

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"


NONE = Held(False)


def _terms(*spellings: str, cls: str = "customer_id") -> Terms:
    return Terms.of((cls, s) for v in spellings for s in text_terms("keyword", v))


def test_a_read_for_two_parties_shows_only_the_classes_both_read() -> None:
    a, b = Held(False, frozenset({"contact", "customer_id"})), Held(False, frozenset({"contact"}))
    assert a.meet(b) == Held(False, frozenset({"contact"}))
    assert EVERY.meet(b) == b and b.meet(EVERY) == b
    assert NONE.meet(EVERY) == NONE


def test_a_name_declared_under_two_classes_is_hidden_unless_both_are_read() -> None:
    declared = {"customer": frozenset({"customer_id"}), "owner": frozenset({"contact", "x"})}
    held = Held(False, frozenset({"customer_id", "contact"}))
    assert hidden_names(declared, held) == {"owner": "x"}
    assert hidden_names(declared, EVERY) == {}
    assert hidden_names(declared, NONE) == {"customer": "customer_id", "owner": "contact"}


def test_a_conflict_names_the_class_and_rule_that_hold_the_field_first() -> None:
    org = OrgClasses.build(
        [
            Declaration("support", "customer", "customer_id", "facet:tickets/cust"),
            Declaration("support", "email", "contact", "facet:mail/addr"),
        ]
    )
    adding = Declaration("support", "customer", "contact", "facet:crm/c")
    assert org.conflicts([adding], replacing="facet:crm/") == [
        (adding, "customer_id", "facet:tickets/cust")
    ]
    # The rule the write replaces is no conflict, nor is another namespace.
    assert org.conflicts([adding], replacing="facet:tickets/") == []
    elsewhere = Declaration("sales", "customer", "contact", "facet:crm/c")
    assert org.conflicts([elsewhere], replacing="facet:crm/") == []


def test_a_facet_origin_names_its_source_and_prefixes_every_rule_of_it() -> None:
    origin = facet_origin("tickets", "customer")
    assert origin == "facet:tickets/customer" and origin.startswith(facet_origin("tickets"))
    assert origin_source(origin) == "tickets"


def test_a_class_another_rule_still_declares_conflicts_when_the_write_replaces_one() -> None:
    org = OrgClasses.build(
        [
            Declaration("support", "customer", "customer_id", "facet:tickets/cust"),
            Declaration("support", "customer", "customer_id", "facet:crm/cust"),
        ]
    )
    assert org.origins[("support", "customer", "customer_id")] == (
        "facet:crm/cust",
        "facet:tickets/cust",
    )
    adding = Declaration("support", "customer", "contact", "facet:crm/c")
    # The write replaces the crm rule; the tickets rule still holds the field.
    assert org.conflicts([adding], replacing="facet:crm/") == [
        (adding, "customer_id", "facet:tickets/cust")
    ]


def test_a_custom_class_is_defined_and_an_unknown_one_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "field_classes_custom", "billing")
    assert defined() == {"contact", "customer_id", "security_posture", "billing"}
    assert check_defined(["billing", "contact", "billing"], field="field_classes") == (
        "billing",
        "contact",
    )
    with pytest.raises(ValidationError) as refused:
        check_defined(["payroll"], field="field_classes")
    assert refused.value.extra["reason"] == "field_class_undefined"
    assert refused.value.extra["field"] == "field_classes"
    assert "billing" in refused.value.extra["defined"]


def test_the_custom_classes_are_parsed_once_per_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "field_classes_custom", " billing, ,payroll ")
    first = defined()
    assert first == {"contact", "customer_id", "security_posture", "billing", "payroll"}
    assert defined() is first
    monkeypatch.setattr(settings, "field_classes_custom", "")
    assert defined() == {"contact", "customer_id", "security_posture"}


def test_the_rollout_gate_names_the_migration_that_adds_classes_to_grants() -> None:
    (migration,) = MIGRATIONS.glob(f"{FIELD_CLASSES_MIGRATION}_*.sql")
    assert migration.name == f"{FIELD_CLASSES_MIGRATION}_grant_field_classes.sql"
    sql = migration.read_text()
    assert "namespace_grants" in sql and "field_classes" in sql


def test_a_value_is_looked_for_under_each_of_its_spellings() -> None:
    assert text_terms("person", "entity:person/jdoe") == ("entity:person/jdoe", "jdoe")
    assert text_terms("address", "entity:customer/ACME-7") == ("entity:customer/ACME-7", "ACME-7")
    assert text_terms("keyword", "ab") == ()  # too short to mask inside text
    assert text_terms("datetime", "2030-01-02T00:00:00Z") == ()
    assert text_terms("keyword", "two\nlines") == ()


def test_a_spelling_is_replaced_as_a_whole_word_in_any_case() -> None:
    m = _terms("ACME-7").mask("Order for acme-7 shipped; ACME-70 and xACME-7 are others")
    assert m.text == f"Order for {MASKED} shipped; ACME-70 and xACME-7 are others"
    assert m.cuts == ((10, 16),) and m.classes == {"customer_id"}


def test_the_longest_spelling_wins_where_one_holds_another() -> None:
    m = _terms("Jane", "Jane Doe", cls="contact").mask("Ask Jane Doe, or Jane.")
    assert m.text == f"Ask {MASKED}, or {MASKED}."


def test_a_window_that_begins_or_ends_inside_a_value_masks_the_fragment() -> None:
    terms = _terms("ACME-7")
    assert terms.mask("ME-7 is late", cut=Cut.BOTH).text == f"{MASKED} is late"
    assert terms.mask("the account of ACM", cut=Cut.BOTH).text == f"the account of {MASKED}"
    # A fragment in the middle of a word is no edge of a value.
    assert terms.mask("an ACMEX order", cut=Cut.BOTH).text == "an ACMEX order"


def test_a_fragment_is_masked_only_on_a_side_the_text_was_cut_on() -> None:
    terms = _terms("ACME-7")
    text = "ME-7 then ACM"
    assert terms.mask(text, cut=Cut.START).text == f"{MASKED} then ACM"
    assert terms.mask(text, cut=Cut.END).text == f"ME-7 then {MASKED}"
    assert terms.mask(text).text == text


def test_the_longest_fragment_of_any_spelling_wins_an_edge() -> None:
    # "Ann" ends the first spelling, "Ann Lee" the second: the longer is cut.
    terms = Terms.of([("customer_id", "Mary Ann"), ("contact", "Jo Ann Lee")])
    m = terms.mask("Ann Lee is here", cut=Cut.START)
    assert m.text == f"{MASKED} is here" and m.classes == {"contact"}


def test_a_long_value_costs_no_more_than_its_length() -> None:
    """No fragment of a spelling is built ahead: a cell of hundreds of thousands of
    characters (a live cell) is one spelling, and a window over it scans it once."""
    value = "x" * 300_000 + " end"
    terms = Terms.of([("contact", value)])
    assert list(terms.spellings) == [value]
    assert terms.mask(f"call {value}").text == f"call {MASKED}"
    assert terms.mask("x end and more", cut=Cut.BOTH).text == f"{MASKED} and more"
    assert terms.mask("and more xxxxx", cut=Cut.BOTH).text == f"and more {MASKED}"


def test_offsets_hold_where_lower_case_takes_two_characters_for_one() -> None:
    """A dotted capital I lowers to two characters; the offsets of a match and of a cut
    side still point into the text as it was sent."""
    terms = _terms("ACME-7")
    assert terms.mask("İİ the account of ACM", cut=Cut.END).text == f"İİ the account of {MASKED}"
    m = terms.mask("İ ACME-7 shipped")
    assert m.text == f"İ {MASKED} shipped" and m.cuts == ((2, 8),)
    assert _terms("İzmir office").mask("Visit izmir office").text == f"Visit {MASKED}"


def test_a_whole_value_keeps_a_word_that_only_starts_or_ends_a_value() -> None:
    terms = _terms("Jane Doe", cls="contact")
    # A title or a tag is no cut-out of a longer text: "Doe" alone is no fragment of it.
    assert terms.mask("Doe review").text == "Doe review"
    assert terms.mask("Notes for Jane").text == "Notes for Jane"
    assert terms.mask("Notes for Jane", cut=Cut.BOTH).text == f"Notes for {MASKED}"
    assert terms.mask("Ask Jane Doe").text == f"Ask {MASKED}"


def test_an_offset_moves_with_the_text_before_it() -> None:
    m = _terms("ACME-7").mask("Order for ACME-7 shipped")
    start, end = m.at(10), m.at(16, end=True)
    assert m.text[start:end] == MASKED
    assert m.text[m.at(17) :] == "shipped"
    assert m.at(12) == 10 and m.at(12, end=True) == 10 + len(MASKED)  # inside the value


def test_values_that_could_not_all_be_read_mask_every_text_whole() -> None:
    m = Terms.every({"contact"}).mask("anything at all")
    assert m.text == MASKED and m.classes == {"contact"}
    assert Terms.every({"contact"}).mask("").text == ""

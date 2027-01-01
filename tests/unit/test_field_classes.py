"""The pure parts of field classes: what a caller holds, which names a read hides, the
declarations of an org and the masking of served text, with one read of an item whose
hidden values overlap in a text."""

from __future__ import annotations

import random
import re
import sys
import unicodedata
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path

import pytest
from hypothesis import assume, example, given
from hypothesis import settings as generated
from hypothesis import strategies as st

from server.core import field_classes, word_edges
from server.core.errors import ValidationError
from server.core.field_classes import (
    EVERY,
    FIELD_CLASSES_MIGRATION,
    MASKED,
    MIN_TERM_CHARS,
    SCANNED_SPELLING_CHARS_MAX,
    Cut,
    Declaration,
    Held,
    MaskedText,
    OrgClasses,
    Terms,
    check_defined,
    defined,
    facet_origin,
    hidden_names,
    origin_source,
    text_terms,
)
from server.core.invisible_chars import INVISIBLE
from server.knowledge.app import field_masking
from server.knowledge.domain import citations
from server.knowledge.domain.citations import compared_text, locate_each, token_start
from server.knowledge.domain.facets import VALUE_CHARS_MAX
from server.knowledge.domain.section_split import detect_sections
from server.settings import settings
from tests.unit._field_class_world import classed_world

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"


NONE = Held(False)


def _terms(*spellings: str, cls: str = "customer_id") -> Terms:
    return Terms.of((cls, s) for v in spellings for s in text_terms("keyword", v))


# Letters of a script that writes vowel signs, in alphabet order: two runs of three
# consonants, a vowel sign, a virama, and a consonant with two marks, a word of its own.
_L1 = "\u0915\u0916\u0917"
_L2 = "\u091a\u091b\u091c"
_SIGN = "\u093e"
_VIRAMA = "\u094d"
_NEXT = "\u091a\u0947\u0902"
# The first six letters of the Mongolian alphabet, in order, as two runs of three.
_M1 = "\u1820\u1821\u1822"
_M2 = "\u1823\u1824\u1825"
# The characters drawn as nothing that are written between the letters of a word, as
# code points: the soft hyphen, the combining grapheme joiner, the Mongolian free
# variation selectors with the vowel separator between them, the zero width non-joiner
# and joiner.
_IN_A_WORD = (0x00AD, 0x034F, 0x180B, 0x180C, 0x180D, 0x180E, 0x180F, 0x200C, 0x200D)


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


# A value of a script written without spaces between words: four Han ideographs.
_UNSPACED_VALUE = "\u67b6\u7a7a\u5546\u4e8b"
_RUNNING_TEXT = f"\u62c5\u5f53\u306f{_UNSPACED_VALUE}\u3067\u3059"


@pytest.mark.parametrize(
    ("value", "text", "masked", "cut"),
    [
        pytest.param(
            "ACME-70",
            "\u9867\u5ba2ACME-70\u69d8",
            f"\u9867\u5ba2{MASKED}\u69d8",
            (2, 9),
            id="between Han ideographs",
        ),
        pytest.param(
            "ACME-70",
            "\u306fACME-70\u30b5",
            f"\u306f{MASKED}\u30b5",
            (1, 8),
            id="after hiragana and before katakana",
        ),
        pytest.param(
            "ACME-70",
            "\u0e01ACME-70\u0e02",
            f"\u0e01{MASKED}\u0e02",
            (1, 8),
            id="between Thai letters",
        ),
        pytest.param(
            "ACME-70",
            "\u0e81ACME-70\u0e81",
            f"\u0e81{MASKED}\u0e81",
            (1, 8),
            id="between Lao letters",
        ),
        pytest.param(
            "ACME-70",
            "\uff76ACME-70\uff76",
            f"\uff76{MASKED}\uff76",
            (1, 8),
            id="between half-width katakana",
        ),
        pytest.param(
            _UNSPACED_VALUE,
            _RUNNING_TEXT,
            f"\u62c5\u5f53\u306f{MASKED}\u3067\u3059",
            (3, 7),
            id="a value of such a script in running text",
        ),
        pytest.param(
            _UNSPACED_VALUE,
            f"PM{_UNSPACED_VALUE}CEO",
            f"PM{MASKED}CEO",
            (2, 6),
            id="a value of such a script between Latin letters",
        ),
        pytest.param(
            _UNSPACED_VALUE,
            f"2{_UNSPACED_VALUE}",
            f"2{MASKED}",
            (1, 5),
            id="a value of such a script after a digit",
        ),
    ],
)
def test_a_spelling_is_found_beside_a_character_of_a_script_written_without_spaces(
    value: str, text: str, masked: str, cut: tuple[int, int]
) -> None:
    """A character of a script written without spaces between words is a word by itself:
    a spelling stands on whole words beside one, and a spelling that ends on one stands
    on whole words whatever is beside that end."""
    m = _terms(value).mask(text)
    assert (m.text, m.cuts, m.classes) == (masked, (cut,), {"customer_id"})


@pytest.mark.parametrize(
    ("first", "last"),
    [
        pytest.param(0x0E00, 0x0EFF, id="Thai and Lao"),
        pytest.param(0x1000, 0x109F, id="Myanmar"),
        pytest.param(0x1780, 0x17FF, id="Khmer"),
        pytest.param(0x3040, 0x30FF, id="hiragana and katakana"),
        pytest.param(0x31F0, 0x31FF, id="katakana phonetic extensions"),
        pytest.param(0x3400, 0x4DBF, id="Han ideographs, extension A"),
        pytest.param(0x4E00, 0x9FFF, id="Han ideographs"),
        pytest.param(0xA9E0, 0xA9FF, id="Myanmar, extended B"),
        pytest.param(0xAA60, 0xAA7F, id="Myanmar, extended A"),
        pytest.param(0xF900, 0xFAFF, id="Han compatibility ideographs"),
        pytest.param(0xFF66, 0xFF9F, id="half-width katakana"),
        pytest.param(0x20000, 0x3FFFF, id="Han ideographs outside the basic plane"),
    ],
)
def test_a_spelling_is_found_beside_the_first_and_the_last_letter_or_digit_of_each_range(
    first: int, last: int
) -> None:
    """Each range of code points of the scripts written without spaces between words is
    held at its first and its last letter or digit: a spelling stands on whole words
    between two of either."""
    chars = [chr(p) for p in range(first, last + 1) if chr(p).isalnum()]
    assert chars
    for char in (chars[0], chars[-1]):
        m = _terms("ACME-70").mask(f"{char}ACME-70{char}")
        assert (m.text, m.cuts) == (f"{char}{MASKED}{char}", ((1, 8),))


def test_a_spelling_that_begins_or_ends_on_no_word_character_needs_no_word_edge_there() -> None:
    m = _terms("ACME-").mask("about ACME-NORTH")
    assert (m.text, m.cuts) == (f"about {MASKED}NORTH", ((6, 11),))
    m = _terms("-NORTH").mask("about ACME-NORTH")
    assert (m.text, m.cuts) == (f"about ACME{MASKED}", ((10, 16),))
    # Nor does the part of a value a text begins with, where the part ends on none.
    assert _terms("ACME-").mask("ME-NORTH", cut=Cut.START).text == f"{MASKED}NORTH"


def test_the_longest_spelling_wins_where_one_holds_another() -> None:
    m = _terms("Jane", "Jane Doe", cls="contact").mask("Ask Jane Doe, or Jane.")
    assert m.text == f"Ask {MASKED}, or {MASKED}."


def test_a_window_that_begins_or_ends_inside_a_value_masks_the_fragment() -> None:
    terms = _terms("ACME-7")
    assert terms.mask("ME-7 is late", cut=Cut.BOTH).text == f"{MASKED} is late"
    assert terms.mask("the account of ACM", cut=Cut.BOTH).text == f"the account of {MASKED}"
    # A fragment in the middle of a word is no edge of a value.
    assert terms.mask("an ACMEX order", cut=Cut.BOTH).text == "an ACMEX order"


def test_a_window_that_begins_or_ends_inside_a_value_of_such_a_script_masks_the_fragment() -> None:
    """A cut side reads the word edge of a whole spelling: the part of a value the text
    begins or ends with is masked where the part meets the rest of the text at a
    character of a script written without spaces between words, in the part or beside
    it."""
    terms = _terms(_UNSPACED_VALUE)
    begins = terms.mask("\u7a7a\u5546\u4e8b\u3067\u3059", cut=Cut.BOTH)
    assert begins.text == f"{MASKED}\u3067\u3059"
    ends = terms.mask("\u62c5\u5f53\u306f\u67b6\u7a7a\u5546", cut=Cut.BOTH)
    assert ends.text == f"\u62c5\u5f53\u306f{MASKED}"
    terms = _terms("ACME-70")
    assert terms.mask("ME-70\u69d8", cut=Cut.BOTH).text == f"{MASKED}\u69d8"
    assert terms.mask("\u9867\u5ba2ACM", cut=Cut.BOTH).text == f"\u9867\u5ba2{MASKED}"
    # A part spelled in such a script, with a letter beside it.
    assert (
        _terms(_UNSPACED_VALUE).mask("\u7a7a\u5546\u4e8bCEO", cut=Cut.BOTH).text == f"{MASKED}CEO"
    )
    assert _terms(_UNSPACED_VALUE).mask("PM\u67b6\u7a7a\u5546", cut=Cut.BOTH).text == f"PM{MASKED}"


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
    characters (a live cell) is one spelling, a window over it scans it once, and a text
    that holds the value whole reads `masked` whole."""
    value = "x" * 300_000 + " end"
    terms = Terms.of([("contact", value)])
    assert list(terms.spellings) == [value]
    assert terms.mask(f"call {value}") == MaskedText(
        MASKED, ((0, len(value) + 5),), frozenset({"contact"})
    )
    assert terms.mask("x end and more", cut=Cut.BOTH).text == f"{MASKED} and more"
    assert terms.mask("and more xxxxx", cut=Cut.BOTH).text == f"and more {MASKED}"


def test_a_text_that_holds_a_value_longer_than_the_scan_bound_reads_masked_whole() -> None:
    """A text that holds a spelling longer than SCANNED_SPELLING_CHARS_MAX reads `masked`
    whole, one range counted under the class of the longest spelling it holds, wherever
    the spelling stands in it. A spelling of that length, and a text that holds no longer
    one, are masked by their occurrences."""
    long = " ".join(["ACME-7"] * 147)
    value = "ACME-7 " * 146 + "AB"
    assert len(long) == 1028 and len(value) == 1024 == SCANNED_SPELLING_CHARS_MAX
    customer = frozenset({"customer_id"})
    terms = Terms.of([("customer_id", long)])
    assert terms.mask(f"about {long} now") == MaskedText(MASKED, ((0, 1038),), customer)
    assert terms.mask(f"about {long} now", cut=Cut.BOTH) == MaskedText(
        MASKED, ((0, 1038),), customer
    )
    assert Terms.of([("customer_id", value)]).mask(f"about {value} now") == MaskedText(
        f"about {MASKED} now", ((6, 1030),), customer
    )
    # One character over the bound reads whole.
    over = "ACME-7 " * 146 + "ABC"
    assert Terms.of([("customer_id", over)]).mask(f"about {over} now") == MaskedText(
        MASKED, ((0, 1035),), customer
    )
    # The longest spelling the text holds gives the class, wherever it is listed.
    beside = Terms.of([("contact", "North"), ("customer_id", long)])
    assert beside.mask(f"North of {long}") == MaskedText(MASKED, ((0, 1037),), customer)
    # The bound reads what the text holds, before any word edge.
    assert terms.mask(f"x{long}") == MaskedText(MASKED, ((0, 1029),), customer)
    # It applies only to a text that holds the long spelling.
    both = Terms.of([("customer_id", long), ("customer_id", "ACME-7")])
    assert both.mask("about ACME-7 now") == MaskedText(f"about {MASKED} now", ((6, 12),), customer)


def test_a_private_use_character_of_the_text_is_never_read_as_a_letter_of_a_value() -> None:
    """The characters of a script written without spaces between words are set aside to
    private-use characters the text does not hold, so a private-use character of the
    text stays itself: the text is masked only where it spells the value."""
    own = [chr(point) + _UNSPACED_VALUE[1:] for point in range(0xE000, 0xE010)]
    text = " ".join([_UNSPACED_VALUE, *own])
    assert _terms(_UNSPACED_VALUE).mask(text).cuts == ((0, 4),)
    assert _terms("\ue000-70").mask("\u67b6-70 and \ue000-70").cuts == ((9, 13),)


def test_a_text_with_more_such_characters_than_can_be_set_aside_reads_masked_whole() -> None:
    """A text that holds a spelling and more distinct characters of scripts written
    without spaces between words than there are private-use characters to set them aside
    to reads `masked` whole, one range counted under the class of the longest spelling it
    holds. A text with one such character fewer is masked by its occurrences, and a text
    that holds no spelling is returned as given. A private-use character the text holds
    is one fewer to set aside to: the text with one character of such a script fewer
    reads `masked` whole where it also holds a private-use character."""
    han = [chr(point) for point in (*range(0x4E00, 0xA000), *range(0x20000, 0x20000 + 116_477))]
    assert len(han) == 137_469
    customer = frozenset({"customer_id"})
    terms = _terms("ACME-70")
    over, most = "".join(han), "".join(han[1:])
    assert terms.mask(f"{over} ACME-70") == MaskedText(MASKED, ((0, 137_477),), customer)
    assert terms.mask(f"{most} ACME-70") == MaskedText(
        f"{most} {MASKED}", ((137_469, 137_476),), customer
    )
    assert terms.mask(f"\ue000{most} ACME-70") == MaskedText(MASKED, ((0, 137_477),), customer)
    assert terms.mask(over) == MaskedText(over)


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


_BOTH = frozenset({"customer_id", "contact"})
_ACME_NORTH = [("customer_id", "ACME-7"), ("contact", "7-NORTH")]
# Two values that overlap in a text without one holding the other: the pairs, the text and
# what it reads as.
_TWO_THAT_OVERLAP = [
    (_ACME_NORTH, "about ACME-7-NORTH", f"about {MASKED}"),
    (_ACME_NORTH[::-1], "about ACME-7-NORTH", f"about {MASKED}"),
    ([("customer_id", "acme-7"), ("contact", "7-north")], "About Acme-7-North", f"About {MASKED}"),
    (
        [("customer_id", "ACME.7"), ("contact", "7+NORTH")],
        "about ACME.7+NORTH and ACMEx7+NORTH",
        f"about {MASKED} and ACMEx7+NORTH",
    ),
]
_CHAIN = ([*_ACME_NORTH, ("security_posture", "NORTH-9")], "ACME-7-NORTH-9 now")


@pytest.mark.parametrize(("pairs", "text", "masked"), _TWO_THAT_OVERLAP)
def test_two_values_that_overlap_in_a_text_are_masked_as_one(
    pairs: list[tuple[str, str]], text: str, masked: str
) -> None:
    m = Terms.of(pairs).mask(text)
    assert (m.text, m.cuts) == (masked, ((6, 18),))
    assert m.classes == _BOTH


def test_three_values_that_overlap_in_a_chain_are_masked_as_one() -> None:
    pairs, text = _CHAIN
    m = Terms.of(pairs).mask(text)
    assert (m.text, m.cuts) == (f"{MASKED} now", ((0, 14),))
    assert m.classes == {"customer_id", "contact", "security_posture"}


def test_a_value_that_overlaps_its_own_next_occurrence_is_masked_as_one() -> None:
    m = _terms("NORTH-NORTH").mask("NORTH-NORTH-NORTH")
    assert (m.text, m.cuts) == (MASKED, ((0, 17),))
    assert m.classes == {"customer_id"}


@pytest.mark.parametrize(
    ("pairs", "text", "cut", "masked", "cuts", "classes"),
    [
        # A value, and the part of another the text begins or ends with inside it.
        (_ACME_NORTH, "ME-7-NORTH is", Cut.START, f"{MASKED} is", (0, 10), _BOTH),
        (_ACME_NORTH, "is ACME-7-NOR", Cut.END, f"is {MASKED}", (3, 13), _BOTH),
        # A part that holds a whole value is counted alone.
        (
            [("customer_id", "ACME North Region"), ("contact", "North")],
            "North Region and",
            Cut.START,
            f"{MASKED} and",
            (0, 12),
            {"customer_id"},
        ),
        (
            [("customer_id", "North Region West"), ("contact", "Region")],
            "the North Region",
            Cut.END,
            f"the {MASKED}",
            (4, 16),
            {"customer_id"},
        ),
        # The parts of the two sides overlap each other.
        (_ACME_NORTH, "E-7-NOR", Cut.BOTH, MASKED, (0, 7), _BOTH),
    ],
)
def test_a_part_on_a_cut_side_is_masked_as_one_with_the_value_it_overlaps(
    pairs: list[tuple[str, str]],
    text: str,
    cut: Cut,
    masked: str,
    cuts: tuple[int, int],
    classes: set[str],
) -> None:
    m = Terms.of(pairs).mask(text, cut=cut)
    assert (m.text, m.cuts) == (masked, (cuts,))
    assert m.classes == classes


_GENERATED = generated(max_examples=300, derandomize=True, database=None, deadline=None)
_PIECE = st.text("abA7- \u67b6\u306f", min_size=1, max_size=3)


@st.composite
def _overlapping(draw: st.DrawFn) -> tuple[list[tuple[str, str]], str]:
    """Values that overlap in a text, each with a class: `x+y`, `y+z` and sometimes `z+w`
    of four short pieces, and a text that holds `x+y+z+w` between blanks among filler."""
    x, y, z, w = (draw(_PIECE) for _ in range(4))
    values = [x + y, y + z, z + w][: draw(st.integers(2, 3))]
    assume(all(len(v) >= MIN_TERM_CHARS and v == v.strip() for v in values))
    classes = st.sampled_from(["customer_id", "contact", "security_posture"])
    filler = st.lists(st.sampled_from([*values, x, "-", "and"]), max_size=3)
    return (
        [(draw(classes), v) for v in values],
        " ".join([*draw(filler), x + y + z + w, *draw(filler)]),
    )


def _is_word(char: str) -> bool:
    """Whether `char` is a word character: a letter, a digit or an underscore, and
    neither of the two characters of a script written without spaces between words that
    `_PIECE` and `_PART_CHARS` hold."""
    return char not in "\u67b6\u306f" and (char.isalnum() or char == "_")


def _inside_a_word(text: str, at: int) -> bool:
    """Whether a word character stands on both sides of the place `at` of `text`."""
    return 0 < at < len(text) and _is_word(text[at - 1]) and _is_word(text[at])


def _whole_words(value: str, text: str) -> Iterator[tuple[int, int]]:
    """The range of each whole-word occurrence of `value` in `text`, in any case, those
    that overlap one another too: an occurrence neither end of which is inside a word,
    found by `str.find`, apart from the mask's pattern."""
    lowered, v = text.lower(), value.lower()
    start = lowered.find(v)
    while start != -1:
        stop = start + len(v)
        if not (_inside_a_word(text, start) or _inside_a_word(text, stop)):
            yield start, stop
        start = lowered.find(v, start + 1)


@_GENERATED
@given(_overlapping())
@example(_TWO_THAT_OVERLAP[0][:2])
@example(_TWO_THAT_OVERLAP[1][:2])
@example(_TWO_THAT_OVERLAP[2][:2])
@example(_TWO_THAT_OVERLAP[3][:2])
@example(_CHAIN)
def test_no_whole_word_occurrence_of_a_value_stays_in_a_masked_text(
    drawn: tuple[list[tuple[str, str]], str],
) -> None:
    pairs, text = drawn
    m = Terms.of(pairs).mask(text)
    for _, value in pairs:
        for start, stop in _whole_words(value, text):
            assert any(a <= start and stop <= b for a, b in m.cuts), (value, start, stop, m)
    # The ranges are in text order and share no character.
    assert all(a < b for a, b in m.cuts)
    assert all(stop <= start for (_, stop), (start, _) in pairwise(m.cuts))
    parts, at = [], 0
    for a, b in m.cuts:
        parts += [text[at:a], MASKED]
        at = b
    assert m.text == "".join([*parts, text[at:]])


_EDGE_CHARS = "ab7- \u00e9\u67b6\u306f\u0e01\uac00"


@st.composite
def _a_value_in_a_compared_text(draw: st.DrawFn) -> tuple[str, str]:
    """A value that is its own compared form, and a compared text drawn around it."""
    value = draw(st.text(_EDGE_CHARS, min_size=MIN_TERM_CHARS, max_size=6))
    assume(value == compared_text(value))
    beside = st.text(_EDGE_CHARS, max_size=5)
    return value, compared_text(draw(beside) + value + draw(beside))


@_GENERATED
@given(_a_value_in_a_compared_text())
def test_a_mask_and_a_citation_check_read_one_word_edge(drawn: tuple[str, str]) -> None:
    """A spelling stands on whole words where a quote of a citation check does. The two
    read one compiled edge, and in a compared text a value is replaced exactly when a
    quote of it is found, from the place the quote's token names."""
    assert citations._INSIDE_A_WORD is word_edges.INSIDE_A_WORD
    value, text = drawn
    ((token, _),) = locate_each(text, [value])
    m = Terms.of([("customer_id", value)]).mask(text)
    assert bool(m.cuts) == bool(token), (value, text, m)
    if token:
        assert m.cuts[0][0] == token_start(token), (value, text, m)


def test_a_quote_and_a_spelling_are_found_at_one_place_beside_a_combining_mark() -> None:
    """A combining mark is no word character of the edge a quote and a spelling are found
    by. Fails when a quote that ends before a vowel sign is not found, when a spelling
    there is not replaced from the place the quote's token names, or when the range ends
    before the end of the word as written."""
    text = compared_text(f"Opening words {_L1}{_SIGN}{_L2} closing words")
    ((token, _),) = locate_each(text, [_L1])
    assert token and citations.holds(text, token)

    m = Terms.of([("customer_id", _L1)]).mask(text)

    start = token_start(token)
    assert m.cuts == ((start, start + len(f"{_L1}{_SIGN}{_L2}")),)
    assert m.text == f"Opening words {MASKED} closing words"


@pytest.mark.parametrize(
    "inside", [chr(p) for p in _IN_A_WORD], ids=[f"U+{p:04X}" for p in _IN_A_WORD]
)
def test_a_quote_and_a_spelling_are_found_at_one_place_beside_a_character_written_inside_a_word(
    inside: str,
) -> None:
    """A character drawn as nothing that is written between the letters of a word is no
    word character of the edge a quote and a spelling are found by. Fails when a quote
    that ends before one is not found, when a spelling there is not replaced from the
    place the quote's token names, or when the range ends before the end of the word as
    written."""
    word = f"{_L1}{inside}{_L2}"
    text = compared_text(f"Opening words {word} closing words")
    assert inside in text
    ((token, _),) = locate_each(text, [_L1])
    assert token and citations.holds(text, token)

    m = Terms.of([("customer_id", _L1)]).mask(text)

    start = token_start(token)
    assert m.cuts == ((start, start + len(word)),)
    assert m.text == f"Opening words {MASKED} closing words"


_PART_CHARS = "ab7-\u00e9\u67b6\u306f"


@st.composite
def _a_part_on_a_cut_side(draw: st.DrawFn) -> tuple[str, Cut, str]:
    """A value, a cut side and a text cut inside the value there: it begins with the
    last characters of the value, or ends with its first ones, at least MIN_TERM_CHARS
    of them and not all, with up to four more characters beside them."""
    value = draw(st.text(_PART_CHARS, min_size=MIN_TERM_CHARS + 1, max_size=6))
    side = draw(st.sampled_from([Cut.START, Cut.END]))
    n = draw(st.integers(MIN_TERM_CHARS, len(value) - 1))
    beside = draw(st.text(_PART_CHARS, max_size=4))
    text = value[-n:] + beside if side is Cut.START else beside + value[:n]
    return value, side, text


@_GENERATED
@given(_a_part_on_a_cut_side())
def test_a_part_on_a_cut_side_is_masked_unless_it_meets_the_text_inside_a_word(
    drawn: tuple[str, Cut, str],
) -> None:
    """On a cut side the longest part of a value the text begins or ends with there is
    replaced, of the parts that meet the rest of the text at a place not inside a word
    (`_inside_a_word`). With no such part, nothing is replaced on that side but a
    whole-word occurrence of the value."""
    value, side, text = drawn
    n = len(text)
    m = Terms.of([("customer_id", value)]).mask(text, cut=side)
    whole = list(_whole_words(value, text))
    lengths = range(MIN_TERM_CHARS, len(value))
    if side is Cut.START:
        ends = [q for q in lengths if text.startswith(value[-q:]) and not _inside_a_word(text, q)]
        if ends:
            reached = {max(ends), *(stop for _, stop in whole if stop > max(ends))}
            assert any(a == 0 and b in reached for a, b in m.cuts), (value, text, m)
        else:
            assert all(a > 0 for a, _ in m.cuts) or any(a == 0 for a, _ in whole), (value, text, m)
    else:
        starts = [
            p
            for p in range(n)
            if n - p in lengths and text.endswith(value[: n - p]) and not _inside_a_word(text, p)
        ]
        if starts:
            reached = {min(starts), *(start for start, _ in whole if start < min(starts))}
            assert any(a in reached and b == n for a, b in m.cuts), (value, text, m)
        else:
            assert all(b < n for _, b in m.cuts) or any(b == n for _, b in whole), (value, text, m)


async def test_a_read_masks_as_one_the_values_of_an_item_that_overlap_and_counts_the_class_of_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = classed_world(
        monkeypatch,
        [
            Declaration("a", "customer", "customer_id", facet_origin("plans", "customer")),
            Declaration("a", "region", "contact", facet_origin("plans", "region")),
        ],
    )
    item = ("a", "doc://made-up/one")
    world.value(item[1], "ACME", ns="a")
    world.value(item[1], "ACME North", ns="a")
    world.value(item[1], "North Region", ns="a", field="region")

    (m,) = await field_masking.masked_texts("org-a", [(item, "ACME North Region")], "search")

    assert (m.text, m.cuts) == (MASKED, ((0, 17),))
    # The one text is counted once under the class of each value it replaced.
    assert world.counted == [("contact", "search", 1), ("customer_id", "search", 1)]
    assert [items for items, _, _ in world.reads] == [[item]]


@pytest.mark.parametrize(
    ("value_type", "typed"),
    [
        pytest.param("person", "entity:person/ACME\u00a0Corp", id="a person's handle"),
        pytest.param("address", "entity:customer/ACME\u00a0Corp", id="an address's key"),
    ],
)
async def test_a_read_looks_for_a_value_as_stored_with_single_spaces_and_in_its_compared_form(
    monkeypatch: pytest.MonkeyPatch, value_type: str, typed: str
) -> None:
    """Fails when a text that spells a value as stored, with each run of whitespace one
    space, and in the form quotes are compared in does not read `masked` at each of the
    three or is counted more than once; when a form shorter than MIN_TERM_CHARS is looked
    for; when the form of another value of the item, a form of MIN_TERM_CHARS characters
    or, on a second item, the form of a person's handle or an address's key is not; or
    when a request that reads the class is served a changed text or reads the item's
    values."""
    world = classed_world(
        monkeypatch,
        [Declaration("a", "customer", "customer_id", facet_origin("plans", "customer"))],
    )
    item, other = ("a", "doc://made-up/one"), ("a", "doc://made-up/two")
    stored, short = "Socie\u0301te\u0301\u00a0Corp", "a\u0301b"
    spaced, compared = " ".join(stored.split()), compared_text(stored)
    assert len({stored, spaced, compared}) == 3
    # The compared form of the second value has two characters.
    assert (len(short), compared_text(short)) == (MIN_TERM_CHARS, "\u00e1b")
    # The single-space form of the fourth value has MIN_TERM_CHARS characters.
    region, least = "North\u00a0Region", "A\u00a0\u00a0B"
    assert len(" ".join(least.split())) == MIN_TERM_CHARS < len(least)
    for value in (stored, short, region, least):
        world.value(item[1], value, ns="a")
    world.value(other[1], typed, ns="a", value_type=value_type)
    text = f"{stored}, {spaced} and {compared}; {short} is not \u00e1b"

    (m,) = await field_masking.masked_texts("org-a", [(item, text)], "search")

    assert m.text == f"{MASKED}, {MASKED} and {MASKED}; {MASKED} is not \u00e1b"
    assert world.counted == [("customer_id", "search", 1)]
    texts = [(item, "in the North Region"), (item, "tier A B is next"), (other, "ACME Corp called")]
    served = [m.text for m in await field_masking.masked_texts("org-a", texts, "search")]
    assert served == [f"in the {MASKED}", f"tier {MASKED} is next", f"{MASKED} called"]
    assert world.counted[1:] == [("customer_id", "search", 3)]
    world.held["a"] = Held(False, frozenset({"customer_id"}))
    world.reads.clear()
    (m,) = await field_masking.masked_texts("org-a", [(item, text)], "search")
    assert (m.text, m.cuts, world.reads) == (text, (), [])


@pytest.mark.parametrize(
    ("stored", "written", "form"),
    [
        pytest.param(
            "Soci\u00e9t\u00e9 Corp", "Socie\u0301te\u0301 Corp", None, id="stored composed"
        ),
        pytest.param(
            "Socie\u0301te\u0301\u00a0Corp",
            "Soci\u00e9t\u00e9\u00a0Corp",
            None,
            id="stored decomposed, its space kept",
        ),
        pytest.param(
            "\uac00\ub098\ub2e4 Corp",
            "\u1100\u1161\u1102\u1161\u1103\u1161 Corp",
            None,
            id="syllables as their jamo",
        ),
        pytest.param(
            "Soci\u00e9t\u00e9\u00a0Corp",
            "Socie\u0301te\u0301 Corp",
            "Soci\u00e9t\u00e9 Corp",
            id="stored composed, its space written as one space",
        ),
        pytest.param(
            "**Soci\u00e9t\u00e9** Corp",
            "Socie\u0301te\u0301 Corp",
            "Soci\u00e9t\u00e9 Corp",
            id="stored composed inside emphasis",
        ),
    ],
)
async def test_a_read_looks_for_a_value_composed_and_decomposed(
    monkeypatch: pytest.MonkeyPatch, stored: str, written: str, form: str | None
) -> None:
    """Fails when a text that spells a value with its letters composed where the value is
    stored decomposed, or decomposed where it is stored composed, does not read `masked`
    there, by whole words and as a text that spells cleaned headings, or is counted more
    than once; so also when only the stored spelling is composed and decomposed. `form`
    is the form of the value the text spells that way where that is not the stored
    spelling: the value with single spaces, or as a heading is cleaned."""
    world = classed_world(
        monkeypatch,
        [Declaration("a", "customer", "customer_id", facet_origin("plans", "customer"))],
    )
    item = ("a", "doc://made-up/one")
    assert written not in (stored, form)
    composed = unicodedata.normalize("NFC", written)
    assert composed == unicodedata.normalize("NFC", form or stored)
    # The text spells the stored spelling, composed or decomposed, exactly where no form
    # is named.
    assert (composed == unicodedata.normalize("NFC", stored)) is (form is None)
    world.value(item[1], stored, ns="a")

    (m,) = await field_masking.masked_texts("org-a", [(item, f"Call {written} now")], "search")

    assert m.text == f"Call {MASKED} now"
    assert world.counted == [("customer_id", "search", 1)]
    path = f"Plans > {written} renewal"
    (m,) = await field_masking.masked_texts("org-a", [(item, path)], "outline", cleaned=True)
    assert m.text == f"Plans > {MASKED} renewal"
    assert world.counted[1:] == [("customer_id", "outline", 1)]


async def test_a_read_finds_a_value_beside_a_character_of_a_script_written_without_spaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a text of an item that spells a value beside a character of a script
    written without spaces between words, or a value of such a script in running text,
    does not read `masked` at the value, as a whole text and as a passage that is its
    own stored words, each counted once; or when a request that reads the class is
    served a changed text or reads the item's values."""
    world = classed_world(
        monkeypatch,
        [Declaration("a", "customer", "customer_id", facet_origin("plans", "customer"))],
    )
    item = ("a", "doc://made-up/one")
    world.value(item[1], "ACME-70", ns="a")
    world.value(item[1], _UNSPACED_VALUE, ns="a")
    beside = "\u9867\u5ba2ACME-70\u69d8\u306e\u5951\u7d04"
    masked = f"\u9867\u5ba2{MASKED}\u69d8\u306e\u5951\u7d04"

    texts = [(item, beside), (item, _RUNNING_TEXT)]
    served = [m.text for m in await field_masking.masked_texts("org-a", texts, "fetch")]

    assert served == [masked, f"\u62c5\u5f53\u306f{MASKED}\u3067\u3059"]
    assert world.counted == [("customer_id", "fetch", 2)]
    (m,) = await field_masking.masked_texts(
        "org-a", [(item, beside)], "corrections", cut_from=[[(0, len(beside), beside)]]
    )
    assert (m.text, m.cuts) == (masked, ((2, 9),))
    assert world.counted[1:] == [("customer_id", "corrections", 1)]
    world.held["a"] = Held(False, frozenset({"customer_id"}))
    world.reads.clear()
    (m,) = await field_masking.masked_texts("org-a", [(item, beside)], "fetch")
    assert (m.text, m.cuts, world.reads) == (beside, (), [])


async def test_a_read_finds_a_value_in_a_passage_whose_compared_form_put_letters_beside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a passage whose stored words hold, after a value, a sign that the
    compared form spells as letters, or as characters of a script written without spaces
    between words, does not read `masked` in place of the value with the rest of the
    passage as it is, counted once."""
    world = classed_world(
        monkeypatch,
        [Declaration("a", "customer", "customer_id", facet_origin("plans", "customer"))],
    )
    item = ("a", "doc://made-up/one")
    world.value(item[1], "ACME-", ns="a")
    world.value(item[1], "ACME-70", ns="a")

    (m,) = await field_masking.masked_texts(
        "org-a",
        [(item, "about ACME-kg now")],
        "corrections",
        cut_from=[[(0, 17, "about ACME-\u338f now")]],
    )

    assert (m.text, m.cuts) == (f"about {MASKED}kg now", ((6, 11),))
    assert world.counted == [("customer_id", "corrections", 1)]
    (m,) = await field_masking.masked_texts(
        "org-a",
        [(item, "about ACME-70\u30a2\u30d1\u30fc\u30c8 now")],
        "corrections",
        cut_from=[[(0, 21, "about ACME-70\u3300 now")]],
    )
    assert (m.text, m.cuts) == (f"about {MASKED}\u30a2\u30d1\u30fc\u30c8 now", ((6, 13),))
    assert world.counted[1:] == [("customer_id", "corrections", 1)]


async def test_a_read_finds_a_value_in_a_passage_that_begins_with_a_heading_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A compared text holds no line feed, so a passage that begins with a `#` run and a
    blank is one heading line to its end. Fails when such a passage, as its own stored
    words or cut from other stored words, does not read `masked` in place of the word a
    value stands in with the rest of the passage as it is; when a passage whose stored
    words begin with the run, where its part of the text does not, is served and not
    read `masked` whole, as its stored words are read by the rule a served text is; or
    when one of the three is not counted once."""
    world = classed_world(
        monkeypatch,
        [Declaration("a", "customer", "customer_id", facet_origin("plans", "customer"))],
    )
    item = ("a", "doc://made-up/one")
    world.value(item[1], "ACME Corp", ns="a")
    own = "## ACME CorpTM renewal The plan is the annual one."
    masked = f"## {MASKED} renewal The plan is the annual one."

    (m,) = await field_masking.masked_texts(
        "org-a", [(item, own)], "corrections", cut_from=[[(0, len(own), own)]]
    )

    assert (m.text, m.cuts) == (masked, ((3, 14),))
    (m,) = await field_masking.masked_texts(
        "org-a",
        [(item, f"{own} A")],
        "corrections",
        cut_from=[[(0, len(own) + 2, f"{own} \uff21")]],
    )
    assert (m.text, m.cuts) == (f"{masked} A", ((3, 14),))
    # The second passage begins after one blank, inside the line the text is.
    text = "Opening words ## ACME CorpTM renewal The plan A"
    passages = [(0, 13, "Opening words"), (14, 47, "## ACME CorpTM renewal The plan \uff21")]
    (m,) = await field_masking.masked_texts(
        "org-a", [(item, text)], "corrections", cut_from=[passages]
    )
    assert m == MaskedText(MASKED, ((0, len(text)),), frozenset({"customer_id"}))
    assert world.counted == [("customer_id", "corrections", 1)] * 3


@pytest.mark.parametrize(
    ("stored", "line", "title"),
    [
        pytest.param("**ACME Corp**", "## Renewal for ", "Renewal for ", id="emphasis"),
        pytest.param("`ACME-70`", "## Renewal for ", "Renewal for ", id="code span"),
        pytest.param("<b>ACME Corp</b>", "## Renewal for ", "Renewal for ", id="inline tag"),
        pytest.param("ACME Corp ##", "## Renewal: ", "Renewal: ", id="closing hashes"),
        pytest.param("ACME Corp {#acme}", "## Renewal: ", "Renewal: ", id="heading id"),
        pytest.param("ACME Corp**", "## **Renewal for ", "Renewal for ", id="end of emphasis"),
        pytest.param(
            "ACME-70`", "## Renewal for `plan ", "Renewal for plan ", id="end of a code span"
        ),
        pytest.param("## ACME Corp", "", "", id="heading marker"),
        pytest.param("<h2>ACME Corp</h2>", "", "", id="heading tag"),
        pytest.param("## A1 ##", "## Unit ", "Unit ", id="short heading line"),
        pytest.param("<h2>**A1**</h2>", "## Unit ", "Unit ", id="short heading tag"),
        pytest.param("ACME* Corp", "## Renewal for *", "Renewal for ", id="emphasis mark inside"),
        pytest.param("ACME-70` plan", "## Renewal for `", "Renewal for ", id="code mark inside"),
        pytest.param("ACME<br>Corp", "## Renewal for ", "Renewal for ", id="lone tag"),
        pytest.param("<https://git.example/acme-70>", "## Renewal: ", "Renewal: ", id="autolink"),
        pytest.param("ACME\x00Corp", "## Renewal for ", "Renewal for ", id="NUL"),
    ],
)
async def test_a_read_looks_for_a_value_in_the_form_a_heading_is_cleaned_to(
    monkeypatch: pytest.MonkeyPatch, stored: str, line: str, title: str
) -> None:
    """A section path holds headings without their marker, inline markup, NULs, closing
    `#` run and heading id. `line` is the heading line up to the value and `title` its
    cleaned title up to it. Fails when the path of a heading that spells a value stored
    with any of them, or with one end of an emphasis pair or of a code span, or the
    heading line as written, does not read `masked` in place of the value, each counted
    once; when a cleaned form shorter than MIN_TERM_CHARS is looked for; or when a
    request that reads the class is served a changed path or reads the item's values."""
    world = classed_world(
        monkeypatch,
        [Declaration("a", "customer", "customer_id", facet_origin("plans", "customer"))],
    )
    item = ("a", "doc://made-up/one")
    world.value(item[1], stored, ns="a")
    world.value(item[1], "**ab**", ns="a")
    heading = f"{line}{stored}"
    sections = detect_sections(f"# Plans\n\n{heading}\n\nThe plan is the annual one.\n")
    path = " > ".join(sections[-1].path)
    assert path.startswith(f"Plans > {title}") and stored not in path

    texts = [(item, path), (item, heading)]
    served = [m.text for m in await field_masking.masked_texts("org-a", texts, "outline")]

    assert served == [f"Plans > {title}{MASKED}", f"{line}{MASKED}"]
    assert world.counted == [("customer_id", "outline", 2)]
    # The cleaned form of the second value has two characters.
    (m,) = await field_masking.masked_texts("org-a", [(item, "**ab** is no ab")], "outline")
    assert m.text == f"{MASKED} is no ab"
    world.held["a"] = Held(False, frozenset({"customer_id"}))
    world.reads.clear()
    (m,) = await field_masking.masked_texts("org-a", [(item, path)], "outline")
    assert (m.text, m.cuts, world.reads) == (path, (), [])


# A stored value, a heading line that spells it, the heading's path read as a text that
# spells cleaned headings, and the path read by whole words where that is not the path as
# it stands.
_INSIDE_A_LONGER_WORD = [
    pytest.param(
        "ACME Corp", "## ACME Corp<sup>TM</sup> renewal", "masked renewal", None, id="paired tag"
    ),
    pytest.param(
        "ACME Corp", "## Renewal for ACME Corp<sup>1</sup>", "Renewal for masked", None, id="digit"
    ),
    pytest.param("ACME Corp", "## Plan of x`ACME Corp`y", "Plan of masked", None, id="code span"),
    pytest.param("ACME-70", "## Handling `ACME-70`s", "Handling masked", None, id="plural"),
    pytest.param(
        "ACME Corp",
        "## ACME Corp<https://git.example/acme> renewal",
        "masked://git.example/acme renewal",
        None,
        id="autolink",
    ),
    pytest.param("ACME Corp", "## <b>re</b>ACME Corp", "masked", None, id="paired tag before"),
    pytest.param("ACME Corp", "## pre\x00ACME Corp", "masked", None, id="NUL"),
    pytest.param("ACME Corp", "## `x`*ACME Corp*`y` ", "masked", None, id="emphasis in code"),
    pytest.param("ACME Corp", "ACME Corp<sub>2</sub>\n-----", "masked", None, id="setext"),
    pytest.param("ACME Corp", "<h2>ACME Corp<sup>TM</sup></h2>", "masked", None, id="heading tag"),
    pytest.param(
        "low",
        "## Overflow below the low mark",
        "masked masked the masked mark",
        "Overflow below the masked mark",
        id="short value",
    ),
    pytest.param("ACME Corp", "## ACME Corporation", "masked", None, id="longer word"),
    pytest.param(
        "ACME Corp",
        "## Renewal for \u00e9ACME Corp\u00e9 now",
        "Renewal for masked now",
        None,
        id="letters past ASCII",
    ),
    pytest.param(
        "ACME-70", "## Renewal for plan_ACME-70", "Renewal for masked", None, id="underscore"
    ),
    pytest.param(
        "ACME-70",
        "## Renewal for \u9867\u5ba2ACME-70\u69d8",
        "Renewal for \u9867\u5ba2masked\u69d8",
        "Renewal for \u9867\u5ba2masked\u69d8",
        id="ideographs",
    ),
    pytest.param(
        "ACME-",
        "## Renewal for ACME-kg",
        "Renewal for maskedkg",
        "Renewal for maskedkg",
        id="sign before a letter",
    ),
    pytest.param(
        "-70 plan",
        "## Renewal for ACME-70 plan",
        "Renewal for ACMEmasked",
        "Renewal for ACMEmasked",
        id="sign after a letter",
    ),
    pytest.param(
        "ACME-70",
        "## Renewal for ACME-70_plan",
        "Renewal for masked",
        None,
        id="underscore after",
    ),
    pytest.param("low", "## Re\u0301flow", "masked", None, id="decomposed accent before"),
    pytest.param(_L1, f"## {_L1}{_SIGN}{_L2}", "masked", "masked", id="vowel sign after"),
]


def _path_of(heading: str) -> str:
    """The path of the section `heading` opens under the heading `Plans`."""
    sections = detect_sections(f"# Plans\n\n{heading}\n\nThe plan is the annual one.\n")
    return " > ".join(sections[-1].path)


@pytest.mark.parametrize(("stored", "heading", "cleaned", "whole"), _INSIDE_A_LONGER_WORD)
async def test_a_text_of_cleaned_headings_masks_each_word_a_spelling_stands_in(
    monkeypatch: pytest.MonkeyPatch, stored: str, heading: str, cleaned: str, whole: str | None
) -> None:
    """A heading is cleaned of markup that stands between a value and a letter. Fails when
    the path of such a heading, read as a text that spells cleaned headings, does not read
    `masked` in place of each word a spelling of the value stands in, a letter that is not
    ASCII, a digit or an underscore beside a letter or digit of the spelling included and
    a combining mark with the letters written after it, or is not counted once; or when it
    reads `masked` in place of a character of a script written without spaces between
    words beside the spelling, or of a letter beside a sign the spelling ends on."""
    world = classed_world(
        monkeypatch,
        [Declaration("a", "customer", "customer_id", facet_origin("plans", "customer"))],
    )
    item = ("a", "doc://made-up/one")
    world.value(item[1], stored, ns="a")
    path = _path_of(heading)
    assert stored.lower() in path.lower()

    (m,) = await field_masking.masked_texts("org-a", [(item, path)], "outline", cleaned=True)

    assert m.text == f"Plans > {cleaned}"
    assert world.counted == [("customer_id", "outline", 1)]


@pytest.mark.parametrize(("stored", "heading", "cleaned", "whole"), _INSIDE_A_LONGER_WORD)
async def test_a_text_that_is_no_heading_keeps_whole_words(
    monkeypatch: pytest.MonkeyPatch, stored: str, heading: str, cleaned: str, whole: str | None
) -> None:
    """Fails when a text that is not read as one that spells cleaned headings reads
    `masked` anywhere but at a spelling that stands on whole words, or at the rest of a
    word a combining mark joins such a spelling to."""
    world = classed_world(
        monkeypatch,
        [Declaration("a", "customer", "customer_id", facet_origin("plans", "customer"))],
    )
    item = ("a", "doc://made-up/one")
    world.value(item[1], stored, ns="a")
    path = _path_of(heading)

    (m,) = await field_masking.masked_texts("org-a", [(item, path)], "outline")

    assert m.text == (path if whole is None else f"Plans > {whole}")


@pytest.mark.parametrize(("stored", "heading", "cleaned", "whole"), _INSIDE_A_LONGER_WORD)
async def test_a_heading_line_of_a_text_masks_each_word_a_spelling_stands_in(
    monkeypatch: pytest.MonkeyPatch, stored: str, heading: str, cleaned: str, whole: str | None
) -> None:
    """A text rendered from a file's blocks writes each heading in a line of its own, as
    it is cleaned. Fails when the heading line of such a text, the third line of a text
    read by whole words, does not read `masked` in place of each word a spelling of the
    value stands in, as the path of the heading does read as a text that spells cleaned
    headings, or when the text is not counted once."""
    world = classed_world(
        monkeypatch,
        [Declaration("a", "customer", "customer_id", facet_origin("plans", "customer"))],
    )
    item = ("a", "doc://made-up/one")
    world.value(item[1], stored, ns="a")
    title = _path_of(heading).removeprefix("Plans > ")
    text = f"# Plans\n\n## {title}\n\nThe plan is the annual one."

    (m,) = await field_masking.masked_texts("org-a", [(item, text)], "fetch")

    assert m.text == f"# Plans\n\n## {cleaned}\n\nThe plan is the annual one."
    assert world.counted == [("customer_id", "fetch", 1)]


def test_a_cleaned_text_cut_at_a_side_masks_the_part_of_a_spelling_inside_a_word() -> None:
    """Fails when a text that spells cleaned headings and is cut at a side does not read
    `masked` in place of the word that holds the part of a spelling it begins or ends
    with there, or when a text that spells none does at a part inside a word; when a
    heading line that begins a text cut at its start, or ends one cut at its end, does
    not read so at the part it begins or ends with; or when one reads so in a text that
    is not cut, or at a side where the line does not begin or end the text."""
    terms = _terms("ACME Corp")
    at_end, at_start = "Plans > xACME Co", "me CorpTM renewal"

    assert terms.mask(at_end, cut=Cut.END, cleaned=True).text == f"Plans > {MASKED}"
    assert terms.mask(at_start, cut=Cut.START, cleaned=True).text == f"{MASKED} renewal"
    assert terms.mask(at_end, cut=Cut.END).text == at_end
    assert terms.mask(at_start, cut=Cut.START).text == at_start
    last_line, first_line = "# Plans\n\n## RenewalACME Co", "## xACME Co\n\nThe plan."
    assert terms.mask(last_line, cut=Cut.END).text == f"# Plans\n\n## {MASKED}"
    assert terms.mask(last_line).text == last_line
    assert terms.mask(first_line, cut=Cut.END).text == first_line
    assert _terms("ACME # 70").mask("# 70s renewal", cut=Cut.START).text == f"{MASKED} renewal"
    assert _terms("ACME # 70").mask("# 70s renewal").text == "# 70s renewal"
    second_line = "The plan.\n\n# 70s renewal"
    assert _terms("ACME # 70").mask(second_line, cut=Cut.START).text == second_line


def test_a_spelling_widened_over_the_word_it_stands_in_keeps_its_class() -> None:
    """Fails when a text that spells cleaned headings and holds a value of each of two
    classes, each inside a longer word of its own, is not counted under both classes;
    when a range of a heading line of a text read by whole words is not placed in the
    text or loses its class; when a spelling such a line holds on whole words is two
    ranges; or when the line after a heading line is not read by whole words."""
    terms = Terms.of([("customer_id", "ACME Corp"), ("contact", "low")])

    m = terms.mask("Plans > Overflow of ACME Corporation", cleaned=True)

    assert (m.text, m.classes) == (f"Plans > {MASKED} of {MASKED}", {"contact", "customer_id"})

    m = terms.mask("Plans > lowland of reACME Corp", cleaned=True)

    assert (m.text, m.classes) == (f"Plans > {MASKED} of {MASKED}", {"contact", "customer_id"})

    m = terms.mask("Call ACME Corp.\n\n# Overflow")

    assert (m.text, m.cuts) == (f"Call {MASKED}.\n\n# {MASKED}", ((5, 14), (19, 27)))
    assert m.classes == {"contact", "customer_id"}
    assert terms.mask("## ACME Corp renewal").cuts == ((3, 12),)
    assert (
        terms.mask("# Overflow\nbelow the ACME Corporation line").text
        == f"# {MASKED}\nbelow the ACME Corporation line"
    )


# A line of a text read by whole words, and the line as it reads under ACME Corp: a
# heading line reads masked in place of the word the spelling stands in, and any other
# line (None) is read by whole words.
_LINES = [
    pytest.param("# ACME CorpTM", "# masked", id="one #"),
    pytest.param("###### ACME CorpTM", "###### masked", id="six #"),
    pytest.param("#\tACME CorpTM", "#\tmasked", id="a tab after the run"),
    pytest.param("   #### ACME CorpTM", "   #### masked", id="three blanks before"),
    pytest.param("    ##### ACME CorpTM", "    ##### masked", id="four blanks before"),
    pytest.param("\t## ACME CorpTM", "\t## masked", id="a tab before"),
    pytest.param("> ## ACME CorpTM", "> ## masked", id="a quote mark before"),
    pytest.param(">> # ACME CorpTM", ">> # masked", id="two quote marks before"),
    pytest.param("#ACME CorpTM", None, id="no blank after the run"),
    pytest.param("#\nACME CorpTM", None, id="a line feed after the run"),
    pytest.param("####### ACME CorpTM", None, id="seven #"),
    pytest.param("Plans ## ACME CorpTM", None, id="the run inside the line"),
    pytest.param("ACME CorpTM\n=====", None, id="underlined"),
    pytest.param("<h2>ACME CorpTM</h2>", None, id="heading tag"),
]


@pytest.mark.parametrize(("line", "masked"), _LINES)
def test_a_heading_line_begins_with_one_to_six_hashes_and_a_blank_or_a_tab(
    line: str, masked: str | None
) -> None:
    """Fails when a line that begins, after any blanks, tabs and `>`, with one to six
    `#` and a blank or a tab does not read `masked` in place of the word a spelling
    stands in; or when a line with no blank or tab after the run, with a run of seven,
    with the run after other characters, or with no run reads `masked` there."""
    m = _terms("ACME Corp").mask(line)

    assert m.text == (masked or line)
    assert m.classes == ({"customer_id"} if masked else set())


# How a line of a text starts, with whether that makes it a heading line, and how it goes
# on: a value with letters written after it, before it, on both sides and on neither, and
# two values, each inside a longer word.
_LINE_STARTS = [
    ("# ", True),
    ("## ", True),
    ("### ", True),
    ("#### ", True),
    ("##### ", True),
    ("###### ", True),
    ("#\t", True),
    ("   ## ", True),
    ("> ## ", True),
    (">> # ", True),
    ("#", False),
    ("####### ", False),
    ("Plans ## ", False),
]
_LINE_ENDS = [
    "ACME CorpTM",
    "reACME Corp",
    "reACME CorpTM",
    "ACME Corp",
    "Overflow of ACME CorpTM",
]


def _joined(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """`ranges` in text order, those that share a character as one."""
    out: list[tuple[int, int]] = []
    for start, stop in sorted(ranges):
        if out and start < out[-1][1]:
            out[-1] = (out[-1][0], max(stop, out[-1][1]))
        else:
            out.append((start, stop))
    return out


def test_a_text_reads_as_its_whole_words_and_as_each_heading_line_of_it_read_alone() -> None:
    """Fails when a text of heading lines and other lines, in any order and with an empty
    line between some, is not replaced at the ranges it holds read by whole words and at
    those each heading line of it holds read alone as a text that spells cleaned
    headings: when a range of a line that is no heading line is kept, when a range of a
    heading line is dropped, or when a range is placed at another offset."""
    terms = Terms.of([("customer_id", "ACME Corp"), ("contact", "low")])
    lines = [(start + end, heading) for start, heading in _LINE_STARTS for end in _LINE_ENDS]
    walk = random.Random(0)
    for _ in range(300):
        text, expected = "", []
        for line, heading in walk.choices(lines, k=walk.randint(1, 8)):
            if text:
                text += walk.choice(("\n", "\n\n"))
            if heading:
                alone = terms.replaced(line, cleaned=True)
                expected += [(len(text) + a, len(text) + b) for a, b, _ in alone]
            text += line
        # With each `#` written as `+` the text holds no heading line.
        expected += [(a, b) for a, b, _ in terms.replaced(text.replace("#", "+"))]

        assert [(a, b) for a, b, _ in terms.replaced(text)] == _joined(expected), text


def test_a_heading_line_of_a_text_is_read_with_the_spellings_the_whole_text_holds() -> None:
    """Fails when a heading line of a text is not read with the spellings the whole text
    holds, in any case."""
    m = _terms("ACME Corps").mask("# ACME CORP\u017fTM\nCall ACME Corps now")

    assert m.text == f"# {MASKED}\nCall {MASKED} now"


_SIGN_WORD = f"{_L1}{_SIGN}{_L2}"
# A value, a text, whether the text spells cleaned headings, its cut side, and its reading.
_WRITTEN_WORDS = [
    # A text that spells cleaned headings: an accent, a vowel sign on each side, a virama,
    # letters past a mark, a mark typed on a blank.
    ("low", "Plans > Re\u0301flow", True, Cut.NONE, "Plans > masked"),
    (_L1, f"Plans > {_SIGN_WORD}", True, Cut.NONE, "Plans > masked"),
    (_L2, f"Plans > {_SIGN_WORD}", True, Cut.NONE, "Plans > masked"),
    (_L1, f"Plans > {_L1}{_VIRAMA}{_L2} now", True, Cut.NONE, "Plans > masked now"),
    ("ACME Corp", "Plans > ACME Corp\u0301TM renewal", True, Cut.NONE, "Plans > masked renewal"),
    ("ACME-7", "a \u0301ACME-7", True, Cut.NONE, "a masked"),
    # A text read by whole words: the same, a mark that is the spelling's own first or
    # last character, a second word that stays, and a letter after the value.
    ("ACME Corp", "Renewal of ACME Corp\u0301 now", False, Cut.NONE, "Renewal of masked now"),
    ("flow", "The Re\u0301flow plan", False, Cut.NONE, "The masked plan"),
    ("Socie", "Socie\u0301te\u0301 Corp", False, Cut.NONE, "masked Corp"),
    (_L1, f"{_SIGN_WORD} {_NEXT}", False, Cut.NONE, f"masked {_NEXT}"),
    (_L2, f"{_SIGN_WORD} {_NEXT}", False, Cut.NONE, f"masked {_NEXT}"),
    ("ACME-7", "a \u0301ACME-7", False, Cut.NONE, "a masked"),
    ("ACME Core\u0301", "ACME Core\u0301s", False, Cut.NONE, "masked"),
    ("\u0301te Corp", "Socie\u0301te Corp now", False, Cut.NONE, "masked now"),
    (_L1, f"{_L1} {_NEXT}", False, Cut.NONE, f"masked {_NEXT}"),
    (_L1, f"{_L1}{_L2} {_NEXT}", False, Cut.NONE, f"{_L1}{_L2} {_NEXT}"),
    # The part of a value on a cut side, in each read.
    ("ACME Corp", "Re\u0301ACME Co", False, Cut.END, "masked"),
    ("ACME Corp", "Plans > Re\u0301xACME Co", True, Cut.END, "Plans > masked"),
    ("ACME Corp", "ME Corp\u0301x renewal", False, Cut.START, "masked renewal"),
    ("ACME Corp", "ME Corpx\u0301y renewal", True, Cut.START, "masked renewal"),
    # A character drawn as nothing that is written between the letters of a word: a soft
    # hyphen on each side in each read, at the end of a word and after a sign, on each cut
    # side in each read; a joiner, a non-joiner, a grapheme joiner, a Mongolian selector
    # and the vowel separator.
    (
        "ACME Corp",
        "Renewal of ACME Corp\u00adoration now",
        False,
        Cut.NONE,
        "Renewal of masked now",
    ),
    ("flow", "The Re\u00adflow plan", False, Cut.NONE, "The masked plan"),
    ("ACME Corp", "Plans > ACME Corp\u00adTM renewal", True, Cut.NONE, "Plans > masked renewal"),
    ("low", "Plans > Re\u00adflow", True, Cut.NONE, "Plans > masked"),
    ("ACME Corp", "Renewal of ACME Corp\u00ad now", False, Cut.NONE, "Renewal of masked now"),
    ("ACME-7", "\u26a0\u00adACME-7 down", False, Cut.NONE, "\u26a0masked down"),
    ("ACME Corp", "Re\u00adACME Co", False, Cut.END, "masked"),
    ("ACME Corp", "Plans > Re\u00adxACME Co", True, Cut.END, "Plans > masked"),
    ("ACME Corp", "ME Corp\u00adx renewal", False, Cut.START, "masked renewal"),
    ("ACME Corp", "ME Corpx\u00ady renewal", True, Cut.START, "masked renewal"),
    ("ACME-7", "x\u200dACME-7 down", False, Cut.NONE, "masked down"),
    ("ACME-7", "x\u200dACME-7 down", True, Cut.NONE, "masked down"),
    (_L1, f"{_L1}\u200c{_L2} {_NEXT}", False, Cut.NONE, f"masked {_NEXT}"),
    (_L2, f"{_L1}\u200d{_L2} {_NEXT}", False, Cut.NONE, f"masked {_NEXT}"),
    ("ACME Corp", "ACME Corp\u034foration now", False, Cut.NONE, "masked now"),
    (_M1, f"{_M1}\u180b{_M2} now", False, Cut.NONE, "masked now"),
    (_M2, f"Plans > {_M1}\u180e{_M2}", True, Cut.NONE, "Plans > masked"),
    # Two of them in a row, and one of them after a combining mark.
    (
        "ACME Corp",
        "Renewal of ACME Corp\u00ad\u200doration now",
        False,
        Cut.NONE,
        "Renewal of masked now",
    ),
    ("ACME Corp", "Renewal of ACME Corp\u0301\u00ad now", False, Cut.NONE, "Renewal of masked now"),
    # Neither a mark nor such a character: a variation selector, a keycap, a zero width
    # space, a word joiner, a directional mark, a mark of a script written without spaces,
    # a tone mark written on an ideograph, an ideograph.
    ("ACME-7", "\u26a0\ufe0fACME-7 down", False, Cut.NONE, "\u26a0\ufe0fmasked down"),
    ("ACME-7", "\u26a0\ufe0fACME-7 down", True, Cut.NONE, "\u26a0\ufe0fmasked down"),
    ("ACME-7", "1\ufe0f\u20e3ACME-7 down", True, Cut.NONE, "1\ufe0f\u20e3masked down"),
    ("ACME-7", "x\u200bACME-7 down", False, Cut.NONE, "x\u200bmasked down"),
    ("ACME-7", "x\u2060ACME-7 down", True, Cut.NONE, "x\u2060masked down"),
    ("ACME-7", "x\u200eACME-7 down", False, Cut.NONE, "x\u200emasked down"),
    ("ACME-7", "x\ufe0fACME-7 down", True, Cut.NONE, "x\ufe0fmasked down"),
    ("ACME-7", "\u0e01\u0e34ACME-7", True, Cut.NONE, "\u0e01\u0e34masked"),
    ("ACME-7", "\u67b6\u302aACME-7", True, Cut.NONE, "\u67b6\u302amasked"),
    ("ACME-7", "\u67b6ACME-7", True, Cut.NONE, "\u67b6masked"),
    # A mark or such a character beside an end of a spelling that is a sign.
    ("ACME-", "ACME-\u0301kg now", False, Cut.NONE, "masked\u0301kg now"),
    ("ACME-", "Plans > ACME-\u0301kg now", True, Cut.NONE, "Plans > masked\u0301kg now"),
    ("-70 plan", "ACME\u0301-70 plan", False, Cut.NONE, "ACME\u0301masked"),
    ("ACME-", "ACME-\u00adkg now", False, Cut.NONE, "masked\u00adkg now"),
]


@pytest.mark.parametrize(("value", "text", "cleaned", "cut", "expected"), _WRITTEN_WORDS)
def test_a_range_is_widened_over_the_word_as_written(
    value: str, text: str, cleaned: bool, cut: Cut, expected: str
) -> None:
    """Fails when a range replaced ends inside a word as written, in a text read by whole
    words or as one that spells cleaned headings, whole or on a cut side, at a combining
    mark or at a character drawn as nothing that is written between the letters of a
    word; or when a variation selector, a keycap, a zero width space, a word joiner, a
    directional mark, a mark of a script written without spaces or an ideograph beside a
    spelling, or a mark or such a character beside an end of a spelling that is a sign,
    reads `masked` with it."""
    m = _terms(value).mask(text, cut=cut, cleaned=cleaned)

    assert m.text == expected
    assert m.classes == ({"customer_id"} if MASKED in expected else set())


@pytest.mark.parametrize("cleaned", [False, True], ids=["by whole words", "cleaned"])
@pytest.mark.parametrize(
    "between", [_SIGN, "\u00ad", "\u200c"], ids=["a vowel sign", "a soft hyphen", "a non-joiner"]
)
def test_two_values_in_one_written_word_are_one_range_counted_under_the_first(
    cleaned: bool, between: str
) -> None:
    """Fails when two values of two classes written in one word around a combining mark
    or a character drawn as nothing that is written between the letters of a word are
    not one range, or the range is not counted under the class of the first alone."""
    terms = Terms.of([("customer_id", _L1), ("contact", _L2)])

    m = terms.mask(f"Plans > {_L1}{between}{_L2}", cleaned=cleaned)

    assert (m.text, m.cuts, m.classes) == (f"Plans > {MASKED}", ((8, 15),), {"customer_id"})


class _CountedEdge:
    """A test of a place of `server.core.word_edges`, counting the places it is asked
    about."""

    def __init__(self, pattern: re.Pattern[str] = word_edges.INSIDE_A_WORD) -> None:
        self.asked = 0
        self._pattern = pattern

    def match(self, text: str, at: int) -> object:
        self.asked += 1
        return self._pattern.match(text, at)


def test_a_word_that_holds_a_spelling_many_times_is_one_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a word of a text that spells cleaned headings is widened over once for
    each occurrence of a spelling it holds: when an occurrence inside the range widened
    last adds a range, or when one that starts inside that range is widened at its
    start."""
    word = "a" * 5000
    found = Terms.of([("customer_id", "aaa")])._occurrences(word, word, cleaned=True)
    assert found == [(0, 5000, "customer_id")]
    # Each spelling starts one letter later inside the word and ends one word later.
    words = 120
    text = "a" * 400 + " b" * words
    spellings = ["a" * (words - k + 1) + " b" * k for k in range(1, words + 1)]
    edge = _CountedEdge()
    monkeypatch.setattr(field_classes, "INSIDE_A_WORD", edge)

    m = Terms.of(("customer_id", s) for s in spellings).mask(text, cleaned=True)

    assert (m.text, m.cuts) == (MASKED, ((0, len(text)),))
    assert 400 <= edge.asked < 2 * len(text)


@pytest.mark.parametrize("cleaned", [False, True], ids=["by whole words", "cleaned"])
def test_a_word_written_with_marks_that_holds_a_spelling_many_times_is_one_range(
    monkeypatch: pytest.MonkeyPatch, cleaned: bool
) -> None:
    """Fails when a word written with combining marks is widened over once for each
    occurrence of a spelling it holds, in either read."""
    text = f"x {'a\u0301' * 2500} y"
    edge = _CountedEdge(word_edges.inside_a_written_word())
    monkeypatch.setattr(field_classes, "inside_a_written_word", lambda: edge)

    m = Terms.of([("customer_id", "a\u0301a")]).mask(text, cleaned=cleaned)

    assert m.cuts == ((2, 5002),)
    assert 0 < edge.asked < 2 * len(text)


def test_a_cut_text_that_holds_no_part_of_a_spelling_asks_for_no_word_as_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a text past ASCII that is cut on both sides and holds neither a
    spelling nor the part of one on a side asks for the test of a place inside a word
    as written, which the first text to ask builds."""
    asked: list[re.Pattern[str]] = []

    def counted() -> re.Pattern[str]:
        asked.append(word_edges.inside_a_written_word())
        return asked[-1]

    monkeypatch.setattr(field_classes, "inside_a_written_word", counted)
    text = "Re\u0301sume\u0301 of the renewal call"

    m = _terms("ACME Corp").mask(text, cut=Cut.BOTH)

    assert (m.text, m.cuts) == (text, ())
    assert asked == []


def test_a_word_as_written_reads_every_combining_mark_of_the_interpreter() -> None:
    """Fails when a place between a letter and a character is inside a word as written
    for a character that is neither a word character, a combining mark nor a character
    drawn as nothing that is written between the letters of a word
    (`server.core.word_edges`), or is not for one that is, over every code point; or
    when such a character is not drawn as nothing."""
    assert all(INVISIBLE.match(chr(point)) for point in _IN_A_WORD)
    inside, word = word_edges.inside_a_written_word(), re.compile(word_edges.WORD)
    # The marks written on a Han ideograph: four tone marks and two reading marks.
    on_an_ideograph = {0x302A, 0x302B, 0x302C, 0x302D, 0x16FF0, 0x16FF1}

    def written(char: str) -> bool:
        return (
            bool(word.match(char))
            or ord(char) in _IN_A_WORD
            or (
                unicodedata.category(char) in ("Mn", "Mc")
                and not word_edges.UNSPACED.match(char)
                and ord(char) not in on_an_ideograph
                and not INVISIBLE.match(char)
            )
        )

    differs = [
        f"U+{point:04X}"
        for point in range(sys.maxunicode + 1)
        if bool(inside.match(f"a{chr(point)}", 1)) != written(chr(point))
    ]

    assert differs == []


_ONE_BRACKET = [
    pytest.param(
        "https://git.example/acme-70>",
        "## Renewal: <https://git.example/acme-70>",
        "Renewal: masked",
        "## Renewal: <masked",
        id="end of an autolink",
    ),
    pytest.param(
        "<https://git.example/acme-70",
        "## Renewal: <https://git.example/acme-70>",
        "Renewal: masked",
        "## Renewal: masked>",
        id="start of an autolink",
    ),
    pytest.param(
        "see <https://git.example/acme-70",
        "## see <https://git.example/acme-70> now",
        "masked now",
        "## masked> now",
        id="text and the start of an autolink",
    ),
    pytest.param(
        "acme-70> now",
        "## see <https://git.example/acme-70> now",
        "see https://git.example/masked",
        "## see <https://git.example/masked",
        id="the end of an autolink and text",
    ),
    pytest.param(
        "ACME Corp</b",
        "## Renewal for <b>ACME Corp</b>",
        "Renewal for masked",
        "## Renewal for <b>masked>",
        id="start of a closing tag",
    ),
    pytest.param(
        "b>ACME Corp",
        "## Renewal for <b>ACME Corp</b>",
        "Renewal for masked",
        "## Renewal for <masked</b>",
        id="end of an opening tag",
    ),
    pytest.param(
        "ACME Corp<sup",
        "## Renewal for ACME Corp<sup>TM</sup>",
        "Renewal for masked",
        "## Renewal for masked>TM</sup>",
        id="start of an opening tag",
    ),
    pytest.param(
        "ACME Corp</h2>",
        "<h2>Renewal for ACME Corp</h2>",
        "Renewal for masked",
        "<h2>Renewal for masked",
        id="closing heading tag",
    ),
    pytest.param(
        "<h2>Renewal",
        "<h2>Renewal for ACME Corp</h2>",
        "masked for ACME Corp",
        "masked for ACME Corp</h2>",
        id="opening heading tag",
    ),
    pytest.param(
        "ACME Corp<",
        "## Renewal for ACME Corp<sup>TM</sup>",
        "Renewal for masked",
        "## Renewal for maskedsup>TM</sup>",
        id="opening bracket alone",
    ),
    pytest.param(
        "b>ACME Corp</b",
        "## Renewal for <b>ACME Corp</b>",
        "Renewal for masked",
        "## Renewal for <masked>",
        id="one bracket of each tag of a pair",
    ),
    pytest.param(
        "b>Home > Plans",
        "## Renewal for <b>Home > Plans</b>",
        "Renewal for masked",
        "## Renewal for <masked</b>",
        id="end of an opening tag before a bracket of the value",
    ),
    pytest.param(
        "Home > Plans</b",
        "## Renewal for <b>Home > Plans</b>",
        "Renewal for masked",
        "## Renewal for <b>masked>",
        id="start of a closing tag after a bracket of the value",
    ),
    pytest.param(
        "*SLA < 4h",
        "## Renewal *SLA < 4h* now",
        "Renewal masked now",
        "## Renewal masked* now",
        id="start of emphasis before a bracket of the value",
    ),
    pytest.param(
        'acme">ACME Corp',
        '## Renewal for <a href="https://git.example/acme">ACME Corp</a>',
        "Renewal for masked",
        '## Renewal for <a href="https://git.example/masked</a>',
        id="end of the attributes of a tag",
    ),
    pytest.param(
        'acme">ACME Corp</a',
        '## Renewal for <a href="https://git.example/acme">ACME Corp</a>',
        "Renewal for masked",
        '## Renewal for <a href="https://git.example/masked>',
        id="end of the attributes of a tag and the start of its closing tag",
    ),
    pytest.param(
        "acme'>ACME Corp",
        "## Renewal for <a href='https://git.example/acme'>ACME Corp</a>",
        "Renewal for masked",
        "## Renewal for <a href='https://git.example/masked</a>",
        id="end of the attributes of a tag in single quotes",
    ),
    pytest.param(
        'acme-70">ACME Corp</h2>',
        '<h2 id="acme-70">ACME Corp</h2>',
        "masked",
        '<h2 id="masked',
        id="end of the attributes of a heading tag and its closing tag",
    ),
    pytest.param(
        'acme">ACME Corp</a></h2>',
        '<h2>Renewal for <a href="https://git.example/acme">ACME Corp</a></h2>',
        "Renewal for masked",
        '<h2>Renewal for <a href="https://git.example/masked',
        id="end of the attributes of a tag and the closing heading tag after its own",
    ),
]


@pytest.mark.parametrize(("stored", "heading", "cleaned", "written"), _ONE_BRACKET)
async def test_a_read_looks_for_a_value_that_holds_one_bracket_as_a_heading_is_cleaned(
    monkeypatch: pytest.MonkeyPatch, stored: str, heading: str, cleaned: str, written: str
) -> None:
    """A heading is cleaned of both brackets of a tag or an autolink. Fails when the path
    of a heading that spells a value stored with one bracket of a pair, with one of each
    tag of a pair, with one `<hN>` tag, with one end of an emphasis pair before a bracket
    of its own or from inside the attributes of a tag on, through the closing `<hN>` tag
    of its line too, read as a text that spells cleaned headings, or the heading line as
    written, read by whole words, does not read `masked` in place of the value, each
    counted once."""
    world = classed_world(
        monkeypatch,
        [Declaration("a", "customer", "customer_id", facet_origin("plans", "customer"))],
    )
    item = ("a", "doc://made-up/one")
    world.value(item[1], stored, ns="a")
    path = _path_of(heading)
    assert stored in heading and stored not in path

    (m,) = await field_masking.masked_texts("org-a", [(item, path)], "outline", cleaned=True)
    (line,) = await field_masking.masked_texts("org-a", [(item, heading)], "outline")

    assert (m.text, line.text) == (f"Plans > {cleaned}", written)
    assert world.counted == [("customer_id", "outline", 1)] * 2


@pytest.mark.parametrize(
    ("stored", "forms"),
    [
        pytest.param("SLA < 4h", ["SLA 4h"], id="less than"),
        pytest.param("Home > Plans", ["Home Plans"], id="path separator"),
        pytest.param("<5 days", ["5 days"], id="bracket first"),
        pytest.param("x -> y", ["x - y"], id="arrow"),
        pytest.param("C# guide", [], id="no bracket"),
        pytest.param("i > 0 check", ["i 0 check", "0 check"], id="tag name first"),
        pytest.param(
            "Jane Doe <jane@acme.example>", ["Jane Doe jane@acme.example"], id="both brackets"
        ),
        pytest.param("*SLA < 4h", ["SLA < 4h", "SLA 4h"], id="emphasis mark before less than"),
        pytest.param("`x -> y", ["x -> y", "x - y"], id="code mark before an arrow"),
        pytest.param("rate=5 > limit", ["rate=5 limit", "limit"], id="equals sign first"),
        pytest.param(
            "rate=5 < 9 > limit", ["rate=5 9 limit"], id="less than before the closing bracket"
        ),
        pytest.param(
            "rate=5 > limit > cap",
            ["rate=5 limit cap", "limit > cap", "limit cap"],
            id="two closing brackets",
        ),
        pytest.param(
            "rate=5 > <h2>limit",
            ["rate=5 h2limit", "<h2>limit", "h2limit", "limit"],
            id="opening heading tag after the attributes",
        ),
        pytest.param(
            "Home > Plans</h2>",
            ["Home Plans/h2", "Home > Plans", "Home Plans"],
            id="closing heading tag after a bracket of the value",
        ),
    ],
)
def test_a_bracket_a_value_holds_as_written_adds_only_the_forms_the_cleaner_reads(
    stored: str, forms: list[str]
) -> None:
    """Fails when a value that holds a bracket no heading is cleaned of gains a form
    with a bracket put before or after it that the cleaner does not read, or the text
    after its `>`, with or without the heading tag it ends with, where neither `=` nor
    a quote nor the name of an inline tag stands before that; or loses the form without
    its brackets, the form that keeps them without the one emphasis or code mark before
    them, or the text after its `>` where `=` stands before that, as it stands and
    without the heading tag it begins with."""
    assert list(field_masking._forms([stored])) == forms


@pytest.mark.parametrize(
    ("stored", "forms"),
    [
        pytest.param("**ACME** Corp", ["ACME Corp"], id="emphasis"),
        pytest.param("`ACME` Corp", ["ACME Corp"], id="code span"),
        pytest.param("<b>ACME</b> Corp", ["ACME Corp"], id="paired tag"),
        pytest.param("ACME <br> Corp", ["ACME Corp"], id="lone tag"),
        pytest.param("ACME\x00 Corp", ["ACME Corp"], id="NUL"),
        pytest.param("*ACME Corp* {#acme}", ["ACME Corp"], id="heading id"),
        pytest.param("## *ACME* Corp ##", ["## ACME Corp", "ACME Corp"], id="ATX line"),
        pytest.param("ACME Corp<sup", ["ACME Corpsup", "ACME Corp"], id="start of a tag"),
        pytest.param("b>ACME Corp", ["bACME Corp", "ACME Corp"], id="end of a tag"),
        pytest.param(
            "b>**ACME** Corp",
            ["b>ACME Corp", "bACME Corp", "ACME Corp"],
            id="end of a tag before emphasis",
        ),
        pytest.param(
            "**ACME** Corp</b",
            ["ACME Corp</b", "ACME Corp/b", "ACME Corp"],
            id="emphasis before the start of a tag",
        ),
    ],
)
def test_markup_a_value_holds_adds_no_form_with_a_bracket_the_cleaner_leaves(
    stored: str, forms: list[str]
) -> None:
    """A bracket is put before or after a spelling to read one the spelling leaves open.
    Fails when a value whose spelling is cleaned of other markup, or of the one bracket
    it holds, gains a form that keeps a bracket put there, or loses a form the cleaner
    reads."""
    assert list(field_masking._forms([stored])) == forms


def test_a_spelling_that_holds_no_bracket_is_cleaned_once_for_each_heading_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the forms of a spelling that holds markup and neither `<` nor `>` clean
    it with a bracket put beside it: it leaves no bracket open, so each of its heading
    texts is cleaned once; when a spelling that holds a bracket is no longer cleaned with
    one put before it, after it and both; when the text after the attributes of a tag a
    spelling begins inside, which holds no bracket, is not cleaned once more; or when the
    text after those attributes that ends with a closing `<hN>` tag is not also cleaned
    without it, or a spelling is cleaned in more than four heading texts."""
    clean_title = field_masking._clean_title
    cleaned: list[str] = []

    def counted(text: str) -> str:
        cleaned.append(text)
        return clean_title(text)

    monkeypatch.setattr(field_masking, "_clean_title", counted)

    assert list(field_masking._forms(["ACME#70", "C# guide", "## *ACME* Corp ##"])) == [
        "## ACME Corp",
        "ACME Corp",
    ]
    assert cleaned == ["ACME#70", "C# guide", "## *ACME* Corp", "*ACME* Corp"]
    cleaned.clear()
    assert list(field_masking._forms(["b>ACME Corp"])) == ["bACME Corp", "ACME Corp"]
    assert len(cleaned) == 8
    cleaned.clear()
    assert list(field_masking._forms(['acme">ACME Corp'])) == ['acme"ACME Corp', "ACME Corp"]
    assert (len(cleaned), cleaned[-1]) == (9, "ACME Corp")
    cleaned.clear()
    assert list(field_masking._forms(['a="1">b>c</h2>'])) == [
        'a="1"bc/h2',
        'a="1">b>c',
        'a="1"bc',
        "b>c</h2>",
        "bc/h2",
        "c</h2>",
        "c/h2",
        "b>c",
    ]
    assert len(cleaned) == 32


def test_a_text_is_read_once_and_once_more_for_all_the_heading_lines_it_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a text with no `#` is read more than once; when a text with a `#` is
    not read once by whole words and once more as a text that spells cleaned headings,
    however many heading lines it holds; or when a text that spells cleaned headings
    reads its heading lines again."""
    occurrences = Terms._occurrences
    reads: list[bool] = []

    def counted(
        terms: Terms, text: str, lowered: str, *, cleaned: bool = False
    ) -> list[tuple[int, int, str]]:
        reads.append(cleaned)
        return occurrences(terms, text, lowered, cleaned=cleaned)

    monkeypatch.setattr(Terms, "_occurrences", counted)
    terms = _terms("ACME Corp")
    lines = [f"## Part {n}" if n % 10 == 0 else f"Line {n} of the plan." for n in range(200)]
    text = "\n".join(lines)

    terms.mask("The plan is the annual one.\nCall ACME Corp.")

    assert reads == [False]
    reads.clear()
    terms.mask(text)
    assert reads == [False, True]
    reads.clear()
    terms.mask(text, cleaned=True)
    assert reads == [True]


def test_a_spelling_that_holds_a_character_that_renders_as_nothing_adds_its_escaped_form() -> None:
    """A line of the file hook writes a character that renders as nothing as `⟨U+XXXX⟩`
    before a mask reads it. Fails when the forms of a spelling that holds such a
    character lack the spelling so written, when only the stored spelling is so written
    and no other form of it, or when a spelling that holds no such character gains a
    form."""
    assert list(field_masking._forms(["validate\u200cToken"])) == ["validate⟨U+200C⟩Token"]
    assert list(field_masking._forms(["ACME  Co\u200crp   east"])) == [
        "ACME  Co⟨U+200C⟩rp   east",
        "ACME Co\u200crp east",
        "ACME Co⟨U+200C⟩rp east",
    ]
    # U+00E9 composed, U+0065 U+0301 decomposed, each beside a zero width space.
    assert list(field_masking._forms(["caf\u00e9\u200bbar"])) == [
        "caf\u00e9⟨U+200B⟩bar",
        "cafe\u0301\u200bbar",
        "cafe\u0301⟨U+200B⟩bar",
    ]
    assert list(field_masking._forms(["ACME Corp", "validateToken"])) == []


async def test_a_passage_masked_whole_is_counted_under_the_classes_its_masks_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a passage that does not read as its stored words do once masked, and so
    reads `masked` whole, is counted under a class of the item none of its masks found,
    or more than once."""
    world = classed_world(
        monkeypatch,
        [
            Declaration("a", "customer", "customer_id", facet_origin("plans", "customer")),
            Declaration("a", "region", "contact", facet_origin("plans", "region")),
        ],
    )
    item = ("a", "doc://made-up/one")
    world.value(item[1], "ACME-70", ns="a")
    world.value(item[1], "North Region", ns="a", field="region")
    # The passage begins with two characters of the value, fewer than a cut side masks.
    text, source = "70 words the plan", "ACME-70 words the plan"

    (m,) = await field_masking.masked_texts(
        "org-a", [(item, text)], "corrections", cut_from=[[(0, len(text), source)]]
    )

    assert m == MaskedText(MASKED, ((0, len(text)),), frozenset({"customer_id"}))
    assert world.counted == [("customer_id", "corrections", 1)]


async def test_a_text_that_holds_a_compared_form_longer_than_the_scan_bound_reads_masked_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A facet value is shorter than SCANNED_SPELLING_CHARS_MAX and its compared form can
    be longer. Fails when a text of the item that holds such a form does not read `masked`
    whole, one range counted once."""
    world = classed_world(
        monkeypatch,
        [Declaration("a", "customer", "customer_id", facet_origin("plans", "customer"))],
    )
    item = ("a", "doc://made-up/one")
    # The compared form holds six characters for each one of the value.
    value = "\u3316" * VALUE_CHARS_MAX
    form = compared_text(value)
    assert len(value) < SCANNED_SPELLING_CHARS_MAX < len(form)
    world.value(item[1], value, ns="a")
    text = f"The plan of {form} is the annual one"

    (m,) = await field_masking.masked_texts("org-a", [(item, text)], "search")

    assert m == MaskedText(MASKED, ((0, len(text)),), frozenset({"customer_id"}))
    assert world.counted == [("customer_id", "search", 1)]


@pytest.mark.parametrize(
    "order", [pytest.param(1, id="the form first"), pytest.param(-1, id="the stored value first")]
)
async def test_a_text_is_counted_under_the_class_of_the_value_it_holds_as_stored(
    monkeypatch: pytest.MonkeyPatch, order: int
) -> None:
    """Fails when a text that holds a value of an item as stored is counted under the
    class of another value of the item, a form of which is the same text, whichever of
    the two values the read answers first."""
    world = classed_world(
        monkeypatch,
        [
            Declaration("a", "customer", "customer_id", facet_origin("plans", "customer")),
            Declaration("a", "region", "contact", facet_origin("plans", "region")),
        ],
    )
    item = ("a", "doc://made-up/one")
    rows = [("region", "ACME\u00a0Corp"), ("customer", "ACME Corp")]
    assert " ".join(rows[0][1].split()) == rows[1][1]
    for name, value in rows[::order]:
        world.value(item[1], value, ns="a", field=name)

    (m,) = await field_masking.masked_texts("org-a", [(item, "ACME Corp called")], "search")

    assert (m.text, m.classes) == (f"{MASKED} called", {"customer_id"})
    assert world.counted == [("customer_id", "search", 1)]


def test_a_value_inside_a_longer_one_adds_no_range_and_no_class() -> None:
    terms = Terms.of([("contact", "NEW-ACME-7"), ("customer_id", "ACME-7")])
    m = terms.mask("about NEW-ACME-7")
    assert (m.text, m.cuts, m.classes) == (f"about {MASKED}", ((6, 16),), {"contact"})


def test_two_values_that_touch_stay_two_ranges() -> None:
    terms = Terms.of([("customer_id", "ACME-"), ("contact", "-NORTH")])
    m = terms.mask("about ACME--NORTH")
    assert (m.text, m.cuts) == (f"about {MASKED}{MASKED}", ((6, 11), (11, 17)))
    assert m.classes == _BOTH


def test_a_part_on_a_cut_side_inside_a_value_adds_no_class() -> None:
    terms = Terms.of([("customer_id", "ACME North"), ("contact", "North Region")])
    m = terms.mask("North Region is", cut=Cut.BOTH)
    assert (m.text, m.cuts, m.classes) == (f"{MASKED} is", ((0, 12),), {"contact"})


def test_an_occurrence_and_a_part_of_one_extent_count_the_occurrence() -> None:
    terms = Terms.of([("customer_id", "ACME North"), ("contact", "North")])
    m = terms.mask("North is", cut=Cut.START)
    assert (m.text, m.cuts, m.classes) == (f"{MASKED} is", ((0, 5),), {"contact"})

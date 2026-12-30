"""The pure parts of field classes: what a caller holds, which names a read hides, the
declarations of an org and the masking of served text, with one read of an item whose
hidden values overlap in a text."""

from __future__ import annotations

from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path

import pytest
from hypothesis import assume, example, given
from hypothesis import settings as generated
from hypothesis import strategies as st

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
from server.knowledge.app import field_masking
from server.knowledge.domain.citations import compared_text
from server.knowledge.domain.facets import VALUE_CHARS_MAX
from server.knowledge.domain.section_split import detect_sections
from server.settings import settings
from tests.unit._field_class_world import classed_world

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
_PIECE = st.text("abA7- ", min_size=1, max_size=3)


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
    return char.isalnum() or char == "_"


def _whole_words(value: str, text: str) -> Iterator[tuple[int, int]]:
    """The range of each whole-word occurrence of `value` in `text`, in any case, those
    that overlap one another too: found by `str.find`, apart from the mask's pattern."""
    lowered, v = text.lower(), value.lower()
    start = lowered.find(v)
    while start != -1:
        stop = start + len(v)
        before = start > 0 and _is_word(text[start - 1])
        after = stop < len(text) and _is_word(text[stop])
        if not (before or after):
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

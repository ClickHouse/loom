"""The first sentence of a description, its cut to a length, and the stops that end a
sentence, as the generators, the worker registry and the server's own cuts use them."""

from __future__ import annotations

import pytest

from server.core.sentence_cut import first_sentence, shorten, stops


@pytest.mark.parametrize(
    ("text", "first"),
    [
        ("Turns it on. Read the guide.", "Turns it on."),
        ("Sets a label (e.g. `iso:x`). Every process sets one.", "Sets a label (e.g. `iso:x`)."),
        ("E.g. `ci` or `iso`. Every process sets one.", "E.g. `ci` or `iso`."),
        ("Reads one value, i.e. `x`. Then more.", "Reads one value, i.e. `x`."),
        ("Rows, keys, etc. Writes stay grant-driven.", "Rows, keys, etc."),
    ],
)
def test_first_sentence_skips_e_g_and_i_e_but_may_end_at_etc(text, first) -> None:
    assert first_sentence(text) == first


def test_first_sentence_is_cut_at_200_characters_unless_told_another_length() -> None:
    """Fails when the cut every caller without a length shares (the worker registry, the
    reference pages) keeps half a code span, a full stop before the "…" or an "e.g." that
    introduces nothing."""
    lead = "Sweeps " + "row " * 44 + "under"
    assert first_sentence(lead + " (`reason: too_many_rows`) and stops") == lead + "…"
    rows = "Sweeps " + "row " * 46
    cases = [
        (rows + "row row. the oldest first, and stops", rows + "row row…"),
        (rows + "row e.g. the oldest first, and stops", rows + "row…"),
        (rows + "of (e.g. the oldest first) and stops", rows + "of…"),
    ]
    for doc, cut in cases:
        assert doc[198] == "."  # the last character the cut can keep
        assert first_sentence(doc) == cut
    whole = rows + "of (e.g. the oldest first) and stops"
    assert first_sentence(whole, 240) == whole


@pytest.mark.parametrize(
    ("text", "limit", "cut"),
    [
        ("one two three", 20, "one two three"),  # it fits
        ("one two three", 10, "one two…"),  # the slice ends inside "three"
        ("one two three four", 14, "one two three…"),  # the slice ends on a whole word
        ("one two three, four", 14, "one two three…"),  # a word that ends at a comma fits
        ("one two three four", 13, "one two…"),  # a word that ends at the limit has no room
        ("one two three. four", 14, "one two…"),  # a full stop after a word does not end it
        ("one two. three four", 9, "one two…"),  # a full stop before the cut goes with it
        ("one two. three four", 11, "one two…"),  # also when the slice ends in the next word
        ("a store, e.g. Redis or other", 14, "a store…"),  # "e.g." goes with what it introduced
        ("a store, i.e. Redis or other", 14, "a store…"),  # and so does "i.e."
        ("a store (e.g. Redis) or other", 15, "a store…"),  # with the bracket it opens in
        ("a store [e.g. Redis] or other", 15, "a store…"),  # a square one too
        ("E.g. one two three", 6, "…"),  # at the start of the text it leaves nothing
        ("the mie.g. one two", 11, "the mie.g…"),  # a word that ends in the letters stays
        ("one two three.", 14, "one two three."),  # a text that fits keeps its full stop
        ("abcdefghij", 5, "abcd…"),  # a first word longer than the limit is cut
        ("abcdefghij klm", 10, "abcdefghi…"),  # so is a first word that ends at the limit
        ("one two/ three", 10, "one two…"),  # a trailing slash goes with the cut
        ("one two( three four", 13, "one two…"),  # so does a bracket that opens there
        ("see the `alpha beta` flag", 18, "see the…"),  # the slice ends inside a code span
        ("limit (`reason: too_many`) reached", 20, "limit…"),  # the span's bracket goes too
        ("see two. `alpha beta` flag", 18, "see two…"),  # and a full stop before the span
        ("sets it (e.g. `iso:x one`) here", 22, "sets it…"),  # and an "e.g." before it
        ("set `alpha` and more words", 12, "set `alpha`…"),  # a closed span stays
        ("set `alpha` or `beta gamma` here", 24, "set `alpha` or…"),  # the first span stays
        ("`abcdefghij klm` more", 14, "…"),  # a span longer than the limit leaves nothing
        ("an `odd one out and more", 12, "an `odd one…"),  # unpaired in the text: kept as is
    ],
)
def test_shorten_keeps_whole_words_from_the_start(text, limit, cut) -> None:
    assert shorten(text, limit) == cut


@pytest.mark.parametrize(
    ("text", "ends"),
    [
        ("Turns it on. Read it. Then stop.", ["Turns it on.", "Turns it on. Read it."]),
        ("Sets a label (e.g. `iso:x`). More.", ["Sets a label (e.g. `iso:x`)."]),
        ("E.g. `ci`. I.e. this. More.", ["E.g. `ci`.", "E.g. `ci`. I.e. this."]),
        ("Reads one value, i.e. `x`", []),  # the stop of "i.e." ends no sentence
        ("Rows, keys, etc. Writes stay.", ["Rows, keys, etc."]),  # the stop of "etc." may
        ("Reads v1.2 of the row.", []),  # no space follows either stop
        # The last dot of "..." ends no sentence.
        ("Allows ALTER ... UPDATE on a replica. More.", ["Allows ALTER ... UPDATE on a replica."]),
        # A stop inside a code span ends no sentence.
        ("Reads `first. second` of it. More.", ["Reads `first. second` of it."]),
        # Backticks that do not pair make no span.
        ("Reads `first. second of it. More.", ["Reads `first.", "Reads `first. second of it."]),
    ],
)
def test_stops_are_the_full_stops_that_end_a_sentence_another_follows(text, ends) -> None:
    """Fails when the stop of "e.g." or "i.e." ends a sentence, or the last dot of "...",
    or a stop inside a token, inside a code span or at the end of the text does: `ends` is
    the text up to each stop found."""
    assert [text[: i + 1] for i in stops(text)] == ends

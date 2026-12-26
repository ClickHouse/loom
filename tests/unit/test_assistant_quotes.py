"""A quote is compared with the text a read returned in a folded form: markup, runs of
whitespace and case do not decide whether the text holds it. A quote verifies only within
its folded length bounds, against the text fields of one result node or the rows of one
live call."""

from __future__ import annotations

import pytest

from server.assistant.domain.quotes import (
    QUOTE_MAX_CHARS,
    QUOTE_MIN_CHARS,
    call_text,
    quote_fits,
    read_text,
)
from server.core.quotes import fold, quote_in


def test_fold_removes_markup_keeps_a_link_label_collapses_whitespace_and_casefolds() -> None:
    text = (
        "**Refunds** take <b>five</b>\n\n business days; see [the policy](https://example.com/p)."
    )
    assert fold(text) == "refunds take five business days; see the policy."


def test_fold_reads_compatibility_forms_as_their_plain_letters() -> None:
    assert fold("ﬁnal  SALE") == "final sale"


@pytest.mark.parametrize("quote", ["", "   ", "**", "<b></b>"])
def test_an_empty_quote_is_in_no_text(quote: str) -> None:
    assert not quote_in(quote, "Refunds take five business days.")


@pytest.mark.parametrize(
    "quote",
    [
        "refunds take five business days",
        "Refunds   take\nfive Business days",
        "REFUNDS TAKE **five** business days",
    ],
)
def test_a_quote_that_differs_only_in_whitespace_case_or_markup_is_in(quote: str) -> None:
    assert quote_in(quote, "Policy:\n\nRefunds take five\tbusiness days.")


def test_a_quote_with_a_changed_word_is_not_in() -> None:
    assert not quote_in("Refunds take six business days", "Refunds take five business days.")


def test_a_quote_fits_by_its_folded_length() -> None:
    assert (QUOTE_MIN_CHARS, QUOTE_MAX_CHARS) == (20, 600)
    assert quote_fits("a" * 20) and quote_fits("a" * 600)
    assert not quote_fits("a" * 19) and not quote_fits("a" * 601)
    # Markup and runs of whitespace do not count.
    assert not quote_fits("**" + "a" * 18 + "**   ")


def test_read_text_joins_a_nodes_text_fields_and_its_memory_value() -> None:
    node = {
        "content": "Refunds take five business days.",
        "snippet": "Refunds take five",
        "source_uri": "guides/refunds.md",
        "line": 4,
    }
    assert read_text(node) == "Refunds take five business days.\nRefunds take five"
    assert read_text({"value": "a plain value"}) == "a plain value"
    assert read_text({"value": {"b": 1, "a": "naïve"}}) == '{"a": "naïve", "b": 1}'
    assert read_text({"value": None, "title": "no text"}) == "null"
    assert read_text({"source_uri": "guides/refunds.md"}) == ""


def test_call_text_joins_each_rows_cells_by_a_space_and_rows_by_newlines() -> None:
    call = {"rows": [{"ticket": "T-1", "open": True}, {"ticket": "T-2", "open": False}]}
    assert call_text(call) == "T-1 True\nT-2 False"
    assert call_text({"rows": "not rows"}) == "" and call_text({}) == ""

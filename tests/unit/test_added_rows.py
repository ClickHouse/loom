"""The rows a person erasure's requester adds from the identifier search, judged by pure
rules (`server.erasure.domain.added_rows`): which lines of a row's current text write one
of the person's forms, in which case, the label a row gets, and the fixed words of each
label and of each outcome a receipt shows."""

from __future__ import annotations

from typing import get_args

import pytest

from server.erasure.domain import added_rows as ar
from server.erasure.domain import keep_out

ORG = "acme"
IDS = keep_out.Identifiers(
    emails=["ana@example.com"],
    upstream_ids=["github:octo-ana", "github:12345"],
    member_ids={"U07ANA": ["Ana Ruiz"]},
)
FORMS = keep_out.form_kinds(ORG, IDS, ["Ana Ruiz"])
TEXT = "\n".join(
    [
        "agenda",
        "mail ANA@Example.com today",
        "ping @Ana Ruiz please",
        "raw <@U07ANA|ana> here",
        "login octo-ana pushed",
        "login OCTO-ANA pushed",
        "account <@12345>",
        "Ana Ruiz wrote this",
        "a bare 12345 names no one",
        "maintainer: @octo-ana",
        "cc @U07ANA on it",
    ]
)


def test_each_form_matches_its_line_with_its_kind() -> None:
    found = [(m.number, m.kind) for m in ar.matched_lines(ORG, TEXT, FORMS)]
    assert found == [
        (2, "identifier"),
        (3, "display_name"),
        (4, "identifier"),
        (5, "identifier"),
        (7, "identifier"),
        (8, "name"),
        # `@` and a login or a member id is that identifier, never a display name.
        (10, "identifier"),
        (11, "identifier"),
    ]


def test_the_forms_hash_as_an_entry_stores_them() -> None:
    assert frozenset(FORMS) == keep_out.form_sha256(ORG, IDS, ["Ana Ruiz"])


def test_an_email_matches_in_any_case_and_a_login_only_as_written() -> None:
    numbers = {m.number for m in ar.matched_lines(ORG, TEXT, FORMS)}
    assert 2 in numbers  # the email, in another case
    assert 6 not in numbers  # the login, in another case


def test_a_line_in_the_search_file_that_the_text_no_longer_holds_matches_nothing() -> None:
    # The search's file may claim any line: only the current text is read.
    assert ar.matched_lines(ORG, "agenda\nnothing about anyone", FORMS) == ()


def test_another_org_reads_none_of_the_forms() -> None:
    assert ar.matched_lines("other", TEXT, FORMS) == ()


def test_a_listed_line_is_cut_at_500_characters_and_hashed_whole() -> None:
    long = "ana@example.com " + "x" * 600
    [m] = ar.matched_lines(ORG, long, FORMS)
    assert m.shown == long[: ar.LINE_CHARS] + "…"
    assert ar.line_sha256(ORG, m.text) in ar.line_hashes(ORG, long)
    assert ar.line_sha256(ORG, m.text) != ar.line_sha256("other", m.text)


def test_lines_are_numbered_and_hashed_as_knowledge_get_numbers_them() -> None:
    """Only a line feed ends a line: a form feed, as PDF text holds between pages, and a
    lone carriage return stay inside it; a carriage return before a line feed does not."""
    text = "cover\fowner: ana@example.com\rsigned\r\nnext: ana@example.com"
    found = ar.matched_lines(ORG, text, FORMS)
    assert [(m.number, m.text) for m in found] == [
        (1, "cover\fowner: ana@example.com\rsigned"),
        (2, "next: ana@example.com"),
    ]
    assert {ar.line_sha256(ORG, m.text) for m in found} == ar.line_hashes(ORG, text)


def test_matched_lines_stop_at_the_cap() -> None:
    text = "\n".join(["ana@example.com"] * (ar.MAX_LINES + 5))
    assert len(ar.matched_lines(ORG, text, FORMS)) == ar.MAX_LINES


def _facts(**kw: object) -> ar.AddedFacts:
    base: dict[str, object] = {"covered": False, "erasable": True, "match": "", "repo_file": False}
    return ar.AddedFacts(**{**base, **kw})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("facts", "label"),
    [
        (
            _facts(covered=True, erasable=False, match="item", repo_file=True),
            "covered_by_selection",
        ),
        (_facts(erasable=False, match="item", repo_file=True), "not_erased_outside"),
        (_facts(match="item", repo_file=True), "matched_item"),
        (_facts(match="name_only", repo_file=True), "matched_name_only"),
        (_facts(repo_file=True), "head_kept"),
        (_facts(), "erased_whole"),
    ],
)
def test_the_first_rule_that_holds_labels_the_row(facts: ar.AddedFacts, label: str) -> None:
    assert ar.label_for(facts) == label


def test_the_label_words_are_fixed() -> None:
    assert ar.LABEL_WORDS == {
        "covered_by_selection": "covered by this preview's selection",
        "matched_item": "the person's item: only their units removed",
        "matched_name_only": "matched by name only: left; a fresh preview reaches it",
        "not_erased_outside": (
            "not erased by this request: outside the namespaces where it erases added rows"
        ),
        "head_kept": "current text not erased: its repository writes it; edit the file",
        "head_clear": (
            "current text no longer holds the person's identifiers or names: versions below "
            "it purged"
        ),
        "erased_whole": "erased whole, every author's text",
    }


def test_a_receipts_row_is_worded_by_its_outcome_and_a_clear_head_by_its_label() -> None:
    assert ar.OUTCOME_WORDS == {
        "erased": "erased with every version",
        "units_removed": "the person's units removed",
        "head_kept": "current text kept, versions below it purged",
        "held": "on legal hold: left until the hold is released",
        "already_removed": "already removed",
    }
    assert ar.outcome_words("erased", "erased_whole") == "erased with every version"
    # Recorded erased while its current text stays: never worded as erased whole; held
    # for a hold placed before the step's writes, it is worded as waiting.
    assert ar.outcome_words("erased", "head_clear") == ar.LABEL_WORDS["head_clear"]
    assert ar.outcome_words("held", "head_clear") == ar.OUTCOME_WORDS["held"]
    # Only the step gives `head_clear`; a preview never answers it.
    assert "head_clear" not in get_args(ar.Label)


def test_an_erased_row_names_what_else_its_kind_loses() -> None:
    assert ar.words_of("erased_whole", "memory", synced=False) == "erased with every version"
    assert ar.words_of("erased_whole", "document", synced=False) == (
        "erased whole, every author's text"
    )
    assert ar.words_of("erased_whole", "document", synced=True) == (
        "erased whole, every author's text, and kept out of later syncs while it holds the "
        "person's identifiers or names"
    )
    assert ar.words_of("head_kept", "document", synced=True) == ar.LABEL_WORDS["head_kept"]


def test_a_row_says_how_many_lines_that_matched_are_gone_or_that_none_is_left() -> None:
    assert (ar.LINE_GONE, ar.NO_LINE_LEFT) == (
        "no longer in its current text",
        "no line that matched is still in its current text",
    )
    assert ar.gone_line(0, 2) == ""
    assert ar.gone_line(1, 2) == "1 line no longer in its current text"
    assert ar.gone_line(1_200, 1_201) == "1,200 lines no longer in its current text"
    assert ar.gone_line(2, 2) == ar.NO_LINE_LEFT


def test_only_the_persons_item_and_a_synced_document_erased_whole_need_an_entry() -> None:
    assert ar.needs_entry("matched_item", synced=False)
    assert ar.needs_entry("erased_whole", synced=True)
    assert not ar.needs_entry("erased_whole", synced=False)
    assert not ar.needs_entry("head_kept", synced=True)


def test_a_token_names_a_namespace_and_a_key() -> None:
    assert ar.parse_token(ar.token("eng", "drive://doc/1")) == ("eng", "drive://doc/1")
    for bad in ("eng", "/key", "eng/"):
        with pytest.raises(ValueError):
            ar.parse_token(bad)

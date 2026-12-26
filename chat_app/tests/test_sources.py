"""An answer's citation markers become numbers by where they first appear, a marker Loom
did not verify leaves the answer, and a statement the answer shows stays as written only
when Loom verified it."""

from __future__ import annotations

from loom.assistant import AssistantCitation
from loom_chat_app import sources

FREEZE = AssistantCitation(
    "doc", "[doc:deploys.md]", True, ref="deploys.md", title="Deploy handbook", date="2026-03-02"
)
CALENDAR = AssistantCitation("doc", "[doc:calendar.md]", True, ref="calendar.md")
GUESS = AssistantCitation("doc", "[doc:rumours.md]", False, reason="not_read")


def test_verified_markers_are_numbered_by_first_place_and_listed() -> None:
    text = (
        "Freezes start Friday [doc:calendar.md] and last the weekend "
        "[doc:deploys.md] [doc:calendar.md]."
    )
    body, listed = sources.number(text, [FREEZE, CALENDAR])
    assert body == "Freezes start Friday [1] and last the weekend [2] [1]."
    assert listed == "[1] calendar.md\n[2] Deploy handbook (Mar 2026)"


def test_an_unverified_marker_is_removed_and_never_listed() -> None:
    body, listed = sources.number("Freezes start Friday [doc:rumours.md].", [GUESS])
    assert (body, listed) == ("Freezes start Friday.", "")


def test_a_citation_the_answer_never_marks_is_not_listed() -> None:
    body, listed = sources.number("Freezes start Friday.", [FREEZE])
    assert (body, listed) == ("Freezes start Friday.", "")


def test_a_date_that_does_not_parse_leaves_the_month_out() -> None:
    odd = AssistantCitation("doc", "[doc:x]", True, title="Notes", date="last spring")
    assert sources.number("See [doc:x].", [odd]) == ("See [1].", "[1] Notes")


STATEMENT = "```sql\nSELECT count() FROM signups\n```"


def test_a_verified_statement_stays_in_the_answer_as_written_and_is_never_listed() -> None:
    ran = AssistantCitation("sql", STATEMENT, True)
    body, listed = sources.number(f"Signups rose 4% [doc:deploys.md]:\n{STATEMENT}", [ran, FREEZE])
    assert body == f"Signups rose 4% [1]:\n{STATEMENT}"
    assert listed == "[1] Deploy handbook (Mar 2026)"


def test_an_unverified_statement_is_replaced_by_a_line_saying_it_was_left_out() -> None:
    unchecked = AssistantCitation(
        "sql", STATEMENT, False, reason="this answer did not read this source"
    )
    body, listed = sources.number(f"Signups rose 4%:\n{STATEMENT}\nSo far.", [unchecked])
    assert body == f"Signups rose 4%:\n{sources.UNCHECKED}\nSo far."
    assert "SELECT" not in body and listed == ""

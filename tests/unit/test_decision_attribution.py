"""The quote checks a mined decision's people pass before they are stored: who a
statement says decided, who it commits, the date it is due, and an issue's assignee."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from server.memory.domain.decision_attribution import (
    commitment,
    explicit_maker,
    issue_assignee,
    plain_statement,
    resolve_due,
)


@pytest.mark.parametrize(
    ("quote", "speaker", "maker"),
    [
        ("Dana decided we ship the cache behind a flag", "Ben", "Dana"),
        ("So Dana Smith made the call to drop the old exporter", "Ben", "Dana Smith"),
        ("Dana made the final call on the retry budget", "Ben", "Dana"),
        ("Priya signed off on moving the queue to the new cluster", "Ben", "Priya"),
        ("Priya has already approved the rollout plan", "Ben", "Priya"),
        ("we agreed with Dana's call on the schema", "Ben", "Dana"),
        ("we went with Dana Smith's final call", "Ben", "Dana Smith"),
        ("we'll go with Priya's call on the retries", "Ben", "Priya"),
        # A decision not to do something is still that person's decision.
        ("Dana decided not to ship the exporter this quarter", "Ben", "Dana"),
        # What was decided may itself be hedged or negated.
        ("Dana decided we should keep the old endpoint", "Ben", "Dana"),
        ("Dana decided we shouldn't ship the exporter", "Ben", "Dana"),
        ("Dana decided that we would migrate in May", "Ben", "Dana"),
        ("Dana approved it so we could ship", "Ben", "Dana"),
        # Two clauses joined, not two people.
        ("We reviewed it and Dana decided to ship", "Ben", "Dana"),
        # Initials are one word: their dots end no sentence.
        ("J.R. Smith decided to drop the old exporter", "Ben", "J.R. Smith"),
    ],
)
def test_an_attribution_names_its_subject(quote: str, speaker: str, maker: str) -> None:
    assert explicit_maker(quote, speaker) == maker


@pytest.mark.parametrize(
    "quote",
    [
        "I decided we keep the old endpoint for now",
        "I have decided to keep the old endpoint",
        "I've approved the migration plan",
    ],
)
def test_i_is_the_speaker(quote: str) -> None:
    assert explicit_maker(quote, "Ben Okafor") == "Ben Okafor"


@pytest.mark.parametrize(
    "quote",
    [
        # Announced, summarised or proposed: no one is said to have decided.
        "Dana announced that we ship on Monday",
        "Dana summarised the plan: ship on Monday",
        "Dana proposed shipping on Monday",
        # Hedged, conditional or questioned.
        "If Dana approved it we can ship",
        "If the load test passes, Dana decided to ship it.",
        "Maybe Dana decided already",
        "Dana probably made the call",
        "Did Dana sign off? Dana approved it?",
        "Dana decided we should keep it?",
        # "I'd" reads "I would" as often as "I had".
        "I'd have approved it",
        # Negated before the verb, or a call nobody agreed with.
        "I don't think Dana approved it",
        "we did not agree with Dana's call",
        "we disagreed with Dana's call",
        "it was not about Dana's call",
        # A group or a pronoun is no one person.
        "We decided to ship on Monday",
        "The team decided to ship on Monday",
        "They made the call yesterday",
        "Someone signed off on it",
        # People joined as a group are no one person.
        "Dana and Sam decided to ship on Monday",
        "Both Dana and Sam signed off",
        "Dana and I decided to ship on Monday",
        "Dana, Sam & Lee approved the plan",
        # A belief or a guess about who decided says no one did.
        "I think Dana approved it",
        "I guess Dana made the call",
        "I believe Priya signed off on it",
        "I suppose Dana decided already",
        "I thought Dana approved the rollout",
        "We assumed Dana decided",
    ],
)
def test_no_attribution(quote: str) -> None:
    assert explicit_maker(quote, "Ben") is None


@pytest.mark.parametrize(
    ("quote", "speaker", "owner"),
    [
        ("I will ship the migration by Friday", "Quinn", "Quinn"),
        ("I'll write the runbook", "Quinn", "Quinn"),
        ("I own the rollout from here", "Quinn", "Quinn"),
        ("Dana will update the dashboards", "Quinn", "Dana"),
        ("Dana Smith owns the cutover", "Quinn", "Dana Smith"),
        ("the cleanup is assigned to Priya", "Quinn", "Priya"),
        ("ok, assigned to me then", "Quinn", "Quinn"),
        # A hedge in another sentence of the quote leaves this one's commitment.
        ("Maybe it slips. I'll take the cutover.", "Quinn", "Quinn"),
        ("We reviewed it and Dana will update the dashboards", "Quinn", "Dana"),
        ("the cleanup is assigned to Priya and due Friday", "Quinn", "Priya"),
        ("the cleanup is assigned to Priya, due Friday", "Quinn", "Priya"),
    ],
)
def test_a_commitment_names_its_owner(quote: str, speaker: str, owner: str) -> None:
    assert commitment(quote, speaker) == owner


@pytest.mark.parametrize(
    "quote",
    [
        "Maybe Dana will look at it",
        "Someone should ship the migration",
        "Dana should update the dashboards",
        "I could try to write the runbook",
        "If I have time I will look",
        # A condition or a negation in another clause of the sentence.
        "If the load test passes, I'll ship it Friday.",
        "Unless Lee objects, Dana owns the rollout.",
        "I'll, if needed, take the cutover.",
        "Dana will, however, not take it.",
        "Will Dana take the cutover?",
        "I will not take the cutover",
        "Dana will never get to it",
        "the cleanup is not assigned to Priya",
        "Dana will no longer own the rollout",
        "I'd own it",
        "We will ship it in May",
        "They will sort it out",
        "it will be done by Friday",
        # People joined as a group commit no one person.
        "Dana and Sam will take the cutover",
        "Dana and I will take the cutover",
        "the cleanup is assigned to Priya and Lee",
        "the cleanup is assigned to me and Priya",
        "the cleanup is assigned to Dana, Sam and Lee",
        "the cleanup is assigned to me, Sam and Lee",
        "Dana and I'll take the cutover",
        # A belief or a guess about who will carry it out commits no one.
        "I think I'll take the cutover",
        "I guess Dana will own it",
        "I suppose Dana owns the rollout",
        "I believe I will ship it Friday",
        "I assume Dana will take it",
        "I expect Dana will take the cutover",
        # An abbreviation's dot ends no sentence, so the condition before it still counts.
        "If it holds, e.g. after the soak, Dana will ship it",
    ],
)
def test_no_commitment(quote: str) -> None:
    assert commitment(quote, "Quinn") is None


def _within(text: str, quote: str) -> tuple[int, int]:
    """The character range of `quote` in `text`."""
    start = text.index(quote)
    return start, start + len(quote)


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        ("If the load test passes, Dana decided to ship it.", "Dana decided to ship it"),
        ("So Dana made the call on the retries?", "Dana made the call on the retries"),
        ("I think we went with Dana's call on the schema.", "we went with Dana's call"),
    ],
)
def test_an_attribution_is_read_in_the_whole_sentence_of_its_quote(text: str, quote: str) -> None:
    """Fails when a condition, a question or a hedge the quote leaves out of its sentence
    goes unread."""
    assert explicit_maker(quote, "Ben") == "Dana"
    assert explicit_maker(text, "Ben", _within(text, quote)) is None


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        ("If the load test passes, I'll ship the refund form Friday.", "I'll ship the refund form"),
        ("So Dana will take the cutover?", "So Dana will take the cutover"),
        ("Dana will take the cutover, I guess.", "Dana will take the cutover"),
        ("Dana will take the cutover, unless Lee objects.", "Dana will take the cutover"),
    ],
)
def test_a_commitment_is_read_in_the_whole_sentence_of_its_quote(text: str, quote: str) -> None:
    assert commitment(quote, "Quinn") is not None
    assert commitment(text, "Quinn", _within(text, quote)) is None


def test_only_the_quote_s_own_verb_counts() -> None:
    """Fails when a check takes another clause's verb of the sentence for the quote's."""
    text = "Sam will review it and I'll ship the form Friday."
    assert commitment(text, "Quinn") == "Sam"
    assert commitment(text, "Quinn", _within(text, "I'll ship the form Friday")) == "Quinn"
    text = "Sam decided on the budget and Dana approved the rollout."
    assert explicit_maker(text, "Ben") == "Sam"
    assert explicit_maker(text, "Ben", _within(text, "Dana approved the rollout")) == "Dana"
    text = "Maybe it slips. I'll take the cutover."
    assert commitment(text, "Quinn", _within(text, "Maybe it slips")) is None


# Statements that commit no one: suggestions, questions, hopes, plans of a group, negations,
# conditions and past ownership.
_NO_COMMITMENT = Path(__file__).parents[1] / "fixtures" / "decision_commitments.json"


def test_fifty_statements_with_no_commitment_name_no_owner() -> None:
    statements = json.loads(_NO_COMMITMENT.read_text())["statements"]
    assert len(statements) == 50
    owned = [s["text"] for s in statements if commitment(s["text"], s["speaker"]) is not None]
    assert owned == []


# A Wednesday, 23:30 in UTC: already Thursday in Tokyo.
_LATE: datetime = datetime(2026, 11, 4, 23, 30, tzinfo=UTC)
_TOKYO = ZoneInfo("Asia/Tokyo")


@pytest.mark.parametrize(
    ("text", "tz", "due"),
    [
        ("by Friday", UTC, date(2026, 11, 6)),
        ("by Friday", _TOKYO, date(2026, 11, 6)),
        # The day it was said is never its own next such day.
        ("on Wednesday", UTC, date(2026, 11, 11)),
        ("on Thursday", UTC, date(2026, 11, 5)),
        ("on Thursday", _TOKYO, date(2026, 11, 12)),
        ("tomorrow", UTC, date(2026, 11, 5)),
        ("tomorrow", _TOKYO, date(2026, 11, 6)),
        ("today", _TOKYO, date(2026, 11, 5)),
        ("by end of week", UTC, date(2026, 11, 6)),
        ("by the end of the week", UTC, date(2026, 11, 6)),
        ("next week", UTC, date(2026, 11, 9)),
        ("by end of month", UTC, date(2026, 11, 30)),
        ("by 2026-12-01", _TOKYO, date(2026, 12, 1)),
        ("by this Friday.", UTC, date(2026, 11, 6)),
    ],
)
def test_a_due_date_is_read_on_the_day_it_was_said(text: str, tz: ZoneInfo, due: date) -> None:
    assert resolve_due(text, _LATE, tz) == due


def test_a_said_time_with_no_zone_is_utc() -> None:
    assert resolve_due("tomorrow", _LATE.replace(tzinfo=None), _TOKYO) == date(2026, 11, 6)


@pytest.mark.parametrize(
    "text",
    [
        "soon",
        "in May",
        "after the launch",
        "2026-02-30",
        # A listed phrase inside a longer one names another day, so none.
        "by the end of next week",
        "Friday after next",
        "Friday next week",
        "next Friday",
        "ship it by Friday",
    ],
)
def test_other_wording_names_no_date(text: str) -> None:
    assert resolve_due(text, _LATE, UTC) is None


@pytest.mark.parametrize(
    ("text", "plain"),
    [
        ("I will ship the form by Friday", True),
        ("Maybe it slips. I will ship the form by Friday.", True),
        ("If the load test passes, I'll ship it Friday", False),
        ("Can we have the form by Friday?", False),
        ("I will not ship the form by Friday", False),
        ("I won't have it by Friday", False),
        ("We should have it by Friday", False),
        ("", False),
    ],
)
def test_a_plain_statement_has_no_hedge_condition_negation_or_question(
    text: str, plain: bool
) -> None:
    assert plain_statement(text, text.find("Friday")) is plain


def test_a_plain_statement_is_read_in_the_sentence_holding_the_words() -> None:
    text = "I'll own it. Maybe Friday."
    assert plain_statement(text, 0) and not plain_statement(text, text.find("Friday"))


def test_a_relative_date_needs_a_said_time() -> None:
    assert resolve_due("by Friday", None, UTC) is None
    assert resolve_due("by 2026-12-01", None, UTC) == date(2026, 12, 1)


@pytest.mark.parametrize(
    ("text", "assignee"),
    [
        ("Issue: Cache misses\nAssignee: Dana Smith\nState: open\n\nDana: on it", "Dana Smith"),
        ("Issue: Cache misses\nState: open\n\nAssignee: Dana Smith", None),
        ("Issue: Cache misses\nAssignee: Dana\nAssignee: Priya\n\nbody", None),
        ("Issue: Cache misses\nAssignee: Dana\nAssignee: Dana\n\nbody", "Dana"),
        ("Issue: Cache misses\nAssignee: \n\nbody", None),
    ],
)
def test_an_issue_names_one_assignee_in_its_head(text: str, assignee: str | None) -> None:
    assert issue_assignee(text) == assignee

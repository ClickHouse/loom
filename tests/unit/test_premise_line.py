"""The premise verdict rides the synthesis call."""

from __future__ import annotations

import time

import pytest

from server.memory.domain import premise_line as pl


def test_split_premise_reads_both_verdicts_and_strips_the_line() -> None:
    body, v, s = pl.split_premise("Premise: supported\n\nRunning. [melanie_running_shoes]")
    assert (body, v, s) == ("Running. [melanie_running_shoes]", "supported", "")
    body, v, s = pl.split_premise(
        "Premise: unsupported — The memories do not record Caroline getting new shoes.\n\n"
        "Melanie, not Caroline, got pink running shoes. [melanie_running_shoes]"
    )
    assert v == "unsupported" and s == "The memories do not record Caroline getting new shoes."
    assert body.startswith("Melanie, not Caroline")
    # bold, colon variants and a missing dash still parse
    assert (
        pl.split_premise("**Premise:** unsupported: nothing about Nate's turtles\nX")[1]
        == "unsupported"
    )
    assert pl.split_premise("premise: SUPPORTED\nX")[1] == "supported"
    # no line → nothing stripped, verdict None
    assert pl.split_premise("Running. [k]") == ("Running. [k]", None, "")
    assert pl.split_premise("") == ("", None, "")


def test_unsupported_moves_the_models_refusal_sentence_first() -> None:
    ans = "Melanie, not Caroline, got pink running shoes for running. [melanie_running_shoes]"
    out, reason = pl.apply(
        ans, "unsupported", "The memories do not record Caroline getting new shoes"
    )
    assert reason == "premise_unsupported"
    assert out == (
        "The memories do not record Caroline getting new shoes. "
        "Melanie, not Caroline, got pink running shoes for running. [melanie_running_shoes]"
    )


def test_a_sentence_that_is_not_a_refusal_falls_back_to_the_generic_one() -> None:
    out, reason = pl.apply("Running. [k]", "unsupported", "Caroline likes running")
    assert reason == "premise_unsupported" and out.startswith(pl.GENERIC_REFUSAL)
    out, _ = pl.apply("Running. [k]", "unsupported", "")
    assert out.startswith(pl.GENERIC_REFUSAL)


def test_an_answer_already_refusing_is_left_alone_and_supported_is_untouched() -> None:
    ans = "The memories do not record Caroline buying shoes. Melanie did. [k]"
    assert pl.apply(ans, "unsupported", "The memories do not record Caroline buying shoes") == (
        ans,
        "premise_unsupported:already_first",
    )
    assert pl.apply("Running. [k]", "supported", "") == ("Running. [k]", "")
    assert pl.apply("Running. [k]", None, "") == ("Running. [k]", "")


def test_instruction_opens_the_reply() -> None:
    assert pl.instruction().lstrip().startswith("FIRST LINE OF YOUR REPLY")


def test_explicit_form_reads_the_clause_then_the_verdict() -> None:
    body, v, s = pl.split_premise(
        "Premise: Caroline got new shoes — unsupported — The memories do not record Caroline getting shoes.\n\n"
        "Melanie, not Caroline, got pink running shoes. [melanie_running_shoes]"
    )
    assert v == "unsupported" and s == "The memories do not record Caroline getting shoes."
    assert body.startswith("Melanie, not Caroline")
    body, v, s = pl.split_premise(
        "Premise: Melanie's new shoes have a use — supported\n\nRunning. [k]"
    )
    assert (v, s, body) == ("supported", "", "Running. [k]")
    # a clause containing a dash still parses on the LAST verdict token
    body, v, s = pl.split_premise("**Premise:** Nate owns a console - supported\nA Switch. [k]")
    assert v == "supported" and body == "A Switch. [k]"
    assert "WHO did, has or said WHAT" in pl.instruction()
    assert "LIKELY" not in pl.instruction()  # forbid posture: a refused inference is the posture
    assert "LIKELY" in pl.instruction(infer_ok=True)  # allow posture: inference is an answer


def test_explicit_line_carries_no_speaker_rule() -> None:
    assert "said by" not in pl.instruction()
    assert "said by" not in pl.instruction(infer_ok=True)


@pytest.mark.parametrize(
    "line",
    [
        "Premise: the user sleeps in on Sundays — supported (as of March)",
        "Premise: the user wants a morning routine — supported (they have an early start).",
        "**Premise:** the user sleeps in on Sundays - **supported** (as of March)",
        "Premise: the user sleeps in on Sundays -- supported (as of March)",
        "**Premise: the user sleeps in on Sundays — supported (as of March).**",
        "Premise: supported (as of March)",
        "Premise: the user sleeps in on Sundays — supported [k1] [k2]",
        "Premise: the user sleeps in on Sundays — supported (as of March) [k1].",
        "Premise: the user sleeps in on Sundays — supported.",
        "Premise: the user sleeps in on Sundays — supported by the memories",
        "Premise: the user sleeps in on Sundays — supported by [k1].",
    ],
)
def test_a_note_after_supported_goes_with_the_line(line: str) -> None:
    assert pl.split_premise(f"{line}\n\nUntil nine. [k]") == ("Until nine. [k]", "supported", "")


@pytest.mark.parametrize(
    ("after", "served"),
    [
        ("supported [k1].", "Until nine. [k1]"),
        ("supported (still true [k1]) [k2]", "Until nine. [k1] [k2]"),
        # a note in square brackets is no citation
        ("supported [as of March]", "Until nine."),
        (
            "unsupported [k1] — The memories do not record Sundays [k2].",
            "The memories do not record Sundays [k2]. Until nine. [k1]",
        ),
    ],
)
def test_an_answer_that_cites_nothing_takes_the_citations_of_its_line(
    after: str, served: str
) -> None:
    text = f"Premise: the user sleeps in on Sundays — {after}\n\nUntil nine."
    assert pl.apply(*pl.split_premise(text))[0] == served


def test_a_long_run_of_spaces_in_the_line_is_read_at_once() -> None:
    """A pattern that backtracks over the run takes about 5 s."""
    text = f"Premise:{' ' * 1_200}a detective is hired\n\nA story. [k]"
    started = time.monotonic()
    assert pl.split_premise(text) == (text, None, "")
    assert time.monotonic() - started < 1.0


_AWAY = "the user is going away"


@pytest.mark.parametrize(
    ("line", "served"),
    [
        # words after the note qualify the verdict
        (
            f"{_AWAY} — supported (as of March), but it no longer holds.",
            "The user is going away: supported by the memories (as of March), but it no longer holds.",
        ),
        (
            f"{_AWAY} — supported for March [k1], not later.",
            "The user is going away: supported by the memories for March [k1], not later.",
        ),
        (
            f"{_AWAY} — supported (a key (the spare one) is recorded).",
            "The user is going away: supported by the memories (a key (the spare one) is recorded).",
        ),
        # a source the line names stands in place of `by the memories`
        (
            f"{_AWAY} — partly supported by the memories (a key).",
            "The user is going away: partly supported by the memories (a key).",
        ),
        (
            f"{_AWAY} — supported by [k1], not later.",
            "The user is going away: supported by [k1], not later.",
        ),
        # words before it do
        (
            f"{_AWAY} — partly supported (a spare key is recorded).",
            "The user is going away: partly supported by the memories (a spare key is recorded).",
        ),
        (
            f"{_AWAY} — **partly supported**",
            "The user is going away: partly supported by the memories",
        ),
        (
            f"{_AWAY} — largely unsupported; only a key is recorded.",
            "The user is going away: largely unsupported by the memories; only a key is recorded.",
        ),
        (
            f"{_AWAY} — supported only partially; no trip is recorded.",
            "The user is going away: supported by the memories only partially; no trip is recorded.",
        ),
        (
            f"{_AWAY} — not supported (no trip is recorded).",
            "The user is going away: not supported by the memories (no trip is recorded).",
        ),
        (
            f"{_AWAY} — no longer supported (it ended in May).",
            "The user is going away: no longer supported by the memories (it ended in May).",
        ),
        (
            f"{_AWAY} — not explicitly supported.",
            "The user is going away: not explicitly supported by the memories.",
        ),
        # a hyphen inside a word is no separator
        (f"{_AWAY} — not-supported", "The user is going away: not-supported by the memories"),
        (f"{_AWAY} — not-**supported**", "The user is going away: not-supported by the memories"),
        (f"{_AWAY} — well-supported", "The user is going away: well-supported by the memories"),
        # no clause
        ("partly supported (a key).", "Partly supported by the memories (a key)."),
        # bold and italic marks go in pairs
        (
            f"{_AWAY} — *partly* supported (a key).",
            "The user is going away: partly supported by the memories (a key).",
        ),
        (
            "**Dana** is away — supported (as of March), but **not** later.",
            "Dana is away: supported by the memories (as of March), but not later.",
        ),
    ],
)
def test_a_line_that_says_more_than_the_verdict_opens_the_answer_without_its_label(
    line: str, served: str
) -> None:
    for text in (f"Premise: {line}", f"**Premise:** {line}", f"**Premise: {line}**"):
        assert pl.split_premise(f"{text}\n\nAsk Sam. [k]") == (
            f"{served}\n\nAsk Sam. [k]",
            None,
            "",
        )


@pytest.mark.parametrize("after", [" (as of March)", " (as of March) [k1].", " [k1]", "."])
def test_a_supported_line_that_is_the_whole_reply_is_the_answer(after: str) -> None:
    served = f"The user is going away: supported by the memories{after}"
    assert pl.split_premise(f"Premise: {_AWAY} — supported{after}\n\n") == (served, None, "")


@pytest.mark.parametrize(
    "text",
    [
        "Premise: a detective is hired (by his own suspect).\n\nIt is a short story. [k]",
        "Premise: a detective is hired — a plot supported by two witnesses.\n\nA story. [k]",
        "Premise: the claim is well-supported\n\nIt is. [k]",
    ],
)
def test_an_answer_that_opens_with_the_word_is_left_as_it_is(text: str) -> None:
    assert pl.split_premise(text) == (text, None, "")


@pytest.mark.parametrize(
    ("after", "refusal"),
    [
        (
            " — The memories do not record Dana choosing an agency.",
            "The memories do not record Dana choosing an agency.",
        ),
        (
            " The memories do not record Dana choosing an agency",
            "The memories do not record Dana choosing an agency.",
        ),
        (", Dana is not named", pl.GENERIC_REFUSAL),
        ("", pl.GENERIC_REFUSAL),
    ],
)
def test_a_note_after_unsupported_keeps_the_refusal_first(after: str, refusal: str) -> None:
    line = f"Premise: Dana chose an adoption agency — unsupported (only Priya did){after}"
    body, verdict, sentence = pl.split_premise(f"{line}\nPriya chose Hope House [k]")
    assert (body, verdict) == ("Priya chose Hope House [k]", "unsupported")
    assert pl.apply(body, verdict, sentence) == (
        f"{refusal} Priya chose Hope House [k]",
        "premise_unsupported",
    )
    # with no answer below, the refusal is the answer
    assert pl.apply(*pl.split_premise(line)) == (refusal, "premise_unsupported")


@pytest.mark.parametrize(
    ("after", "refusal"),
    [
        (
            ". The memories do not record Dana's agency.",
            "The memories do not record Dana's agency.",
        ),
        (", the memories do not record Dana's agency", "The memories do not record Dana's agency."),
        (" [k1] — no memory names Dana's agency", "No memory names Dana's agency."),
        (" as stated; only Priya did.", pl.GENERIC_REFUSAL),
        # a few words before the refusal go
        (
            " by the memories. The memories do not record Dana's agency.",
            "The memories do not record Dana's agency.",
        ),
        (
            " as stated, for Dana — The memories do not record Dana's agency.",
            "The memories do not record Dana's agency.",
        ),
        (
            " (a key (the spare one)) — The memories do not record Dana's agency.",
            "The memories do not record Dana's agency.",
        ),
    ],
)
def test_any_words_after_unsupported_leave_the_refusal_first(after: str, refusal: str) -> None:
    text = f"Premise: Dana chose an adoption agency — unsupported{after}\n\nPriya did. [k]"
    assert pl.apply(*pl.split_premise(text)) == (f"{refusal} Priya did. [k]", "premise_unsupported")

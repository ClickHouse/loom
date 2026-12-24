"""The premise verdict rides the synthesis call."""

from __future__ import annotations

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
    ],
)
def test_a_note_after_supported_goes_with_the_line(line: str) -> None:
    assert pl.split_premise(f"{line}\n\nUntil nine. [k]") == ("Until nine. [k]", "supported", "")


@pytest.mark.parametrize(
    "text",
    [
        # words after the note qualify the verdict
        "Premise: the user is on leave — supported (as of March), but it no longer holds.\n\nNo. [k]",
        "Premise: the user is on leave — supported (as of March) and nothing later.\n\nYes. [k]",
        # the line is the whole reply
        "Premise: the user is on leave — supported (as of March)",
        "Premise: the user is on leave — supported (as of March)\n\n",
        # neither verdict
        "Premise: the user is going away — partly supported (a spare key is recorded).\n\nAsk. [k]",
        "Premise: the user is going away — not supported (no trip is recorded).\n\nAsk. [k]",
        "Premise: the user is going away — not-supported (no trip is recorded).\n\nAsk. [k]",
        "Premise: the user is going away — not-**supported** (no trip is recorded).\n\nAsk. [k]",
        "Premise: a friend visits — supported only partially; no friend is recorded.\n\nCook. [k]",
        # an answer that opens with the word
        "Premise: a detective is hired (by his own suspect).\n\nIt is a short story. [k]",
    ],
)
def test_a_line_that_says_more_than_the_verdict_is_left_as_it_is(text: str) -> None:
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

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


LATER = {"new_job", "tea"}
CHANGED = (
    "On 2024-05-02 you took a job with office days all week [new_job], so Friday is no home day."
)
PLAN = "Pack a lunch for the office."


@pytest.mark.parametrize(
    "line",
    [
        f"Premise: you work from home on Fridays — outdated — {CHANGED}",
        f"Premise: outdated: {CHANGED}",
        f"**Premise:** you work from home on Fridays — **outdated** — {CHANGED}",
        f"**Premise: you work from home on Fridays - outdated - {CHANGED}**",
        f"Premise: you work from home on Fridays — outdated (a later memory conflicts) — {CHANGED}",
        f"Premise: the outdated calendar still holds — now outdated. {CHANGED}",
    ],
)
def test_an_outdated_premise_opens_the_answer_with_the_later_memory(line: str) -> None:
    text = f"{line}\n\n{PLAN}"
    assert pl.split_premise(text, LATER) == (PLAN, "outdated", CHANGED)
    assert pl.read_reply(text, LATER) == (PLAN, pl.PremiseLine("outdated", CHANGED, "new_job"))
    assert pl.apply(PLAN, "outdated", CHANGED, "new_job")[0] == f"{CHANGED}\n\n{PLAN}"
    # A prompt that printed no later memory offered no such verdict.
    assert pl.split_premise(text) == (text, None, "")


@pytest.mark.parametrize(
    ("written", "served"),
    [
        ("on 2024-05-02 you took a job [new_job].", "On 2024-05-02 you took a job [new_job]."),
        ("you've taken an office job [new_job].", "You've taken an office job [new_job]."),
        ("user_events is split by month [new_job].", "user_events is split by month [new_job]."),
        ("main.py moved [new_job].", "main.py moved [new_job]."),
        ("[new_job] records a job.", "[new_job] records a job."),
    ],
)
def test_an_outdated_sentence_opens_with_a_capital_letter_unless_a_name_does(
    written: str, served: str
) -> None:
    reply = f"Premise: you work from home on Fridays — outdated — {written}\n\n{PLAN}"
    assert pl.read_reply(reply, LATER) == (PLAN, pl.PremiseLine("outdated", served, "new_job"))
    copied = f"{written} {PLAN}"
    assert pl.apply(copied, "outdated", served) == (copied, "premise_outdated:already_first")


@pytest.mark.parametrize(
    ("line", "verdict"),
    [
        ("Premise: the outdated docs are still in use — supported", "supported"),
        ("Premise: the outdated docs are still in use", None),
        ("Premise: you work from home on Fridays — not outdated", None),
        ("Premise: you work from home on Fridays — not-outdated", None),
    ],
)
def test_the_word_outdated_is_a_verdict_only_in_its_place(line: str, verdict: str | None) -> None:
    assert pl.split_premise(f"{line}\n\n{PLAN}", LATER)[1] == verdict


@pytest.mark.parametrize(
    ("sentence", "key"),
    [
        ("You took a job in an office.", ""),
        ("You took a job in an office [home].", ""),  # the memory that recorded it
        ("You took a job in an office [home, `new_job`].", "new_job"),
    ],
)
def test_the_key_is_that_of_a_later_memory_or_empty(sentence: str, key: str) -> None:
    reply = f"Premise: you work from home on Fridays — outdated — {sentence}\n\n{PLAN}"
    assert pl.read_reply(reply, LATER) == (PLAN, pl.PremiseLine("outdated", sentence, key))
    assert pl.apply(PLAN, "outdated", sentence, key)[0] == f"{sentence}\n\n{PLAN}"


def test_an_answer_that_opens_with_the_change_is_left_alone() -> None:
    assert pl.apply(PLAN, "outdated", CHANGED, "new_job")[1] == "premise_outdated"
    for answer in (f"{CHANGED}\n\n{PLAN}", f"Your new job [new_job] changes that.\n\n{PLAN}"):
        assert pl.apply(answer, "outdated", CHANGED, "new_job") == (
            answer,
            "premise_outdated:already_first",
        )
    late = f"{PLAN}\n\nYour new job [new_job] changes that."
    assert pl.apply(late, "outdated", CHANGED, "new_job")[0] == f"{CHANGED}\n\n{late}"
    # no sentence, nothing to put first; no answer, the sentence is the answer
    assert pl.apply(PLAN, "outdated", "") == (PLAN, "")
    assert pl.read_reply("Premise: Fridays — outdated", LATER) == ("", pl.PremiseLine("outdated"))
    assert pl.apply("", "outdated", CHANGED) == (CHANGED, "premise_outdated")


@pytest.mark.parametrize(
    ("answer", "room", "kept"),
    [
        ("Pack soup. Take bread.", 22, "Pack soup. Take bread."),
        ("Pack soup. Take bread.", 21, "Pack soup."),
        ("Pack soup. [tea] Take bread.", 20, "Pack soup. [tea]"),
        ("Pack soup at 12.30 or later. Take bread.", 30, "Pack soup at 12.30 or later."),
        ("Pack:\n1. soup\n2. bread and a cup", 20, "Pack:\n1. soup"),
        ("A warm lunch [soup] [job]", 22, "A warm lunch [soup]"),
        ("Pack soup.", 0, ""),
        ("Pack soup.", -40, ""),
    ],
)
def test_an_answer_behind_the_change_ends_where_the_cap_leaves_a_whole_sentence(
    answer: str, room: int, kept: str
) -> None:
    cap = len(CHANGED) + 2 + room
    capped, _ = pl.apply(answer, "outdated", CHANGED, "new_job", cap)
    assert capped == f"{CHANGED}\n\n{kept}".strip()


def test_advice_is_never_refused() -> None:
    reply = f"Premise: Fridays at home — unsupported — The memories do not record it.\n\n{PLAN}"
    assert pl.read_reply(reply, LATER, refusable=False) == (PLAN, pl.NO_LINE)
    answer, premise = pl.read_reply(reply, LATER)
    assert answer == f"The memories do not record it. {PLAN}" and premise.verdict == "unsupported"

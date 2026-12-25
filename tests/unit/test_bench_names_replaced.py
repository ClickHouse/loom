"""The labelled set of `names_replaced`: its stored numbers are what the scorer finds, and
they hold the share of marks worth a look that the feature ships on."""

from __future__ import annotations

import json
from collections import Counter

from bench import names_replaced


def test_the_stored_numbers_are_the_scorers() -> None:
    """Fails when a change to the names, or to a case, moves the numbers and leaves the
    file behind: run `bench/names_replaced.py --write` and read what moved."""
    assert names_replaced.score(names_replaced.load()) == json.loads(
        names_replaced.NUMBERS.read_text()
    )


def test_four_marks_in_five_are_worth_a_look_on_the_cases_no_word_was_chosen_on() -> None:
    held_out = json.loads(names_replaced.NUMBERS.read_text())["served"]["held_out"]["all"]
    assert held_out["marks"] >= 30 and held_out["share"] >= 0.80


def test_every_case_is_whole() -> None:
    cases = names_replaced.load()
    assert max(Counter(case["id"] for case in cases).values()) == 1
    for case in cases:
        assert case["split"] in ("build", "held_out") and case["change"] in names_replaced.KINDS
        assert (case["new"] is None) is (case["change"] == "set_aside")
        assert len({note["key"] for note in case["notes"]}) == 6, case["id"]
        assert {note["label"] for note in case["notes"]} <= {"worth", "not"}

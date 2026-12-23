"""The audit arithmetic of a source extractor: the Wilson interval of its labels, the verdict
against the precision floor, the correct labels that would pass it and the authority its
links serve at by origin. A defect these fail on: an interval that is not Wilson's (a
normal interval passes 50 of 50 at a 0.95 floor), a verdict reached below the label
minimum, a version passed or failed on its observed share alone, a labels-to-pass one off
or answered when no number passes, and a default extractor demoted, or an inline one
promoted, by a verdict that should leave it as it is."""

from __future__ import annotations

import pytest

from server.knowledge.domain.link_audits import (
    LABELS_TO_PASS_MAX,
    Verdict,
    labels_to_pass,
    serving_of,
    verdict,
    wilson,
)

FLOOR, MIN = 0.95, 50


def test_wilson_matches_the_closed_form() -> None:
    assert wilson(0, 0) is None
    lower, upper = wilson(50, 50) or (0.0, 0.0)
    assert lower == pytest.approx(0.928650, abs=1e-6) and upper == 1.0
    lower, upper = wilson(51, 60) or (0.0, 0.0)
    assert lower == pytest.approx(0.738852, abs=1e-6)
    assert upper == pytest.approx(0.919027, abs=1e-6)
    # Rounding never takes a bound out of [0, 1].
    assert wilson(0, 7) is not None and wilson(0, 7)[0] == 0.0  # type: ignore[index]


@pytest.mark.parametrize(
    ("correct", "incorrect", "floor", "expected"),
    [
        (0, 0, FLOOR, Verdict.UNDECIDED),  # no label yet
        (49, 0, FLOOR, Verdict.UNDECIDED),  # under the minimum, however clean
        (50, 0, 0.90, Verdict.PASSING),  # lower bound 0.9287 >= 0.90
        (60, 0, FLOOR, Verdict.UNDECIDED),  # lower bound 0.9398 < 0.95, share 1.0 >= 0.95
        (73, 0, FLOOR, Verdict.PASSING),  # lower bound 0.95001
        (51, 9, FLOOR, Verdict.BELOW_FLOOR),  # share 0.85 and lower bound 0.739 both under
        (40, 20, 0.5, Verdict.PASSING),
    ],
)
def test_verdict(correct: int, incorrect: int, floor: float, expected: Verdict) -> None:
    assert verdict(correct, incorrect, floor=floor, min_labels=MIN) is expected


@pytest.mark.parametrize(
    ("correct", "incorrect", "floor", "expected"),
    [
        (0, 0, FLOOR, 73),
        (50, 0, FLOOR, 23),
        (72, 0, FLOOR, 1),
        (73, 0, FLOOR, None),  # passes already
        (12, 0, 0.90, 38),  # the minimum, not the bound, holds it back
        (51, 9, FLOOR, 277),
        (0, 0, 1.0, None),  # no number of labels reaches a floor of 1.0
    ],
)
def test_labels_to_pass(correct: int, incorrect: int, floor: float, expected: int | None) -> None:
    k = labels_to_pass(correct, incorrect, floor=floor, min_labels=MIN)
    assert k == expected
    if k is not None:
        # k passes and k - 1 does not.
        assert verdict(correct + k, incorrect, floor=floor, min_labels=MIN) is Verdict.PASSING
        if k > 0:
            before = verdict(correct + k - 1, incorrect, floor=floor, min_labels=MIN)
            assert before is not Verdict.PASSING
    assert k is None or k <= LABELS_TO_PASS_MAX


def test_a_default_extractor_serves_strong_until_below_the_floor() -> None:
    fresh = serving_of("default", 0, 0, floor=FLOOR, min_labels=MIN)
    assert (fresh.serving, fresh.verdict, fresh.lower, fresh.labels) == (
        "strong",
        Verdict.UNDECIDED,
        None,
        0,
    )
    undecided = serving_of("default", 60, 0, floor=FLOOR, min_labels=MIN)
    assert undecided.serving == "strong"
    below = serving_of("default", 51, 9, floor=FLOOR, min_labels=MIN)
    assert (below.serving, below.verdict, below.labels_to_pass) == (
        "lead",
        Verdict.BELOW_FLOOR,
        277,
    )


def test_a_deployment_extractor_serves_lead_until_it_passes() -> None:
    fresh = serving_of("deployment", 0, 0, floor=FLOOR, min_labels=MIN)
    assert (fresh.serving, fresh.labels_to_pass, fresh.upper) == ("lead", 73, None)
    assert serving_of("deployment", 60, 0, floor=FLOOR, min_labels=MIN).serving == "lead"
    passing = serving_of("deployment", 73, 0, floor=FLOOR, min_labels=MIN)
    assert (passing.serving, passing.verdict, passing.labels_to_pass) == (
        "strong",
        Verdict.PASSING,
        None,
    )
    # A floor raised past what the labels show takes effect at the next read.
    assert serving_of("deployment", 73, 0, floor=0.97, min_labels=MIN).serving == "lead"

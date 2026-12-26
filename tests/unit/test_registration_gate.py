"""Each pair of a language family and a reason that code.callers serves as candidate sites
passed the labelled sample: enough rows of it, and enough of them right."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bench.registration_links import MIN_ROWS, MIN_SHARE, score
from server.code.app.registrations import LINKED

GATE = Path(__file__).parents[1] / "fixtures" / "registrations" / "gate.json"


def test_only_the_pairs_that_passed_are_served() -> None:
    pairs = score(json.loads(GATE.read_text())["samples"])
    assert {f"{family} {reason}" for family, reason in LINKED} == {
        pair for pair, found in pairs.items() if found["passes"]
    }


def _rows(right: int, wrong: int) -> list[dict[str, object]]:
    return [{"reason": "same_event", "right": r} for r in [True] * right + [False] * wrong]


@pytest.mark.parametrize(
    ("right", "wrong", "passes"), [(24, 6, True), (29, 0, False), (79, 21, False)]
)
def test_a_pair_needs_its_rows_and_its_share(right: int, wrong: int, passes: bool) -> None:
    assert (MIN_ROWS, MIN_SHARE) == (30, 0.8)
    found = score([{"family": "js", "rows": _rows(right, wrong)}])
    assert found == {"js same_event": {"rows": right + wrong, "right": right, "passes": passes}}

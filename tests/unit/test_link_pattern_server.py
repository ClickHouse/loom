"""The server's copy of the link pattern's rules and of how it maps a link to an id, held
to the vector file the worker's copy is held to."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain.source_contract import LINK_PATTERN_MAX, check_link_pattern, link_id

_CASES = json.loads(
    (
        Path(__file__).parents[2]
        / "source_worker"
        / "tests"
        / "fixtures"
        / "link_pattern_cases.json"
    ).read_text()
)


@pytest.mark.parametrize("case", _CASES["refused"], ids=lambda case: case["rule"])
def test_a_pattern_is_refused_by_the_first_rule_it_breaks(case: dict[str, Any]) -> None:
    assert check_link_pattern(case["pattern"]) == case["rule"]


@pytest.mark.parametrize("case", _CASES["resolved"], ids=lambda case: case["link"])
def test_a_link_resolves_to_the_id_the_vector_names(case: dict[str, Any]) -> None:
    assert check_link_pattern(case["pattern"]) is None
    assert link_id(case["pattern"], case["link"]) == case["id"]


def test_the_bound_is_the_workers() -> None:
    """Fails when the server's bound on a pattern differs from the worker's, so a
    pattern one copy admits is refused by the other."""
    assert LINK_PATTERN_MAX == 512
    longest = "https://docs.example.com/" + "p" * (LINK_PATTERN_MAX - 29) + "{id}"
    assert len(longest) == LINK_PATTERN_MAX and check_link_pattern(longest) is None
    assert check_link_pattern(longest + "x") == "size"

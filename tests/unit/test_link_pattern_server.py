"""The server's copy of the link pattern's rules and of how it maps a link to an id, held
to the vector file the worker's copy is held to."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from server.knowledge.domain.source_contract import LINK_PATTERN_MAX, check_link_pattern, link_id

_WORKER = Path(__file__).parents[2] / "source_worker"
_CASES = json.loads((_WORKER / "tests" / "fixtures" / "link_pattern_cases.json").read_text())


def _worker_copy() -> ModuleType:
    """The worker's copy, loaded from its file: the worker package is not installed beside
    the server's unit tests, and the module imports nothing outside the standard library."""
    spec = importlib.util.spec_from_file_location(
        "worker_link_pattern", _WORKER / "loom_source_worker" / "link_pattern.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
    worker = _worker_copy()
    assert worker.LINK_PATTERN_MAX == LINK_PATTERN_MAX
    longest = "https://docs.example.com/" + "p" * (LINK_PATTERN_MAX - 29) + "{id}"
    assert len(longest) == LINK_PATTERN_MAX
    for check in (check_link_pattern, worker.check):
        assert check(longest) is None and check(longest + "x") == "size"

"""The helper the unit and the integration tests of the knowledge factory example share:
the example as a module, and the form in which two result documents are compared."""

from __future__ import annotations

import copy
import json
import sys
from typing import Any

from tests.knowledge_factory_example import EXAMPLE, VOLATILE, comparable, load_example

RESULT: dict[str, Any] = {
    "status": "passed",
    "run": {"id": "0a1b2c3d", "org": "an-org", "subjects": {"reviewer": "kf-reviewer"}},
    "stages": [
        {
            "stage": "setup",
            "request_ids": ["a", "b"],
            "revision": {"version": "17", "sha256": "ab"},
        },
        {
            "stage": "run_1",
            "served": {"waited_ms": 0, "governed": True},
            "revision": "not_recorded",
        },
    ],
    "checks": [
        {"name": "refused", "detail": "403", "request_id": "r-1"},
        {"name": "read", "detail": "", "request_id": ""},
    ],
    "observations": {"window_hits": [{"key": "a", "governed": False}]},
    "ids": {"doc_id": None, "promotion_events": ["e-1", "e-2"]},
}


def test_comparable_names_each_volatile_value_and_keeps_the_rest() -> None:
    before = copy.deepcopy(RESULT)
    assert comparable(RESULT) == {
        "status": "passed",
        "run": {"id": "<id>", "org": "<org>", "subjects": {"reviewer": "kf-reviewer"}},
        "stages": [
            # A stage's request ids are dropped: their count grows with every repeated read.
            {"stage": "setup", "revision": {"version": "<version>", "sha256": "<sha256>"}},
            {
                "stage": "run_1",
                "served": {"waited_ms": "<waited_ms>", "governed": True},
                "revision": "not_recorded",
            },
        ],
        "checks": [
            {"name": "refused", "detail": "403", "request_id": "<request_id>"},
            # An empty value stays empty: this check names no request.
            {"name": "read", "detail": "", "request_id": ""},
        ],
        "observations": {"window_hits": "<window_hits>"},
        # A value that is absent stays absent, and the promotions are counted.
        "ids": {"doc_id": None, "promotion_events": ["<promotion_events>"] * 2},
    }
    assert before == RESULT


def test_two_results_compare_equal_when_only_volatile_values_differ() -> None:
    other = copy.deepcopy(RESULT)
    other["run"].update(id="ffffffff", org="another-org")
    other["stages"][0].update(request_ids=["c"], revision={"version": "18", "sha256": "cd"})
    other["checks"][0]["request_id"] = "r-2"
    assert other != RESULT and comparable(other) == comparable(RESULT)
    assert comparable(comparable(RESULT)) == comparable(RESULT)

    for change in (
        lambda found: found.update(status="failed"),
        lambda found: found["checks"][1].update(request_id="r-3"),
        lambda found: found["ids"]["promotion_events"].append("e-3"),
        lambda found: found["stages"][1].update(revision={"version": "19"}),
    ):
        changed = copy.deepcopy(RESULT)
        change(changed)
        assert comparable(changed) != comparable(RESULT)


def test_every_volatile_name_is_a_field_of_the_expected_result() -> None:
    expected = json.loads((EXAMPLE.parent / "knowledge_factory_fixture/expected.json").read_text())
    text = json.dumps(expected["result"])
    assert {name for name in VOLATILE if f'"{name}": ' in text} == VOLATILE
    assert comparable(expected["result"]) == expected["result"]


def test_the_example_loads_as_a_module_that_stays_registered() -> None:
    example = load_example()
    assert example.__file__ == str(EXAMPLE) and callable(example.main)
    assert sys.modules[example.__name__] is example

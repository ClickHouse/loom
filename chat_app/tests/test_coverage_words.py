"""The chat app's coverage words, generated from the server's, give the server's phrase
for every leg, state and reason of tests/fixtures/coverage_phrases.json, so a post names
what an answer did not search in the words of the server's summary sentence."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from loom_chat_app.coverage_words import leg_phrase, leg_words

CASES: list[dict[str, Any]] = json.loads(
    (Path(__file__).parents[2] / "tests/fixtures/coverage_phrases.json").read_text(encoding="utf-8")
)["cases"]


@pytest.mark.parametrize("case", CASES, ids=lambda c: f"{c['leg']}-{c['state']}-{c['reason']}")
def test_each_phrase_is_the_server_s(case: dict[str, Any]) -> None:
    assert leg_phrase(case["leg"], case["state"], case["reason"]) == case["phrase"]


def test_a_live_leg_reads_as_a_live_source_by_name() -> None:
    assert leg_words("live:x") == "live source x"

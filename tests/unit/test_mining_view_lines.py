"""A source's decision mining prints one way in `loom knowledge source inspect` and on the
source card: the CLI's lines against the vectors the dashboard's test reads too
(`sdk/testdata/mining_view_lines.json`), each vector a view the server can answer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from server.cli.knowledge_source_inspect import MINING_REASONS, mining_lines
from server.knowledge.api.models_sources import KnowledgeSourceMiningView
from server.knowledge.domain import mining_defaults

VECTORS: list[dict[str, Any]] = json.loads(
    (Path(__file__).resolve().parents[2] / "sdk/testdata/mining_view_lines.json").read_text()
)


@pytest.mark.parametrize("row", VECTORS, ids=[r["case"] for r in VECTORS])
def test_a_view_prints_its_vector_lines(row: dict[str, Any]) -> None:
    withheld, per_item = row.get("withheld", False), row.get("per_item", False)
    assert mining_lines(row["view"], withheld=withheld, per_item=per_item) == row["lines"]


@pytest.mark.parametrize("row", VECTORS, ids=[r["case"] for r in VECTORS])
def test_every_vector_is_a_view_the_server_answers(row: dict[str, Any]) -> None:
    view = KnowledgeSourceMiningView.model_validate(row["view"])
    withheld, per_item = row.get("withheld", False), row.get("per_item", False)
    shown = mining_lines(view.model_dump(mode="json"), withheld=withheld, per_item=per_item)
    assert shown == row["lines"]


def test_every_stored_reason_has_its_sentence_and_a_vector() -> None:
    assert set(MINING_REASONS) == set(mining_defaults.DEFAULT_REASONS)
    assert {r["view"]["default_reason"] for r in VECTORS} >= set(mining_defaults.DEFAULT_REASONS)


def test_an_answer_without_the_view_prints_nothing() -> None:
    assert mining_lines(None) == []
    assert mining_lines("on") == []


def test_a_reason_a_newer_server_sends_prints_the_switch_alone() -> None:
    lines = mining_lines({"mine_decisions": False, "default_reason": "later", "quiet_period_s": 60})
    assert lines[0] == "Decision mining: off."
    assert lines[-1] == "Quiet period: 1 min (deployment default)"


def test_a_view_missing_its_counts_and_budget_prints_the_paused_budget() -> None:
    assert mining_lines({"mine_decisions": True}) == [
        "Decision mining: on.",
        "Mines everything",
        "Paused: the daily budget is $0.",
        "Quiet period: none (deployment default)",
    ]


def test_an_empty_selection_or_rule_prints_no_field() -> None:
    view = {
        "select": [{"field": "channels", "values": []}, "projects"],
        "exclude": [{"facet": "label", "values": [""]}, None],
    }
    assert mining_lines(view)[1] == "Mines everything"

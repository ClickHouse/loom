"""`loom knowledge vector-search status` words a scope's phase, its progress and its
clusters as the dashboard does: both read frontend/src/lib/vectorStatusProgress.fixture.json,
and vectorMethods.test.ts asserts the dashboard's lines from the same answers.

A defect these fail on: a phase the command line words otherwise than the dashboard, a
phase either side has no word for, a copy line that differs from the dashboard's, a
percentage or a cluster count one side prints and the other does not, a phase one side
shows for a scope that waits for no build (on a default no build reads, or with every
index switched off) or hides for one whose build is coming, a half one side rounds up and
the other to even, a budget figure one side leaves out.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, get_args

from server.cli import knowledge_vector_search as cli
from server.core.vectors.index.methods import MethodPhase
from server.knowledge.domain.vector_search_option import duration_text, size

FIXTURE = Path(__file__).resolve().parents[2] / "frontend/src/lib/vectorStatusProgress.fixture.json"


def _fixture() -> dict[str, Any]:
    fixture: dict[str, Any] = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return fixture


def test_the_phase_words_are_the_dashboards_and_cover_every_phase() -> None:
    assert _fixture()["phase_text"] == cli.PHASE_TEXT
    assert set(cli.PHASE_TEXT) == set(get_args(MethodPhase))


def test_each_answer_prints_the_dashboards_copy_line_phase_percentage_and_clusters() -> None:
    fixture = _fixture()
    printed = [cli.status_lines(status) for status in fixture["statuses"]]
    for lines, (copy, phase, _serving) in zip(printed, fixture["lines"], strict=True):
        assert lines[1] == f"  {copy}"
        assert lines[2].endswith(f"; {phase[:1].lower()}{phase[1:]}")
    assert printed[0][1] == "  Vector copy: backfilling 42% (1,234,567 of 2,939,445 rows)"
    assert (
        printed[0][2] == "  whole namespace: configured ivf; serving ivf; waiting for a build slot"
    )
    assert printed[1][2] == "  whole namespace: configured ivf; serving ivf; clustering 42%"
    assert printed[2][2] == "  whole namespace: configured ivf; serving ivf, 812 clusters; ready"


def test_a_scope_no_build_moves_on_prints_no_phase_as_the_dashboard_shows_none() -> None:
    cases = _fixture()["follows_unbuilt"]
    for case in cases:
        scope = case["scope"]
        assert cli.follows_unbuilt(scope) is case["follows"], scope
        assert cli.no_build_coming(scope) is case["no_build"], scope
        line = cli.scope_line(scope)
        assert line.endswith("; serving codes_first") is case["no_build"], line
    unbuilt, switched_off, coming = (cases[i]["scope"] for i in (0, 3, 4))
    assert cli.scope_line(unbuilt) == "whole namespace: configured ivf; serving codes_first"
    # A graph set while every index is switched off keeps its rows' phase; no build moves it.
    assert (switched_off["source"], switched_off["reason"]) == ("override", "disabled")
    assert cli.scope_line(switched_off) == "whole namespace: configured hnsw; serving codes_first"
    # The graph default the discovery queued waits for a slot, as the dashboard says.
    assert coming["reason"] == "queued"
    assert cli.scope_line(coming) == (
        "whole namespace: configured hnsw; serving codes_first; waiting for a build slot"
    )


def test_a_half_rounds_up_as_the_dashboard_rounds_it() -> None:
    rounding = _fixture()["rounding"]
    for case in rounding["durations"]:
        assert duration_text(case["seconds"]) == case["text"]
    for case in rounding["sizes"]:
        assert size(case["bytes"]) == case["text"]
    for case in rounding["budgets"]:
        assert cli.budget_line({"org_budget": case["org_budget"]}) == [case["line"]]
    for case in rounding["figures"]:
        assert cli.figure(case["n"]) == case["text"], case

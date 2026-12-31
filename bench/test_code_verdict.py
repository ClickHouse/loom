"""Offline checks of the paired decision, including failures and missing evidence."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from bench import code_verdict
from bench.bootstrap import bootstrap_statistic
from bench.code_cost import Row
from bench.code_verdict import Card, Design, verdict
from bench.sdk_issue_resolution import digest


def study() -> tuple[Row, Design, list[Row], list[Card]]:
    protocol = "fixed"
    cells: list[Row] = []
    rows: list[Row] = []
    cards: list[Card] = []
    rubric: dict[str, list[str]] = {}
    for repo in ("one", "two", "three"):
        for known in (True, False):
            task = f"{repo}-{known}"
            rubric[task] = ["owner", "line"]
            for rep in (1, 2):
                for arm in "ADEF":
                    attempt = digest([protocol, task, rep, arm])
                    cell = dict(task=task, arm=arm, repetition=rep, attempt=attempt)
                    cells.append(cell)
                    prefix = "mcp__other__" if arm == "E" else "mcp__loom__"
                    listed = (
                        []
                        if arm == "A"
                        else [prefix + ("read" if arm == "E" else "loom_code_read")]
                    )
                    price = 1.0 if arm == "F" else 2.0
                    rows.append(
                        dict(
                            **cell,
                            repository=repo,
                            protocol=protocol,
                            client="stream",
                            model="one",
                            revision="same",
                            cache_policy="cold",
                            instructions=task,
                            oracle=task,
                            tool_prefix=prefix if arm in "EF" else None,
                            version="v",
                            known_site=known,
                            long=False,
                            multi_file=True,
                            listed=listed,
                            plugins=["clickhouse-loom"] if arm in "DF" else [],
                            hooks=[],
                            pointers_delivered=0,
                            stream_complete=True,
                            tool_calls={},
                            index_verified=True,
                            state="finished",
                            grader_status="graded",
                            resolved=rep == 1,
                            dollars=price,
                            task_dollars=price,
                            server_dollars=0,
                            elapsed_seconds=price * 10,
                        )
                    )
                    cards.append(
                        Card(
                            attempt=attempt,
                            blinded=True,
                            claims={"owner": True, "line": arm == "F"},
                            unsupported=0,
                        )
                    )
    plan = dict(protocol=protocol, cells=cells)
    return plan, Design(plan_digest=digest(plan), min_repositories=3, rubric=rubric), rows, cards


def test_failures_and_unused_tool_sessions_are_in_both_totals() -> None:
    p, d, rows, cards = study()
    result = verdict(p, d, rows, cards, draws=100)
    assert result["criteria_met"]
    assert result["paired_quality"] == {
        arm: {"pairs": 12, "missing_scorecards": [], "losses": [], "passed": True} for arm in "ADE"
    }
    assert result == verdict(p, d, rows[::-1], cards[::-1], draws=100)
    check = result["estimates"]["A"]
    assert check["cost_per_solve"]["value"] == -0.5
    assert check["cost_per_solve"]["clusters"] == 3
    assert check["claim_accuracy_difference"]["lb"] == 0.5
    assert check["better_answers"] and not check["higher_solve_rate"]
    candidate = result["paired_reports"]["A"]["groups"]["all"]["candidate"]
    assert candidate["failed"] == 6 and candidate["no_calls"] == 12
    assert candidate["task_dollars_per_solve"] == 2
    assert result["interval_alpha"] == pytest.approx(0.05 / 19)


@pytest.mark.parametrize(
    "change",
    [
        {"task_dollars": None},
        {"resolved": None},
        {"known_site": None},
        {"index_verified": False},
        {"listed": ["mcp__loom__other"]},
        {"stream_complete": False},
        {"elapsed_seconds": 0},
        {"grader_status": "invalid_setup"},
        {"tool_calls": {"Agent": 1}},
    ],
)
def test_missing_or_wrong_treatments_are_not_wins(change: Row) -> None:
    p, d, rows, cards = study()
    if "known_site" in change:
        # Unknown cohort is recorded for the entire task across arms and repetitions.
        for row in rows:
            if row["task"] == rows[-1]["task"]:
                row.update(change)
    else:
        rows[-1].update(change)
    result = verdict(p, d, rows, cards, draws=30)
    assert result["blocked"] and not result["criteria_met"]


def test_comparator_and_short_tasks_can_veto_a_pooled_win() -> None:
    p, d, rows, cards = study()
    for r in rows:
        if r["arm"] == "E":
            r.update(task_dollars=0.6)
        if r["arm"] == "F":
            r.update(task_dollars=2.1 if r["known_site"] else 0.5)
    result = verdict(p, d, rows, cards, draws=30)
    assert result["estimates"]["A"]["lower_cost"]
    assert not result["estimates"]["E"]["lower_cost"]
    assert not result["cohorts"]["known"]["passed"]
    assert result["cohorts"]["remaining"]["passed"]
    assert not result["criteria_met"]


def test_answer_claims_are_independent_and_required() -> None:
    p, d, rows, cards = study()
    candidates = {row["attempt"] for row in rows if row["arm"] == "F"}
    for row in rows:
        row.update(correct=int(row["arm"] == "F"), unsupported=0)
    for changed in [
        [],
        cards[:-1],
        [c.model_copy(update={"unsupported": 1}) if c.attempt in candidates else c for c in cards],
    ]:
        result = verdict(p, d, rows, changed, draws=40)
        assert not result["estimates"]["A"]["better_answers"] and not result["criteria_met"]
        assert result["estimates"]["A"]["lower_cost"]
    with pytest.raises(ValueError, match="unblinded"):
        verdict(p, d, rows, [cards[0].model_copy(update={"blinded": False})])
    with pytest.raises(ValueError, match="prescribed"):
        verdict(p, d, rows, [cards[0].model_copy(update={"claims": {"owner": True}})])


def test_equal_claim_counts_can_hide_a_lost_answer() -> None:
    plan, design, rows, cards = study()
    control = next(r for r in rows if r["arm"] == "E" and r["repetition"] == 2)
    candidate = digest([plan["protocol"], control["task"], 2, "F"])
    next(c for c in cards if c.attempt == candidate).claims = {"line": True, "owner": False}

    result = verdict(plan, design, rows, cards, draws=100)
    assert result == verdict(plan, design, rows[::-1], cards[::-1], draws=100)
    assert result["estimates"]["E"]["better_answers"]
    check = result["paired_quality"]["E"]
    assert check["losses"] == [
        {
            "control": control["attempt"],
            "candidate": candidate,
            "lost_solve": False,
            "lost_claims": [1],
            "extra_unsupported": 0,
        }
    ]
    assert not check["passed"] and not result["criteria_met"]


def test_a_loss_against_the_shipped_client_blocks_a_pooled_win() -> None:
    plan, design, rows, cards = study()
    control = next(r for r in rows if r["arm"] == "D" and not r["resolved"])
    control["resolved"] = True
    result = verdict(plan, design, rows, cards, draws=50)
    assert result["estimates"]["D"]["no_cost_increase"]
    assert all(result["paired_quality"][arm]["passed"] for arm in "AE")
    check = result["paired_quality"]["D"]
    assert check["losses"][0]["lost_solve"] and not result["criteria_met"]
    incomplete = [c for c in cards if c.attempt != control["attempt"]]
    missing = verdict(plan, design, rows, incomplete, draws=50)["paired_quality"]["D"]
    assert missing["missing_scorecards"] == [control["attempt"]]
    assert missing["losses"][0]["lost_solve"]
    assert "lost_claims" not in missing["losses"][0]


def test_fewer_unsupported_claims_elsewhere_do_not_cover_an_increase() -> None:
    plan, design, rows, cards = study()
    comparisons = {r["attempt"] for r in rows if r["arm"] in "ADE"}
    for card in cards:
        card.unsupported = int(card.attempt in comparisons)
    first = next(c for c in cards if c.attempt not in comparisons)
    first.unsupported = 2
    result = verdict(plan, design, rows, cards, draws=50)
    assert result["estimates"]["A"]["better_answers"]
    assert result["paired_quality"]["A"]["losses"][0]["extra_unsupported"] == 1
    assert not result["criteria_met"]


@pytest.mark.parametrize("arm", list("ADEF"))
def test_one_missing_card_blocks_the_decision_even_for_the_shipped_client(arm: str) -> None:
    plan, design, rows, cards = study()
    missing = next(r["attempt"] for r in rows if r["arm"] == arm)
    result = verdict(plan, design, rows, [c for c in cards if c.attempt != missing], draws=50)
    for ref, check in result["paired_quality"].items():
        affected = arm in (ref, "F")
        assert check["missing_scorecards"] == ([missing] if affected else [])
        assert check["passed"] != affected
    assert not result["criteria_met"]


def test_no_solve_or_too_few_repositories_is_inconclusive() -> None:
    p, d, rows, cards = study()
    for r in rows:
        if r["arm"] == "A":
            r.update(resolved=False)
    result = verdict(p, d, rows, cards, draws=40)
    assert not result["criteria_met"] and "reason" in result["estimates"]["A"]["cost_per_solve"]
    result = verdict(p, d.model_copy(update={"min_repositories": 4}), rows, cards, draws=40)
    assert not result["criteria_met"]
    assert result["estimates"]["E"]["verified_seconds"]["reason"] == "too few repositories"


def test_failures_increase_elapsed_and_billing_without_changing_time_on_success() -> None:
    p, d, rows, cards = study()
    for r in rows:
        if r["arm"] == "F" and not r["resolved"]:
            r.update(elapsed_seconds=80, task_dollars=7)
    result = verdict(p, d, rows, cards, draws=30)
    cost = result["estimates"]["A"]
    assert cost["verified_seconds"]["value"] == -0.5 and cost["elapsed_per_solve"]["value"] > 0
    assert not cost["faster"] and not cost["lower_cost"]


def test_incomplete_plan_and_controls_are_rejected() -> None:
    p, d, rows, cards = study()
    with pytest.raises(ValueError, match="assignment plan"):
        verdict({**p, "cells": p["cells"][1:]}, d, rows, cards)
    with pytest.raises(ValueError, match="receipt"):
        verdict(p, d, rows[1:], cards)
    with pytest.raises(ValueError, match="controls"):
        verdict(p, d, [*rows[:-1], dict(rows[-1], client="other")], cards)
    with pytest.raises(ValueError, match="preregistration"):
        verdict(p, d, [*rows[:-1], dict(rows[-1], task="other")], cards)


def test_cli_reconciles_external_invoices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    p, d, rows, cards = study()
    (tmp_path / "plan.json").write_text(json.dumps(p))
    (tmp_path / "design").write_text(d.model_dump_json())
    (tmp_path / "receipts.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    (tmp_path / "cards").write_text("".join(c.model_dump_json() + "\n" for c in cards))
    (tmp_path / "ledger").write_text(
        "".join(
            json.dumps(
                dict(
                    attempt=r["attempt"],
                    includes_children=True,
                    client=dict(complete=True, billed_usd=r["dollars"]),
                    server=dict(complete=True, billed_usd=3 if r["arm"] == "F" else 0),
                )
            )
            + "\n"
            for r in rows
        )
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["verdict", ".", "design", "ledger", "cards"])

    def short_run(*args: Any, **kwargs: Any) -> Any:
        return bootstrap_statistic(*args, **{**kwargs, "resamples": 50})

    monkeypatch.setattr(code_verdict, "bootstrap_statistic", short_run)
    code_verdict.main()
    data = json.loads(capsys.readouterr().out)
    assert data["estimates"]["A"]["cost_per_solve"]["value"] == 1
    assert not data["criteria_met"]


def test_candidate_search_needs_observed_work_and_keeps_unused_attempts():
    p, d, rows, cards = study()
    captures = []
    for item in [*p["cells"], *rows]:
        if item["arm"] == "F":
            item["candidate_search"] = dict(connectivity="pagerank")
    d.plan_digest = digest(p)
    for row in rows:
        if row["arm"] == "F":
            captures.append(
                code_verdict.Capture(attempt=row["attempt"], complete=True, searches=[])
            )
    assert verdict(p, d, rows, cards, draws=100)["blocked"][
        "missing candidate search capture"
    ] == len(captures)

    def grade():
        return verdict(p, d, rows, cards, draws=100, captures=captures)

    assert not grade()["criteria_met"]
    graph = code_verdict.Search(
        connectivity="pagerank",
        work={"connectivity_pagerank": 1, "connectivity_candidates": 2},
    )
    captures[0].searches.append(graph)
    good = grade()
    assert good["criteria_met"]
    assert good["candidate_search"]["unused"] == len(captures) - 1
    captures[-1].complete = False
    assert "incomplete candidate search capture" in grade()["blocked"]
    captures[-1].complete = True
    graph.work["connectivity_sampled"] = 1
    assert "no observed graph ranking with candidates" in grade()["blocked"]
    graph.work["connectivity_support"] = 1
    with pytest.raises(ValueError, match="ranking counters"):
        grade()
    graph.work.clear()
    captures.append(captures[0])
    with pytest.raises(ValueError, match="duplicate"):
        grade()
    captures[-1] = code_verdict.Capture(attempt="outside", complete=True, searches=[])
    with pytest.raises(ValueError, match="foreign"):
        grade()


@pytest.mark.parametrize("arm,on_plan", [("D", False), ("D", True), ("F", False)])
def test_foreign_candidate_policy_cannot_pass_as_control(tmp_path, arm, on_plan):
    plan, design, rows, cards = study()
    row = next(r for r in rows if r["arm"] == arm)
    row["candidate_search"] = {"connectivity": "weighted"}
    if on_plan:
        next(c for c in plan["cells"] if c["attempt"] == row["attempt"])["candidate_search"] = row[
            "candidate_search"
        ]
        design.plan_digest = digest(plan)
    with pytest.raises(ValueError, match="candidate search"):
        verdict(plan, design, rows, cards, draws=10)
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    (tmp_path / "receipts.jsonl").write_text(json.dumps(row) + "\n")
    with pytest.raises(ValueError, match="candidate search"):
        code_verdict.attempts(tmp_path)

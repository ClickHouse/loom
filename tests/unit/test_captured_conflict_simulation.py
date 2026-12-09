from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from scripts.ops import simulate_captured_conflicts as simulation


@pytest.mark.parametrize(
    ("outcomes", "daily_budget", "arrival_day", "judged", "failed", "pending"),
    [
        ([0.5], 1, 0, 1, 0, 0),
        ([0.0, 0.5], 2, 0, 1, 0, 0),
        ([0.0] * (simulation.MAX_ATTEMPTS - 1) + [0.5], 1, 0, 1, 0, 0),
        ([0.0] * simulation.MAX_ATTEMPTS, 1, 0, 0, 1, 0),
        ([0.0, 0.5], 1, simulation.DAYS - 2, 1, 0, 0),
        ([0.0], 1, simulation.DAYS - 1, 0, 0, 1),
    ],
)
def test_resolver_attempts_and_review_backlog(
    monkeypatch: pytest.MonkeyPatch,
    outcomes: list[float],
    daily_budget: int,
    arrival_day: int,
    judged: int,
    failed: int,
    pending: int,
) -> None:
    draws = iter(outcomes)
    candidate = simulation.Case(
        "plugin_contradiction", "plugin", simulation.cr.CONTRADICTION, 0.99, origin="codex"
    )
    monkeypatch.setattr(
        simulation,
        "_cases",
        lambda seed, candidates, day: [candidate] if day == arrival_day else [],
    )
    monkeypatch.setattr(
        simulation,
        "random",
        SimpleNamespace(Random=lambda seed: SimpleNamespace(random=draws.__next__)),
    )
    scenario = simulation.Scenario("controlled", 1, daily_budget, 0)

    result = simulation._scenario(scenario, seed=2077, captured_policy=False)

    assert next(draws, None) is None
    assert result["resolver_judged"] == judged
    assert result["failed_resolver_jobs"] == failed
    assert result["resolver_pending"] == pending
    assert result["retries"] == len(outcomes) - 1
    assert result["processing_latency_seconds"] == pytest.approx(
        (len(outcomes) / simulation.CONCURRENCY) * 0.8
    )
    assert result["conflicted_rows"] == 2
    assert result["audit_records_created"] == judged
    assert result["human_reviewable_pairs"] == judged + failed
    assert result["backlog_growth"] == judged + failed


def test_seven_day_simulation_is_reproducible_and_checks_policy_invariants() -> None:
    first = simulation.run(seed=2077, review_capacity_per_sitting=2000)
    second = simulation.run(seed=2077, review_capacity_per_sitting=2000)

    assert first == second
    assert first["days"] == 7
    assert first["assumptions"]["namespace_conflict_policy"] == "manual_review"
    assert all(first["checks"].values())
    defaults = first["default_policy"]
    opted_in = first["opt_in_capture_policy"]
    assert len(defaults) == len(opted_in) == 3
    for baseline, enabled in zip(defaults, opted_in, strict=True):
        assert enabled["policy_automatically_settled"] > 0
        assert enabled["human_reviewable_pairs"] < baseline["human_reviewable_pairs"]
        assert enabled["genuine_contradictions_settled"] == 0
        assert enabled["backlog_growth"] == 0


def test_simulation_cli_reports_backlog_when_capacity_is_low(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        sys, "argv", ["simulate_captured_conflicts", "--review-capacity-per-sitting", "100"]
    )

    simulation.main()

    report = json.loads(capsys.readouterr().out)
    assert report["days"] == 7
    assert not report["checks"]["review_backlog_fits_configured_capacity"]
    light = next(
        scenario for scenario in report["opt_in_capture_policy"] if scenario["scenario"] == "light"
    )
    assert light["review_capacity_per_sitting"] == 100
    assert light["backlog_growth"] > 0
    assert light["backlog_growth"] == light["human_reviewable_pairs"] - 100

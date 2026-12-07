from __future__ import annotations

from scripts.ops.simulate_captured_conflicts import run


def test_seven_day_simulation_is_reproducible_and_checks_policy_invariants() -> None:
    first = run(seed=2077, review_capacity_per_sitting=2000)
    second = run(seed=2077, review_capacity_per_sitting=2000)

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

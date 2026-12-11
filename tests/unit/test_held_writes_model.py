"""The held-writes state model (`held_writes_model.py`) as a test.

Each design rule the model checks is one flag; with the rule flipped, a small scenario
reaches the named violation, so the model still tells the rule apart from its absence.
The design itself passing its smaller scenarios takes about a minute each (marked `slow`:
`-m "not slow"` skips them, and CI runs them with the unit suite), as does each scenario a
rule is caught in only after a few seconds; the two largest are the script's. Six rules are
caught only by the full scenarios (`python3 tests/unit/held_writes_model.py
--mutation-sweep`): the erased-ids, blacklist and policy-generation re-checks, a delete or
pin committing directly, and the lease fence and one-verdict guard, each of which covers
the other.
"""

from __future__ import annotations

import contextlib
import io
from collections.abc import Iterator

import pytest

from tests.unit import held_writes_model as model

# (rule flipped, the scenario that catches it, the violation it reaches)
_FAST = [
    ("verdict_with_head", "erasure-N", "head_moves_only_with_admitted_verdict"),
    ("supersede_check", "bounds", "older_held_superseded_by_newer_commit"),
    ("rechecks_in_commit", "bounds", "older_held_superseded_by_newer_commit"),
    ("recheck_erasure_ledger", "erasure-N-1", "no_erased_content_served"),
    ("erase_held_rows", "erasure-N", "erased_held_content_removed_within_bound"),
    ("held_erasure_sweep", "erasure-N-1", "erased_held_content_removed_within_bound"),
    ("match_on_completion", "erasure-N-1", "no_erased_content_served"),
    ("defer_on_unfinished_erasure", "erasure-N-1", "no_erased_content_served"),
    ("held_bounds", "bounds-ns", "held_bounds_respected"),
    ("ns_bound_check", "bounds-ns", "held_bounds_respected"),
    ("bound_before_store", "bounds-ns", "answer_503_stores_nothing"),
    ("held_not_a_revision", "erasure-N", "held_content_published_only_after_admitted"),
    ("bound_check_in_hold_txn", "bounds-ns", "held_bounds_respected"),
    ("org_bound_lock", "bounds", "held_bounds_respected"),
    ("idempotent_held_answer", "erasure-N", "idempotent_retry_replays_held"),
    ("bulk_set_not_held", "bounds", "delete_pin_bulk_never_held"),
]
_SLOW = [("admit_in_commit_order", "erasure-N-1", "held_admitted_in_commit_order")]


@pytest.fixture(autouse=True)
def _design() -> Iterator[None]:
    yield
    model.DESIGN.clear()
    model.DESIGN.update(model.DEFAULT_DESIGN)


def _run(scenario: str, *flipped: str) -> tuple[bool, str | None]:
    for name in flipped:
        model.DESIGN[name] = not model.DEFAULT_DESIGN[name]
    with contextlib.redirect_stdout(io.StringIO()):
        ok, _states, _secs, violation = model.run_all(verbose=False, only=[scenario])
    return ok, violation


def test_every_rule_is_checked_here_or_named_as_caught_only_by_the_full_run() -> None:
    full_run_only = {
        "recheck_erased_ids",
        "recheck_blacklist",
        "recheck_policy_generation",
        "delete_pin_direct",
        "lease_fence",
        "verdict_once",
    }
    tested = {rule for rule, _, _ in _FAST + _SLOW}
    assert tested | full_run_only == set(model.DEFAULT_DESIGN)
    assert not tested & full_run_only
    assert all(model.DEFAULT_DESIGN.values())


@pytest.mark.parametrize(("rule", "scenario", "violation"), _FAST)
def test_a_flipped_rule_reaches_its_violation(rule: str, scenario: str, violation: str) -> None:
    assert _run(scenario, rule) == (False, violation)


@pytest.mark.slow
@pytest.mark.parametrize(("rule", "scenario", "violation"), _SLOW)
def test_a_flipped_rule_reaches_its_violation_in_a_larger_scenario(
    rule: str, scenario: str, violation: str
) -> None:
    assert _run(scenario, rule) == (False, violation)


@pytest.mark.slow
def test_the_lease_fence_and_the_one_verdict_guard_cover_each_other() -> None:
    assert _run("erasure-N", "lease_fence") == (True, None)
    assert _run("erasure-N", "verdict_once") == (True, None)


# The design's own runs of about a minute or less; `order` and `erasure-policy` take a few
# minutes each and are the script's.
_DESIGN_RUNS = ["erasure-N", "erasure-N-1", "bounds", "bounds-ns"]


@pytest.mark.slow
@pytest.mark.parametrize("scenario", _DESIGN_RUNS)
def test_the_design_keeps_every_invariant(scenario: str) -> None:
    assert _run(scenario) == (True, None)


def test_the_design_runs_name_scenarios_of_the_model() -> None:
    assert set(_DESIGN_RUNS) <= {sc["name"] for sc in model.SCENARIOS}

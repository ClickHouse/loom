"""The latency objective from `sli_minute` rows (`server.insights.domain.objectives`) judges
each scenario of the chart's promtool cases (deploy/helm/loom/rules/tests/
objectives.test.yaml) as the rules do, on the windows `ops_store.request_objectives` sums:
every minute from the window's start, with the rollup's newest two minutes not folded yet."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from server.insights.domain import objectives
from server.insights.domain.objectives import Calls, burn, burn_state

ROOT = Path(__file__).resolve().parents[2]
RULES = ROOT / "deploy" / "helm" / "loom" / "rules" / "objectives.rules.yaml"
# The rollup folds a row 70 to 130 seconds after ClickHouse took it.
LAG_MIN = 2

Rows = dict[tuple[str, int], tuple[int, int]]


def _state(rows: Rows, cls: str, now: int) -> str:
    """The class's state at minute `now`, from the minutes the rollup holds by then."""

    def calls(minutes: int) -> Calls:
        held = range(max(0, now - minutes), now - LAG_MIN)
        return Calls(
            ok=sum(rows.get((cls, m), (0, 0))[0] for m in held),
            slow=sum(rows.get((cls, m), (0, 0))[1] for m in held),
        )

    return burn_state(calls(5), calls(30), calls(60), calls(360))


def _steady(cls: str, ok: int, slow: int, minutes: int = 480) -> Rows:
    return {(cls, m): (ok, slow) for m in range(minutes)}


def _every(cls: str, n: int) -> Rows:
    """One ok call every `n` minutes, each over its budget."""
    return {(cls, m): (1, 1) if m % n == 0 else (0, 0) for m in range(480)}


def _recovery() -> Rows:
    rows = {("write", m): (100, 20) for m in range(70)}
    rows.update({("write", m): (100, 1) for m in range(70, 480)})
    return rows


# (scenario, rows, [(minute, class, state)]), the promtool cases' latency verdicts.
CASES = [
    ("20% over budget", _steady("write", 100, 20), [(70, "write", "fast_burn")]),
    (
        "1% over budget",
        _steady("write", 100, 1),
        [(70, "write", "within"), (420, "write", "within")],
    ),
    ("8% over budget", _steady("search", 100, 8), [(420, "search", "slow_burn")]),
    (
        "one burning class",
        {**_steady("read", 100, 30), **_steady("write", 100, 1)},
        [(70, "read", "fast_burn"), (70, "write", "within")],
    ),
    # 15 an hour: the 6-hour window passes 20 calls, the hour never does.
    (
        "under 20 ok calls an hour",
        _every("write", 4),
        [(70, "write", "within"), (420, "write", "slow_burn")],
    ),
    ("under 20 ok calls in 6 hours", _every("write", 100), [(420, "write", "within")]),
    (
        "no slow calls",
        _steady("write", 100, 0),
        [(70, "write", "within"), (420, "write", "within")],
    ),
    # sli_minute's ok calls leave the refusals out, so 50 ok calls a minute beside 50
    # client errors burn as 50 alone.
    ("refusals beside 20% over budget", _steady("write", 50, 10), [(70, "write", "fast_burn")]),
    ("recovery", _recovery(), [(70, "write", "fast_burn"), (80, "write", "slow_burn")]),
]


@pytest.mark.parametrize(
    ("rows", "checks"), [(r, c) for _, r, c in CASES], ids=[n for n, _, _ in CASES]
)
def test_the_rows_give_the_verdicts_the_rules_give(
    rows: Rows, checks: list[tuple[int, str, str]]
) -> None:
    assert [(at, cls, _state(rows, cls, at)) for at, cls, _ in checks] == checks


def test_a_window_with_no_ok_calls_burns_nothing() -> None:
    none = Calls(ok=0, slow=0)
    assert none.share == 0.0
    assert burn_state(none, none, none, none) == "within"
    assert burn(Calls(ok=200, slow=40)) == 20.0
    assert burn(none) == 0.0


def test_the_thresholds_are_the_charts() -> None:
    """The latency rules compare each window's share with the module's thresholds and
    floor the long window at its number of ok calls."""
    (group,) = yaml.safe_load(RULES.read_text(encoding="utf-8"))["groups"]
    rules = {r["alert"]: r["expr"] for r in group["rules"]}

    def compared(expr: str) -> tuple[set[float], set[int]]:
        shares = {float(x) for x in re.findall(r"\)\s*> ([0-9.]+)", expr)}
        floors = {int(x) for x in re.findall(r">= ([0-9]+)", expr)}
        return shares, floors

    assert compared(rules["LoomLatencyBudgetFastBurn"]) == (
        {objectives.FAST_BURN_SHARE},
        {objectives.MIN_OK_CALLS},
    )
    assert compared(rules["LoomLatencyBudgetSlowBurn"]) == (
        {objectives.SLOW_BURN_SHARE},
        {objectives.MIN_OK_CALLS},
    )
    assert objectives.FAST_BURN_SHARE == pytest.approx(14.4 * objectives.OBJECTIVE_SHARE)
    assert objectives.SLOW_BURN_SHARE == pytest.approx(6 * objectives.OBJECTIVE_SHARE)

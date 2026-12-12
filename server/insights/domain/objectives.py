"""The latency objective judged from `loom_telemetry.sli_minute`, for `ops.incidents` in the
ClickHouse-only mode.

The objective is 99% of a class's ok calls within their op's latency budget over 30 days:
`sli_minute.slow` counts an ok call over its budget, as `loom.over_budget` marks it on
`loom.requests`. A class burns its error budget fast when its share of slow calls passes
14.4 times the 1% the objective leaves over 1 hour and over 5 minutes, with at least 20 ok
calls in the hour, and slowly when it passes 6 times over 6 hours and over 30 minutes, with
20 ok calls in 6 hours. These are the chart's LoomLatencyBudgetFastBurn and
LoomLatencyBudgetSlowBurn (deploy/helm/loom/rules/objectives.rules.yaml), so a deployment
without Prometheus, Lite included, reads the states its rules would fire on.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

BurnState = Literal["within", "slow_burn", "fast_burn"]

# not a setting: the objective's share of slow calls, the same in the chart's rules
OBJECTIVE_SHARE = 0.01
# not a setting: 14.4 and 6 times OBJECTIVE_SHARE, the chart's thresholds
FAST_BURN_SHARE = 0.144
# not a setting: the chart's slow-burn threshold
SLOW_BURN_SHARE = 0.06
# not a setting: the chart's floor of ok calls in a burn's long window
MIN_OK_CALLS = 20


@dataclass(frozen=True)
class Calls:
    """A class's ok calls in a window, and how many of them were slow."""

    ok: int
    slow: int

    @property
    def share(self) -> float:
        return self.slow / self.ok if self.ok else 0.0


def burn(hour: Calls) -> float:
    """How many times the objective's share the hour's slow calls are."""
    return round(hour.share / OBJECTIVE_SHARE, 2)


def burn_state(m5: Calls, m30: Calls, h1: Calls, h6: Calls) -> BurnState:
    """`fast_burn`, `slow_burn` or `within`, as the chart's rules judge the same windows."""

    def burning(long: Calls, short: Calls, share: float) -> bool:
        return long.ok >= MIN_OK_CALLS and long.share > share and short.share > share

    if burning(h1, m5, FAST_BURN_SHARE):
        return "fast_burn"
    if burning(h6, m30, SLOW_BURN_SHARE):
        return "slow_burn"
    return "within"

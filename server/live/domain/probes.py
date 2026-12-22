"""What one golden-parameter probe of an approved live operation found, from the outcome
of its call, and the count of failing probes in a row its operation row keeps.

A probe reads `ok` when the call answered and `failing` when the target refused or failed
it, with a fixed reason, never the target's text. An outcome that says nothing of the
operation itself (a rate limit, a skip, an open breaker, a registration that does not
serve, an operation gone since the read) is no outcome: the probe writes nothing, so the
next pass probes it again and its count of failures neither grows nor resets.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

from server.live.domain import outcomes
from server.live.domain.model import LegResult

ProbeState = Literal["ok", "failing"]

# The stored count's ceiling: the UInt16 column's.
FAILURES_MAX: Final = 65_535  # not a setting: the column's type bounds it
# The refusals before a run that fail a probe: the golden parameters no longer bind, or
# the call would read more than its ceiling.
_REFUSED: Final[Mapping[str, str]] = {
    "estimate_over_budget": "estimate_over_budget",
    "param_invalid": "param_invalid",
    "required_filter_missing": "param_invalid",
}


@dataclass(frozen=True, slots=True)
class ProbeOutcome:
    state: ProbeState
    # "" when ok; else `deadline`, `estimate_over_budget`, `param_invalid` or
    # `upstream_error:<class>` (`outcomes.UpstreamClass`).
    reason: str = ""


_OK: Final = ProbeOutcome("ok")


def probe_outcome(result: LegResult) -> ProbeOutcome | None:
    """What the probe call `result` says of its operation; None when it says nothing."""
    state, reason = result.state, result.reason
    # An answer, one the engine stopped at its own bound on its rows included.
    if outcomes.breaker_verdict(state, reason) == "ok":
        return _OK
    if reason == "upstream_error":
        return ProbeOutcome("failing", f"upstream_error:{result.detail.get('class') or 'other'}")
    if state == "cut_off" and reason == "deadline":
        return ProbeOutcome("failing", "deadline")
    refused = _REFUSED.get(reason or "") if state == "refused" else None
    return ProbeOutcome("failing", refused) if refused else None


def next_failures(previous: int, outcome: ProbeOutcome) -> int:
    """The failing probes in a row after `outcome`: one more on `failing`, held at
    FAILURES_MAX, and 0 on `ok`."""
    return min(previous + 1, FAILURES_MAX) if outcome.state == "failing" else 0

"""The advice on one pending proposal, and the reasons for it.

The advice is what the policy's thresholds say (`ready`), with `accept` emptied by a
blocker: a recorded conflict, a harm report, usage counters that could not be read, or a
`high` row, whose text a listing does not serve. A rejection has one source, the policy's
fail limit, and no blocker removes it. Every row carries at least one reason, in one fixed
order: what decides, what blocks an acceptance, what informs.

Advice is not a decision: nothing here changes what `memory.proposal_decide` allows.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Literal, NamedTuple

Advice = Literal["", "accept", "reject"]

# not a setting: the threshold of a label, not of a behaviour; nothing is retired by it
STALE_AFTER_DAYS = 14

# Each code with the title every client shows for it, in the order a row lists them.
REASON_TITLES: dict[str, str] = {
    "policy_ready": "Meets the evidence thresholds",
    "policy_reject": "At the failed-run limit",
    "contradicts_fact": "A conflict is recorded",
    "harm_reported": "A harm report is recorded",
    "usage_unread": "Usage counters unread",
    "sensitive": "Marked sensitive",
    "policy_unmet": "Evidence thresholds not met",
    "untested": "No graded run relied on it",
    "stale": f"Waiting {STALE_AFTER_DAYS} days, never used",
}
_BLOCKERS = frozenset({"contradicts_fact", "harm_reported", "usage_unread", "sensitive"})


class Reason(NamedTuple):
    code: str
    title: str


def advise(
    *,
    ready: str,
    graded_passes: int,
    graded_fails: int,
    conflict_with: Sequence[str],
    harm_count: int,
    used_count: int,
    sensitivity: str,
    usage_read: bool,
    created_at: datetime | None,
    now: datetime,
) -> tuple[Advice, list[Reason]]:
    """The advice and its reasons for a proposal with these served fields. `usage_read`
    is false when the usage counters could not be read: their zeros then say nothing, so
    the row is neither advised `accept` nor called unused. `created_at` and `now` are
    naive UTC."""
    graded = graded_passes + graded_fails > 0
    waited = created_at is not None and now - created_at >= timedelta(days=STALE_AFTER_DAYS)
    holds = {
        "policy_ready": ready == "accept",
        "policy_reject": ready == "reject",
        "contradicts_fact": bool(conflict_with),
        "harm_reported": harm_count > 0,
        "usage_unread": not usage_read,
        "sensitive": sensitivity == "high",
        "policy_unmet": graded and not ready,
        "untested": not graded,
        "stale": waited and usage_read and used_count == 0,
    }
    codes = [code for code in REASON_TITLES if holds[code]]
    advice: Advice = ""
    if ready == "reject":
        advice = "reject"
    elif ready == "accept" and _BLOCKERS.isdisjoint(codes):
        advice = "accept"
    return advice, [Reason(code, REASON_TITLES[code]) for code in codes]

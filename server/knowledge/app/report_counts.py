"""A namespace's open problem reports as other parts of the server read them: how many
wait, by kind and since when, and which memory rows and documents they are about.

Open is `OPEN_STATES`. Each function is one statement of `server/knowledge/store/reports.py`
and keeps nothing. Neither authorizes anybody: the caller has authorized its own caller
for the `(org, namespace)` it passes. Neither catches a failed read: what the client
raises reaches the caller, which then says the answer is unavailable, never zero. The
answers hold counts, a time, report ids, keys and identity tuples, and no word of a report.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.knowledge.store import reports as store


@dataclass(frozen=True, slots=True)
class OpenReportCounts:
    """The open reports of a namespace by kind, and when the oldest was filed: the stored
    time, a naive datetime in UTC, None when no report is open."""

    missing: int
    incorrect: int
    outdated: int
    oldest_at: datetime | None

    @property
    def total(self) -> int:
        return self.missing + self.incorrect + self.outdated


@dataclass(frozen=True, slots=True)
class ReportedTarget:
    """A memory row or a document with an open `incorrect` or `outdated` report: how many
    (`reports`) and the newest one's id. A memory is one row identity; a document's three
    identity fields are ''. A document read in a mirrored copy is `mirrored` and has no
    `key`: its address is served only to a reader of that copy, and no reader is known here.
    The address of the namespace's own document is the stored one, unchecked."""

    kind: str
    key: str
    agent: str
    user_id: str
    session_id: str
    reports: int
    newest_report_id: str
    mirrored: bool


@dataclass(frozen=True, slots=True)
class ReportedTargets:
    """The reported targets, most reports first, and whether more exist than the cap."""

    targets: tuple[ReportedTarget, ...]
    filled: bool


async def open_report_counts(org: str, namespace: str) -> OpenReportCounts:
    """The namespace's open reports by kind. A namespace with no report, or one that does
    not exist, answers three zeros and no time."""
    row = await store.open_counts(org, namespace)
    return OpenReportCounts(
        missing=int(row["missing"]),
        incorrect=int(row["incorrect"]),
        outdated=int(row["outdated"]),
        oldest_at=row["oldest_at"],
    )


def _target(row: dict[str, Any]) -> ReportedTarget:
    return ReportedTarget(
        kind=str(row["target_kind"]),
        key=str(row["shown_key"]),
        agent=str(row["at_agent"]),
        user_id=str(row["at_user"]),
        session_id=str(row["at_session"]),
        reports=int(row["reports"]),
        newest_report_id=str(row["newest"]),
        mirrored=bool(row["mirrored"]),
    )


async def reported_targets(org: str, namespace: str, cap: int) -> ReportedTargets:
    """The first `cap` reported targets of the namespace, most open reports first, in an
    order two calls agree on. The read asks for one row over the cap: getting it means
    more targets are reported than the answer holds (`filled`). A target is listed while
    its report is open, whether or not its memory or document still exists."""
    if cap < 1:
        # `LIMIT 0` would answer "no target" for a namespace that has some.
        raise ValueError(f"cap must be at least 1, got {cap}")
    rows = await store.open_on_targets(org, namespace, cap + 1)
    return ReportedTargets(tuple(_target(r) for r in rows[:cap]), filled=len(rows) > cap)

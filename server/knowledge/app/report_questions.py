"""A missing-knowledge report as a question: what the curator's `assist` pass reads of
the namespace's reports.

A `missing` report with no target says the namespace holds no answer to its writer's
question. While it is `open` or `taken` the pass may draft an answer to it from a shared
document. The pass reads the reports through the two functions here and nothing else of
the report plane: one statement a pass, and one point read before a draft is stored
(docs/architecture/knowledge-reports.md).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from server.knowledge.store import reports as store

# What `still_open` answers of a report.
OPEN = "open"
CLOSED = "closed"
GONE = "gone"
# The states a report can still get a drafted answer in. `needs_evidence` waits for its
# reporter, and a final state is decided.
_DRAFTABLE_STATES = ("open", "taken")


@dataclass(frozen=True, slots=True)
class ReportQuestion:
    """One open missing-knowledge report, as the pass reads it."""

    report_id: str
    # The reporter's words, whole.
    problem: str
    created_at: datetime


async def open_missing_questions(
    org: str, namespace: str, day: date, limit: int
) -> list[ReportQuestion]:
    """Up to `limit` of the namespace's open missing-knowledge reports, oldest filed
    first. Which ones a namespace with more than `limit` gives changes with `day`
    (`store.open_missing`)."""
    rows = await store.open_missing(org, namespace, day, limit)
    return [ReportQuestion(str(r["report_id"]), str(r["problem"]), r["created_at"]) for r in rows]


async def still_open(org: str, namespace: str, report_id: str) -> str:
    """Whether the report can still get a drafted answer: `gone` when no row is held,
    `open` for a `missing` report with no target that is `open` or `taken`, else
    `closed`."""
    row = await store.latest(org, namespace, report_id)
    if row is None:
        return GONE
    waiting = row["kind"] == "missing" and not row["target_kind"]
    return OPEN if waiting and row["state"] in _DRAFTABLE_STATES else CLOSED

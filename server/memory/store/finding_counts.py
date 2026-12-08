"""Repository for `loom.namespace_finding_counts` (migration 159): the finding counts
the curator's scheduled pass stores, one row per (org, namespace, UTC day). The newest
pass of a day is the day's row."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from server.core.ch import get_client
from server.memory.domain.finding_counts import Counts

COLUMNS = (
    "org",
    "namespace",
    "day",
    "computed_at",
    "counts",
    "severity",
    "rule_versions",
    "rules_run",
    "rules_skipped",
    "complete",
    "version",
)


def row(
    org: str, namespace: str, started_s: int, computed_at: datetime, counts: Counts
) -> dict[str, Any]:
    """The row of the pass that started at `started_s`. Its day is the UTC date of that
    second and its version the second itself, which rises with every pass of a
    namespace: a later pass of the day replaces the row whatever a replica's clock
    reads."""
    return {
        "org": org,
        "namespace": namespace,
        "day": datetime.fromtimestamp(started_s, UTC).date(),
        "computed_at": computed_at,
        "counts": counts.counts,
        "severity": counts.severity,
        "rule_versions": counts.rule_versions,
        "rules_run": counts.rules_run,
        "rules_skipped": counts.rules_skipped,
        "complete": int(counts.complete),
        "version": started_s,
    }


async def store(
    org: str, namespace: str, started_s: int, computed_at: datetime, counts: Counts
) -> None:
    """Write the pass's row."""
    await get_client().insert(
        "loom.namespace_finding_counts", [row(org, namespace, started_s, computed_at, counts)]
    )

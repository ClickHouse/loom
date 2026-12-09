"""Windows queued for the audit verifier to verify again.

`loom reconcile` publishes audit rows again after a ClickHouse restore, each with the
`ts` of its first commit, which the verifier's watermark may have passed long ago. It
queues their windows here; the verifier merges the queue when it reads its progress
(server/insights/workers/audit_verifier.py). The queue is its own append-only row, so
a reconcile that runs beside a live verifier (`--allow-live`) never races the
verifier's write of its progress.
"""

from __future__ import annotations

from typing import Any

from server.insights.domain.audit_verify import REQUEUE_EVENT
from server.observability import audit


async def requeue(starts: list[int], *, ch: Any = None) -> None:
    """Queue the windows starting at `starts` (epoch seconds) for a re-scan. Raises
    when the row is not written."""
    await audit.emit_strict(
        REQUEUE_EVENT,
        org="-",
        namespace="-",
        actor="loom-reconcile",
        subject={"starts": sorted(set(starts))},
        ch=ch,
    )

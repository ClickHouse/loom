"""A task event that became visible more than the cursor lag (`LAG_SECONDS`) after its seq:
a cursor read of its scope may have passed the seq before the event could be read, behind a
later event or at the bound of a read of a quiet scope, and skipped it for good. Each is
logged and counted, whether its write was a Postgres commit (`pg_tasks.writing`) or an
insert straight into ClickHouse (`repo.count_late`)."""

from __future__ import annotations

import logging

from server.observability import metrics

log = logging.getLogger(__name__)


def note(age_s: float, org: str, inbox: str, task_id: str, seq: int) -> None:
    """Log and count one event whose write returned `age_s` seconds after its seq."""
    log.warning(
        "a task event became visible %.1f s after its stamp; a cursor may have passed "
        "it: org=%s inbox=%s task=%s seq=%d",
        age_s,
        org,
        inbox,
        task_id,
        seq,
    )
    metrics.record_task_event_late_commit()

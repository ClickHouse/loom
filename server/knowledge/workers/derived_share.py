"""Deleted-row share of the link, alias, facet and entity tables: once an hour, each
table's share of tombstone rows and their count, for LoomDerivedTableDeletedShare.

The process that runs the workers under their lease (the workers child by default)
publishes them as gauges. Each table is one statement over its tombstone column
(`derived_share.table_share`). A table that cannot be read is a noted failure, and the
others are still published. The pass writes no row: its readings are this process's
telemetry, reported for three hours (`metrics_gauges.set_derived_share`), and its outcome
on the worker's status row carries each table's share for the Health page and
`loom workers status`."""

from __future__ import annotations

import logging
from typing import Final

from server.core.ch import set_query_tag
from server.knowledge.store import derived_share
from server.observability import metrics_gauges
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "knowledge_derived_share"


async def first_pass_due() -> bool:
    """Always: a process that takes the workers' lease publishes the shares at once, not
    after a boot stagger of up to an hour."""
    return True


async def run_pass() -> dict[str, float | int]:
    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER) as rec:
        threshold = float(settings.knowledge_derived_deleted_share_alert)
        # Only tables_checked ends in a suffix status_store counts (_DONE_KEYS,
        # _WRITTEN_KEYS): the tombstone counts are on the gauge alone.
        outcome: dict[str, float | int] = {}
        checked = over = failed = 0
        for table in derived_share.DERIVED_TABLES:
            pass_context.check_stop()
            try:
                reading = await derived_share.table_share(table)
            except Exception as e:  # noqa: BLE001 — one unreadable table must not hide the other tables' shares
                pass_context.note_failure(e, f"share of {table}")
                failed += 1
                continue
            metrics_gauges.set_derived_share(table, reading.share, reading.deleted_rows)
            outcome[f"{table}_share"] = round(reading.share, 4)
            checked += 1
            if reading.share > threshold:
                over += 1
        outcome |= {"tables_checked": checked, "over_threshold": over, "failed": failed}
        rec.outcome = outcome
    log.info(
        "%s: %d tables read, %d over %.2f, %d unread", WORKER, checked, over, threshold, failed
    )
    return outcome

"""Postgres delivery worker: publishes the audit outbox and reads the backlogs for the
pipeline gauges. The outbox holds the audit rows an erasure moved there, and those a claim
deferred because the holder it replaced may still insert them. The revisions a request did
not publish are the publication lanes' (`server.memory.app.pg_lanes`); what has served its
time is the retention worker's (`server.memory.workers.pg_retention_sweep`). Runs only
under the Postgres authority.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from server.core.error_summary import error_summary
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)


@dataclass
class DeliveryResult:
    # Audit rows published from the outbox.
    published_audits: int = 0


async def run_pass() -> DeliveryResult:
    from server.memory.app.pg_delivery import publish_audit_outbox

    result = DeliveryResult()
    with record_pass("pg_delivery") as rec:
        await _read_backlog()
        result.published_audits = await publish_audit_outbox(settings.pg_delivery_batch_rows)
        rec.outcome = {"published_audits": result.published_audits}
        if not result.published_audits:
            pass_context.mark_idle()
        else:
            log.info("pg_delivery: published %d outbox audit rows", result.published_audits)
    return result


async def _read_backlog() -> None:
    """The memory and audit outbox backlogs for the pipeline gauges, first in the pass so
    a pass that fails on ClickHouse still takes them."""
    from server.memory.store import pg_memory
    from server.observability import pg_pipeline

    try:
        pg_pipeline.set_backlog("memory", await pg_memory.backlog(settings.pg_backlog_count_cap))
        pg_pipeline.set_backlog(
            "audit_outbox", await pg_memory.outbox_backlog(settings.pg_backlog_count_cap)
        )
    except Exception as e:  # noqa: BLE001 — the pass's publishes must not wait on a gauge
        log.warning("pg_delivery: backlog not read: %s", error_summary(e))

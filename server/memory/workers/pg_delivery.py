"""Postgres delivery worker: publishes committed revisions a request did not.

Each pass takes the deliveries whose writer's lease ran out before it published
them (`server.memory.app.pg_delivery`), then publishes the audit rows waiting in the
outbox (rows an erasure moved there, or those a claim deferred because the holder it
replaced may still insert them). What has served its time is the retention worker's
(`server.memory.workers.pg_retention_sweep`). Idle under the ClickHouse authority.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from server.core import org_registry, pg
from server.core.error_summary import error_summary
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)


@dataclass
class DeliveryResult:
    claimed: int = 0
    published: int = 0
    # Failed publish attempts counted on their deliveries.
    failed: int = 0
    # Audit rows published from the outbox (rows an erasure moved there, or those a
    # claim deferred because the holder it replaced may still insert them).
    published_audits: int = 0


async def run_pass() -> DeliveryResult:
    from server.memory.app.pg_delivery import publish_audit_outbox, publish_claims
    from server.memory.store import pg_memory

    result = DeliveryResult()
    if not pg.enabled():
        pass_context.mark_idle()
        return result
    with record_pass("pg_delivery") as rec:
        await _read_backlog()
        refused = await org_registry.work_refused()
        claims = []
        if refused is not None:  # a shut cell gate: nothing may be taken
            claims = await pg_memory.claim_due(settings.pg_delivery_batch_rows, refused=refused)
            if claims:
                result.published, result.failed = await publish_claims(claims, refused=refused)
        result.claimed = len(claims)
        result.published_audits = await publish_audit_outbox(settings.pg_delivery_batch_rows)
        rec.outcome = {
            "claimed": result.claimed,
            "published": result.published,
            "failed": result.failed,
            "published_audits": result.published_audits,
        }
        if not claims and not result.published_audits:
            pass_context.mark_idle()
        elif result.published or result.published_audits:
            log.info(
                "pg_delivery: published %d revisions, %d outbox audit rows",
                result.published,
                result.published_audits,
            )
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

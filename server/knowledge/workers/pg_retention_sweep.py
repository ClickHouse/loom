"""Postgres retention worker for the knowledge plane: deletes erased documents' ids past
LOOM_PG_ERASURE_EVIDENCE_HOURS, settled deliveries past the insert bound, and the
ingestion jobs no run has saved for 30 days (`loom.knowledge_jobs`, as
loom.knowledge_ingestions' TTL drops them), whether or not the ingest worker runs, in
keyset batches from the cursor its last pass left, until each is caught up or half the
pass deadline has gone (`server.workers.pg_sweep`). Each pass first reads the swept
tables' vacuum statistics for the gauges. Runs whatever LOOM_PG_DELIVERY_ENABLED says;
idle under the ClickHouse authority.
"""

from __future__ import annotations

from server.core import pg
from server.settings import settings
from server.workers import pass_context, pg_sweep
from server.workers.status import record_pass

WORKER = "knowledge_pg_retention_sweep"
TABLES = ("erased_documents", "knowledge_deliveries", "knowledge_jobs")


def sweeps() -> list[pg_sweep.Sweep]:
    from server.knowledge.store import pg_documents, pg_jobs

    return [
        pg_sweep.Sweep(
            "expired_evidence",
            "erased_documents",
            pg_documents.sweep_erasure_evidence,
            pg_documents.erasure_evidence_age,
        ),
        pg_sweep.Sweep(
            "swept_settled",
            "knowledge_deliveries",
            pg_documents.sweep_settled,
            pg_documents.settled_age,
        ),
        pg_sweep.Sweep("expired_jobs", "knowledge_jobs", pg_jobs.expire, pg_jobs.expired_age),
    ]


async def run_pass() -> pg_sweep.SweepRun:
    if not pg.enabled():
        pass_context.mark_idle()
        return pg_sweep.SweepRun()
    until = pg_sweep.budget_end(WORKER)
    with record_pass(WORKER) as rec:
        await pg_sweep.read_stats(WORKER, TABLES)
        run = await pg_sweep.run(WORKER, sweeps(), settings.pg_delivery_batch_rows, until)
        rec.outcome = run.outcome()
    if not sum(run.deleted.values()) and not run.behind:
        pass_context.mark_idle()
    return run

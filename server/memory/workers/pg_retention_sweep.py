"""Postgres retention worker for the memory plane: deletes idempotency keys past their
retention, erased memories' ids past LOOM_PG_ERASURE_EVIDENCE_HOURS, and settled
deliveries past the insert bound (`pg_memory.complete`), in keyset batches from the
cursor its last pass left, until each is caught up or half the pass deadline has gone
(`server.workers.pg_sweep`). Each pass first reads the swept tables' vacuum statistics
and the database's transaction id ages and xmin horizon for the gauges. Runs whatever
LOOM_PG_DELIVERY_ENABLED says; idle under the ClickHouse authority.
"""

from __future__ import annotations

from server.core import pg
from server.settings import settings
from server.workers import pass_context, pg_sweep
from server.workers.status import record_pass

WORKER = "pg_retention_sweep"
TABLES = ("idempotency", "erased_memories", "memory_deliveries")


def sweeps() -> list[pg_sweep.Sweep]:
    from server.core import idempotency
    from server.memory.store import pg_memory

    return [
        pg_sweep.Sweep(
            "expired_keys", "idempotency", idempotency.sweep_expired, idempotency.expired_age
        ),
        pg_sweep.Sweep(
            "expired_evidence",
            "erased_memories",
            pg_memory.sweep_erasure_evidence,
            pg_memory.erasure_evidence_age,
        ),
        pg_sweep.Sweep(
            "swept_settled", "memory_deliveries", pg_memory.sweep_settled, pg_memory.settled_age
        ),
    ]


async def run_pass() -> pg_sweep.SweepRun:
    if not pg.enabled():
        pass_context.mark_idle()
        return pg_sweep.SweepRun()
    until = pg_sweep.budget_end(WORKER)
    with record_pass(WORKER) as rec:
        await pg_sweep.read_stats(WORKER, TABLES, database=True)
        run = await pg_sweep.run(WORKER, sweeps(), settings.pg_delivery_batch_rows, until)
        rec.outcome = run.outcome()
    if not sum(run.deleted.values()) and not run.behind:
        pass_context.mark_idle()
    return run

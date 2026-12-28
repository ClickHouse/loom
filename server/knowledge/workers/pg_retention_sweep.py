"""Postgres retention worker for the knowledge plane: deletes erased documents' ids past
LOOM_PG_ERASURE_EVIDENCE_HOURS, settled deliveries past the insert bound, the ingestion
jobs no run has saved for 30 days (`loom.knowledge_jobs`, as loom.knowledge_ingestions'
TTL drops them), and the uploads 7 days past their expiry (`loom.knowledge_uploads`, as
the ClickHouse table's TTL drops them), whether or not the ingest worker runs, in
keyset batches from the cursor its last pass left, until each is caught up or half the
pass deadline has gone (`server.workers.pg_sweep`), then deletes the conversation thread
heads past their thread's window whose turns are all gone
(`server.knowledge.app.thread_retention`) and the conversation message heads whose turns
are all gone (`server.knowledge.app.state_retention`), in the rest of that budget. Each
pass first reads the swept tables' vacuum statistics for the gauges. Runs only under the
Postgres authority, whatever LOOM_PG_DELIVERY_ENABLED says.

Each pass also keeps the published document copies' hourly partitions
(`loom.knowledge_published`) 48 hours ahead of the Postgres clock, and drops each whose
hour ended the restore horizon or more ago (`effective_horizon_minutes`), once this process
adopted the deployment's setting overrides. Nothing points into a copy, so a partition is
dropped whole. A DDL whose lock is refused is tried again at the next pass. The pass
reports how far ahead the partitions run for the gauges; one that cannot read them reports
nothing.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from server.core import governance_journal, hourly_partitions, settings_overrides
from server.core.ch import get_client, query_tag
from server.core.restore_horizon import effective_horizon_minutes
from server.knowledge.app import state_retention, thread_retention
from server.knowledge.store.pg_documents import PUBLISHED
from server.observability import pg_pipeline
from server.settings import settings
from server.workers import pg_sweep

log = logging.getLogger(__name__)

WORKER = "knowledge_pg_retention_sweep"
TABLES = ("erased_documents", "knowledge_deliveries", "knowledge_jobs", "knowledge_uploads")


def sweeps() -> list[pg_sweep.Sweep]:
    from server.knowledge.store import pg_documents, pg_jobs, pg_uploads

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
        pg_sweep.Sweep(
            "expired_uploads", "knowledge_uploads", pg_uploads.expire, pg_uploads.expired_age
        ),
    ]


async def _expire_conversations(result: pg_sweep.SweepRun, until: float) -> bool:
    """The walks over the conversation thread heads (`thread_retention`) and message heads
    (`state_retention`); whether either stopped before it went over every namespace."""
    batch = settings.pg_delivery_batch_rows
    with query_tag("worker.thread_retention"):
        threads = await thread_retention.walk(get_client(), batch=batch, until=until)
    result.deleted["expired_threads"] = threads.deleted
    with (
        query_tag("worker.state_retention"),
        governance_journal.not_journalled("conversation.state_retention"),
    ):
        states = await state_retention.walk(get_client(), batch=batch, until=until)
    result.deleted["expired_states"] = states.deleted
    return threads.part_way or states.part_way


async def keep_partitions() -> None:
    """Add the copies' partitions due and drop those past the horizon."""
    found = await hourly_partitions.existing(PUBLISHED)
    added: set[str] = set()
    try:
        refused = await hourly_partitions.add_due(
            PUBLISHED, hourly_partitions.missing(PUBLISHED, found), added
        )
        # The horizon's settings are LIVE: until this process adopted the deployment's
        # overrides, it reads the values it started with, so nothing is dropped yet.
        if not refused and settings_overrides.adopted():
            keep = timedelta(minutes=effective_horizon_minutes())
            past = hourly_partitions.behind(found.now, found.tables, keep)
            # A partition a detach left pending is past the horizon too, so it is in `past`.
            if past:
                _, refused = await hourly_partitions.drop_partitions(PUBLISHED, past)
        if refused:
            log.warning("published copies partition %s: lock refused; retried next pass", refused)
    finally:
        ahead = hourly_partitions.ahead(PUBLISHED, found.now, found.attached | added)
        pg_pipeline.set_published_ahead(ahead.total_seconds())


async def run_pass() -> pg_sweep.SweepRun:
    with governance_journal.not_journalled("pg.retention_sweep"):
        try:
            await keep_partitions()
        except Exception as e:  # noqa: BLE001 — a partition's DDL must not stop the sweeps
            log.warning("published copies partitions not kept: %s", e)
        return await pg_sweep.run_worker(WORKER, TABLES, sweeps(), then=_expire_conversations)

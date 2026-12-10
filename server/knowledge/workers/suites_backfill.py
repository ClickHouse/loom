"""Suites backfill worker: under the Postgres authority, copies into Postgres the suite
rows a build that writes ClickHouse alone sent (`id` ''), so every such row stamped
before the backfill's boundary is in Postgres and the reads take ClickHouse's tail alone
(`server/knowledge/app/suite_stores.py`). Idle under the ClickHouse authority.

A pass reads the Postgres clock and the marker first, then walks the namespaces holding
such rows stamped at or after the marker less `pg_suites.BACKFILL_MARGIN_S` (every row
before the first pass). Each namespace is copied in one transaction under its suite lock,
so an erasure of it runs before or after the copy, never between its read and its
insert; a copy keeps the row's derived id, so a second copy inserts nothing. The marker
then moves to the pass's start.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from server.core import pg
from server.core.ch import set_query_tag
from server.knowledge.store import pg_suites, suite_copies
from server.workers import pass_context
from server.workers.status import record_pass

WORKER = "suites_backfill"


async def run_pass() -> int:
    set_query_tag(f"worker.{WORKER}")
    if not pg.enabled():
        pass_context.mark_idle()
        return 0
    with record_pass(WORKER) as rec:
        copied = await copy_pass()
        rec.outcome = {"copied": copied}
    if not copied:
        pass_context.mark_idle()
    return copied


async def copy_pass() -> int:
    """One pass: the rows copied."""
    async with pg.transaction() as conn:
        started = await pg_suites.clock(conn)
        through, _ = await pg_suites.marker(conn)
    start = None if through is None else through - timedelta(seconds=pg_suites.BACKFILL_MARGIN_S)
    copied = 0
    after = ("", "")
    while page := await suite_copies.tail_namespaces(start, after):
        for org, namespace in page:
            copied += await copy_namespace(org, namespace, start)
        after = page[-1]
    async with pg.transaction() as conn:
        await pg_suites.set_marker(conn, started)
    return copied


async def copy_namespace(org: str, namespace: str, start: datetime | None) -> int:
    """The namespace's ClickHouse-only rows stamped at or after `start`, copied under its
    suite lock; how many were new."""
    copied = 0
    async with pg.transaction() as conn:
        # Idle in the transaction while each ClickHouse read runs.
        await conn.execute(
            f"SET LOCAL idle_in_transaction_session_timeout = {pg.idle_across_ch_read_ms()}"
        )
        await pg.lock_suites(conn, org, [namespace])
        for table, (pg_table, _) in suite_copies.TABLES.items():
            rows = await suite_copies.tail_rows(table, org, namespace, start)
            copied += await pg_suites.insert(conn, pg_table, rows, copied=True)
    return copied

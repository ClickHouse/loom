"""Suites backfill worker: under the Postgres authority, copies into Postgres the suite
rows a build that writes ClickHouse alone sent (`id` ''), so every such row stamped
before the backfill's boundary is in Postgres and the reads take ClickHouse's tail alone
(`server/knowledge/app/suite_stores.py`). Idle under the ClickHouse authority.

A walk starts at the Postgres clock and goes over the namespaces holding such rows
stamped at or after the marker less `pg_suites.BACKFILL_MARGIN_S` (every row before the
first walk ended), in key order. Each namespace is copied one page of rows at a time, each
page in one transaction under its suite lock, so an erasure of it runs before or after
the page, never between its read and its insert; a copy keeps the row's derived id, so a
second copy inserts nothing. Once a namespace is copied the walk records it, so a pass
cut by its deadline or a restart leaves the next pass to go on from there; the marker
moves to the walk's start once the walk has gone over every namespace.
"""

from __future__ import annotations

from datetime import datetime

from server.core import pg
from server.core.ch import set_query_tag
from server.knowledge.domain.suites import PG_TABLES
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
    """One pass, from where the walk stopped: the rows copied."""
    async with pg.transaction() as conn:
        walk = await pg_suites.open_walk(conn)
    copied = 0
    after = walk.after
    while page := await suite_copies.tail_namespaces(walk.start, after):
        for org, namespace in page:
            copied += await copy_namespace(org, namespace, walk.start)
            async with pg.transaction() as conn:
                await pg_suites.advance_walk(conn, walk, org, namespace)
        after = page[-1]
    async with pg.transaction() as conn:
        await pg_suites.end_walk(conn, walk)
    return copied


async def copy_namespace(org: str, namespace: str, start: datetime | None) -> int:
    """The namespace's ClickHouse-only rows stamped at or after `start`, copied a page
    at a time under its suite lock; how many were new."""
    copied = 0
    for table, spec in suite_copies.TABLES.items():
        after = None
        while True:
            pass_context.check_stop()
            async with pg.transaction() as conn:
                # Idle in the transaction while the ClickHouse read runs.
                await conn.execute(
                    f"SET LOCAL idle_in_transaction_session_timeout = {pg.idle_across_ch_read_ms()}"
                )
                await pg.lock_suites(conn, org, [namespace], exclusive=False)
                rows = await suite_copies.tail_page(table, org, namespace, start, after)
                copied += await pg_suites.copy(conn, PG_TABLES[table], org, namespace, rows)
            if len(rows) < spec.page_rows:
                break
            after = suite_copies.key_of(table, rows[-1])
    return copied

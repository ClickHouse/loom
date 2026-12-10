"""The copy of the regression suites a server process runs before it serves, under the
Postgres authority.

A build below `SUITE_IDS_MIGRATION` writes the suites to ClickHouse alone, and the build
before this one copied those rows into Postgres in a background worker. This build reads
and writes Postgres alone, so it boots only once no such build can still land a row: it
refuses while one is live in any deployment that shares the ClickHouse, then waits until
the newest beat or stop of one is older than the live window plus a send's bound. It then
copies, a page at a time under each namespace's suite lock, the rows such a build left
since the marker less `pg_suites.BACKFILL_MARGIN_S` (every row with no marker). On the
first boot it also deletes the Postgres rows an erasure of such a build left (rule 14).
Last it moves the marker and records `pg_only_since`, the first boot of a Postgres-only
build, in one transaction (docs/architecture/rolling-upgrades.md, "The regression suites
in Postgres"). A copy keeps the row's derived id, so a second copy inserts nothing. A
deployment installed at this build has no such row and copies nothing.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Iterable
from datetime import datetime
from typing import Any

from server.core import instances, pg, rmt_carry
from server.core.ch import query_tag
from server.core.ch_errors import table_absent
from server.erasure.app import ledger_reads
from server.knowledge.store import pg_suites, suite_copies

log = logging.getLogger("loom.knowledge.suites_boot")

# 169_knowledge_suite_ids.sql: a build below it writes the suites to ClickHouse alone.
SUITE_IDS_MIGRATION = 169  # tests/unit/test_suites_boot.py ties it to the file


class ClickHouseOnlyBuildLive(RuntimeError):
    """A build that writes the regression suites to ClickHouse alone still serves."""


async def copy_at_boot(ch: Any) -> int:
    """Under the Postgres authority, wait out the ClickHouse-only builds, copy what they
    left and record this boot; the rows copied. Raises `ClickHouseOnlyBuildLive` while
    one serves."""
    if not pg.enabled():
        return 0
    with query_tag("boot.suites_copy"):
        await _wait_out_clickhouse_only_builds(ch)
        async with pg.transaction() as conn:
            through, pg_only_since = await pg_suites.marker(conn)
            started = await conn.fetchval("SELECT clock_timestamp()")
        start = None if through is None else pg_suites.edge_of(through)
        copied = await _copy_since(start, ch)
        if pg_only_since is None:
            await _drop_rows_erased_in_clickhouse(ch)
        async with pg.transaction() as conn:
            await pg_suites.close_boot(conn, started)
    if copied:
        log.info("copied %d regression suite rows a ClickHouse-only build left", copied)
    return copied


async def _wait_out_clickhouse_only_builds(ch: Any) -> None:
    """Return once no ClickHouse-only build is live and the newest one's last beat or
    stop is older than the live window plus a send's bound, so no insert of one can
    still land; checked again after each wait."""
    bound_ms = (instances.live_window_s() + rmt_carry.send_bound_s()) * 1000
    while True:
        age_ms, live = await instances.read_below(ch, SUITE_IDS_MIGRATION)
        if live:
            rows = await instances.live_below(ch, SUITE_IDS_MIGRATION)
            names = ", ".join(
                f"{r['label'] or '-'} on {r['host'] or '-'} (deployment {r['deployment']}, "
                f"migration {r['schema_version']})"
                for r in rows
            )
            raise ClickHouseOnlyBuildLive(
                f"a Loom process below migration {SUITE_IDS_MIGRATION} still serves "
                f"({names or 'not named'}); finish the rollout of the previous release "
                "before starting this one"
            )
        if age_ms >= bound_ms:
            return
        await asyncio.sleep((bound_ms - age_ms) / 1000)


async def _copy_since(start: datetime | None, ch: Any) -> int:
    copied = 0
    after = ("", "")
    while page := await _absent_is_empty(suite_copies.tail_namespaces(start, after, ch=ch)):
        for org, namespace in page:
            if not (pg.unstorable(org) or pg.unstorable(namespace)):
                copied += await _copy_namespace(org, namespace, start, ch)
        after = page[-1]
    return copied


async def _copy_namespace(org: str, namespace: str, start: datetime | None, ch: Any) -> int:
    """The namespace's ClickHouse-only rows stamped at or after `start`, copied a page
    at a time under its suite lock, so an erasure runs before or after a page, never
    between its read and its insert; how many were new."""
    copied = 0
    for table, spec in suite_copies.TABLES.items():
        after = None
        while True:
            async with pg.transaction() as conn:
                # Idle in the transaction while the ClickHouse read runs.
                await conn.execute(
                    f"SET LOCAL idle_in_transaction_session_timeout = {pg.idle_across_ch_read_ms()}"
                )
                await pg.lock_suites(conn, org, [namespace], exclusive=False)
                rows = await _absent_is_empty(
                    suite_copies.tail_page(table, org, namespace, start, after, ch=ch)
                )
                copied += await pg_suites.copy(conn, spec.pg_table, org, namespace, rows)
            if len(rows) < spec.page_rows:
                break
            after = suite_copies.key_of(table, rows[-1])
    return copied


async def _drop_rows_erased_in_clickhouse(ch: Any) -> None:
    """Delete the Postgres rows whose ClickHouse twin an erasure of a ClickHouse-only
    build deleted (rule 14): that erasure kept the rows the build before this one wrote
    to Postgres too, case text included. That build commits a row only after its
    ClickHouse insert, so in a namespace a completed erasure named, a row with no twin is
    one the erasure asked to delete. Each namespace runs under its exclusive suite lock,
    and the walk stops once another process of this build has booted: its rows have no
    twin."""
    dropped = 0
    for org, namespace in sorted(await ledger_reads.completed_namespaces(ch=ch)):
        if pg.unstorable(org) or pg.unstorable(namespace):
            continue
        async with pg.transaction() as conn:
            await conn.execute(
                f"SET LOCAL idle_in_transaction_session_timeout = {pg.idle_across_ch_read_ms()}"
            )
            await pg.lock_suites(conn, org, [namespace], exclusive=True)
            _, pg_only_since = await pg_suites.marker(conn)
            if pg_only_since is not None:
                break
            for table, spec in suite_copies.TABLES.items():
                held = await pg_suites.stored_ids(conn, spec.pg_table, org, namespace)
                if not held:
                    continue
                twins = await suite_copies.twin_ids(table, org, namespace, ch=ch)
                if orphans := sorted(held - twins):
                    dropped += await pg_suites.delete_ids(
                        conn, spec.pg_table, org, namespace, orphans
                    )
    if dropped:
        log.info("deleted %d regression suite rows an older build's erasure left", dropped)


async def _absent_is_empty(read: Awaitable[Iterable[Any]]) -> list[Any]:
    """`read`'s rows, none when its table is gone: the release after this one drops the
    ClickHouse suite tables while this build may still boot."""
    try:
        return list(await read)
    except Exception as e:
        if table_absent(e):
            return []
        raise

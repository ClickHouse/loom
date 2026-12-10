"""The upgrade procedure's vacuum and pg_dump check, run as docs/operations/upgrades.md
prints it in step 3, against a real Postgres in a database of its own (`_pg_database`):
it lists a running VACUUM and a running ANALYZE on a table of schema `loom` and an open
pg_dump session, and nothing when none runs."""

from __future__ import annotations

import asyncio
import re
import textwrap
from pathlib import Path
from typing import Any

import pytest

from tests.integration._pg_database import own_database

PAGE = Path(__file__).resolve().parents[2] / "docs/operations/upgrades.md"


def _page_sql() -> str:
    """The SQL block of the upgrade procedure's step 3, as printed."""
    text = PAGE.read_text()
    procedure = text[text.index("## Upgrade procedure") :]
    step = procedure[procedure.index("\n3. ") : procedure.index("\n4. ")]
    return textwrap.dedent(re.findall(r"```sql\n(.*?)```", step, re.S)[0])


async def _poll(conn: Any, sql: str, holder: str) -> list[Any]:
    """The check's rows once one names `holder`, polled every 100 ms for up to 10 s."""
    for _ in range(100):
        rows: list[Any] = await conn.fetch(sql)
        if any(r["holder"] == holder for r in rows):
            return rows
        await asyncio.sleep(0.1)
    raise AssertionError(f"no {holder} row in 10 s: {rows}")


async def _running(admin: Any, dsn: str, sql: str, statement: str, holder: str) -> Any:
    """The check's row for `statement` on loom.it_vacuum_check while it runs."""
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        # A VACUUM and an ANALYZE sleep 100 ms on about every page: tens of seconds.
        await conn.execute("SET vacuum_cost_limit = 1; SET vacuum_cost_delay = 100")
        pid = await conn.fetchval("SELECT pg_backend_pid()")
        running = asyncio.create_task(conn.execute(f"{statement} loom.it_vacuum_check"))
        try:
            rows = await _poll(admin, sql, holder)
        finally:
            await admin.execute("SELECT pg_cancel_backend($1)", pid)
            with pytest.raises(asyncpg.QueryCanceledError):
                await running
    finally:
        await conn.close()
    [found] = [r for r in rows if r["holder"] == holder]
    assert found["pid"] == pid
    return found


@pytest.mark.asyncio
async def test_the_check_lists_a_running_vacuum_analyze_and_pg_dump_session() -> None:
    import asyncpg

    sql = _page_sql()
    async with own_database() as dsn:
        admin = await asyncpg.connect(dsn)
        dump = None
        try:
            assert await admin.fetch(sql) == []

            # Autovacuum off, so no autovacuum makes the pages all-visible first.
            await admin.execute(
                "CREATE TABLE loom.it_vacuum_check (id int, pad text)"
                " WITH (autovacuum_enabled = false)"
            )
            await admin.execute(
                "INSERT INTO loom.it_vacuum_check"
                " SELECT g, repeat('x', 500) FROM generate_series(1, 5000) AS g"
            )
            for statement, holder in (("VACUUM", "manual vacuum"), ("ANALYZE", "manual analyze")):
                found = await _running(admin, dsn, sql, statement, holder)
                assert found["relname"] == "it_vacuum_check"
                assert found["phase"]

            dump = await asyncpg.connect(dsn, server_settings={"application_name": "pg_dump"})
            tx = dump.transaction()
            await tx.start()
            await dump.execute("SELECT 1")
            rows = await _poll(admin, sql, "pg_dump")
            [found] = [r for r in rows if r["holder"] == "pg_dump"]
            assert found["pid"] == await dump.fetchval("SELECT pg_backend_pid()")
            assert found["xact_start"] is not None
            await tx.rollback()
        finally:
            for conn in (admin, dump):
                if conn is not None:
                    await conn.close()

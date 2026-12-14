"""The memory journal's partition worker on a Postgres database of the test's own
(LOOM_PG_DSN; server/memory/workers/pg_journal_partitions.py): the partitions 48 hours
ahead with the journal's keys and settings, a partition added beside an open write, one
refused while the journal's lock is held and added by the next pass, two passes at once,
and none dropped."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest

from server.core import pg
from server.memory.store import pg_journal
from server.memory.workers import pg_journal_partitions
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def conn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    import asyncpg

    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "cell", "")
        c = await asyncpg.connect(target)
        try:
            yield c
        finally:
            await c.close()
            await pg.close_pool()


async def _partitions(conn: Any) -> dict[str, list[str]]:
    rows = await conn.fetch(
        "SELECT c.relname, coalesce(c.reloptions, '{}') AS options FROM pg_inherits i "
        "JOIN pg_class c ON c.oid = i.inhrelid "
        "WHERE i.inhparent = 'loom.memory_journal'::regclass"
    )
    return {r["relname"]: list(r["options"]) for r in rows}


async def _row(conn: Any, committed_at: str) -> None:
    await conn.execute(
        "INSERT INTO loom.memory_journal (org, namespace, seq, committed_at, user_id, agent, "
        "session_id, memory_key, memory_id, version, content_sha256, actor, source_class, "
        "payload) VALUES ('o', 'n', 1, " + committed_at + ", 'u', 'a', '-', 'k', "
        "gen_random_uuid(), 1, '', 't', 'asserted', '{}')"
    )


async def test_a_pass_keeps_48_hours_ahead_and_drops_nothing(conn: Any) -> None:
    now = await conn.fetchval("SELECT now()")
    past = pg_journal.partition_name(now - timedelta(hours=72))
    start = (now - timedelta(hours=72)).replace(minute=0, second=0, microsecond=0)
    await conn.execute(
        f"CREATE TABLE loom.{past} PARTITION OF loom.memory_journal "
        f"FOR VALUES FROM ('{start.isoformat()}') TO ('{(start + timedelta(hours=1)).isoformat()}')"
    )
    assert await pg_journal_partitions.run_pass() == {"added": 49, "refused": 0}
    found = await _partitions(conn)
    wanted = {pg_journal.partition_name(h) for h in pg_journal.hours_ahead(now)}
    assert set(found) == wanted | {past}
    for name in wanted:
        assert found[name] == ["autovacuum_vacuum_insert_threshold=-1"], name
    # The journal's keys reach each partition with the attach.
    first = pg_journal.partition_name(now)
    indexes = await conn.fetch(
        "SELECT pg_get_indexdef(indexrelid) AS d FROM pg_index WHERE indrelid = $1::regclass",
        f"loom.{first}",
    )
    columns = sorted(d["d"].split(" USING btree ")[1] for d in indexes)
    assert columns == ["(org, memory_id)", "(org, namespace, seq, committed_at)", "(org, user_id)"]
    await _row(conn, "now()")
    assert await conn.fetchval("SELECT count(*) FROM loom.memory_journal") == 1
    # Caught up: the next pass adds and drops nothing.
    assert await pg_journal_partitions.run_pass() == {"added": 0, "refused": 0}
    assert set(await _partitions(conn)) == wanted | {past}


async def test_a_partition_is_added_beside_an_open_write_and_waits_out_a_held_lock(
    conn: Any,
) -> None:
    import asyncpg

    assert (await pg_journal_partitions.run_pass())["added"] == 49
    now = await conn.fetchval("SELECT now()")
    last = pg_journal.partition_name(pg_journal.hours_ahead(now)[-1])
    await conn.execute(f"DROP TABLE loom.{last}")
    writer = await asyncpg.connect(settings.pg_dsn)
    try:
        # A write of the journal in flight: the attach does not wait for it.
        tx = writer.transaction()
        await tx.start()
        await _row(writer, "now()")
        started = time.monotonic()
        assert await pg_journal_partitions.run_pass() == {"added": 1, "refused": 0}
        assert time.monotonic() - started < 5
        await tx.rollback()
        await conn.execute(f"DROP TABLE loom.{last}")
        # A lock the attach conflicts with, held: refused, then added once it is gone.
        tx = writer.transaction()
        await tx.start()
        await writer.execute("LOCK TABLE loom.memory_journal IN SHARE UPDATE EXCLUSIVE MODE")
        assert await pg_journal_partitions.run_pass() == {"added": 0, "refused": 1}
        await tx.rollback()
    finally:
        await writer.close()
    assert last not in await _partitions(conn)
    assert await pg_journal_partitions.run_pass() == {"added": 1, "refused": 0}
    assert last in await _partitions(conn)


async def test_two_passes_at_once_leave_each_partition_once(conn: Any) -> None:
    """A lease handover can run two passes at once: neither fails, and the partitions are
    the ones a single pass makes."""
    await asyncio.gather(*(pg_journal_partitions.run_pass() for _ in range(2)))
    now = await conn.fetchval("SELECT now()")
    found = await _partitions(conn)
    assert len(found) == 49
    assert set(found) >= {pg_journal.partition_name(h) for h in pg_journal.hours_ahead(now)[:-1]}

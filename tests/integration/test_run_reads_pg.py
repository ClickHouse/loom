"""A run's record under the Postgres authority (`server.memory.store.run_reads_pg`): a
duplicate row adds nothing, a retention pass deletes the rows past their expiry and keeps
a fresh one, and the erasure steps leave none of their scope's rows. Runs in a database of
its own; needs only LOOM_PG_DSN."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest

from server.core import pg
from server.core.datetimes import naive_utc_now
from server.erasure.store import steps_pg
from server.memory.app import run_reads
from server.memory.domain.labels import Claims, principal_of
from server.memory.store import run_reads_pg
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

BOT = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))


@contextlib.asynccontextmanager
async def _authority(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    import asyncpg

    async with own_database() as dsn:
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(pg, "_expected", None)
        admin = await asyncpg.connect(dsn)
        try:
            yield admin
        finally:
            await admin.close()
            await pg.close_pool()


def _read(key: str, ns: str, *, session: str = "-") -> dict[str, Any]:
    ident = run_reads.Ident(session_id=session, actor="sa:x")
    return run_reads._row("acme", key, "read", ns, 0, "", BOT, ident)


async def test_a_duplicate_row_adds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _authority(monkeypatch) as admin:
        row = _read("run:a", "r1")
        await run_reads_pg.insert([row])
        await run_reads_pg.insert([row])
        assert await admin.fetchval("SELECT count(*) FROM loom.run_reads") == 1
        got = await run_reads.reads_of("acme", "run:a")
        assert got.entries == frozenset({"r1#0"})


async def test_a_sweep_deletes_expired_rows_and_keeps_a_fresh_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _authority(monkeypatch) as admin:
        old = _read("run:old", "r1")
        old["expires_at"] = naive_utc_now() - timedelta(days=1)
        await run_reads_pg.insert([old, _read("run:new", "r1")])
        deleted, _ = await run_reads_pg.sweep_expired(100)
        assert deleted == 1
        assert await admin.fetchval("SELECT array_agg(run_key) FROM loom.run_reads") == ["run:new"]


async def test_the_erasure_steps_leave_none_of_their_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _authority(monkeypatch) as admin:
        await run_reads_pg.insert(
            [_read("run:a", "r1"), _read("run:b", "r2", session="s1"), _read("run:c", "r3")]
        )
        await steps_pg.delete_pg_run_reads_by_namespace("acme", "r1")
        await steps_pg.delete_pg_run_reads_by_session("acme", "team", "s1")
        assert await admin.fetchval("SELECT array_agg(namespace) FROM loom.run_reads") == ["r3"]
        await steps_pg.delete_pg_run_reads_by_user("acme", "sa:x", ["SA:X"])
        assert await admin.fetchval("SELECT count(*) FROM loom.run_reads") == 0

"""A new deployment's first Postgres migration run applies its files through the upgrade
floor in one transaction: one that fails before the floor leaves an empty ledger, which
the next run migrates, never a ledger the floor reads as a store older than the release
this build upgrades from (server/core/schema/pg_migrate.py)."""

from __future__ import annotations

import os
from typing import Any

import pytest

from server.core import pg
from server.core.schema import pg_migrate, upgrade_floor
from server.core.schema.journal import migration_number
from server.settings import settings
from tests.integration._pg_database import create_database, drop_database


async def test_a_first_run_that_fails_below_the_floor_leaves_nothing_and_the_next_migrates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncpg

    admin = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    name, target = await create_database(admin)
    monkeypatch.setattr(settings, "pg_dsn", target)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    files = pg_migrate.migration_files()
    failing = next(f.name for f in files if migration_number(f.name) == upgrade_floor.POSTGRES)
    real = pg_migrate._apply

    async def apply(conn: Any, filename: str, sql: str, digest: str, **kw: Any) -> None:
        # the floor's own file fails as a statement would (a missing privilege, a typo)
        await real(conn, filename, "SELECT 1/0" if filename == failing else sql, digest, **kw)

    try:
        monkeypatch.setattr(pg_migrate, "_apply", apply)
        with pytest.raises(asyncpg.DivisionByZeroError):
            await pg_migrate.migrate()
        conn = await asyncpg.connect(target)
        try:
            assert await conn.fetchval("SELECT count(*) FROM loom.pg_migrations") == 0
            # the files before it rolled back with their rows
            assert await conn.fetchval("SELECT to_regclass('loom.memory_revisions')") is None
        finally:
            await conn.close()
        monkeypatch.setattr(pg_migrate, "_apply", real)
        done = await pg_migrate.migrate()
        assert done == [f.name for f in files]
        assert await pg_migrate.pending() == []
    finally:
        await pg.close_pool()
        await drop_database(admin, name)

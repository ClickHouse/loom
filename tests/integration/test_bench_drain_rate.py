"""The drain-rate harness (`bench/scale_drain.py`) through the real delivery pass, on a
Postgres database of the test's own (no server's worker claims from it) and this
process's ClickHouse client."""

from __future__ import annotations

import os
import time
import uuid

import pytest

from bench import scale_drain as drain
from bench import scale_load
from server.settings import settings
from tests.integration._pg_database import own_database


async def test_a_drain_publishes_every_staged_revision_through_the_real_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncpg

    from server.core import pg
    from server.core.ch import get_client
    from server.memory.store import pg_memory
    from server.memory.workers import pg_delivery

    os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    if not pg.enabled():
        pytest.skip("the pytest process is not of the Postgres authority")
    run = uuid.uuid4().hex[:10]
    plan = drain.drain_plan(200, 4, run)

    async def owed() -> int:
        return (await pg_memory.backlog(1)).pending

    async with own_database() as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        ch = get_client()
        await ch.connect()
        probes = drain.Probes()
        try:
            committed = await drain.stage(plan, 4)
            t0 = time.time()
            with probes.installed():
                passes, _, ended = await drain.drain_loop(
                    pg_delivery.run_pass, owed, probes, max_seconds=300
                )
            t1 = time.time()
        finally:
            await pg.close_pool()
            await ch.disconnect()
        conn = await asyncpg.connect(dsn)
        try:
            left = await drain.postgres_after(conn)
        finally:
            await conn.close()
    assert ended == "drained", passes
    assert left == {"owed": 0, "parked": 0, "outbox": 0}
    claimed = [p for p in passes if p["claimed"]]
    assert sum(p["published"] for p in claimed) == 200
    for p in claimed:
        assert p["claimed"] == p["published"] and p["failed"] == 0, p
        assert p["groups_started"] == p["groups_formed"] > 0, p
    sync = scale_load.ch_client(scale_load._env(os.environ.get("LOOM_ENV_FILE", ".env")))
    versions = {(r["org"], r["namespace"], r["memory_key"]): int(r["version"]) for r in committed}
    assert drain.verify(sync, f"scale-drain-{run}-", versions) == {
        "missing": {"memory": 0, "memory_embeddings": 0}
    }
    tally, _, _ = drain.clickhouse_window(sync, t0, t1)
    groups = sum(p["groups_started"] for p in passes)
    assert tally["fence_statements"] / groups > 0

"""`loom.instances` under the Postgres authority (`server.core.pg_instances`), on a database
of the test's own (LOOM_PG_DSN) with the test ClickHouse (LOOM_CH_*): two processes read
each other's beats at once and a stopped one leaves the live read at its stop, with no
ClickHouse statement naming the table; the upgrade's copy carries every KeeperMap row, an
older build's included, which `read_below` then reports, a failed page leaves it open and a
second boot copies nothing; billing's read answers the oldest schema version of a day and 0
for a day with no row; and a workers pod beats with every request place of its pool held."""

from __future__ import annotations

import asyncio
import contextvars
import os
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import asyncpg
import pytest

from server import boot
from server.core import instances, mode_steps, pg, pg_instances, tenant_pool
from server.core.ch import CHClient, query_tag
from server.core.paths import REPO_ROOT
from server.erasure.domain.scopes import Unfinished
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

# docs/operations/billing.md's read under the Postgres authority.
_BILLING = (
    "SELECT coalesce(min(schema_version), 0) FROM loom.instances "
    "WHERE started_at < $1 AND heartbeat_at >= $2"
)


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(instances.deployment_config, "check", AsyncMock())
        instances._reset_for_tests()
        # A pool an earlier file left open would still point at another database.
        await pg.close_pool()
        try:
            yield target
        finally:
            await pg.close_pool()
            instances._reset_for_tests()


@pytest.fixture
async def client(dsn: str) -> AsyncIterator[CHClient]:
    conn = CHClient()
    await conn.connect()
    try:
        yield conn
    finally:
        await conn.disconnect()


async def _fetch(dsn: str, sql: str, *args: Any) -> list[dict[str, Any]]:
    conn = await asyncpg.connect(dsn)
    try:
        return [dict(r) for r in await conn.fetch(sql, *args)]
    finally:
        await conn.close()


async def _beat_as(instance_id: str, **row: Any) -> None:
    """Another process's beat into the same Postgres."""
    async with pg.transaction() as conn:
        await pg_instances.upsert(conn, instances.row() | {"instance_id": instance_id, **row})


async def _statements(client: CHClient, tag: str) -> list[dict[str, Any]]:
    await client.execute("SYSTEM FLUSH LOGS query_log")
    return await client.query_all(
        "SELECT query, tables FROM system.query_log "
        "WHERE event_date >= yesterday() AND type = 'QueryFinish' AND log_comment = {tag:String}",
        params={"tag": tag},
    )


async def test_two_processes_read_each_other_and_a_stopped_one_leaves_at_once(
    dsn: str, client: CHClient
) -> None:
    other = f"it-{uuid.uuid4().hex}"
    mine = instances.instance_id()
    tag = f"it.instances_pg.{uuid.uuid4().hex}"
    with query_tag(tag):
        await _beat_as(other)
        await instances.tick(client, term=None)
        assert sorted(r["instance_id"] for r in instances.live_rows()) == sorted([mine, other])
        await instances.stop(client)
        live = await instances.read_live(client, all_deployments=True)
        assert [(r["instance_id"], r["pid"]) for r in live] == [(other, os.getpid())]
        await client.query_one("SELECT 1 AS one")  # the tag reaches the log
    sent = await _statements(client, tag)
    assert sent and not [r for r in sent if "loom.instances" in r["tables"]], sent
    stored = await _fetch(dsn, "SELECT instance_id, stopped FROM loom.instances")
    assert sorted((r["instance_id"], r["stopped"]) for r in stored) == sorted(
        [(mine, True), (other, False)]
    )
    # Neither beat reached the KeeperMap, so billing's ClickHouse read answers 0 for any
    # day after the upgrade.
    keeper = await client.query_one(
        "SELECT count() AS n FROM loom.instances WHERE instance_id IN {ids:Array(String)}",
        params={"ids": [mine, other]},
    )
    assert keeper["n"] == 0


async def test_the_copy_carries_every_keepermap_row_once(dsn: str, client: CHClient) -> None:
    tag = uuid.uuid4().hex[:8]
    old, current = f"it-{tag}-old", f"it-{tag}-current"
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    rows = [
        # An older build's last beat, stopped two hours ago: read_below tells from it when
        # that build last ran.
        instances.row()
        | {
            "instance_id": old,
            "schema_version": 1,
            "started_at": now - timedelta(hours=3),
            "heartbeat_at": now - timedelta(hours=2),
            "stopped": 1,
        },
        instances.row() | {"instance_id": current, "heartbeat_at": now, "stopped": 0},
    ]
    await client.insert(instances.TABLE, rows)
    try:

        class _Down:
            async def query_all(self, *_a: Any, **_k: Any) -> list[Any]:
                raise ConnectionError("clickhouse")

        with pytest.raises(ConnectionError):
            await mode_steps.run_once(
                boot.COPY_INSTANCES, boot.MODE_STEPS[boot.COPY_INSTANCES](_Down(), Unfinished())
            )
        assert await mode_steps.open_steps([boot.COPY_INSTANCES]) == [boot.COPY_INSTANCES]

        step = boot.MODE_STEPS[boot.COPY_INSTANCES](client, Unfinished())
        assert await mode_steps.run_once(boot.COPY_INSTANCES, step) >= 2
        copied = {
            r["instance_id"]: r
            for r in await _fetch(
                dsn, "SELECT * FROM loom.instances WHERE instance_id = ANY($1)", [old, current]
            )
        }
        assert set(copied) == {old, current}
        assert copied[old]["schema_version"] == 1 and copied[old]["stopped"] is True
        assert copied[old]["heartbeat_at"] == (now - timedelta(hours=2)).replace(tzinfo=UTC)
        assert copied[current]["host"] == instances.row()["host"]
        # A second boot finds the step passed.
        again = boot.MODE_STEPS[boot.COPY_INSTANCES](client, Unfinished())
        assert await mode_steps.run_once(boot.COPY_INSTANCES, again) == 0

        # The database is the test's own: leave the copied rows of this test alone, so no
        # other process's row is below version 2.
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute(
                "DELETE FROM loom.instances WHERE NOT instance_id = ANY($1)", [old, current]
            )
        finally:
            await conn.close()
        age_ms, live = await instances.read_below(client, 2)
        assert not live
        # Postgres's clock against the test's, a minute either way.
        assert (2 * 3600 - 60) * 1000 <= age_ms < (2 * 3600 + 60) * 1000
    finally:
        await client.execute(
            "ALTER TABLE loom.instances DELETE WHERE has({ids:Array(String)}, instance_id)",
            params={"ids": [old, current]},
        )


async def test_billing_reads_the_oldest_schema_version_of_a_day(dsn: str) -> None:
    text = re.sub(r"\s+", " ", (REPO_ROOT / "docs/operations/billing.md").read_text())
    assert _BILLING in text
    day = datetime(2026, 3, 4, tzinfo=UTC)
    rows = [
        # Ran into the day on migration 171, then one on 172 served the rest of it.
        ("it-billing-171", 171, day - timedelta(hours=14), day + timedelta(hours=12)),
        ("it-billing-172", 172, day + timedelta(hours=6), day + timedelta(hours=25)),
    ]
    async with pg.transaction() as conn:
        await pg_instances.copy_rows(
            conn,
            [
                instances.row()
                | {
                    "instance_id": instance_id,
                    "schema_version": version,
                    "started_at": started,
                    "heartbeat_at": beat,
                    "stopped": 1,
                }
                for instance_id, version, started, beat in rows
            ],
        )
    end = day + timedelta(days=1)
    assert await _fetch(dsn, _BILLING, end, day) == [{"coalesce": 171}]
    later = day + timedelta(days=30)
    assert await _fetch(dsn, _BILLING, later + timedelta(days=1), later) == [{"coalesce": 0}]


async def test_a_workers_pod_beats_with_every_request_place_held(
    dsn: str, client: CHClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chart workers pod runs main.py's lifespan, of role `server`, with
    LOOM_SERVES_TRAFFIC=false: it opens the heartbeat connection beside its pool, so a pool
    whose request places are all held still takes its beat."""
    monkeypatch.setattr(settings, "serves_traffic", False)
    monkeypatch.setattr(settings, "pg_pool_max_size", 2)
    monkeypatch.setattr(settings, "tenant_pool_reserve", 0.0)
    monkeypatch.setattr(settings, "pg_acquire_wait_ms", 200)
    monkeypatch.setattr(tenant_pool, "serving", lambda: True)
    leave = asyncio.Event()
    entered: list[asyncio.Event] = [asyncio.Event(), asyncio.Event()]

    async def hold(ready: asyncio.Event) -> None:
        async with pg.transaction() as conn:
            await conn.execute("SELECT 1")
            ready.set()
            await leave.wait()

    holders = [asyncio.create_task(hold(e)) for e in entered]
    try:
        for e in entered:
            await asyncio.wait_for(e.wait(), timeout=10)
        answering = contextvars.copy_context()
        answering.run(pg.answer_request)
        with pytest.raises(pg.PgPoolBusyError):
            await asyncio.create_task(pg.fetchval("SELECT 1"), context=answering)
        async with asyncio.timeout(10):
            await instances.tick(client, term=None)
        assert [r["instance_id"] for r in instances.live_rows()] == [instances.instance_id()]
        assert pg.pool_reading()["heartbeat_max"] == 1
    finally:
        leave.set()
        await asyncio.gather(*holders)
    stored = await _fetch(dsn, "SELECT serving FROM loom.instances")
    assert stored == [{"serving": False}]

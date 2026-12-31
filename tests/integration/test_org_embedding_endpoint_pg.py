"""Each org's embedding route under the Postgres authority (`server.core.pg_embedding_routes`),
on a database of the test's own (LOOM_PG_DSN) with the test ClickHouse (LOOM_CH_*): a route
is written to Postgres and read back whole, every process's copy reads it there, the
upgrade's copy takes ClickHouse's rows once with their address ranges, mending text
Postgres cannot store, and none of these paths sends a ClickHouse statement naming the
table."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import asyncpg
import pytest

from server import boot
from server.core import ch, embedding_routes, mode_steps, pg
from server.core.ch import CHClient, query_tag
from server.erasure.domain.scopes import Unfinished
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

_SYNC = {"async_insert": 0, "wait_for_async_insert": 1}
_AT = datetime(2030, 1, 2, 3, 4, 5, 678000)


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        try:
            yield target
        finally:
            await pg.close_pool()


@pytest.fixture
async def client(dsn: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[CHClient]:
    conn = CHClient()
    await conn.connect()
    monkeypatch.setattr(ch, "get_client", lambda: conn)
    try:
        yield conn
    finally:
        await conn.disconnect()


def _route(org: str, **kw: Any) -> dict[str, Any]:
    row = embedding_routes.empty(org, "served")
    row.update(
        # A column of the row, passed by name in a mapping: the suite's target census
        # reads a `base_url` keyword as the target of a client.
        {"base_url": "https://embed.example.com/v1"},
        key_enc="sealed-key",
        fallback=1,
        concurrency=6,
        spaces=json.dumps([{"space": "s", "model": "m", "dims": 8, "verified_at": "x"}]),
        generation=3,
        last_error="answered HTTP 500",
        admitted_host="embed.example.com",
        admitted_private=1,
        admitted_ranges=["10.1.0.0/16", "10.2.0.0/16"],
        platform_by="platform:ops",
        updated_by="alice",
        updated_at=_AT,
    )
    row.update(kw)
    return row


def _as_written(row: dict[str, Any]) -> dict[str, Any]:
    """A route as Postgres reads it back: flags as booleans."""
    out = dict(row)
    for flag in ("fallback", "admitted_private", "held"):
        out[flag] = bool(out[flag])
    return out


async def _execute(dsn: str, sql: str, *args: object) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(dsn)
    try:
        return list(await conn.fetch(sql, *args))
    finally:
        await conn.close()


async def _statements(client: CHClient, tag: str) -> list[dict[str, Any]]:
    await client.execute("SYSTEM FLUSH LOGS query_log")
    return await client.query_all(
        "SELECT query, tables FROM system.query_log "
        "WHERE event_date >= yesterday() AND type = 'QueryFinish' AND log_comment = {tag:String}",
        params={"tag": tag},
    )


async def test_a_route_is_written_in_postgres_and_read_back_whole(
    dsn: str, client: CHClient
) -> None:
    org, cleared = unique_org("route-pg"), unique_org("route-pg-off")
    tag = f"it.org_embedding_endpoints.{uuid.uuid4().hex}"
    with query_tag(tag):
        await embedding_routes.write(_route(org))
        await embedding_routes.write(_route(cleared, admitted_host="") | {"base_url": ""})
        assert await embedding_routes.get(org, "served") == _as_written(_route(org))
        # A change replaces the row in place.
        changed = _route(org, generation=4, held=1, last_error="", admitted_ranges=[])
        await embedding_routes.write(changed)
        assert await embedding_routes.get(org, "served") == _as_written(changed)
        assert await embedding_routes.get(org, "content") is None
        copied = {r["org"] for r in await embedding_routes.all_rows()}
        await client.query_one("SELECT 1 AS one")  # the tag reaches the log
    assert org in copied and cleared not in copied
    rows = await _execute(
        dsn, "SELECT count(*) FROM loom.org_embedding_endpoints WHERE org = $1", org
    )
    assert rows[0][0] == 1
    sent = await _statements(client, tag)
    assert not [r for r in sent if "loom.org_embedding_endpoints" in r["tables"]], sent


async def test_the_first_boot_copies_the_clickhouse_routes_once(dsn: str, client: CHClient) -> None:
    kept, mended = unique_org("route-copy"), unique_org("route-mend")
    rows = [
        {**_route(kept), "version": 11},
        # Text Postgres cannot store, which the ClickHouse authority took.
        {**_route(mended, last_error="answered\x00 HTTP 500"), "version": 11},
    ]
    await client.insert(embedding_routes.TABLE, rows, settings=_SYNC)
    try:
        # Tagged as the boot tags the step, the one sender the moved-table check lets read
        # the ClickHouse table once the step passed (tests/integration/_moved_tables.py).
        with query_tag(f"boot.{boot.COPY_ROUTES}"):
            step = boot.MODE_STEPS[boot.COPY_ROUTES](client, Unfinished())
            assert await mode_steps.run_once(boot.COPY_ROUTES, step) >= 2
        assert await embedding_routes.get(kept, "served") == _as_written(_route(kept))
        fixed = await embedding_routes.get(mended, "served")
        assert fixed is not None and fixed["last_error"] == "answered\ufffd HTTP 500"
        assert fixed["admitted_ranges"] == ["10.1.0.0/16", "10.2.0.0/16"]
        # A second boot finds the step passed.
        with query_tag(f"boot.{boot.COPY_ROUTES}"):
            again = boot.MODE_STEPS[boot.COPY_ROUTES](client, Unfinished())
            assert await mode_steps.run_once(boot.COPY_ROUTES, again) == 0
    finally:
        await client.execute(
            "DELETE FROM loom.org_embedding_endpoints WHERE org IN {orgs:Array(String)}",
            params={"orgs": [kept, mended]},
        )

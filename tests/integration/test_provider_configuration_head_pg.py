"""The model provider configurations' Postgres table
(`server.insights.store.pg_provider_configuration`), on a database of the test's own
(LOOM_PG_DSN): a write stores its row only above the stored version and moves the
deployment's `providers` generation, and a refresh reads the rows again only once it
moved. With the test ClickHouse (LOOM_CH_*), the upgrade's copy takes ClickHouse's rows,
which are served after it with no ClickHouse statement on the table, and the migration
fence runs that copy before its read, so a change that failed in ClickHouse refuses the
files and the discard after them settles it in Postgres.

The copy test's rows carry a state no policy reads (`it.copied`). The fence test's rows
are a real active configuration and a failed change: a ClickHouse-only server sharing the
ClickHouse would hold model work while they are there, and the test deletes them."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from time import time_ns
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest

from server import boot
from server.cli._ch import _then_discard
from server.core import ch, mode_steps, pg
from server.core.ch import CHClient, query_tag
from server.erasure.domain.scopes import Unfinished
from server.insights.api.models_provider_setup import ProviderSetupInput
from server.insights.app import provider_coordinator, provider_runtime
from server.insights.app.provider_credentials import seal_configuration
from server.insights.store import provider_configuration as store
from server.settings import settings
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def dsn(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    async with own_database() as target:
        monkeypatch.setattr(settings, "pg_dsn", target)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        try:
            yield target
        finally:
            await pg.close_pool()


async def _providers(dsn: str) -> int:
    conn = await asyncpg.connect(dsn)
    try:
        found = await conn.fetchval(
            "SELECT generation FROM loom.cache_generations WHERE org = '' AND kind = 'providers'"
        )
    finally:
        await conn.close()
    return int(found or 0)


def _row(state: str, version: int, **changes: Any) -> dict[str, Any]:
    row = {
        "config_id": uuid.uuid4(),
        "parent_id": uuid.UUID(int=0),
        "state": state,
        "envelope": "",
        "progress": "{}",
        "error_code": "",
        "created_at": datetime.now(UTC).replace(tzinfo=None),
        "version": version,
    }
    return row | changes


async def test_a_write_stores_its_row_above_the_stored_version_and_moves_providers(
    dsn: str,
) -> None:
    row = _row("active", time_ns(), envelope="sealed", progress='{"action": "x"}')
    await store.write_configuration(row)
    assert await store.configuration(row["config_id"]) == row
    assert await _providers(dsn) == 1

    # A write at or below the stored version leaves the row and moves nothing.
    for version in (row["version"] - 1, row["version"]):
        await store.write_configuration({**row, "state": "failed", "version": version})
    assert await store.configuration(row["config_id"]) == row
    assert await _providers(dsn) == 1

    newer = {**row, "envelope": "resealed", "version": row["version"] + 1}
    other = _row("queued", row["version"] + 2, parent_id=row["config_id"])
    await store.write_configuration(newer)
    await store.write_configuration(other)
    assert await store.configurations() == [other, newer]
    assert await _providers(dsn) == 3


async def test_a_refresh_reads_the_rows_again_only_once_providers_moved(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.write_configuration(_row("it.copied", 1))
    later = _row("it.copied", 2)
    applied: list[list[dict[str, Any]]] = []
    reads = [0]
    read = store.configurations

    async def counted() -> list[dict[str, Any]]:
        reads[0] += 1
        return await read()

    async def sleep(_s: float) -> None:
        if len(applied) == 4:
            raise asyncio.CancelledError

    async def load(rows: list[dict[str, Any]]) -> None:
        applied.append(rows)
        if len(applied) == 2:
            await store.write_configuration(later)  # another process's save

    async def coordinate(rows: list[dict[str, Any]]) -> None:
        pass

    monkeypatch.setattr(provider_runtime, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(provider_runtime, "configurations", counted)
    monkeypatch.setattr(provider_runtime, "load_active_configuration", load)
    monkeypatch.setattr(provider_coordinator, "coordinate_once", coordinate)
    with pytest.raises(asyncio.CancelledError):
        await provider_runtime.refresh_loop()
    assert [len(rows) for rows in applied] == [1, 1, 2, 2]
    assert reads[0] == 2


# -- with the test ClickHouse -------------------------------------------------------------


@pytest.fixture
async def client(dsn: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[CHClient]:
    conn = CHClient()
    await conn.connect()
    monkeypatch.setattr(ch, "get_client", lambda: conn)
    try:
        yield conn
    finally:
        await conn.disconnect()


async def _clickhouse_rows(client: CHClient, ids: list[uuid.UUID]) -> list[dict[str, Any]]:
    return await client.query_all(
        "SELECT config_id, state, version FROM loom.provider_configuration FINAL "
        "WHERE config_id IN {ids:Array(UUID)} ORDER BY version",
        params={"ids": [str(i) for i in ids]},
    )


async def _delete(client: CHClient, ids: list[uuid.UUID]) -> None:
    await client.execute(
        "DELETE FROM loom.provider_configuration WHERE config_id IN {ids:Array(UUID)}",
        params={"ids": [str(i) for i in ids]},
    )


async def _statements(client: CHClient, tag: str) -> list[dict[str, Any]]:
    await client.execute("SYSTEM FLUSH LOGS query_log")
    return await client.query_all(
        "SELECT query, tables FROM system.query_log "
        "WHERE event_date >= yesterday() AND type = 'QueryFinish' AND log_comment = {tag:String}",
        params={"tag": tag},
    )


@pytest.mark.usefixtures("ch_target_required")
async def test_the_copy_takes_every_clickhouse_row_and_they_are_served_after_it(
    dsn: str, client: CHClient
) -> None:
    rows = [
        _row("it.copied", 11, envelope="sealed-a", progress='{"phase": "drain"}'),
        _row("it.copied", 12, envelope="sealed-b", error_code="rebuild_failed"),
    ]
    ids = [r["config_id"] for r in rows]
    await client.insert("loom.provider_configuration", rows, settings={"async_insert": 0})
    try:
        step = boot.MODE_STEPS[boot.COPY_PROVIDERS](client, Unfinished())
        assert await mode_steps.run_once(boot.COPY_PROVIDERS, step) >= 2
        for source in rows:
            assert await store.configuration(source["config_id"]) == source
        assert await _providers(dsn) >= 1
        # A second boot finds the step passed.
        again = boot.MODE_STEPS[boot.COPY_PROVIDERS](client, Unfinished())
        assert await mode_steps.run_once(boot.COPY_PROVIDERS, again) == 0

        # The copied rows are served, and a later write lands above the copied version.
        tag = f"it.provider_configuration.{uuid.uuid4().hex}"
        with query_tag(tag):
            assert {r["config_id"] for r in await store.configurations()} >= set(ids)
            await store.write_configuration({**rows[0], "state": "it.written", "version": 13})
            written = await store.configuration(ids[0])
            await client.query_one("SELECT 1 AS one")  # the tag reaches the log
        assert written is not None and written["state"] == "it.written"
        sent = await _statements(client, tag)
        assert [r["tables"] for r in sent] == [["system.one"]], sent
        assert [r["state"] for r in await _clickhouse_rows(client, ids)] == ["it.copied"] * 2
    finally:
        await _delete(client, ids)


@pytest.mark.usefixtures("ch_target_required")
async def test_the_fence_copies_a_failed_change_first_and_the_discard_settles_it_in_postgres(
    dsn: str, client: CHClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The release's first `loom migrate` on a deployment whose ClickHouse holds a change
    that failed at its `rebuild` step, with Postgres empty: the fence refuses the files,
    and with `--discard-failed-model-change` lets them through, then discards the change
    in Postgres (`run_fenced_migrations`' body, its CLI gates left out)."""
    monkeypatch.setattr(settings, "jwt_secret", "it-provider-configuration-root-secret-x")
    setup = ProviderSetupInput.model_validate(
        {
            "llm": {"provider": "anthropic", "model": "claude-it"},
            "embedding": {"provider": "openai", "model": "text-embedding-it"},
        }
    )
    active = _row("active", time_ns(), envelope=seal_configuration(setup, {}))
    failed = _row(
        "failed",
        active["version"] + 1,
        parent_id=active["config_id"],
        envelope=seal_configuration(setup, {}),
        progress=json.dumps({"phase": "rebuild"}),
        error_code="rebuild_failed",
    )
    ids = [active["config_id"], failed["config_id"]]
    await client.insert(
        "loom.provider_configuration", [active, failed], settings={"async_insert": 0}
    )
    try:
        with pytest.raises(RuntimeError) as refused:
            async with boot.migrations_fence(client, wait_s=5):
                pytest.fail("the fence let the files through under a failed change")
        assert str(refused.value) == boot.MIGRATIONS_REFUSED + boot.DISCARDABLE
        assert await mode_steps.open_steps([boot.COPY_PROVIDERS]) == []
        copied = await _providers(dsn)

        async with boot.migrations_fence(client, wait_s=5, discard_failed=True) as fenced:
            assert fenced is not None and fenced.discard is not None
            assert fenced.discard["config_id"] == failed["config_id"]
            files: asyncio.Future[int] = asyncio.get_running_loop().create_future()
            files.set_result(0)
            assert await _then_discard(files, fenced) == 0

        discarded = await store.configuration(failed["config_id"])
        assert discarded is not None and discarded["state"] == "active"
        assert discarded["envelope"] == active["envelope"] and discarded["error_code"] == ""
        assert await _providers(dsn) == copied + 1
        # ClickHouse's table is not written: it still holds the change as it failed.
        assert [r["state"] for r in await _clickhouse_rows(client, ids)] == ["active", "failed"]
        async with boot.migrations_fence(client, wait_s=5) as after:
            assert after is not None and after.discard is None
    finally:
        await _delete(client, ids)

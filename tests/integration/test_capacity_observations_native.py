"""The capacity diagnostic's statements against migrated stores of the test's own
(server/memory/store/capacity.py): the write-request window over `sli_minute`, live heads
under both authorities and physical vector rows. Needs LOOM_PG_DSN and LOOM_CH_HOST."""

from __future__ import annotations

import contextlib

import pytest

from server import boot
from server.core import cell, namespace_write_marks, pg
from server.core import ch as ch_core
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.store import capacity
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration.test_cell_attach import (
    cell_clickhouse_databases as cell_clickhouse_databases,
)


@pytest.mark.asyncio
async def test_capacity_statements_run_on_migrated_stores(
    cell_clickhouse_databases: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    previous_deployment = cell.deployment_id()
    async with own_database() as dsn:
        for key, value in {
            "storage_authority": "postgres",
            "pg_dsn": dsn,
            "ch_database": cell_clickhouse_databases[0],
            "ch_telemetry_database": cell_clickhouse_databases[1],
            "ch_reader_user": "",
            "ch_cluster": "",
        }.items():
            monkeypatch.setattr(settings, key, value)
        ch = ch_core.CHClient()
        monkeypatch.setattr(ch_core, "_ch", ch)
        # Marks an earlier test left buffered would flush through this client into the pair.
        monkeypatch.setattr(namespace_write_marks, "_pending", {})
        try:
            await pg.close_pool()
            pg.expect_deployment(None)
            await ch.connect()
            await boot.require_storage_authority(ch)

            rates = await capacity.write_requests(ch=ch)
            assert rates is not None
            assert (rates["single_requests"], rates["bulk_requests"]) == (0, 0)
            assert rates["observed_at"] is not None

            heads = await capacity.live_heads("acme", "work", scope=WHOLE_NAMESPACE, ch=ch)
            assert heads is not None and heads["n"] == 0
            assert heads["observed_at"].tzinfo is not None  # Postgres statement_timestamp()

            vectors = await capacity.vector_rows("acme", "work", scope=WHOLE_NAMESPACE, ch=ch)
            assert vectors is not None and vectors["n"] == 0

            # The ClickHouse authority reads live heads from `loom.memory FINAL`.
            monkeypatch.setattr(settings, "storage_authority", "clickhouse")
            heads = await capacity.live_heads("acme", "work", scope=WHOLE_NAMESPACE, ch=ch)
            assert heads is not None and heads["n"] == 0
        finally:
            for close in (pg.close_pool, ch.disconnect):
                with contextlib.suppress(Exception):
                    await close()
            pg.expect_deployment(None)
            cell.set_deployment_id(previous_deployment)

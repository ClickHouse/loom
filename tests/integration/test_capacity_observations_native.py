"""The capacity diagnostic's statements against migrated stores of the test's own
(server/memory/store/capacity.py): the write-request window over `sli_minute`, live heads
under both authorities and physical vector rows. Needs LOOM_PG_DSN and LOOM_CH_HOST."""

from __future__ import annotations

import contextlib
import json
import uuid

import asyncpg
import pytest

from server import boot
from server.core import cell, namespace_write_marks, pg
from server.core import ch as ch_core
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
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

            # A head stored without `status` is served as active and counted; a tombstone
            # is not; a narrowed read scope counts only its user's rows.
            conn = await asyncpg.connect(dsn)
            try:
                for n, (user, row) in enumerate(
                    [
                        ("u1", {}),
                        ("u1", {"status": "active"}),
                        ("u2", {"status": "active"}),
                        ("u1", {"status": "active", "tombstoned_at": "2026-01-01 00:00:00"}),
                    ]
                ):
                    await conn.execute(
                        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, "
                        "session_id, memory_key, memory_id, version, seq, content_sha256, row) "
                        "VALUES ('acme', 'work', 'a', $1, '-', $2, $3, 1, $4, '', $5::jsonb)",
                        user,
                        f"k{n}",
                        uuid.uuid4(),
                        n + 1,
                        json.dumps(row),
                    )
            finally:
                await conn.close()
            heads = await capacity.live_heads("acme", "work", scope=WHOLE_NAMESPACE, ch=ch)
            assert heads is not None and heads["n"] == 3
            own = ReadFilters(scope="own_user", user_id="u1", session_id=None)
            heads = await capacity.live_heads("acme", "work", scope=own, ch=ch)
            assert heads is not None and heads["n"] == 2

            # Past the threshold a count reads one more row than it, so the diagnostic
            # reports at least that.
            monkeypatch.setattr(settings, "capacity_scope_max_rows", 1)
            heads = await capacity.live_heads("acme", "work", scope=WHOLE_NAMESPACE, ch=ch)
            assert heads is not None and heads["n"] == 2
            monkeypatch.setattr(settings, "capacity_scope_max_rows", 1_000_000)
            vectors = await capacity.vector_rows("acme", "work", scope=own, ch=ch)
            assert vectors is not None and vectors["n"] == 0

            # The ClickHouse authority reads live heads from `loom.memory FINAL`, and with
            # no physical-row ceiling a count past the threshold is read, not refused.
            monkeypatch.setattr(settings, "storage_authority", "clickhouse")
            await ch.insert(
                "loom.memory",
                [
                    {"org": "acme", "namespace": "work", "user_id": "u1", "memory_key": key}
                    for key in ("m0", "m1", "m2")
                ],
            )
            monkeypatch.setattr(settings, "capacity_scope_max_rows", 1)
            heads = await capacity.live_heads("acme", "work", scope=WHOLE_NAMESPACE, ch=ch)
            assert heads is not None and heads["n"] == 2
        finally:
            for close in (pg.close_pool, ch.disconnect):
                with contextlib.suppress(Exception):
                    await close()
            pg.expect_deployment(None)
            cell.set_deployment_id(previous_deployment)

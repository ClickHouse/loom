"""`loom cell move abort` end to end (server/cli/cell_move.py): two migrated Postgres
databases and two ClickHouse databases of one server stand for the source and the target
cell, and the router's move routes answer over HTTP from a database of their own. A run
opened the move, marked both tenancy rows (`mark_source`, `mark_target`) and left rows of
the org, unit records and a staging table at the target, and a session of its process is
still open there. The abort takes the move over, ends that session, aborts the move,
deletes the org's rows at the target through the move's fence and leaves another org's,
writes the target's row `moved` naming the source, clears the source's mark and releases
both cells, each change audited; a second abort is refused.

Needs LOOM_CH_HOST, LOOM_PG_DSN and LOOM_ROUTER_PG_DSN."""

from __future__ import annotations

import contextlib
import hashlib
import os
import secrets
import uuid
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.cli import cell_move, cell_move_copy
from server.core import cell_triggers, pg
from server.core.ch import ExternalCHClient
from server.core.schema import pg_migrate
from server.router import app as router_app
from server.router import directory, moves
from server.settings import settings
from tests.integration._pg_database import create_database, drop_database
from tests.integration._resources import ch_target

ORG = "x"
OPERATOR = "lco_" + "7" * 128
_LOOM = {"loom.tenancy_checked": "on", "default_transaction_isolation": "read committed"}
_EVENTS = (
    "CREATE TABLE {db}.agent_events (org String, id UInt64, ts DateTime) "
    "ENGINE = MergeTree PARTITION BY toYYYYMM(ts) ORDER BY (org, id)"
)
_AUTHORITY = (
    "CREATE TABLE {db}.storage_authority (authority String, epoch UInt64, "
    "deployment_id String) ENGINE = ReplacingMergeTree(epoch) ORDER BY tuple()"
)


def _ch(database: str) -> ExternalCHClient:
    found = ch_target()
    return ExternalCHClient(
        host=found["host"],
        port=found["port"],
        secure=found["secure"],
        database=database,
        username=found["username"],
        password=found["password"],
    )


@contextlib.asynccontextmanager
async def _router(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """The router's directory on a database of its own, its operator credential, and the
    move commands' HTTP calls answered by its app."""
    admin = os.environ.get("LOOM_ROUTER_PG_DSN") or pytest.skip("LOOM_ROUTER_PG_DSN not set")
    name, dsn = await create_database(admin)
    monkeypatch.setattr(settings, "router_pg_dsn", dsn)
    monkeypatch.setattr(settings, "router_operator_token", OPERATOR)
    monkeypatch.setattr(
        settings, "router_operator_sha256", hashlib.sha256(OPERATOR.encode()).hexdigest()
    )
    monkeypatch.setattr(directory, "_pool", None)
    app = router_app.build_app(router_app.Router())
    real = httpx.AsyncClient
    monkeypatch.setattr(
        cell_move.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.ASGITransport(app=app), **kw),
    )
    try:
        await directory.migrate()
        yield
    finally:
        await directory.close()
        await drop_database(admin, name)


@contextlib.asynccontextmanager
async def _cell_pg(admin: str, cell: str, *, target: bool) -> AsyncIterator[str]:
    """A migrated database of `cell`, holding the org (the source) or another org `y`
    (a `target`, an enforced cell whose org triggers guard its tables and whose fence
    guards `loom.namespace_types`)."""
    import asyncpg

    name, dsn = await create_database(admin)
    try:

        @contextlib.asynccontextmanager
        async def _connect() -> AsyncIterator[Any]:
            conn = await asyncpg.connect(dsn)
            try:
                yield conn
            finally:
                await conn.close()

        await pg_migrate.migrate(connect=_connect)
        conn = await asyncpg.connect(dsn, server_settings=_LOOM)
        try:
            await conn.execute(
                "INSERT INTO loom.authority (authority, epoch, deployment_id) "
                "VALUES ('postgres', 1, $1)",
                f"dep-{cell}",
            )
            held = "y" if target else ORG
            await conn.execute("INSERT INTO loom.tenancy (org, state) VALUES ($1, 'held')", held)
            if target:
                await conn.execute(
                    "INSERT INTO loom.cell_first (is_first, cell) VALUES (true, $1)", cell
                )
                await conn.execute("INSERT INTO loom.tenancy_mode (mode) VALUES ('enforced')")
                await conn.execute(
                    "INSERT INTO loom.cell_self (current_fp, next_fp) VALUES ($1::jsonb, NULL)",
                    '{"v": 1, "fields": {}}',
                )
                await cell_triggers.ensure(conn)
                await conn.execute(
                    cell_triggers.create_statement("namespace_types", cell_triggers.FENCE_TRIGGER)
                )
        finally:
            await conn.close()
        yield dsn
    finally:
        await drop_database(admin, name)


@contextlib.asynccontextmanager
async def _cell_ch(deployment: str) -> AsyncIterator[tuple[ExternalCHClient, str]]:
    """A ClickHouse database recording `deployment`, with one table a move clears, and a
    client on it."""
    db = f"move_{uuid.uuid4().hex[:10]}"
    admin = _ch("default")
    await admin.connect()
    try:
        await admin.execute(f"CREATE DATABASE {db}")
        for sql in (_EVENTS, _AUTHORITY):
            await admin.execute(sql.replace("{db}", db))
        await admin.execute(
            f"INSERT INTO {db}.storage_authority VALUES ('postgres', 1, {{d:String}})",
            {"d": deployment},
        )
        client = _ch(db)
        await client.connect()
        try:
            yield client, db
        finally:
            await client.disconnect()
    finally:
        await admin.execute(f"DROP DATABASE IF EXISTS {db} SYNC")
        await admin.disconnect()


async def _directory_rows(c1: str, c2: str) -> None:
    async with directory.session() as conn:
        for name in (c1, c2):
            await conn.execute(
                "INSERT INTO loom_router.cells (cell, host, state, mode, credential_sha256, "
                "deployment_id) VALUES ($1, $2, 'serving', 'enforced', $3, $4)",
                name,
                f"{name}.example.test",
                hashlib.sha256(name.encode()).hexdigest(),
                f"dep-{name}",
            )
        await conn.execute(
            "INSERT INTO loom_router.placements (org, cell) VALUES ($1, $2)", ORG, c1
        )
        await conn.execute("UPDATE loom_router.cells SET placed = 1 WHERE cell = $1", c1)
        await conn.execute(
            "INSERT INTO loom_router.org_directory (org, state, display_name, origin, version) "
            "VALUES ($1, 'active', $1, 'admin', 1)",
            ORG,
        )


@pytest.mark.asyncio
async def test_an_abort_takes_the_move_over_empties_the_target_and_releases_both_cells(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncpg

    admin = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    c1, c2 = (f"it-{uuid.uuid4().hex[:8]}" for _ in range(2))
    monkeypatch.setattr(settings, "cell", c2)
    monkeypatch.setattr(settings, "ch_cluster", "")
    async with contextlib.AsyncExitStack() as stack:
        await stack.enter_async_context(_router(monkeypatch))
        source_dsn = await stack.enter_async_context(_cell_pg(admin, c1, target=False))
        target_dsn = await stack.enter_async_context(_cell_pg(admin, c2, target=True))
        source_ch, source_db = await stack.enter_async_context(_cell_ch(f"dep-{c1}"))
        target_ch, target_db = await stack.enter_async_context(_cell_ch(f"dep-{c2}"))
        monkeypatch.setattr(settings, "ch_database", target_db)
        monkeypatch.setattr(settings, "ch_telemetry_database", target_db)
        await _directory_rows(c1, c2)
        source = SimpleNamespace(
            cell=c1, ch_database=source_db, ch_telemetry_database=source_db, ch_cluster=""
        )
        source_pg = await pg.connect_dedicated(
            dsn=source_dsn, extra_settings=cell_move_copy.TEXT_SETTINGS
        )
        stack.push_async_callback(source_pg.close)
        target_pg = await pg.connect_dedicated(
            dsn=target_dsn, extra_settings=cell_move_copy.TEXT_SETTINGS
        )
        stack.push_async_callback(target_pg.close)
        cells = cell_move.Cells(source, source_pg, target_pg, source_ch, target_ch)  # type: ignore[arg-type]

        # The run that precopy started, in another process: the move opened, both rows
        # marked, the org's rows and unit records at the target, and a session left open.
        run = moves.Owner(secrets.token_hex(16), "run", f"loom-participant/{uuid.uuid4().hex}")
        opened = await moves.open_move(ORG, c1, c2, run)
        await cell_move.mark_source(source_pg, ORG, opened.move_id, run.owner)
        await cell_move.mark_target(target_pg, ORG, opened.move_id, run.owner, c1)
        copied = cell_move_copy.Move(opened.move_id, run.owner, ORG)
        async with target_pg.transaction():
            await cell_move_copy.as_move(target_pg, copied)
            await target_pg.execute(
                "INSERT INTO loom.namespace_types (org, namespace, memory_type) "
                "VALUES ($1, 'a', 'fact'), ($1, 'b', 'fact')",
                ORG,
            )
            for move_id in (opened.move_id, "e" * 32):
                await cell_move_copy.record(
                    target_pg, cell_move_copy.Move(move_id, run.owner, ORG), "t", "a", "", "f"
                )
        y_rows = await asyncpg.connect(target_dsn, server_settings=_LOOM)
        stack.push_async_callback(y_rows.close)
        await y_rows.execute(
            "INSERT INTO loom.namespace_types (org, namespace, memory_type) VALUES ('y', 'a', 'f')"
        )
        await target_ch.execute(
            f"INSERT INTO {target_db}.agent_events VALUES "
            "('x', 1, '2030-01-01'), ('x', 2, '2030-02-01'), ('y', 3, '2030-01-01')"
        )
        staging = f"{target_db}.{cell_move_copy.STAGING_PREFIX}{run.owner[:12]}_agent_events"
        await target_ch.execute(f"CREATE TABLE {staging} AS {target_db}.agent_events")
        lingering = await asyncpg.connect(
            target_dsn, server_settings={"application_name": run.process}
        )
        stack.push_async_callback(lingering.close)

        directory_client = cell_move.Directory(httpx.URL("http://router.test"))
        result = await cell_move.abort(cells, directory_client, ORG)
        assert result == {"org": ORG, "move_id": opened.move_id, "state": "aborted"}

        # The router: aborted, the target's count given back, both cells free, audited.
        async with directory.session() as conn:
            assert await moves.unfinished(conn, ORG) is None
            assert (
                await conn.fetchval("SELECT placed FROM loom_router.cells WHERE cell = $1", c2) == 0
            )
            assert await conn.fetchval("SELECT count(*) FROM loom_router.move_cells") == 0
            actions = [
                r["action"]
                for r in await conn.fetch(
                    "SELECT action FROM loom_router.audit WHERE action LIKE 'move%' ORDER BY id"
                )
            ]
        assert actions == ["move_open", "move_owner", "move_waited", "move_abort", "move_release"]
        # The run's session at the target was ended by the takeover.
        assert (
            await target_pg.fetchval(
                "SELECT count(*) FROM pg_stat_activity WHERE application_name = $1", run.process
            )
            == 0
        )

        # The target holds nothing of the org but its row, `moved` and naming the source.
        row = await target_pg.fetchrow(
            "SELECT state, move_id, owner, peer_cell FROM loom.tenancy WHERE org = $1", ORG
        )
        assert (row["state"], row["move_id"], row["peer_cell"]) == ("moved", opened.move_id, c1)
        assert row["owner"] not in (None, run.owner)
        kinds = await target_pg.fetch(
            "SELECT org FROM loom.namespace_types ORDER BY org, namespace"
        )
        assert [r["org"] for r in kinds] == ["y"]
        assert (
            await target_pg.fetchval(
                "SELECT count(*) FROM loom.cell_move_units WHERE org = $1", ORG
            )
            == 0
        )
        events = await target_ch.query_all(
            f"SELECT org, count() AS n FROM {target_db}.agent_events GROUP BY org ORDER BY org"
        )
        assert [(r["org"], int(r["n"])) for r in events] == [("y", 1)]
        assert await cell_move_copy.staging_tables(target_ch, [target_db]) == []
        # The source holds the org as before, with no move's mark.
        mark = await source_pg.fetchrow(
            "SELECT state, move_id, owner FROM loom.tenancy WHERE org = $1", ORG
        )
        assert tuple(mark) == ("held", None, None)

        with pytest.raises(cell_move.Refused, match="no open move"):
            await cell_move.abort(cells, directory_client, ORG)

"""The Postgres copy engine of `loom cell move precopy` (server/cli/cell_move_copy.py)
between two migrated databases: a unit's rows land at the target as the source holds them,
in the binary format and in the text format a newer major reads, through the target's
fence while the org's row there reads `incoming`; a cascading child goes with its parent's
unit; a later pass replaces the unit; a target that writes a value back differently fails
the unit closed after its attempts, with nothing committed; and the first pass's clear
deletes the org's rows in batches. With LOOM_MOVE_OLDER_PG_DSN naming an older major's
server, the source database is made there, so the copy crosses majors.

Needs LOOM_PG_DSN."""

from __future__ import annotations

import contextlib
import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.cli import cell_move_copy as copy
from server.core import cell_triggers, pg
from server.core.schema import pg_migrate
from tests.integration._pg_database import create_database, drop_database

MOVE = copy.Move("a" * 32, "b" * 32, "x")
_LOOM = {"loom.tenancy_checked": "on", "default_transaction_isolation": "read committed"}
_PROBES = (
    'CREATE TABLE loom.move_probe (org text COLLATE "C" NOT NULL, namespace text '
    'COLLATE "C" NOT NULL, id int NOT NULL, body jsonb, at timestamptz, span interval, '
    "raw bytea, ratio float8, PRIMARY KEY (org, namespace, id))",
    'CREATE TABLE loom.move_parent (org text COLLATE "C" NOT NULL, id int NOT NULL, '
    'namespace text COLLATE "C" NOT NULL, PRIMARY KEY (org, id))',
    'CREATE TABLE loom.move_child (org text COLLATE "C" NOT NULL, parent int NOT NULL, '
    "n int NOT NULL, PRIMARY KEY (org, parent, n), FOREIGN KEY (org, parent) "
    "REFERENCES loom.move_parent (org, id) ON DELETE CASCADE)",
)


@contextlib.asynccontextmanager
async def _database(admin_dsn: str, *, cell: bool) -> AsyncIterator[tuple[str, Any]]:
    """A migrated database with the probe tables, and a connection to it; a `cell` one
    is an enforced cell whose triggers and fences guard the probes, holding `x` as the
    move's `incoming` org and `y` as `held`."""
    import asyncpg

    name, dsn = await create_database(admin_dsn)
    try:

        @contextlib.asynccontextmanager
        async def _connect() -> AsyncIterator[Any]:
            conn = await asyncpg.connect(dsn)
            try:
                yield conn
            finally:
                await conn.close()

        await pg_migrate.migrate(connect=_connect)
        conn = await asyncpg.connect(dsn, server_settings={**_LOOM, **copy.TEXT_SETTINGS})
        await pg.init_connection(conn)
        try:
            for sql in _PROBES:
                await conn.execute(sql)
            if cell:
                await conn.execute(
                    "INSERT INTO loom.cell_first (is_first, cell) VALUES (true, 'eu-2')"
                )
                await conn.execute("INSERT INTO loom.tenancy_mode (mode) VALUES ('enforced')")
                await conn.execute(
                    "INSERT INTO loom.cell_self (current_fp, next_fp) VALUES ($1::jsonb, NULL)",
                    {"v": 1, "fields": {}},
                )
                await conn.execute(
                    "INSERT INTO loom.tenancy (org, state, move_id, owner, peer_cell) "
                    "VALUES ('x', 'incoming', $1, $2, 'eu-1'), ('y', 'held', NULL, NULL, NULL)",
                    MOVE.move_id,
                    MOVE.owner,
                )
                await cell_triggers.ensure(conn)
            yield dsn, conn
        finally:
            await conn.close()
    finally:
        await drop_database(admin_dsn, name)


@contextlib.asynccontextmanager
async def _cells() -> AsyncIterator[tuple[Any, Any]]:
    admin = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    older = os.environ.get("LOOM_MOVE_OLDER_PG_DSN") or admin
    async with (
        _database(older, cell=False) as (_, source),
        _database(admin, cell=True) as (_, target),
    ):
        yield source, target


async def _fill(source: Any) -> None:
    at = datetime(2030, 1, 2, 3, 4, 5, 678901, tzinfo=UTC)
    for org in ("x", "y"):
        for ns in ("a", "b"):
            for i in range(3):
                await source.execute(
                    "INSERT INTO loom.move_probe VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
                    org,
                    ns,
                    i,
                    {"k": [i, "é", None]},
                    at + timedelta(seconds=i),
                    timedelta(days=i, microseconds=7),
                    bytes([0, i, 255]),
                    0.1 + i / 3,
                )
        for pid in (1, 2):
            await source.execute("INSERT INTO loom.move_parent VALUES ($1, $2, 'a')", org, pid)
            for n in range(2):
                await source.execute("INSERT INTO loom.move_child VALUES ($1, $2, $3)", org, pid, n)


async def _rows(conn: Any, table: str, org: str) -> list[tuple[Any, ...]]:
    rows = await conn.fetch(f"SELECT * FROM loom.{table} WHERE org = $1 ORDER BY 1, 2, 3", org)
    return [tuple(r) for r in rows]


async def _copy_all(source: Any, target: Any, fmt: str) -> None:
    probe = await copy.pg_table(source, target, "move_probe")
    parent = await copy.pg_table(source, target, "move_parent", ["move_child"])
    assert probe.by_namespace and not parent.by_namespace
    for namespace in await copy.pg_units(source, probe, MOVE.org):
        await copy.copy_pg_unit(source, target, MOVE, probe, namespace, fmt=fmt)
    await copy.copy_pg_unit(source, target, MOVE, parent, "", fmt=fmt)


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["binary", "text"])
async def test_a_unit_lands_as_the_source_holds_it_and_is_recorded(fmt: str) -> None:
    async with _cells() as (source, target):
        if fmt == "binary" and await copy.pg_major(source) != await copy.pg_major(target):
            pytest.skip("the binary format is for equal majors")
        await _fill(source)
        await _copy_all(source, target, fmt)
        for table in ("move_probe", "move_parent", "move_child"):
            assert await _rows(target, table, "x") == await _rows(source, table, "x")
            assert await _rows(target, table, "y") == []
        records = await target.fetch(
            "SELECT source_table, namespace, partition_id, unit, fingerprint "
            "FROM loom.cell_move_units WHERE org = 'x' AND move_id = $1 ORDER BY 1, 2",
            MOVE.move_id,
        )
        assert [(r["source_table"], r["namespace"]) for r in records] == [
            ("move_parent", ""),
            ("move_probe", "a"),
            ("move_probe", "b"),
        ]
        assert all(r["fingerprint"].startswith("sha256:") for r in records)
        assert {(r["partition_id"], r["unit"]) for r in records} == {("", "")}

        # A later pass replaces each unit with what the source holds then.
        await source.execute("DELETE FROM loom.move_probe WHERE org = 'x' AND id = 0")
        await source.execute("UPDATE loom.move_probe SET body = '{\"v\": 2}' WHERE org = 'x'")
        await source.execute("DELETE FROM loom.move_child WHERE org = 'x' AND n = 1")
        await _copy_all(source, target, fmt)
        for table in ("move_probe", "move_parent", "move_child"):
            assert await _rows(target, table, "x") == await _rows(source, table, "x")


@pytest.mark.asyncio
async def test_a_value_the_target_writes_back_differently_fails_the_unit_closed() -> None:
    async with _cells() as (source, target):
        await _fill(source)
        probe = await copy.pg_table(source, target, "move_probe")
        first = await copy.copy_pg_unit(source, target, MOVE, probe, "a", fmt="text")
        before = await _rows(target, "move_probe", "x")
        await target.execute(
            "CREATE FUNCTION loom.move_probe_skew() RETURNS trigger LANGUAGE plpgsql AS "
            "$$BEGIN NEW.ratio := NEW.ratio + 1; RETURN NEW; END$$"
        )
        await target.execute(
            "CREATE TRIGGER move_probe_skew BEFORE INSERT ON loom.move_probe "
            "FOR EACH ROW EXECUTE FUNCTION loom.move_probe_skew()"
        )
        await source.execute("UPDATE loom.move_probe SET ratio = 7 WHERE org = 'x'")
        with pytest.raises(copy.CopyFailed, match="loom.move_probe"):
            await copy.copy_pg_unit(source, target, MOVE, probe, "a", fmt="text")
        # Every attempt rolled back: the rows and the record are the first copy's.
        assert await _rows(target, "move_probe", "x") == before
        recorded = await target.fetchval(
            "SELECT fingerprint FROM loom.cell_move_units WHERE org = 'x' AND namespace = 'a'"
        )
        assert recorded == first


@pytest.mark.asyncio
async def test_a_session_not_of_the_move_cannot_write_the_incoming_org() -> None:
    import asyncpg

    async with _cells() as (_source, target):
        with pytest.raises(asyncpg.PostgresError) as refused:
            await target.execute(
                "INSERT INTO loom.move_probe (org, namespace, id) VALUES ('x', 'a', 1)"
            )
        assert refused.value.sqlstate == pg.ORG_MOVING_SQLSTATE


@pytest.mark.asyncio
async def test_the_first_pass_clear_deletes_the_orgs_rows_in_batches() -> None:
    async with _cells() as (source, target):
        await _fill(source)
        await _copy_all(source, target, "text")
        await target.execute(
            "INSERT INTO loom.move_probe (org, namespace, id) VALUES ('y', 'a', 1)"
        )
        assert await copy.clear_pg(target, MOVE, "move_probe", batch=2) == 6
        assert await copy.clear_pg(target, MOVE, "move_parent", batch=1) == 2
        for table in ("move_probe", "move_parent", "move_child"):
            assert await _rows(target, table, "x") == []
        assert len(await _rows(target, "move_probe", "y")) == 1


@pytest.mark.asyncio
async def test_the_tenancy_rows_take_a_runs_owner_and_refuse_an_aborts_or_another_moves() -> None:
    from types import SimpleNamespace

    from server.cli import cell_move

    later = copy.Move(MOVE.move_id, "e" * 32, "x")
    record = {"owners": {MOVE.owner: {"kind": "run"}, later.owner: {"kind": "run"}}}
    async with _cells() as (source, target):
        cells = cell_move.Cells(SimpleNamespace(cell="eu-1"), source, target, None, None)
        await source.execute("INSERT INTO loom.tenancy (org) VALUES ('x')")
        await target.execute("DELETE FROM loom.tenancy WHERE org = 'x'")
        await cell_move.own_rows(cells, MOVE, record)
        row = await source.fetchrow("SELECT * FROM loom.tenancy WHERE org = 'x'")
        assert (row["state"], row["move_id"], row["owner"]) == ("held", MOVE.move_id, MOVE.owner)
        assert row["change_seq"] > 0
        # A later run of the move takes both rows over from the earlier one.
        await cell_move.own_rows(cells, later, record)
        row = await target.fetchrow("SELECT * FROM loom.tenancy WHERE org = 'x'")
        assert (row["state"], row["move_id"], row["owner"], row["peer_cell"]) == (
            "incoming",
            MOVE.move_id,
            later.owner,
            "eu-1",
        )
        assert (
            await source.fetchval("SELECT owner FROM loom.tenancy WHERE org = 'x'") == later.owner
        )
        with pytest.raises(cell_move.Refused):
            await cell_move.own_rows(cells, copy.Move("f" * 32, MOVE.owner, "x"), record)
        # An owner the record lists as no run's is an abort's: a run never takes it back.
        await source.execute("UPDATE loom.tenancy SET owner = $1 WHERE org = 'x'", "a" * 32)
        with pytest.raises(cell_move.Refused, match="abort"):
            await cell_move.own_rows(cells, MOVE, record)

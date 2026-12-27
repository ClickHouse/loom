"""What `loom cell retire` and `loom cell move remove` find left of moved orgs at a cell
(`cell_move_remove.residues`), over a migrated Postgres and a ClickHouse database, two orgs
to a read: each org is named with every table that still holds a row of it (a table removal
empties, one whose rows refuse a move at `plan`, or one the move's inventory does not name),
in Postgres and in ClickHouse; an org with no row left is named nowhere; and neither a view
nor a table with no `org` column is read. The unit tests count the statements.

Needs LOOM_PG_DSN and LOOM_CH_HOST."""

from __future__ import annotations

import uuid

import pytest

from server.cli import cell_move_inventory as inventory
from server.cli import cell_move_remove as remove
from server.core.ch import ExternalCHClient
from tests.integration._pg_database import own_database
from tests.integration._resources import ch_target

_UNNAMED = "(a table the move's inventory does not name)"
# A table whose rows of an org refuse its move at `plan`, so removal deletes none there.
_REFUSED = "org_token_issuers"


def _client(database: str) -> ExternalCHClient:
    found = ch_target()
    return ExternalCHClient(
        host=found["host"],
        port=found["port"],
        secure=found["secure"],
        database=database,
        username=found["username"],
        password=found["password"],
    )


@pytest.mark.asyncio
async def test_residues_name_each_org_with_the_tables_left_holding_its_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncpg

    removed = inventory.removed(inventory.CLICKHOUSE)[0].split(".", 1)[1]
    db = f"retire_{uuid.uuid4().hex[:10]}"
    admin = _client("default")
    await admin.connect()
    try:
        await admin.execute(f"CREATE DATABASE {db}")
        for name in (removed, "stray_probe"):
            await admin.execute(
                f"CREATE TABLE {db}.{name} (org String, id UInt64) "
                "ENGINE = MergeTree ORDER BY (org, id)"
            )
        # Neither a table with no `org` column nor a view is read.
        await admin.execute(f"CREATE TABLE {db}.no_org (id UInt64) ENGINE = MergeTree ORDER BY id")
        await admin.execute(f"CREATE VIEW {db}.probe_view AS SELECT org FROM {db}.stray_probe")
        await admin.execute(f"INSERT INTO {db}.{removed} VALUES ('a', 1), ('a', 2)")
        await admin.execute(f"INSERT INTO {db}.stray_probe VALUES ('c', 1)")
        ch = _client(db)
        await ch.connect()
        async with own_database() as dsn:
            conn = await asyncpg.connect(dsn)
            try:
                await conn.execute("CREATE TABLE loom.retire_probe (org text NOT NULL, id int)")
                await conn.execute("INSERT INTO loom.retire_probe VALUES ('b', 1), ('c', 1)")
                await conn.execute(
                    f"INSERT INTO loom.{_REFUSED} (org, issuer, jwks_url) "
                    "VALUES ('b', 'https://idp.example.test', 'https://idp.example.test/jwks')"
                )
                store = remove.Store(conn, ch, {"loom": db})
                monkeypatch.setattr(remove, "ORGS_PER_READ", 2)
                assert await remove.residues(store, ["a", "b", "c", "d"]) == {
                    "a": [f"clickhouse loom.{removed}"],
                    "b": [
                        f"postgres loom.{_REFUSED} (refused at plan)",
                        f"postgres loom.retire_probe {_UNNAMED}",
                    ],
                    "c": [
                        f"postgres loom.retire_probe {_UNNAMED}",
                        f"clickhouse loom.stray_probe {_UNNAMED}",
                    ],
                }
                assert await remove.residue(store, "d") == []
            finally:
                await conn.close()
                await ch.disconnect()
    finally:
        await admin.execute(f"DROP DATABASE IF EXISTS {db} SYNC")
        await admin.disconnect()

"""What `loom cell retire` finds left of the orgs a cell held, over a migrated Postgres and
a ClickHouse database, two orgs to a read.

Moved orgs (`cell_move_remove.residues`, also `loom cell move remove`'s proof): each org is
named with every table that still holds a row of it (a table removal empties, one whose rows
refuse a move at `plan`, or one the move's inventory does not name), in Postgres and in
ClickHouse; an org with no row left is named nowhere; and neither a view nor a table with no
`org` column is read.

Deleted orgs (`cell_retire.deleted_rows`), on the suite's migrated ClickHouse database under
the Postgres authority: every table of the deletion's census is read as the live schema
names it, the batch logs by the content directory's id, and each Postgres batch table. The
unit tests count the statements.

Needs LOOM_PG_DSN and LOOM_CH_HOST."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from server.cli import cell_move_inventory as inventory
from server.cli import cell_move_remove as remove
from server.cli import cell_retire
from server.core import pg
from server.core.ch import ExternalCHClient, get_client
from server.erasure.app import org_delete
from server.erasure.store import org_scope
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import ch_target, unique_org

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


@pytest.mark.asyncio
async def test_deleted_rows_name_each_deleted_org_with_the_tables_left_holding_its_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncpg

    ch_target()  # skips without LOOM_CH_HOST
    a, b, c, d = (unique_org(f"retire-deleted-{n}") for n in "abcd")
    org_id = uuid.uuid4().int >> 66  # an id no other run holds
    ch = get_client()
    await ch.connect()
    async with own_database() as dsn:
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "cell", "")
        try:
            await ch.execute("INSERT INTO loom.agent_events (org) SELECT {org:String}", {"org": a})
            await ch.insert(
                "loom.instance_transfer_orgs",
                [
                    {
                        "org": a,
                        "transfer_id": "t",
                        "expires_at": datetime.now(UTC) + timedelta(days=1),
                    }
                ],
            )
            # Now, or the table's TTL drops the row.
            await ch.insert(
                org_scope.BATCH_LOGS,
                [
                    {
                        "org_id": org_id,
                        "ns_id": 1,
                        "writer_bucket": 0,
                        "head_version": 1,
                        "kind": "batch",
                        "prev_landed": 1,
                        "payload": "{}",
                        "written_at": datetime.now(UTC).replace(tzinfo=None),
                    }
                ],
            )
            conn = await asyncpg.connect(dsn)
            try:
                # b's deletion kept its content id at its content key step.
                await conn.execute(
                    "INSERT INTO loom.org_deletions (org, stop_from, d_s, step, content) "
                    "VALUES ($1, now(), 0, 'done', jsonb_build_object('org_id', $2::bigint))",
                    b,
                    org_id,
                )
                await conn.execute(
                    "INSERT INTO loom.org_token_issuers (org, issuer, jwks_url) "
                    "VALUES ($1, 'https://idp.example.test', 'https://idp.example.test/jwks')",
                    c,
                )
            finally:
                await conn.close()
            monkeypatch.setattr(org_delete, "ORGS_PER_DELETE", 2)
            assert await cell_retire.deleted_rows([a, b, c, d]) == {
                a: ["loom.agent_events", "loom.instance_transfer_orgs"],
                b: [org_scope.BATCH_LOGS],
                c: ["pg:loom.org_token_issuers"],
            }
        finally:
            # The suite's purge takes a's rows; the batch logs have no `org` column.
            await org_scope.delete_batch_logs({org_id: b}, wait_s=60)
            await pg.close_pool()

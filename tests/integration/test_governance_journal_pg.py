"""The governance journal's Postgres store on a real Postgres (LOOM_PG_DSN), each test in a
database of its own: the drainer's passes append the outbox's rows, a straggler included, as
a chain that verifies and exports for a standard signed-note verifier; the triggers refuse
an update, a delete and a truncate; an append killed inside its transaction leaves its
number to the next record; two appends racing take consecutive numbers and each answers the
latest committed_at; and `loom doctor`'s setup reads name the table's owner and a privilege
the server's role lacks."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import pytest

from server.auth import machines
from server.cli import governance_journal as journal_cli
from server.core import audit_keys, cell, pg, secrets_at_rest
from server.core import governance_journal_store as journal_store
from server.core.store import governance_outbox as outbox
from server.settings import settings
from server.workers import governance_journal_drainer as drainer
from server.workers import governance_journal_health as health
from tests.fixtures import signed_note
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def db(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The server's pool on a migrated database of the test's own under the Postgres
    authority, with the journal there and every replica past every migration; an audit key;
    and an admin connection to the database."""
    import asyncpg

    async with own_database(steps_passed=True) as dsn:
        await pg.close_pool()
        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        monkeypatch.setattr(settings, "governance_journal_store", "postgres")
        monkeypatch.setattr(settings, "cell", "")
        monkeypatch.setattr(pg, "_expected", None)
        monkeypatch.setattr(cell, "_deployment_id", f"acme-{uuid.uuid4().hex[:8]}")

        async def fleet_at(_ch: Any, _migration: int) -> bool:
            return True

        monkeypatch.setattr(machines, "fleet_at", fleet_at)
        for reset in (audit_keys, secrets_at_rest, journal_store, drainer):
            reset._reset_for_tests()
        assert await audit_keys.ensure(keep=()) is not None
        conn = await asyncpg.connect(dsn)
        try:
            yield conn
        finally:
            await conn.close()
            await pg.close_pool()
            for reset in (audit_keys, secrets_at_rest, journal_store, drainer):
                reset._reset_for_tests()


def _rows(n: int) -> list[dict[str, Any]]:
    return [
        {
            "record_id": str(uuid.uuid4()),
            "org": "acme",
            "namespace": "team",
            "kind": "memory.delete",
            "effect": "restrictive",
            "filed_on": "namespace",
            "change_id": f"req-{i}",
            "actor": "alice@example.com",
            "config_generation": "",
            "body": json.dumps({"ids": [f"m{i}"]}),
            "agent": "-",
            "user_id": "-",
            "session_id": "-",
        }
        for i in range(n)
    ]


async def _drain() -> drainer._Out:
    st = journal_store.open_store()
    assert st is not None
    return await drainer._drain(st, None)


async def test_drained_rows_verify_and_export_for_a_standard_verifier(
    db: Any, tmp_path: Path
) -> None:
    """Fails when a pass leaves a row out or appends one twice, when a straggler behind the
    hold-back waits for the day check, when the chain does not verify, or when an exported
    note fails a verifier written apart from Loom."""
    rows = _rows(3)
    await outbox.insert_pg(rows, conn=None)
    first = await _drain()
    st = journal_store.open_store()
    assert st is not None
    assert await st.holds([r["record_id"] for r in rows]) == {r["record_id"] for r in rows}
    head = await st.head()
    assert head is not None and first.appended == head.seq
    latest = await db.fetchval("SELECT max(committed_at) FROM loom.governance_outbox")
    assert head.committed_at == latest

    # A row that shows up behind the hold-back after the watermark passed it.
    late = _rows(1)
    await outbox.insert_pg(late, conn=None)
    hold = await drainer.hold_back(None)
    await db.execute(
        "UPDATE loom.governance_outbox SET committed_at = $1 WHERE record_id = $2::uuid",
        drainer.state().watermark - 3 * hold,
        late[0]["record_id"],
    )
    second = await _drain()
    assert second.stragglers == 1
    assert await st.holds([late[0]["record_id"]]) == {late[0]["record_id"]}
    assert (await _drain()).appended == 0

    checked = await journal_store.verify_range(st)
    assert checked.ok, checked
    assert await journal_cli.export(tmp_path) == 0
    vkeys = [p.read_text().strip() for p in (tmp_path / "keys").iterdir()]
    notes = sorted((tmp_path / "seq").iterdir())
    assert len(notes) == (await st.head()).seq  # type: ignore[union-attr]
    for path in notes:
        note = path.read_text()
        assert any(signed_note.verify(note, vkey) for vkey in vkeys), path.name
        assert "alice@example.com" not in note  # the actor is sealed


async def test_the_journal_refuses_an_update_a_delete_and_a_truncate(db: Any) -> None:
    import asyncpg

    await outbox.insert_pg(_rows(1), conn=None)
    await _drain()
    held = await db.fetchval("SELECT count(*) FROM loom.governance_journal")
    for sql in (
        "UPDATE loom.governance_journal SET kind = 'changed'",
        "DELETE FROM loom.governance_journal",
        "TRUNCATE loom.governance_journal",
    ):
        with pytest.raises(asyncpg.PostgresError, match="append-only"):
            await db.execute(sql)
    assert await db.fetchval("SELECT count(*) FROM loom.governance_journal") == held


class _KilledBeforeCommit:
    """A transaction's connection whose append dies after its rows went in, before the head
    moved and the transaction committed."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if sql == journal_store.PG_MOVE_HEAD:
            raise RuntimeError("killed inside the append")
        return await self._conn.fetchval(sql, *args)


async def test_an_append_killed_inside_its_transaction_leaves_its_number_to_the_next(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await outbox.insert_pg(_rows(1), conn=None)
    await _drain()
    st = journal_store.open_store()
    assert st is not None
    before = await st.head()
    assert before is not None
    killed, kept = _rows(2)
    real = pg.transaction

    @contextlib.asynccontextmanager
    async def dying(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        async with real(*args, **kwargs) as conn:
            yield _KilledBeforeCommit(conn)

    monkeypatch.setattr(pg, "transaction", dying)
    with pytest.raises(RuntimeError, match="killed"):
        await st.append([journal_store.Pending.from_row(await _row_of(db, killed))])
    monkeypatch.setattr(pg, "transaction", real)
    assert await st.holds([killed["record_id"]]) == set()
    assert await st.head() == before
    done = await st.append([journal_store.Pending.from_row(await _row_of(db, kept))])
    assert done.head is not None and done.head.seq == before.seq + 1
    assert [p.record_id for p in done.items] == [kept["record_id"]]
    assert (await journal_store.verify_range(st)).ok


async def _row_of(db: Any, row: dict[str, Any]) -> dict[str, Any]:
    """`row` written to the outbox and read back as the drainer reads it."""
    await outbox.insert_pg([row], conn=None)
    found = await outbox.rows_by_id(
        await db.fetchval("SELECT now() - interval '1 hour'"),
        await db.fetchval("SELECT now() + interval '1 hour'"),
        [row["record_id"]],
        in_pg=True,
    )
    return found[0]


async def test_two_appends_racing_take_consecutive_numbers_and_the_latest_time(
    db: Any,
) -> None:
    """Fails when two appends take one number, or when the second to lock the head answers a
    committed_at older than one the first appended: the head lock is taken before the latest
    committed_at is read."""
    await outbox.insert_pg(_rows(1), conn=None)
    await _drain()
    early, late = [await _row_of(db, r) for r in _rows(2)]
    late["committed_at"] = early["committed_at"] + timedelta(hours=1)
    one, two = journal_store.PostgresStore(), journal_store.PostgresStore()
    a, b = await asyncio.gather(
        one.append([journal_store.Pending.from_row(early)]),
        two.append([journal_store.Pending.from_row(late)]),
    )
    assert a.head is not None and b.head is not None
    assert abs(a.head.seq - b.head.seq) == 1
    second = a.head if a.head.seq > b.head.seq else b.head
    assert second.committed_at == late["committed_at"]
    assert (await journal_store.verify_range(one)).ok


def _as(dsn: str, role: str) -> str:
    parts = urlsplit(dsn)
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit(parts._replace(netloc=f"{role}:{role}@{host}"))


async def _setup_lines() -> dict[str, str]:
    return {text: grade for grade, text in await health.store_setup("postgres")}


async def test_doctor_names_the_owner_and_a_privilege_the_server_role_lacks(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the setup read does not run on Postgres, passes a journal its server role
    owns, or misses a privilege the drain needs; and when a refused insert is not named as
    the store's refusal."""
    import asyncpg

    await outbox.insert_pg(_rows(1), conn=None)
    await _drain()
    lines = await _setup_lines()
    assert "WARN" in lines.values() and "FAIL" not in lines.values(), lines
    pending = journal_store.Pending.from_row(await _row_of(db, _rows(1)[0]))
    suffix = uuid.uuid4().hex[:8]
    owner, server = f"loom_it_owner_{suffix}", f"loom_it_server_{suffix}"
    dsn, me = settings.pg_dsn, await db.fetchval("SELECT current_user")
    admin = await asyncpg.connect(os.environ["LOOM_PG_DSN"])
    try:
        await admin.execute(f'CREATE ROLE "{owner}" NOLOGIN')
        await admin.execute(f"CREATE ROLE \"{server}\" LOGIN PASSWORD '{server}'")
        await db.execute(f'ALTER TABLE loom.governance_journal OWNER TO "{owner}"')
        lines = await _setup_lines()
        assert set(lines.values()) == {"PASS"}, lines
        # The server's role with what the drain needs but INSERT on the journal.
        for grant in (
            f'GRANT USAGE ON SCHEMA loom TO "{server}"',
            f'GRANT SELECT ON ALL TABLES IN SCHEMA loom TO "{server}"',
            f'GRANT UPDATE ON loom.governance_journal_head TO "{server}"',
            f'GRANT INSERT, UPDATE, DELETE ON loom.governance_journal_keys TO "{server}"',
        ):
            await db.execute(grant)
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", _as(dsn, server))
        lines = await _setup_lines()
        lacking = (
            "the server's role lacks INSERT on loom.governance_journal: grant it to the "
            f"role; see {health.STORE_DOCS}"
        )
        assert lines.get(lacking) == "FAIL", lines
        st = journal_store.PostgresStore()
        with pytest.raises(journal_store.JournalUnavailable, match="insufficient privilege"):
            await st.append([pending])
    finally:
        await pg.close_pool()
        monkeypatch.setattr(settings, "pg_dsn", dsn)
        await db.execute(f'ALTER TABLE loom.governance_journal OWNER TO "{me}"')
        await db.execute(f'DROP OWNED BY "{server}"')
        await admin.execute(f'DROP ROLE IF EXISTS "{owner}"')
        await admin.execute(f'DROP ROLE IF EXISTS "{server}"')
        await admin.close()

"""`loom doctor --rollback-to`'s count of the labelled rows the Postgres memory authority
holds that ClickHouse may lack (`doctor_rollback._PG_LABELLED_STATE`), run on a migrated
database of its own: a memory revision whose `loom.memory` row a delivery still owes
counts by its journal row, a document delivery not yet published by its own copy of the
row and every working-memory block by its columns, while a revision whose row was
delivered and a published document count nowhere. Needs only LOOM_PG_DSN."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from server.cli import doctor_rollback
from server.memory.store import pg_memory
from tests.integration._pg_database import own_connection

pytestmark = pytest.mark.asyncio

SHADOW = "team~derived"
REMOVED = {"reach_removed": ["finance#1"]}


async def _revision(conn: Any, namespace: str, seq: int, targets: int, row: dict[str, Any]) -> None:
    """A journal row and the delivery that points at it, owing `targets`."""
    at = await conn.fetchval("SELECT now()")
    await conn.execute(
        f"INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) VALUES ('acme', $1, "
        "$2, $3, 'u', 'a', 's', $4, $5, 1, $6, 'user:a', 'user', '', $7)",
        namespace,
        seq,
        at,
        f"key-{seq}",
        uuid.uuid4(),
        "c" * 64,
        {"row": row, "audit": {}},
    )
    await conn.execute(
        "INSERT INTO loom.memory_deliveries (org, namespace, seq, targets, lease_until, "
        "committed_at) VALUES ('acme', $1, $2, $3, now() + interval '1 day', $4)",
        namespace,
        seq,
        targets,
        at,
    )


async def _document(
    conn: Any, namespace: str, uri: str, row: dict[str, Any], *, settled: bool
) -> None:
    await conn.execute(
        "INSERT INTO loom.knowledge_deliveries (org, namespace, source_uri, version, user_id, "
        "row, targets, lease_until, settled) "
        "VALUES ('acme', $1, $2, 1, '-', $3, 1, now() + interval '1 day', $4)",
        namespace,
        uri,
        row,
        settled,
    )


async def _block(conn: Any, namespace: str, key: str, removed: list[str]) -> None:
    await conn.execute(
        "INSERT INTO loom.working_memory (org, namespace, agent, user_id, session_id, run_id, "
        "block_key, content, char_limit, created_at, updated_at, version, reach_removed) "
        "VALUES ('acme', $1, 'a', 'u', 's', '-', $2, 'notes', 100, now(), now(), 1, $3)",
        namespace,
        key,
        removed,
    )


async def test_the_count_reads_what_clickhouse_may_lack_and_nothing_delivered() -> None:
    async with own_connection() as conn:
        owed = pg_memory.MEMORY_ROW | pg_memory.AUDIT_ROW
        await _revision(conn, SHADOW, 1, pg_memory.MEMORY_ROW, {})
        await _revision(conn, "team", 2, owed, REMOVED)
        # The row was delivered; its audit row is still owed.
        await _revision(conn, SHADOW, 3, pg_memory.AUDIT_ROW, REMOVED)
        await _revision(conn, SHADOW, 4, 0, REMOVED)  # settled
        await _document(conn, SHADOW, "https://docs.example.com/plan", {}, settled=False)
        await _document(conn, "team", "https://docs.example.com/budget", REMOVED, settled=False)
        await _document(conn, SHADOW, "https://docs.example.com/notes", REMOVED, settled=True)
        await _block(conn, SHADOW, "plan", ["finance#1"])
        await _block(conn, "team", "todo", [])
        row = await conn.fetchrow(doctor_rollback._PG_LABELLED_STATE)
        assert dict(row) == {"shadow_rows": 3, "reach_removed_rows": 3}

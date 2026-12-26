"""`loom deployment move`'s Postgres copy between two databases of the test's own
(LOOM_PG_DSN), each migrated from empty (`server/cli/move_pg.py`): the append-only
governance journal takes the source's records in place of the target's, and refuses a
change again once the copy is done."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from server.cli import move_pg
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

_JOURNAL = (
    "INSERT INTO loom.governance_journal (seq, record_id, kind, committed_at, appended_at, "
    "key_id, prev_hash, record_hash, note) VALUES ($1, $2, $3, now(), now(), 'k1', "
    "decode(repeat('00', 32), 'hex'), $4, $5)"
)
_READ = "SELECT seq, record_id, kind, record_hash, note FROM loom.governance_journal ORDER BY seq"


async def _run(dsn: str, sql: str, *args: Any) -> list[Any]:
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        return [tuple(r) for r in await conn.fetch(sql, *args)]
    finally:
        await conn.close()


@pytest.mark.parametrize("owner", [False, True], ids=["superuser", "table-owner"])
async def test_the_copy_replaces_the_targets_governance_journal_and_keeps_it_append_only(
    owner: bool,
) -> None:
    """Fails when the copy's `TRUNCATE` meets the journal's refusal (every move between two
    Postgres then stops), or when the copy leaves the journal's triggers off. With `owner`,
    the move's role is no superuser but owns the target's tables, as on a managed service:
    the role the move guide requires."""
    import asyncpg

    async with own_database() as source, own_database(owner=owner) as target:
        for seq, kind in ((1, "genesis"), (2, "coverage")):
            await _run(source, _JOURNAL, seq, uuid.uuid4(), kind, bytes([seq]) * 32, f"n{seq}")
        await _run(target, _JOURNAL, 1, uuid.uuid4(), "genesis", b"\xff" * 32, "the target's")
        report = await move_pg.copy_all_async(source, target, parallel=2)
        assert report.tables["governance_journal"] == 2
        assert await _run(target, _READ) == await _run(source, _READ)
        for change in (
            "DELETE FROM loom.governance_journal",
            "UPDATE loom.governance_journal SET note = 'edited'",
            "TRUNCATE loom.governance_journal",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):
                await _run(target, change)

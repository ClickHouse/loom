"""The Postgres twin's insert (`server.memory.store.run_reads_pg.insert`): one transaction
that deletes the expired rows of the run keys it writes before it inserts, so a row the
retention sweep has not reached yet, a run's expired begin row included, never stands in
for the new one; a row whose key Postgres cannot index is refused before it."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.core import governance_journal, pg
from server.core.errors import ValidationError
from server.memory.app import run_reads
from server.memory.domain.labels import Claims, principal_of
from server.memory.store import run_reads_pg

BOT = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))


class _Tx:
    """`pg.transaction`, logging each statement sent in it; `fail` raises from the insert."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, tuple[Any, ...]]] = []
        self.fail = False

    async def execute(self, sql: str, *args: Any) -> None:
        if self.fail and "INSERT" in sql:
            raise ConnectionError("primary lost")
        self.sent.append((" ".join(sql.split()), args))

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[_Tx]:
        yield self


@pytest.fixture
def tx(monkeypatch: pytest.MonkeyPatch) -> _Tx:
    tx = _Tx()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "transaction", tx)
    run_reads._families.clear()
    return tx


async def test_a_run_begun_again_drops_its_expired_rows_before_the_insert(tx: _Tx) -> None:
    assert BOT is not None
    await run_reads.begin("acme", "a", BOT, parent="p")
    [(drop, keys), (insert, columns)] = tx.sent
    assert drop.startswith("DELETE FROM loom.run_reads") and "r.expires_at <= now()" in drop
    assert keys == (["acme"], ["run:a"]), "each run key once, whatever its rows"
    assert insert.startswith("INSERT INTO loom.run_reads") and "ON CONFLICT DO NOTHING" in insert
    kinds = columns[run_reads_pg.COLUMNS.index("kind")]
    assert kinds == ["begin", "parent"]


async def test_the_drop_of_expired_rows_runs_on_the_retention_sweeps_path(
    tx: _Tx, pooled_guard: Callable[[Any], Any]
) -> None:
    """The rows a write drops are past their expiry, as the retention sweep's are: the drop
    runs inside that path, so the governance guard counts no bypass."""
    assert BOT is not None
    pooled_guard(tx)
    await run_reads.begin("acme", "a", BOT, parent="p")
    assert governance_journal.bypasses() == []
    assert [sql.split(" ", 3)[:3] for sql, _ in tx.sent] == [
        ["DELETE", "FROM", "loom.run_reads"],
        ["INSERT", "INTO", "loom.run_reads"],
    ]


async def test_a_failed_transaction_is_a_record_not_stored(tx: _Tx) -> None:
    assert BOT is not None
    tx.fail = True
    with pytest.raises(run_reads_pg.RunReadsUnavailable):
        await run_reads.begin("acme", "a", BOT)


async def test_a_key_postgres_cannot_index_is_refused_before_any_statement(tx: _Tx) -> None:
    """Postgres refuses an index entry past its limit, and nothing caps the session a
    request names: a begin whose row's key passes `pg.KEY_MAX_BYTES` answers 422."""
    assert BOT is not None
    reader = run_reads.Ident(session_id="s" * pg.KEY_MAX_BYTES, actor=BOT.subject)
    with pytest.raises(ValidationError, match="Postgres can index"):
        await run_reads.begin("acme", "a", BOT, reader)
    assert tx.sent == []


def test_the_key_bound_counts_the_primary_key_s_text_and_the_room_asked() -> None:
    row: dict[str, Any] = {c: "" for c in run_reads_pg.COLUMNS}
    row |= {"org": "acme", "run_key": "run:a", "kind": "read", "subjects": ["ana"]}
    used = len("acme") + len("run:a") + len("read") + len("ana")
    row["session_id"] = "s" * (pg.KEY_MAX_BYTES - used)
    run_reads_pg.refuse_unstorable(row)
    with pytest.raises(ValidationError):
        run_reads_pg.refuse_unstorable(row, room=1)
    with pytest.raises(ValidationError):
        run_reads_pg.refuse_unstorable(row | {"subjects": ["ana", "b"]})

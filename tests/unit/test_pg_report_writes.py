"""A record write under the Postgres authority (`record_writes.committed`): one transaction
that bounds its lock waits, takes the org's lock shared, reads the erasure ledger on its own
connection and writes. The directory read an open user erasure needs runs with no
transaction open, and a lock wait past the timeout answers the record's busy error. The
reports' ClickHouse erasure steps take the writers' fence only where writers take it.

These tests fail when the ledger is read on another connection or before the lock, when the
spellings are read inside a transaction, when an unreadable directory lets the write through,
and when a lock wait reaches the caller as an outage instead of the record's busy error."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import asyncpg
import pytest

from server.core import pg
from server.core.errors import ErasureRunningError
from server.knowledge.app import gaps, record_writes
from server.knowledge.store.pg_reports import ReportsBusy

ORG, NS = "acme", "team"


class _Conn:
    """A transaction's connection that logs its statements; `refuse` names a statement
    fragment answered with a lock timeout."""

    def __init__(self, log: list[tuple[Any, ...]], refuse: str = "") -> None:
        self.log = log
        self.refuse = refuse

    async def execute(self, sql: str, *args: Any) -> None:
        self.log.append(("execute", sql, args))
        if self.refuse and self.refuse in sql:
            raise asyncpg.exceptions.LockNotAvailableError("canceling statement: lock timeout")


class _Tx:
    """`pg.transaction` as the caller sees it: an error raised in the block rolls back and
    leaves as the real one turns it (a lock wait as an outage)."""

    def __init__(self) -> None:
        self.log: list[tuple[Any, ...]] = []
        self.open = False
        self.conns: list[_Conn] = []
        self.refuse = ""

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[_Conn]:
        conn = _Conn(self.log, self.refuse)
        self.conns.append(conn)
        self.open = True
        self.log.append(("begin",))
        try:
            yield conn
        except Exception as e:
            self.log.append(("rollback",))
            pg._raise_if_unavailable(e)
            raise
        else:
            self.log.append(("commit",))
        finally:
            self.open = False


@pytest.fixture
def tx(monkeypatch: pytest.MonkeyPatch) -> _Tx:
    t = _Tx()
    monkeypatch.setattr(pg, "transaction", t)
    return t


def _ledger(
    monkeypatch: pytest.MonkeyPatch, tx: _Tx, answer: Any = False
) -> list[tuple[Any, set[str] | None, set[str] | None]]:
    """The ledger check answers `answer` (an exception class is raised while no spellings
    are passed); returns the connection, the askers and the spellings of each check."""
    asked: list[tuple[Any, set[str] | None, set[str] | None]] = []

    async def since(
        org: str,
        namespace: str,
        since_s: int,
        askers: set[str] | None,
        *,
        conn: Any = None,
        spelled: set[str] | None = None,
    ) -> bool:
        tx.log.append(("ledger",))
        asked.append((conn, askers, spelled))
        if isinstance(answer, type) and spelled is None:
            raise answer()
        return bool(answer) and not isinstance(answer, type)

    monkeypatch.setattr(gaps, "erasure_since", since)
    return asked


async def _commit(written: list[Any], people: set[str] | None = None) -> str:
    async def write(conn: Any) -> str:
        written.append(conn)
        return "written"

    return await record_writes.committed(
        ORG,
        NS,
        100,
        {"ana@acme.com", "-", ""} if people is None else people,
        lock_key=pg.REPORTS_LOCK_KEY,
        busy=ReportsBusy,
        write=write,
    )


async def test_a_write_reads_the_ledger_under_the_lock_on_its_own_connection(
    tx: _Tx, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _ledger(monkeypatch, tx)
    written: list[Any] = []
    assert await _commit(written) == "written"
    [conn] = tx.conns
    assert written == [conn] and asked == [(conn, {"ana@acme.com"}, None)]
    steps = [e[0] if e[0] != "execute" else e[1] for e in tx.log]
    assert steps == [
        "begin",
        f"SET LOCAL lock_timeout = {pg.settings.pg_commit_lock_timeout_ms}",
        f"SELECT pg_advisory_xact_lock_shared({pg.REPORTS_LOCK_KEY})",
        "ledger",
        "commit",
    ]
    assert tx.log[2][2] == (ORG,)


async def test_an_open_user_erasure_reads_the_spellings_with_no_transaction_open(
    tx: _Tx, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _ledger(monkeypatch, tx, gaps.SpellingsNeeded)

    async def spellings(org: str, askers: set[str]) -> set[str]:
        assert not tx.open, "the directory was read inside a transaction"
        tx.log.append(("directory",))
        return {"ana@acme.com", "ana.l@acme.com"}

    monkeypatch.setattr(gaps, "asker_spellings", spellings)
    written: list[Any] = []
    assert await _commit(written) == "written"
    assert [e[0] for e in tx.log if e[0] != "execute"] == [
        "begin",
        "ledger",
        "rollback",
        "directory",
        "begin",
        "ledger",
        "commit",
    ]
    assert asked[-1] == (tx.conns[1], {"ana@acme.com"}, {"ana@acme.com", "ana.l@acme.com"})
    assert written == [tx.conns[1]]


async def test_an_unreadable_directory_refuses_as_an_erasure_does(
    tx: _Tx, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ledger(monkeypatch, tx, gaps.SpellingsNeeded)

    async def unreadable(org: str, askers: set[str]) -> set[str]:
        raise RuntimeError("ClickHouse did not answer")

    monkeypatch.setattr(gaps, "asker_spellings", unreadable)
    written: list[Any] = []
    with pytest.raises(ErasureRunningError):
        await _commit(written)
    assert written == []


async def test_an_erasure_reaching_the_record_refuses_with_nothing_written(
    tx: _Tx, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ledger(monkeypatch, tx, True)
    written: list[Any] = []
    with pytest.raises(ErasureRunningError):
        await _commit(written)
    assert written == [] and tx.log[-1] == ("rollback",)


@pytest.mark.parametrize("waits_on", ["pg_advisory_xact_lock_shared", "UPDATE"])
async def test_a_lock_wait_past_the_timeout_answers_the_records_busy_error(
    tx: _Tx, monkeypatch: pytest.MonkeyPatch, waits_on: str
) -> None:
    """Fails when the lock wait is caught outside the transaction, which answers it as a
    503 POSTGRES_UNAVAILABLE: the record's busy error, with its retry, never reached."""
    _ledger(monkeypatch, tx)
    tx.refuse = waits_on

    async def update(conn: Any) -> None:
        await conn.execute("UPDATE loom.knowledge_reports SET version = 2")

    with pytest.raises(ReportsBusy) as busy:
        await record_writes.committed(
            ORG,
            NS,
            100,
            {"ana@acme.com"},
            lock_key=pg.REPORTS_LOCK_KEY,
            busy=ReportsBusy,
            write=update,
        )
    assert busy.value.status_code == 503 and busy.value.extra["retry_after_s"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [False, True])
async def test_the_reports_clickhouse_erasure_takes_the_write_fence_only_where_writers_do(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """ClickHouse-only, both report steps run inside the writers' fence; under the Postgres
    authority no writer writes the ClickHouse table, so neither takes it. Either way the
    statements read in sequence."""
    from server.core import lease_writes
    from server.core.ch import sequential_reads_active
    from server.erasure.store import steps_ledgers
    from server.knowledge.domain.reports import writer_lease_name

    fences: list[str] = []
    sent: list[bool] = []

    @asynccontextmanager
    async def fenced(name: str, **_: Any) -> AsyncIterator[Any]:
        fences.append(name)
        yield lambda _uncertain: None

    async def statement(*_: Any, **__: Any) -> int:
        sent.append(sequential_reads_active())
        return 1

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(lease_writes, "fenced", fenced)
    monkeypatch.setattr(steps_ledgers, "delete_scoped", statement)
    monkeypatch.setattr(steps_ledgers, "count_then_mutate", statement)
    assert await steps_ledgers.delete_knowledge_reports_by_user(ORG, ["erin"], ch=None) == 2
    assert await steps_ledgers.delete_knowledge_reports_by_namespace(ORG, NS, ch=None) == 1
    assert fences == ([] if postgres else [writer_lease_name(ORG)] * 2)
    assert sent == [True, True, True]

"""The memory journal's partition worker (server/memory/workers/pg_journal_partitions.py)
and its DDL (server/memory/store/pg_journal.py): the partitions 48 hours ahead, a refused
DDL left to the next pass, and nothing dropped."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest

from server.core import pg
from server.memory.store import pg_journal
from server.memory.workers import pg_journal_partitions

NOW = datetime(2030, 3, 4, 5, 6, 7, tzinfo=UTC)


def test_the_partitions_run_from_the_current_hour_to_48_hours_ahead() -> None:
    hours = pg_journal.hours_ahead(NOW)
    assert hours[0] == datetime(2030, 3, 4, 5, tzinfo=UTC)
    assert hours[-1] == datetime(2030, 3, 6, 5, tzinfo=UTC)
    assert len(hours) == 49
    assert [pg_journal.partition_name(h) for h in hours[:2]] == [
        "memory_journal_2030030405",
        "memory_journal_2030030406",
    ]
    # Named by the UTC hour, whatever zone the clock reads in.
    east = NOW.astimezone(datetime.fromisoformat("2030-01-01T00:00+09:00").tzinfo)
    assert pg_journal.hours_ahead(east) == hours


class _Journal:
    """The store as the pass sees it: the partitions that exist, and an `add_partition`
    that refuses the hours in `refuse` once each."""

    def __init__(self, names: set[str], refuse: set[datetime] = frozenset()) -> None:
        self.names = set(names)
        self.refuse = set(refuse)
        self.tried: list[datetime] = []

    async def existing(self) -> tuple[datetime, set[str]]:
        return NOW, set(self.names)

    async def add_partition(self, hour: datetime) -> bool:
        self.tried.append(hour)
        if hour in self.refuse:
            self.refuse.discard(hour)
            return False
        self.names.add(pg_journal.partition_name(hour))
        return True


def _store(monkeypatch: pytest.MonkeyPatch, journal: _Journal) -> None:
    monkeypatch.setattr(pg_journal, "existing", journal.existing)
    monkeypatch.setattr(pg_journal, "add_partition", journal.add_partition)


async def test_a_pass_adds_every_missing_hour_and_drops_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hours = pg_journal.hours_ahead(NOW)
    past = "memory_journal_2030030105"  # three days old: kept
    journal = _Journal({past, pg_journal.partition_name(hours[0])})
    _store(monkeypatch, journal)
    assert await pg_journal_partitions.run_pass() == {"added": 48, "refused": 0}
    assert journal.tried == hours[1:]
    assert journal.names == {past, *map(pg_journal.partition_name, hours)}
    # Caught up: the next pass adds nothing.
    assert await pg_journal_partitions.run_pass() == {"added": 0, "refused": 0}
    assert journal.tried == hours[1:]


async def test_a_refused_partition_ends_the_pass_and_the_next_pass_adds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hours = pg_journal.hours_ahead(NOW)
    journal = _Journal(set(map(pg_journal.partition_name, hours[:40])), refuse={hours[42]})
    _store(monkeypatch, journal)
    assert await pg_journal_partitions.run_pass() == {"added": 2, "refused": 1}
    assert journal.tried == hours[40:43]
    assert await pg_journal_partitions.run_pass() == {"added": 7, "refused": 0}
    assert journal.names == set(map(pg_journal.partition_name, hours))


class _Conn:
    """A pooled connection that records statements; `refuse_at` raises a lock timeout on
    the statement that contains it."""

    def __init__(self, *, exists: bool = False, refuse_at: str = "") -> None:
        self.sql: list[str] = []
        self.exists = exists
        self.refuse_at = refuse_at
        self.committed = False

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        yield
        self.committed = True

    async def execute(self, sql: str, *_a: Any) -> str:
        self.sql.append(sql)
        if self.refuse_at and self.refuse_at in sql:
            raise asyncpg.exceptions.LockNotAvailableError("canceling statement due to lock")
        return ""

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.sql.append(sql)
        return "loom.x" if self.exists else None


def _pool(monkeypatch: pytest.MonkeyPatch, conn: _Conn) -> None:
    @contextlib.asynccontextmanager
    async def connection() -> AsyncIterator[_Conn]:
        yield conn

    monkeypatch.setattr(pg, "connection", connection)


async def test_a_partition_is_created_and_attached_under_the_lock_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn()
    _pool(monkeypatch, conn)
    assert await pg_journal.add_partition(datetime(2030, 3, 4, 5, tzinfo=UTC)) is True
    assert conn.committed
    assert conn.sql[0] == "SET LOCAL lock_timeout = '100ms'"
    assert conn.sql[-2] == (
        "CREATE TABLE loom.memory_journal_2030030405 (LIKE loom.memory_journal INCLUDING "
        "DEFAULTS) WITH (autovacuum_vacuum_insert_threshold = -1)"
    )
    assert conn.sql[-1] == (
        "ALTER TABLE loom.memory_journal ATTACH PARTITION loom.memory_journal_2030030405 "
        "FOR VALUES FROM ('2030-03-04T05:00:00+00:00') TO ('2030-03-04T06:00:00+00:00')"
    )
    assert not any(word in s for s in conn.sql for word in ("DROP", "DETACH"))


async def test_a_partition_another_pass_made_is_left_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn(exists=True)
    _pool(monkeypatch, conn)
    assert await pg_journal.add_partition(NOW.replace(minute=0, second=0)) is True
    assert not any("CREATE TABLE" in s or "ATTACH" in s for s in conn.sql)


@pytest.mark.parametrize("step", ["pg_advisory_xact_lock", "ATTACH PARTITION"])
async def test_a_lock_not_taken_in_time_refuses_the_partition(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    conn = _Conn(refuse_at=step)
    _pool(monkeypatch, conn)
    assert await pg_journal.add_partition(NOW + timedelta(hours=1)) is False
    assert not conn.committed

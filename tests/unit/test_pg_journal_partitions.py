"""The memory journal's partition worker (server/memory/workers/pg_journal_partitions.py)
and its DDL (server/memory/store/pg_journal.py): the partitions 48 hours ahead, a refused
DDL left to the next pass, the past partitions that hold no row dropped, and the reading
each pass reports for the gauges."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest

from server.core import pg
from server.memory.store import pg_journal
from server.memory.workers import pg_journal_partitions
from server.observability import pg_pipeline
from server.settings import settings
from tests.unit.clock_fake import ManualClock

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
    assert pg_journal.hour_of("memory_journal_2030030405") == hours[0]
    # Named by the UTC hour, whatever zone the clock reads in.
    east = NOW.astimezone(datetime.fromisoformat("2030-01-01T00:00+09:00").tzinfo)
    assert pg_journal.hours_ahead(east) == hours


def test_a_partition_is_behind_once_its_hour_ended_an_hour_ago() -> None:
    names = {
        "memory_journal_2030030402",  # ended 05:00 - 2 h
        "memory_journal_2030030403",  # ended 04:00, 2 h 6 min ago
        "memory_journal_2030030404",  # ended 05:00, 6 min ago: a commit may still write it
        "memory_journal_2030030405",
    }
    assert pg_journal.behind(NOW, names) == [
        "memory_journal_2030030402",
        "memory_journal_2030030403",
    ]
    assert pg_journal.behind(datetime(2030, 3, 4, 5, tzinfo=UTC), names) == [
        "memory_journal_2030030402",
        "memory_journal_2030030403",
    ]
    assert pg_journal.behind(datetime(2030, 3, 4, 4, 59, tzinfo=UTC), names) == [
        "memory_journal_2030030402"
    ]


def test_the_partitions_run_ahead_to_the_first_hour_missing() -> None:
    hours = pg_journal.hours_ahead(NOW)
    names = set(map(pg_journal.partition_name, hours))
    to_hour = timedelta(minutes=53, seconds=53)  # from NOW to the next hour
    assert pg_journal.ahead(NOW, names) == timedelta(hours=48) + to_hour
    names.discard(pg_journal.partition_name(hours[25]))
    assert pg_journal.ahead(NOW, names) == timedelta(hours=24) + to_hour
    # The current hour has none: commits fail now.
    assert pg_journal.ahead(NOW, names - {pg_journal.partition_name(hours[0])}) < timedelta(0)
    assert pg_journal.oldest_end(set()) is None
    assert pg_journal.oldest_end(names | {"memory_journal_2030030102"}) == datetime(
        2030, 3, 1, 3, tzinfo=UTC
    )


class _Journal:
    """The store as the pass sees it: the partitions that exist, an `add_partition` that
    refuses the hours in `refuse` once each, and a `drop_empty` that keeps `rows`."""

    def __init__(
        self,
        names: set[str],
        refuse: frozenset[datetime] = frozenset(),
        rows: frozenset[str] = frozenset(),
        refuse_drop: str = "",
    ) -> None:
        self.names = set(names)
        self.refuse = set(refuse)
        self.rows = rows
        self.refuse_drop = refuse_drop
        self.tried: list[datetime] = []
        self.dropping: list[list[str]] = []

    async def existing(self) -> pg_journal.Partitions:
        return pg_journal.Partitions(NOW, set(self.names), set(self.names))

    async def add_partition(self, hour: datetime) -> bool:
        self.tried.append(hour)
        if hour in self.refuse:
            self.refuse.discard(hour)
            return False
        self.names.add(pg_journal.partition_name(hour))
        return True

    async def drop_empty(self, names: Sequence[str]) -> tuple[int, str]:
        self.dropping.append(list(names))
        dropped = 0
        for name in names:
            if name == self.refuse_drop:
                self.refuse_drop = ""
                return dropped, name
            if name not in self.rows:
                self.names.discard(name)
                dropped += 1
        return dropped, ""


def _store(monkeypatch: pytest.MonkeyPatch, journal: _Journal) -> None:
    for name in ("existing", "add_partition", "drop_empty"):
        monkeypatch.setattr(pg_journal, name, getattr(journal, name))


async def test_a_pass_adds_every_missing_hour_and_drops_the_empty_past_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hours = pg_journal.hours_ahead(NOW)
    old, written, last_hour = (
        "memory_journal_2030030105",  # three days old, empty: dropped
        "memory_journal_2030030205",  # holds a row: kept
        "memory_journal_2030030404",  # ended 6 min ago: not yet behind
    )
    journal = _Journal(
        {old, written, last_hour, pg_journal.partition_name(hours[0])}, rows=frozenset({written})
    )
    _store(monkeypatch, journal)
    assert await pg_journal_partitions.run_pass() == {"added": 48, "dropped": 1, "refused": 0}
    assert journal.tried == hours[1:]
    assert journal.dropping == [[old, written]]
    assert journal.names == {written, last_hour, *map(pg_journal.partition_name, hours)}
    # The next pass adds nothing and looks at the kept partition again.
    assert await pg_journal_partitions.run_pass() == {"added": 0, "dropped": 0, "refused": 0}
    assert journal.tried == hours[1:]
    assert journal.dropping[-1] == [written]


async def test_a_caught_up_journal_takes_no_step(monkeypatch: pytest.MonkeyPatch) -> None:
    journal = _Journal(set(map(pg_journal.partition_name, pg_journal.hours_ahead(NOW))))
    _store(monkeypatch, journal)
    assert await pg_journal_partitions.run_pass() == {"added": 0, "dropped": 0, "refused": 0}
    assert journal.tried == [] and journal.dropping == []


async def test_a_refused_partition_ends_the_pass_and_the_next_pass_adds_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hours = pg_journal.hours_ahead(NOW)
    old = "memory_journal_2030030105"
    journal = _Journal(
        {old, *map(pg_journal.partition_name, hours[:40])}, refuse=frozenset({hours[42]})
    )
    _store(monkeypatch, journal)
    assert await pg_journal_partitions.run_pass() == {"added": 2, "dropped": 0, "refused": 1}
    assert journal.tried == hours[40:43]
    assert journal.dropping == []
    assert await pg_journal_partitions.run_pass() == {"added": 7, "dropped": 1, "refused": 0}
    assert journal.names == set(map(pg_journal.partition_name, hours))


async def test_a_refused_drop_is_tried_again_by_the_next_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ahead = set(map(pg_journal.partition_name, pg_journal.hours_ahead(NOW)))
    old = ["memory_journal_2030030100", "memory_journal_2030030101", "memory_journal_2030030102"]
    journal = _Journal({*ahead, *old}, refuse_drop=old[1])
    _store(monkeypatch, journal)
    assert await pg_journal_partitions.run_pass() == {"added": 0, "dropped": 1, "refused": 1}
    assert await pg_journal_partitions.run_pass() == {"added": 0, "dropped": 2, "refused": 0}
    assert journal.dropping == [old, old[1:]]
    assert journal.names == ahead


@pytest.fixture
def reading(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The worker's reading, kept apart from the module's own, on a clock the test moves;
    the horizon at its default, 49 hours."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(pg_journal_partitions, "time", clock)
    monkeypatch.setattr(pg_journal_partitions, "_refused_since", None)
    monkeypatch.setattr(pg_pipeline, "_journal", {})
    monkeypatch.setattr(settings, "ch_backup_interval_minutes", 1440)
    monkeypatch.setattr(settings, "pg_payload_restore_horizon_minutes", 0)
    return clock


def _journal_reading() -> pg_pipeline.Journal:
    ((found, _),) = pg_pipeline._journal.values()
    return found


async def test_each_pass_reports_how_far_ahead_and_past_the_horizon_the_partitions_run(
    monkeypatch: pytest.MonkeyPatch, reading: ManualClock
) -> None:
    ahead = set(map(pg_journal.partition_name, pg_journal.hours_ahead(NOW)))
    # Held by a row 52 h after its hour ended: 3 h past the 49 h horizon.
    kept = "memory_journal_2030030200"
    _store(monkeypatch, _Journal({*ahead, kept}, rows=frozenset({kept})))
    await pg_journal_partitions.run_pass()
    found = _journal_reading()
    assert found.ahead_s == (timedelta(hours=48, minutes=53, seconds=53)).total_seconds()
    assert found.past_horizon_s == timedelta(hours=3, minutes=6, seconds=7).total_seconds()
    assert found.refused_s == 0.0
    _store(monkeypatch, _Journal(set()))
    await pg_journal_partitions.run_pass()
    found = _journal_reading()
    assert found.ahead_s < 0 and found.past_horizon_s is None  # the pass read no partition


async def test_the_refusals_are_timed_until_a_pass_goes_through(
    monkeypatch: pytest.MonkeyPatch, reading: ManualClock
) -> None:
    hours = pg_journal.hours_ahead(NOW)
    journal = _Journal(set(map(pg_journal.partition_name, hours[:40])))
    _store(monkeypatch, journal)
    for _ in range(3):
        journal.refuse.add(hours[40])
        assert (await pg_journal_partitions.run_pass())["refused"] == 1
        reading.advance(10)
    assert _journal_reading().refused_s == 20.0  # from the first refused pass
    assert (await pg_journal_partitions.run_pass())["refused"] == 0
    assert _journal_reading().refused_s == 0.0
    assert (await pg_journal_partitions.run_pass())["added"] == 0  # caught up: idle
    assert _journal_reading().refused_s == 0.0


class _Conn:
    """A connection that records statements. `state` is what the state read answers (a
    dict answers by table), `rows` whether the partition holds a row (a list answers each
    read in turn), `pending` the table whose detach is pending, `locked` whether another
    session holds the drop lock, and `refuse_at` raises a lock timeout on the statement
    that contains it."""

    def __init__(
        self,
        *,
        state: str | None | dict[str, str] = None,
        rows: bool | list[bool] = False,
        pending: str | None = None,
        locked: bool = False,
        refuse_at: str = "",
    ) -> None:
        self.sql: list[str] = []
        self.state = state
        self.rows = rows if isinstance(rows, list) else [rows] * 3
        self.pending = pending
        self.locked = locked
        self.refuse_at = refuse_at
        self.committed = 0

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        self.sql.append("BEGIN")
        yield
        self.sql.append("COMMIT")
        self.committed += 1

    async def execute(self, sql: str, *_a: Any) -> str:
        self.sql.append(sql)
        if self.refuse_at and self.refuse_at in sql:
            raise asyncpg.exceptions.LockNotAvailableError("canceling statement due to lock")
        return ""

    async def fetchval(self, sql: str, *args: Any) -> Any:
        self.sql.append(sql)
        if self.refuse_at and self.refuse_at in sql:
            raise asyncpg.exceptions.LockNotAvailableError("canceling statement due to lock")
        if "pg_try_advisory_lock" in sql:
            return not self.locked
        if "SELECT EXISTS" in sql:
            return self.rows.pop(0)
        if sql == pg_journal._PENDING:
            return self.pending
        if isinstance(self.state, dict):
            return self.state[args[0].removeprefix("loom.")]
        return self.state


def _pool(monkeypatch: pytest.MonkeyPatch, conn: _Conn) -> None:
    @contextlib.asynccontextmanager
    async def connection(**_kw: Any) -> AsyncIterator[_Conn]:
        yield conn

    monkeypatch.setattr(pg, "connection", connection)
    monkeypatch.setattr(pg, "dedicated", connection)


_NAME = "memory_journal_2030030405"
_CREATE = (
    f"CREATE TABLE loom.{_NAME} (LIKE loom.memory_journal INCLUDING DEFAULTS) "
    "WITH (autovacuum_vacuum_insert_threshold = -1)"
)
_ATTACH = (
    f"ALTER TABLE loom.memory_journal ATTACH PARTITION loom.{_NAME} "
    "FOR VALUES FROM ('2030-03-04T05:00:00+00:00') TO ('2030-03-04T06:00:00+00:00')"
)
_DETACH = f"ALTER TABLE loom.memory_journal DETACH PARTITION loom.{_NAME}"


async def test_a_partition_is_created_and_attached_under_the_lock_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn()
    _pool(monkeypatch, conn)
    assert await pg_journal.add_partition(datetime(2030, 3, 4, 5, tzinfo=UTC)) is True
    assert conn.committed == 1
    assert conn.sql[1] == "SET LOCAL lock_timeout = '100ms'"
    assert conn.sql[-3:] == [_CREATE, _ATTACH, "COMMIT"]
    assert not any(word in s for s in conn.sql for word in ("DROP", "DETACH"))


async def test_a_partition_another_pass_made_is_left_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn(state="attached")
    _pool(monkeypatch, conn)
    assert await pg_journal.add_partition(NOW.replace(minute=0, second=0)) is True
    assert not any("CREATE TABLE" in s or "ATTACH" in s for s in conn.sql)


async def test_a_table_left_out_of_the_journal_is_attached_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A table of the hour's name that is not attached (an operator's detach) is no
    partition: the hour's commits would find none."""
    conn = _Conn(state="detached")
    _pool(monkeypatch, conn)
    assert await pg_journal.add_partition(datetime(2030, 3, 4, 5, tzinfo=UTC)) is True
    assert conn.sql[-2:] == [_ATTACH, "COMMIT"]
    assert _CREATE not in conn.sql
    conn = _Conn(state="pending")
    _pool(monkeypatch, conn)
    assert await pg_journal.add_partition(datetime(2030, 3, 4, 5, tzinfo=UTC)) is True
    assert conn.sql[-3:] == [f"{_DETACH} FINALIZE", _ATTACH, "COMMIT"]


@pytest.mark.parametrize("step", ["pg_advisory_xact_lock", "ATTACH PARTITION"])
async def test_a_lock_not_taken_in_time_refuses_the_partition(
    monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    conn = _Conn(refuse_at=step)
    _pool(monkeypatch, conn)
    assert await pg_journal.add_partition(NOW + timedelta(hours=1)) is False
    assert not conn.committed


async def test_an_empty_partition_is_detached_concurrently_then_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn(state="attached")
    _pool(monkeypatch, conn)
    assert await pg_journal.drop_empty([_NAME]) == (1, "")
    assert conn.sql[0] == "SET lock_timeout = '100ms'"
    statements = [s for s in conn.sql if not s.startswith("SELECT")]
    assert statements[1:] == [
        f"{_DETACH} CONCURRENTLY",
        "BEGIN",
        f"DROP TABLE loom.{_NAME}",
        "COMMIT",
    ]
    # Empty when the detach began and once it finished.
    assert [s for s in conn.sql if s.startswith("SELECT EXISTS")] == [
        f"SELECT EXISTS (SELECT 1 FROM loom.{_NAME})"
    ] * 2


async def test_a_partition_holding_a_row_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _Conn(state="attached", rows=True)
    _pool(monkeypatch, conn)
    assert await pg_journal.drop_empty([_NAME]) == (0, "")
    assert not any("DETACH" in s or "DROP" in s for s in conn.sql)


async def test_a_partition_written_during_its_detach_is_attached_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn(state="attached", rows=[False, True])
    _pool(monkeypatch, conn)
    assert await pg_journal.drop_empty([_NAME]) == (0, "")
    assert conn.sql[-3:] == [f"SELECT EXISTS (SELECT 1 FROM loom.{_NAME})", _ATTACH, "COMMIT"]
    assert not any("DROP" in s for s in conn.sql)


async def test_a_detach_left_pending_is_finished_then_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn(state="pending")
    _pool(monkeypatch, conn)
    assert await pg_journal.drop_empty([_NAME]) == (1, "")
    statements = [s for s in conn.sql if not s.startswith("SELECT")]
    assert statements[1:] == ["BEGIN", f"{_DETACH} FINALIZE", f"DROP TABLE loom.{_NAME}", "COMMIT"]


async def test_a_detach_left_pending_is_finished_before_any_other_begins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Postgres refuses a second detach while one is pending, so the pending one goes
    first, ahead of an older empty partition, and none begins while it cannot finish."""
    older = "memory_journal_2030030404"
    state = {older: "attached", _NAME: "pending"}
    conn = _Conn(state=state, pending=_NAME)
    _pool(monkeypatch, conn)
    assert await pg_journal.drop_empty([older, _NAME]) == (2, "")
    assert [s for s in conn.sql if "DETACH" in s] == [
        f"{_DETACH} FINALIZE",
        f"ALTER TABLE loom.memory_journal DETACH PARTITION loom.{older} CONCURRENTLY",
    ]
    # Left out of the names another pass read on an earlier clock, it still goes first.
    conn = _Conn(state=state, pending=_NAME)
    _pool(monkeypatch, conn)
    assert await pg_journal.drop_empty([older]) == (2, "")
    assert f"{_DETACH} FINALIZE" in conn.sql
    # An older snapshot still open: the finish times out and ends the step.
    conn = _Conn(state=state, pending=_NAME, refuse_at="FINALIZE")
    _pool(monkeypatch, conn)
    assert await pg_journal.drop_empty([older, _NAME]) == (0, _NAME)
    assert not any("CONCURRENTLY" in s or "DROP" in s for s in conn.sql)


async def test_a_refused_detach_ends_the_step(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _Conn(state="attached", refuse_at="CONCURRENTLY")
    _pool(monkeypatch, conn)
    assert await pg_journal.drop_empty([_NAME, "memory_journal_2030030406"]) == (0, _NAME)
    assert not any("DROP" in s for s in conn.sql)


async def test_drops_wait_for_none_while_another_session_holds_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn(state="attached", locked=True)
    _pool(monkeypatch, conn)
    # Skipped, not refused: no lock timed out, and the other session's pass drops them.
    assert await pg_journal.drop_empty([_NAME]) == (0, "")
    assert not any("DETACH" in s or "EXISTS" in s for s in conn.sql)

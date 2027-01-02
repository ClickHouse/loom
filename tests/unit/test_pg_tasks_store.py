"""The tasks store's statements under the Postgres authority
(server/tasks/store/pg_tasks.py, schemas/pg_migrations/075_tasks.sql), on a fake
connection: each write is one guarded statement that stamps every row it changes, the
rows map to TaskRow as ClickHouse-only reads them, a heartbeat sets no indexed column,
text Postgres cannot store answers 422 before any statement, the reads walk bounded
ranges, a write transaction bounds its lock waits and refuses a stale stamp at COMMIT, the
sweeps move a batch a transaction, and the namespace erasure waits the insert bound only
after deleting a task in progress. CH-free and Postgres-free.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import pg
from server.core.errors import ValidationError
from server.erasure.store import steps_pg
from server.erasure.store.predicates import ERASED_ANSWER
from server.tasks.domain.cursors import LAG_SECONDS
from server.tasks.domain.questions import QUESTION_COLUMNS, QUESTION_KIND
from server.tasks.domain.reminders import REMINDER_KIND, REMINDER_SUBJECT
from server.tasks.store import pg_tasks
from server.tasks.store.rows import NONE_LEFT_OUT, TASK_FIELDS
from tests.unit import test_task_claims_model, test_task_stamp_model

MIGRATION = Path(__file__).parents[2] / "schemas/pg_migrations/075_tasks.sql"
QUESTIONS = MIGRATION.with_name("089_task_questions.sql")
LINE = MIGRATION.with_name("179_task_per_item.sql")
READERS = MIGRATION.with_name("182_question_readers.sql")
ORG = "acme"
NOW = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)


def _record(**over: Any) -> dict[str, Any]:
    """A loom.tasks row as asyncpg returns it, with its stamp's lag."""
    row: dict[str, Any] = {
        "org": ORG,
        "inbox": "work",
        "namespace": "team",
        "task_id": uuid.uuid4(),
        "kind": "fix",
        "priority": 3,
        "disclosure": "internal",
        "status": "todo",
        "reason": "",
        "blocked_on": "",
        "not_before": None,
        "resume_at": None,
        "deadline": None,
        "defer_count": 0,
        "title": "a task",
        "brief": "{}",
        "from_agent": "bot",
        "from_subject": "alice@example.com",
        "origin": "",
        "parent_task_id": None,
        "idempotency_key": "",
        "owner": "",
        "attempt": 0,
        "fence": 0,
        "lease_until": None,
        "outcome": "{}",
        "last_actor": "process:bot",
        "created_at": NOW,
        "updated_at": NOW,
        "version": 1_893_553_445_000_000,
        "item_set_id": 0,
        "kept_person": "",
        "readers": [],
        "stamp_lag_us": 0,
    }
    row.update(over)
    return row


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Conn:
    """A connection that records each statement and answers it with `answer`."""

    def __init__(self, answer: Callable[[str, tuple[Any, ...]], list[Any]]) -> None:
        self.answer = answer
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.sent.append((sql, args))
        return "SET"

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        self.sent.append((sql, args))
        return self.answer(sql, args)


class _Store:
    """pg.transaction over one fake connection: each transaction's statements, whether
    it committed, and a COMMIT that takes `commit_s` on the clock."""

    def __init__(self, clock: _Clock) -> None:
        self.clock = clock
        self.commit_s = 0.0
        self.answer: Callable[[str, tuple[Any, ...]], list[Any]] = lambda sql, args: []
        self.txns: list[tuple[_Conn, str]] = []

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[_Conn]:
        conn = _Conn(lambda sql, args: self.answer(sql, args))
        try:
            yield conn
        except BaseException:
            self.txns.append((conn, "rolled back"))
            raise
        self.clock.now += self.commit_s
        self.txns.append((conn, "committed"))

    def writes(self) -> list[str]:
        """The statements sent, lock_timeout's SET LOCAL left out."""
        return [sql for conn, _ in self.txns for sql, _ in conn.sent if "lock_timeout" not in sql]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    c = _Clock()
    monkeypatch.setattr(pg_tasks, "_clock", c)
    return c


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> _Store:
    s = _Store(clock)
    monkeypatch.setattr(pg, "transaction", s.transaction)
    return s


def _one_update(sql: str) -> None:
    assert sql.startswith(("UPDATE loom.tasks t SET", "INSERT INTO loom.tasks", "WITH c AS "))
    assert sql.count("UPDATE loom.tasks") + sql.count("INSERT INTO loom.tasks") == 1
    assert "version = loom.task_stamp()" in sql or "loom.task_stamp()," in sql
    assert "RETURNING" in sql and "stamp_lag_us" in sql


def test_the_table_holds_clickhouse_onlys_columns_and_statuses() -> None:
    sql = MIGRATION.read_text()
    table = sql.split("CREATE TABLE IF NOT EXISTS loom.tasks (", 1)[1].split("PRIMARY KEY", 1)[0]
    columns = re.findall(r"^    ([a-z_]+) ", table, re.M)
    # A row's line and readers came later, added at the table's end.
    added = [
        c
        for f in (LINE, READERS)
        for c in re.findall(r"ADD COLUMN IF NOT EXISTS ([a-z_]+) ", f.read_text())
    ]
    assert columns == [*pg_tasks.COLUMNS[: -len(added)], "escalated_at", "ended_at"]
    assert pg_tasks.COLUMNS[-len(added) :] == tuple(added)
    assert "is_deleted" not in columns
    statuses = re.search(r"CHECK \(status IN \(([^)]*)\)\)", table)
    assert statuses is not None
    assert re.findall(r"'([a-z_]+)'", statuses[1]) == list(pg_tasks.STATUSES)


def test_the_models_check_the_stores_constants() -> None:
    assert test_task_claims_model.DEADLOCK_RETRIES == pg_tasks.DEADLOCK_RETRIES
    assert test_task_stamp_model.LAG_SECONDS == LAG_SECONDS
    assert test_task_stamp_model.STAMP_AGE_S == pg_tasks.STAMP_AGE_S == LAG_SECONDS - 1


async def test_a_claim_is_one_update_guarded_on_todo_and_the_fence_read(
    store: _Store,
) -> None:
    claimed = _record(status="in_progress", fence=5, owner="bot", attempt=1)
    store.answer = lambda sql, args: [claimed]
    async with pg_tasks.writing() as w:
        got = await pg_tasks.claim(
            w, ORG, str(claimed["task_id"]), fence=4, owner="bot", lease_seconds=60, actor="a"
        )
    [sql] = store.writes()
    _one_update(sql)
    assert "t.status = 'todo' AND t.fence = $6" in sql
    assert "fence = t.fence + 1" in sql and "attempt = t.attempt + 1" in sql
    assert "not_before IS NULL OR t.not_before <= now()" in sql
    conn = store.txns[0][0]
    assert conn.sent[1][1] == (ORG, str(claimed["task_id"]), "bot", 60.0, "a", 4)
    assert got is not None and got["fence"] == 5 and store.txns[0][1] == "committed"


async def test_a_pull_is_one_update_over_rows_no_other_pull_holds(store: _Store) -> None:
    first = _record(priority=1, created_at=NOW + timedelta(seconds=1))
    second = _record(priority=1, created_at=NOW)
    store.answer = lambda sql, args: [first, second]
    async with pg_tasks.writing() as w:
        got = await pg_tasks.pull(
            w,
            ORG,
            "work",
            limit=5,
            owner="bot",
            lease_seconds=60,
            actor="a",
            kinds=["fix"],
            admitted=None,
            readers=None,
        )
    [sql] = store.writes()
    _one_update(sql)
    # Locked once, in a CTE: a subquery could run again for each row it updates.
    assert sql.startswith("WITH c AS MATERIALIZED (")
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "ORDER BY priority, created_at, task_id LIMIT $6" in sql
    assert "WHERE t.org = c.org AND t.task_id = c.task_id AND t.status = 'todo'" in sql
    # The claimed rows come back in the pull's order.
    assert [g["task_id"] for g in got] == [second["task_id"], first["task_id"]]


@pytest.mark.parametrize(
    ("admitted", "bound"), [(None, None), ((), []), ((3, 2**63), [3, -(2**63)])]
)
async def test_a_pull_claims_only_the_labelled_lines_its_caller_admits(
    store: _Store, admitted: tuple[int, ...] | None, bound: list[int] | None
) -> None:
    """An allow-list: a labelled line whose set the caller's check did not admit, one that
    reached todo after the check included, is not claimed; None (no check) claims all."""
    async with pg_tasks.writing() as w:
        await pg_tasks.pull(
            w,
            ORG,
            "work",
            limit=5,
            owner="bot",
            lease_seconds=60,
            actor="a",
            admitted=admitted,
            readers=None,
        )
    [(sql, args)] = [s for s in store.txns[0][0].sent if "lock_timeout" not in s[0]]
    assert (
        "AND ($9::bigint[] IS NULL OR item_set_id = 0 OR kept_person <> '' "
        "OR item_set_id = ANY($9::bigint[])) "
    ) in sql
    assert len(args) == 10 and args[8] == bound


@pytest.mark.parametrize(
    ("readers", "bound"),
    [(None, None), ((), []), (("pat@example.com", "bot\x00"), ["pat@example.com"])],
)
async def test_a_pull_claims_a_row_with_readers_only_for_a_reader_it_names(
    store: _Store, readers: tuple[str, ...] | None, bound: list[str] | None
) -> None:
    """A row whose readers name none of the caller's identities is not claimed; None (no
    check) claims every row, and an identity Postgres cannot store is no row's reader."""
    async with pg_tasks.writing() as w:
        await pg_tasks.pull(
            w,
            ORG,
            "work",
            limit=5,
            owner="bot",
            lease_seconds=60,
            actor="a",
            admitted=None,
            readers=readers,
        )
    [(sql, args)] = [s for s in store.txns[0][0].sent if "lock_timeout" not in s[0]]
    assert (
        "AND ($10::text[] IS NULL OR cardinality(readers) = 0 OR readers && $10::text[]) "
    ) in sql
    assert len(args) == 10 and args[9] == bound


async def test_a_pull_for_a_kind_no_task_can_hold_sends_nothing(store: _Store) -> None:
    async with pg_tasks.writing() as w:
        got = await pg_tasks.pull(
            w,
            ORG,
            "work",
            limit=5,
            owner="bot",
            lease_seconds=60,
            actor="a",
            kinds=["a\x00"],
            admitted=None,
            readers=None,
        )
    assert got == [] and store.writes() == []


async def test_the_owners_writes_are_guarded_on_the_fence_and_the_owner(store: _Store) -> None:
    store.answer = lambda sql, args: [_record(status="in_progress")]
    async with pg_tasks.writing() as w:
        await pg_tasks.heartbeat(
            w, ORG, str(uuid.uuid4()), fence=2, agent="bot", lease_seconds=30, actor="a"
        )
        await pg_tasks.owner_write(
            w,
            ORG,
            str(uuid.uuid4()),
            fence=2,
            agent="bot",
            actor="a",
            changes={"status": "done", "outcome": "{}"},
        )
    for sql in store.writes():
        _one_update(sql)
        assert (
            "t.status = 'in_progress' AND t.fence = $3 "
            "AND ($4::text = '-' OR t.owner IN ('', $4::text))"
        ) in sql


async def test_a_transition_is_guarded_on_the_version_read(store: _Store) -> None:
    task = _record(version=77)
    store.answer = lambda sql, args: []
    async with pg_tasks.writing() as w:
        got = await pg_tasks.transition(w, task, {"status": "cancelled"}, actor="a")
    [sql] = store.writes()
    _one_update(sql)
    assert "WHERE t.org = $1 AND t.task_id = $2 AND t.version = $3" in sql
    assert got is None


async def test_a_terminal_write_sets_ended_at_and_a_reopen_clears_it(store: _Store) -> None:
    store.answer = lambda sql, args: [_record()]
    async with pg_tasks.writing() as w:
        await pg_tasks.transition(w, _record(), {"status": "done"}, actor="a")
        await pg_tasks.transition(w, _record(), {"status": "todo"}, actor="a")
        await pg_tasks.transition(w, _record(), {"reason": "a note"}, actor="a")
        await pg_tasks.create(w, _record(status="done"))
    done, reopened, note, created = store.writes()
    ended = (
        "ended_at = CASE WHEN $4::text IN ('cancelled', 'done', 'failed', 'wont_do') "
        "THEN date_trunc('second', clock_timestamp()) END"
    )
    # The status is the fourth parameter; a terminal one sets the end and any other
    # clears it, so a reopened task leaves tasks_ended.
    assert ended in done and ended in reopened
    assert "ended_at" not in note
    assert "CASE WHEN $8::text IN ('cancelled', 'done', 'failed', 'wont_do')" in created


async def test_a_change_to_a_column_no_transition_sets_is_refused(store: _Store) -> None:
    async with pg_tasks.writing() as w:
        with pytest.raises(ValueError, match="version"):
            await pg_tasks.transition(w, _record(), {"version": 3}, actor="a")


def _index_columns() -> set[str]:
    """Every identifier in loom.tasks' index keys and partial-index predicates."""
    sql = MIGRATION.read_text() + QUESTIONS.read_text()
    found: set[str] = set()
    for m in re.finditer(r"CREATE (?:UNIQUE )?INDEX[^;]* ON loom\.tasks ([^;]*);", sql):
        found |= set(re.findall(r"[a-z_]+", m.group(1)))
    return found


def test_no_column_a_heartbeat_sets_is_indexed() -> None:
    sets = pg_tasks._HEARTBEAT.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
    columns = set(re.findall(r"(?:^|, )([a-z_]+) =", sets))
    assert columns == {"lease_until", "last_actor", "version", "updated_at"}
    indexed = _index_columns()
    assert {"org", "status", "created_at", "ended_at", "escalated_at"} <= indexed
    assert {"q_run_id", "q_addressed_to"} <= indexed
    assert not columns & indexed


def test_the_question_columns_are_added_as_the_store_writes_them() -> None:
    added = re.findall(
        r"^ALTER TABLE loom\.tasks ADD COLUMN IF NOT EXISTS (\w+) text COLLATE \"C\" "
        r"NOT NULL DEFAULT '';$",
        QUESTIONS.read_text(),
        re.M,
    )
    assert added == list(QUESTION_COLUMNS)
    assert pg_tasks._INSERTED[-3:] == added


def test_the_counter_shard_is_the_task_ids_low_four_bits() -> None:
    sql = MIGRATION.read_text()
    assert "shard smallint NOT NULL CHECK (shard BETWEEN 0 AND 15)" in sql
    shards = re.findall(r"hashtext\((?:\w+\.)?task_id::text\) & 15", sql)
    assert len(shards) == 4  # insert, delete, and the update's two arms
    assert "% 16" not in sql


async def test_unstorable_text_is_refused_naming_its_column(store: _Store) -> None:
    texts = [c for c, v in _record().items() if isinstance(v, str)]
    assert len(texts) >= 15
    for column in texts:
        for bad in ("a\x00b", "a\ud800b"):
            async with pg_tasks.writing() as w:
                with pytest.raises(ValidationError) as e:
                    await pg_tasks.create(w, _record(**{column: bad}))
            assert column in str(e.value) and bad not in str(e.value)
    async with pg_tasks.writing() as w:
        with pytest.raises(ValidationError, match="owner"):
            await pg_tasks.claim(w, ORG, "x", fence=0, owner="\x00", lease_seconds=1, actor="a")
        with pytest.raises(ValidationError, match="outcome"):
            await pg_tasks.transition(w, _record(), {"outcome": "\x00"}, actor="a")
    assert store.writes() == []


async def test_a_task_key_past_what_postgres_indexes_is_refused_before_any_statement(
    store: _Store,
) -> None:
    """Fails when a task whose org, inbox, poster and idempotency key take more than
    `pg.KEY_MAX_BYTES` together reaches the insert, where Postgres would refuse the btree
    entry of `tasks_key` with no answer a caller can act on, when a key at the bound is
    refused, or when the refusal names a key that no shorter one would save. A poster's
    subject comes from its token, with no bound of its own."""
    fixed = sum(len(str(_record()[c]).encode()) for c in ("org", "inbox", "from_subject"))
    over = _record(idempotency_key="é" * ((pg.KEY_MAX_BYTES - fixed) // 2 + 1))
    async with pg_tasks.writing() as w:
        with pytest.raises(ValidationError) as e:
            await pg_tasks.create(w, over)
    assert e.value.to_detail()["field"] == "idempotency_key"
    assert str(pg.KEY_MAX_BYTES) in e.value.message
    assert store.writes() == []
    async with pg_tasks.writing() as w:
        await pg_tasks.create(w, _record(idempotency_key="k" * (pg.KEY_MAX_BYTES - fixed)))
    assert [sql for sql in store.writes() if sql.startswith("INSERT INTO loom.tasks")]
    # With no key, or a key that no shorter one would save, the poster is what to name.
    written = store.writes()
    for key in ("", "k"):
        long_poster = _record(from_subject="p" * pg.KEY_MAX_BYTES, idempotency_key=key)
        async with pg_tasks.writing() as w:
            with pytest.raises(ValidationError) as e:
                await pg_tasks.create(w, long_poster)
        assert e.value.to_detail()["field"] == "from_subject"
        assert "idempotency_key" not in e.value.message
        assert "org, inbox and poster take" in e.value.message
    assert store.writes() == written


def test_a_row_maps_to_taskrow_as_clickhouse_only_reads_it() -> None:
    parent = uuid.uuid4()
    record = _record(
        lease_until=datetime(2030, 1, 2, 4, 0, 0, tzinfo=UTC),
        parent_task_id=parent,
        deadline=datetime(2031, 1, 1, tzinfo=UTC),
    )
    row = pg_tasks._task(record)
    assert set(row) == set(TASK_FIELDS)
    assert row["created_at"] == datetime(2030, 1, 2, 3, 4, 5)
    assert row["lease_until"] == datetime(2030, 1, 2, 4, 0, 0)
    assert all(row[c] is None or row[c].tzinfo is None for c in pg_tasks._TIMES)
    assert row["task_id"] == record["task_id"] and row["parent_task_id"] == parent
    assert row["is_deleted"] == 0 and row["deadline"] == datetime(2031, 1, 1)
    # A time is written at the second ClickHouse's DateTime holds, a naive one as UTC.
    naive = datetime(2030, 1, 2, 3, 4, 5, 999_999)
    assert pg_tasks._bind("not_before", naive) == datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert pg_tasks._bind("parent_task_id", "") is None


async def test_every_write_transaction_bounds_its_lock_waits(store: _Store) -> None:
    async with pg_tasks.writing():
        pass
    conn, outcome = store.txns[0]
    assert conn.sent[0][0].startswith("SET LOCAL lock_timeout = ")
    assert outcome == "committed"


async def test_a_stamp_older_than_two_seconds_at_commit_rolls_back(
    store: _Store, clock: _Clock
) -> None:
    store.answer = lambda sql, args: [_record(stamp_lag_us=500_000)]
    with pytest.raises(pg.PostgresUnavailableError):
        async with pg_tasks.writing() as w:
            await pg_tasks.transition(w, _record(), {"status": "done"}, actor="a")
            clock.now += 1.6  # 0.5 s behind when it returned, 2.1 s at the commit
    assert store.txns[-1][1] == "rolled back"
    async with pg_tasks.writing() as w:
        await pg_tasks.transition(w, _record(), {"status": "done"}, actor="a")
        clock.now += 1.4
    assert store.txns[-1][1] == "committed"


async def test_a_commit_visible_past_the_lag_is_logged_and_counted(
    store: _Store, clock: _Clock, monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    counted: list[None] = []
    monkeypatch.setattr(
        pg_tasks.metrics, "record_task_event_late_commit", lambda: counted.append(None)
    )
    store.answer = lambda sql, args: [_record(stamp_lag_us=200_000)]
    store.commit_s = 3.8  # a standby's acknowledgement: 4 s after the stamp
    with caplog.at_level("WARNING", logger=pg_tasks.__name__):
        async with pg_tasks.writing() as w:
            await pg_tasks.transition(w, _record(), {"status": "done"}, actor="a")
    assert store.txns[-1][1] == "committed"
    assert len(counted) == 1
    assert "a cursor may have passed it" in caplog.text and "seq=" in caplog.text
    # A commit within the lag counts nothing.
    store.commit_s = 1.0
    async with pg_tasks.writing() as w:
        await pg_tasks.transition(w, _record(), {"status": "done"}, actor="a")
    assert len(counted) == 1


class _Deadlock(Exception):
    sqlstate = "40P01"


async def test_a_deadlocked_transaction_runs_again(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[None] = []

    async def attempt(fail: int, cause: Exception) -> str:
        calls.append(None)
        if len(calls) <= fail:
            raise pg.PostgresUnavailableError("deadlock") from cause
        return "done"

    assert await pg_tasks.retry_deadlocks(lambda: attempt(3, _Deadlock())) == "done"
    assert len(calls) == 4
    calls.clear()
    with pytest.raises(pg.PostgresUnavailableError):
        await pg_tasks.retry_deadlocks(lambda: attempt(9, _Deadlock()))
    assert len(calls) == pg_tasks.DEADLOCK_RETRIES + 1
    calls.clear()
    with pytest.raises(pg.PostgresUnavailableError):
        await pg_tasks.retry_deadlocks(lambda: attempt(9, TimeoutError()))
    assert len(calls) == 1


async def test_a_reassign_cancels_and_creates_in_one_transaction(store: _Store) -> None:
    store.answer = lambda sql, args: [_record()]
    got = await pg_tasks.reassign(
        _record(), cancel={"status": "cancelled"}, child=_record(), actor="a"
    )
    assert got is not None and len(store.txns) == 1
    cancel, create = store.writes()
    assert "t.version = $3" in cancel and create.startswith("INSERT INTO loom.tasks")


async def _list_sql(store: _Store, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> str:
    sent: list[str] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append(sql)
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    await pg_tasks.list_tasks(ORG, **kwargs, left_out=NONE_LEFT_OUT)
    [sql] = sent
    return sql


async def test_each_list_walks_bounded_ranges(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    sql = await _list_sql(store, monkeypatch, inbox="work", limit=51)
    assert "FROM unnest($4::text[]) AS s(status) CROSS JOIN LATERAL" in sql
    assert "ORDER BY priority, created_at, task_id LIMIT $2" in sql
    sql = await _list_sql(store, monkeypatch, inbox="work", newest_first=True)
    assert "FROM loom.task_counts" in sql and "HAVING sum(n) > 0" in sql
    assert "blocked_on = g.blocked_on" in sql and "ORDER BY created_at DESC, task_id" in sql
    sql = await _list_sql(store, monkeypatch, inbox="work", posted_by="carol", limit=501)
    assert sql.count("SELECT") == 3 and " UNION " in sql
    assert "from_subject = $4" in sql and "from_agent = $4" in sql
    sql = await _list_sql(store, monkeypatch, inbox="work", from_subject="carol@example.com")
    assert " UNION " not in sql and "from_agent" not in sql.split("FROM loom.tasks", 1)[1]
    sql = await _list_sql(store, monkeypatch, from_subject="Carol@example.com")
    assert "lower(from_subject) = lower($3::text) AND from_subject = $3" in sql
    with pytest.raises(ValueError):
        await pg_tasks.list_tasks(ORG, left_out=NONE_LEFT_OUT)


async def test_a_list_or_count_with_unstorable_text_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fetch(sql: str, *args: Any) -> list[Any]:
        raise AssertionError(sql)

    monkeypatch.setattr(pg, "fetch", fetch)
    assert await pg_tasks.list_tasks(ORG, inbox="a\x00", left_out=NONE_LEFT_OUT) == []
    assert await pg_tasks.inbox_counts(ORG, inbox="a\x00") == []
    assert await pg_tasks.fetch_task(ORG, "not a uuid") is None


async def test_a_write_guard_with_unstorable_text_sends_nothing(store: _Store) -> None:
    """No stored task is in an org or an inbox, or owned by an agent, whose text Postgres
    cannot store: the guard fails before any statement."""
    task_id = str(uuid.uuid4())
    async with pg_tasks.writing() as w:
        for agent in ("bot\x00x", "bot\ud800"):
            beat = await pg_tasks.heartbeat(
                w, ORG, task_id, fence=1, agent=agent, lease_seconds=30, actor="a"
            )
            owned = await pg_tasks.owner_write(
                w, ORG, task_id, fence=1, agent=agent, actor="a", changes={"reason": "r"}
            )
            assert beat is None and owned is None
        for org, inbox in ((ORG, "work\x00"), ("acme\x00", "work")):
            pulled = await pg_tasks.pull(
                w,
                org,
                inbox,
                limit=5,
                owner="bot",
                lease_seconds=60,
                actor="a",
                admitted=None,
                readers=None,
            )
            assert pulled == []
        claimed = await pg_tasks.claim(
            w, "acme\x00", task_id, fence=0, owner="bot", lease_seconds=60, actor="a"
        )
        assert claimed is None
    assert store.writes() == []


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, tuple[Any, ...]]]:
    """Each read pg.fetch is sent, answered with no row."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return []

    monkeypatch.setattr(pg, "fetch", fetch)
    return sent


async def test_a_list_drops_only_the_kinds_no_task_can_hold(
    sent: list[tuple[str, tuple[Any, ...]]],
) -> None:
    await pg_tasks.list_tasks(ORG, inbox="work", kinds=["fix", "x\x00"], left_out=NONE_LEFT_OUT)
    [(sql, args)] = sent
    assert "kind = ANY($2::text[])" in sql and args[1] == ["fix"]
    sent.clear()
    assert (
        await pg_tasks.list_tasks(ORG, inbox="work", kinds=["x\x00"], left_out=NONE_LEFT_OUT) == []
    )
    assert sent == []


async def test_a_namespaces_count_finds_the_oldest_task_of_the_namespace(
    sent: list[tuple[str, tuple[Any, ...]]],
) -> None:
    await pg_tasks.inbox_counts(ORG, namespace="team")
    await pg_tasks.inbox_counts(ORG, inbox="work")
    (team, team_args), (inbox, _) = sent
    assert "t.namespace = $2" in team.split("LEFT JOIN LATERAL", 1)[1]
    assert team_args == (ORG, "team", [])
    assert "namespace" not in inbox


async def test_a_counts_oldest_over_the_served_rows_steps_over_the_others(
    sent: list[tuple[str, tuple[Any, ...]]],
) -> None:
    """With `readers`, the probe of each group's oldest and the oldest of the open questions
    split off take only the rows whose readers name the caller or no one and whose line is
    not labelled; the labelled lines' oldest, per item set, comes with their counts.
    Without, the statement reads every row."""
    await pg_tasks.inbox_counts(ORG, inbox="work", me=["ana"], readers=["sub:ana", "x\x00"])
    await pg_tasks.inbox_counts(ORG, inbox="work", me=["ana"])
    await pg_tasks.labelled_counts(ORG, inbox="work", readers=["sub:ana"])
    (sql, args), (every, every_args), (labelled, _) = sent
    unlabelled = (
        "(cardinality(readers) = 0 OR readers && $4::text[]) AND "
        "(item_set_id = 0 OR kept_person <> '')"
    )
    assert f"min(created_at) FILTER (WHERE {unlabelled}) AS oldest" in sql
    probe = sql.split("LATERAL", 1)[1]
    assert f"AND {unlabelled} ORDER BY t.created_at LIMIT 1) m ON true" in probe
    assert args == (ORG, "work", ["ana"], ["sub:ana"])
    assert "readers" not in every and "FILTER" not in every and every_args == args[:3]
    assert "count(*) AS n, min(created_at) AS oldest FROM loom.tasks" in labelled


async def test_the_triage_count_of_an_empty_pull_counts_only_the_served_rows(
    sent: list[tuple[str, tuple[Any, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `readers` and `admitted`, the rows whose readers name the caller or no one and
    whose line is not labelled or is of an admitted set, bound as Postgres stores it;
    with neither, the counter rows. The line sets of a status are read as the pull reads
    its todo lines."""
    counted: list[tuple[str, tuple[Any, ...]]] = []

    async def fetchval(sql: str, *args: Any) -> int:
        counted.append((sql, args))
        return 2

    monkeypatch.setattr(pg, "fetchval", fetchval)
    got = await pg_tasks.triage_waiting(ORG, "work", readers=["sub:ana"], admitted=[2**63])
    assert got == 2
    assert await pg_tasks.triage_waiting(ORG, "work", readers=None, admitted=None) == 2
    (served, served_args), (every, every_args) = counted
    assert served == (
        "SELECT count(*) FROM loom.tasks WHERE org = $1 AND inbox = $2 AND status = 'triage' "
        "AND (cardinality(readers) = 0 OR readers && $3::text[]) "
        "AND (item_set_id = 0 OR kept_person <> '' OR item_set_id = ANY($4::bigint[]))"
    )
    assert served_args == (ORG, "work", ["sub:ana"], [-(2**63)])
    assert "FROM loom.task_counts" in every and every_args == (ORG, "work")
    await pg_tasks.line_sets(ORG, "work", "triage")
    [(sets, sets_args)] = sent
    assert "status = $3 AND item_set_id <> 0 AND kept_person = '' LIMIT $4" in sets
    assert sets_args == (ORG, "work", "triage", pg_tasks.LINE_SETS_MAX + 1)


async def test_a_group_of_questions_for_others_none_served_has_no_oldest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fetch(sql: str, *args: Any) -> list[Any]:
        group = {"inbox": "work", "status": "blocked", "blocked_on": "human"}
        return [{**group, "n": 0, "oldest": None, "others": 2, "others_oldest": None}]

    monkeypatch.setattr(pg, "fetch", fetch)
    got = await pg_tasks.inbox_counts(ORG, inbox="work", readers=["sub:ana"])
    assert [(c["for_me"], c["n"], c["oldest"]) for c in got] == [(0, 2, None)]


async def test_only_the_per_set_read_of_the_labelled_lines_is_bounded(
    sent: list[tuple[str, tuple[Any, ...]]],
) -> None:
    """The per-group read, taken past the bound, reads every group as `inbox_counts` does:
    a group it cut would keep its refused lines in the count."""
    await pg_tasks.labelled_counts(ORG, inbox="work")
    await pg_tasks.labelled_counts(ORG, inbox="work", per_set=False)
    (by_set, by_set_args), (by_group, by_group_args) = sent
    assert by_set.endswith("GROUP BY 1, 2, 3, 4, 5, 6 LIMIT $4")
    assert by_set_args[-1] == pg_tasks.LINE_SETS_MAX + 1
    assert "LIMIT" not in by_group and "0::bigint AS set_id" in by_group
    assert by_group_args == by_set_args[:-1]


async def test_a_cursor_pages_task_lines_are_one_read_by_the_primary_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pairs bound as two arrays over `(inbox, task_id)`, labelled lines alone, each
    set id read back unsigned; a pair whose inbox Postgres cannot store is not sent."""
    sent: list[tuple[str, tuple[Any, ...]]] = []
    tid = "00000000-0000-4000-8000-000000000001"

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return [{"tid": tid, "item_set_id": -5}]

    monkeypatch.setattr(pg, "fetch", fetch)
    assert await pg_tasks.task_line_sets(ORG, [("work", tid), ("x\x00", tid)]) == {tid: 2**64 - 5}
    ((sql, args),) = sent
    assert "(inbox, task_id) IN (SELECT * FROM unnest($2::text[], $3::uuid[]))" in sql
    assert "item_set_id <> 0 AND kept_person = ''" in sql
    assert args == (ORG, ["work"], [tid])
    assert await pg_tasks.task_line_sets(ORG, [("x\x00", tid)]) == {} and len(sent) == 1


async def test_a_count_sums_the_counter_rows_above_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append(sql)
        return [
            {
                "inbox": "work",
                "status": "todo",
                "blocked_on": "",
                "n": 3,
                "oldest": NOW,
                "others": None,
                "others_oldest": None,
            },
        ]

    monkeypatch.setattr(pg, "fetch", fetch)
    [count] = await pg_tasks.inbox_counts(ORG, inbox="work")
    assert count == {
        "inbox": "work",
        "status": "todo",
        "blocked_on": "",
        "for_me": 1,
        "n": 3,
        "oldest": datetime(2030, 1, 2, 3, 4, 5),
    }
    [sql] = sent
    assert "FROM loom.task_counts" in sql and "HAVING sum(n) > 0" in sql
    assert "LEFT JOIN LATERAL" in sql and "ORDER BY t.created_at LIMIT 1) m ON true" in sql


async def test_the_sweeps_move_a_batch_a_transaction_until_one_comes_back_short(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def answer(sql: str, args: tuple[Any, ...]) -> list[Any]:
        if sql == pg_tasks._RESUME:
            left = sizes.pop(0)
            return [_record() for _ in range(left)]
        return [_record() for _ in args[1]]  # one row per task id

    store.answer = answer
    batches: list[tuple[int, int]] = []

    async def note(w: pg_tasks.Write, rows: list[Any]) -> None:
        batches.append((id(w), len(rows)))

    due = [pg_tasks.Expiry(ORG, str(uuid.uuid4()), 1, False, "expired") for _ in range(2345)]
    moved = await pg_tasks.expire(due, actor="s", until=float("inf"), on_batch=note)
    assert moved == 2345 and [n for _, n in batches] == [1000, 1000, 345]
    assert len({w for w, _ in batches}) == 3
    assert [s == pg_tasks._EXPIRE for s in store.writes()] == [True] * 3

    store.txns.clear()
    batches.clear()
    sizes = [1000, 1000, 7]
    assert await pg_tasks.resume([], actor="s", until=float("inf"), on_batch=note) == 2007
    assert [n for _, n in batches] == [1000, 1000, 7] and len(store.writes()) == 3

    store.txns.clear()
    batches.clear()
    due_triage = [pg_tasks.Escalation(ORG, str(uuid.uuid4()), 1, "{}") for _ in range(1001)]
    moved = await pg_tasks.escalate(
        due_triage, escalated_at=NOW, actor="s", until=float("inf"), on_batch=note
    )
    assert moved == 1001 and [n for _, n in batches] == [1000, 1]
    for sql in store.writes():
        _one_update(sql)


async def test_a_sweep_stops_at_its_deadline(store: _Store, clock: _Clock) -> None:
    store.answer = lambda sql, args: [_record() for _ in range(pg_tasks.BATCH)]
    assert await pg_tasks.resume([], actor="s", until=clock.now) == pg_tasks.BATCH


def test_the_sweep_statements_keep_their_guards() -> None:
    assert "t.status = 'in_progress' AND t.fence = u.fence" in pg_tasks._EXPIRE
    assert "t.lease_until < now()" in pg_tasks._EXPIRE
    assert pg_tasks._RESUME.startswith("WITH d AS MATERIALIZED (")
    assert "FOR UPDATE SKIP LOCKED" in pg_tasks._RESUME
    assert "t.version = u.version" in pg_tasks._ESCALATE
    assert "t.escalated_at IS NULL" in pg_tasks._ESCALATE


def test_the_retention_deletes_through_tasks_ended_oldest_first() -> None:
    sql = pg_tasks._DELETE_ENDED
    assert "ended_at IS NOT NULL" in sql and "ORDER BY ended_at LIMIT $1" in sql
    assert "CREATE INDEX IF NOT EXISTS tasks_ended ON loom.tasks (ended_at) " in (
        MIGRATION.read_text()
    )


async def test_the_retention_sends_its_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[Any, ...]] = []

    async def fetchrow(sql: str, *args: Any) -> Any:
        sent.append(args)
        return (1000, NOW)

    monkeypatch.setattr(pg, "fetchrow", fetchrow)
    assert await pg_tasks.delete_ended(1000, None, days=30) == (1000, NOW)
    assert sent == [(1000, None, 30)]


class _ErasureConn:
    """A dedicated session over a namespace's tasks, `leased` marking those in progress."""

    def __init__(self, ids: list[uuid.UUID], leased: set[uuid.UUID]) -> None:
        self.ids, self.leased = sorted(ids), leased
        self.deleted: list[uuid.UUID] = []
        self.pages: list[uuid.UUID | None] = []

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        yield

    async def execute(self, sql: str, *args: Any) -> str:
        return "OK"

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        if sql == steps_pg._DELETE_TASKS:
            self.deleted += args[1]
            self.ids = sorted(set(self.ids) - set(args[1]))
            return [{"leased": i in self.leased} for i in args[1]]
        after = args[3] if sql == steps_pg._TASK_NEXT_PAGE else None
        self.pages.append(after)
        left = [i for i in self.ids if after is None or i > after]
        return [{"task_id": i} for i in left[: args[2]]]


@pytest.mark.parametrize("in_progress", [False, True])
async def test_the_namespace_erasure_waits_the_insert_bound_after_a_task_in_progress(
    monkeypatch: pytest.MonkeyPatch, in_progress: bool
) -> None:
    ids = [uuid.uuid4() for _ in range(17)]
    conn = _ErasureConn(ids, {ids[5]} if in_progress else set())
    order: list[str] = []

    @asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[_ErasureConn]:
        yield conn

    @asynccontextmanager
    async def transaction() -> AsyncIterator[_ErasureConn]:
        order.append("counts and mark")
        yield conn

    async def sleep(seconds: float) -> None:
        order.append(f"wait {seconds}")

    monkeypatch.setattr(steps_pg.settings, "pg_erasure_page_rows", 5)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg, "insert_bound_s", lambda: 2.5)
    monkeypatch.setattr(steps_pg, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(steps_pg, "_mark_step", lambda conn, org: _nothing())
    assert await steps_pg.delete_pg_tasks_by_namespace(ORG, "team") == 17
    assert conn.deleted == sorted(ids) and conn.ids == []
    # Each next page starts after the last one, never from the start of the range again.
    assert conn.pages == [None, *sorted(ids)[4:15:5]]
    expected = ["wait 2.5", "counts and mark"] if in_progress else ["counts and mark"]
    assert order == expected


async def _nothing() -> None:
    return None


async def test_the_user_erasure_deletes_the_reminders_and_questions_naming_the_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a task that names the user stays, or when a question whose answer is
    kept for her is deleted rather than its answer blanked: its asker keeps it."""
    named = [uuid.uuid4() for _ in range(3)]
    asked = [uuid.uuid4() for _ in range(3)]
    answered = uuid.uuid4()

    def reminder(task_id: uuid.UUID, brief: str) -> dict[str, Any]:
        return {
            "task_id": task_id,
            "kind": REMINDER_KIND,
            "from_subject": REMINDER_SUBJECT,
            "brief": brief,
        }

    def question(
        task_id: uuid.UUID, poster: str, brief: Any, outcome: Any = None
    ) -> dict[str, Any]:
        return {
            "task_id": task_id,
            "kind": QUESTION_KIND,
            "from_subject": poster,
            "brief": json.dumps(brief),
            "outcome": json.dumps(outcome or {}),
        }

    tasks = sorted(
        [
            *(reminder(i, '{"accounts": ["bob", "alice"]}') for i in named),
            reminder(uuid.uuid4(), '{"accounts": ["bob"]}'),
            reminder(uuid.uuid4(), "not json"),
            # A reminder is matched on its accounts alone, never on an addressee.
            reminder(uuid.uuid4(), '{"addressed_to": "human:alice"}'),
            # Addressed to alice as a person and as a token; posted by her under a case.
            question(asked[0], "bob", {"addressed_to": "human:alice"}),
            question(asked[1], "bob", {"addressed_to": "process:alice"}),
            question(asked[2], "Alice", {"addressed_to": "human:carl"}),
            # Holding an answer kept for her, which only its outcome names: blanked, not
            # deleted.
            question(answered, "bob", {"addressed_to": "human:bob"}, {"kept_for": "Alice"}),
            question(uuid.uuid4(), "bob", {"addressed_to": "human:bob"}, {"kept_for": "carl"}),
            question(uuid.uuid4(), "bob", {"addressed_to": "alice"}),
            question(uuid.uuid4(), "bob", {"addressed_to": "human:bob"}),
            question(uuid.uuid4(), "bob", ["human:alice"]),
            # A question is matched on its addressee and poster alone, never on accounts.
            question(uuid.uuid4(), "bob", {"accounts": ["alice"]}),
        ],
        key=lambda r: r["task_id"],
    )
    pages: list[Any] = []
    deleted: list[uuid.UUID] = []
    blanked: list[tuple[Any, ...]] = []
    marked: list[str] = []

    class _Conn(_ErasureConn):
        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            if sql == steps_pg._DELETE_TASKS:
                deleted.extend(args[1])
                return [{"leased": False} for _ in args[1]]
            assert sql == (steps_pg._PERSON_NEXT_PAGE if pages else steps_pg._PERSON_PAGE)
            after = args[2] if pages else None
            pages.append(after)
            return [t for t in tasks if after is None or t["task_id"] > after][: args[1]]

        async def execute(self, sql: str, *args: Any) -> str:
            if sql == steps_pg._BLANK_KEPT_ANSWERS:
                blanked.append(args)
                return f"UPDATE {len(args[1])}"
            return "UPDATE 0" if sql == steps_pg._SCRUB_KEPT_TASKS else "SET"

        async def fetchval(self, sql: str, *args: Any) -> int:
            return 0

    @asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[_Conn]:
        yield _Conn([], set())

    @asynccontextmanager
    async def transaction() -> AsyncIterator[None]:
        yield None

    async def mark(conn: Any, org: str) -> None:
        marked.append(org)

    monkeypatch.setattr(steps_pg.settings, "pg_erasure_page_rows", 2)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(steps_pg, "_mark_step", mark)
    assert await steps_pg.delete_pg_tasks_by_user(ORG, ["alice", "a\x00"]) == 7
    assert sorted(deleted) == sorted(named + asked) and marked == [ORG]
    assert blanked == [(ORG, [answered], ERASED_ANSWER)]
    # One pass over both kinds, each page after the last one's final id.
    ids = [t["task_id"] for t in tasks]
    assert pages == [None, *ids[1::2]]


async def test_the_user_census_counts_an_answer_kept_for_the_user_up_to_the_erasure() -> None:
    """Fails when the census of `pg:loom.tasks` misses an answer kept for the user, which
    the step blanks, or counts one stored after the second the erasure was recorded in, as
    the kept lines' count leaves those out."""
    from server.erasure.store import mutations

    def answered(updated_at: datetime) -> dict[str, Any]:
        outcome = json.dumps({"choice": "a", "kept_for": "alice"})
        return {
            "task_id": uuid.uuid4(),
            "kind": QUESTION_KIND,
            "brief": "{}",
            "from_subject": "bob",
            "readers": [],
            "outcome": outcome,
            "updated_at": updated_at,
        }

    page = [answered(NOW + timedelta(milliseconds=999)), answered(NOW + timedelta(seconds=1))]

    class _Conn:
        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            assert sql == steps_pg._PERSON_PAGE
            return page

        async def fetchval(self, sql: str, *args: Any) -> int:
            return 0

    with mutations.recorded_scope(NOW):
        got = await steps_pg._scope_tasks(_Conn(), ORG, "user_id", "alice", ["alice"])
    assert got == {"pg:loom.tasks": 1}


@pytest.mark.parametrize("unsent", [0, 2])
async def test_the_user_erasure_blanks_the_task_lines_kept_for_the_user(
    monkeypatch: pytest.MonkeyPatch, unsent: int
) -> None:
    """Fails when a task line kept for the user keeps its text or its holder, when the
    statements bind a spelling Postgres cannot store, or when the step marks itself before
    an unsent event kept for the user can reach ClickHouse, whose `tasks.delete` then
    blanks it."""
    sent: list[tuple[str, tuple[Any, ...]]] = []
    order: list[str] = []

    class _Conn(_ErasureConn):
        async def fetch(self, sql: str, *args: Any) -> list[Any]:
            return []

        async def execute(self, sql: str, *args: Any) -> str:
            sent.append((sql, args))
            return "UPDATE 3" if sql == steps_pg._SCRUB_KEPT_TASKS else "SET"

        async def fetchval(self, sql: str, *args: Any) -> int:
            sent.append((sql, args))
            return unsent

    @asynccontextmanager
    async def dedicated(**_: Any) -> AsyncIterator[_Conn]:
        yield _Conn([], set())

    @asynccontextmanager
    async def transaction() -> AsyncIterator[None]:
        order.append("mark")
        yield None

    async def sleep(s: float) -> None:
        order.append(f"wait {s}")

    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg, "insert_bound_s", lambda: 2.5)
    monkeypatch.setattr(steps_pg, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(steps_pg, "_mark_step", lambda conn, org: _nothing())
    assert await steps_pg.delete_pg_tasks_by_user(ORG, ["erin@example.com", "e\x00"]) == 3
    assert steps_pg._SCRUB_KEPT_TASKS == (
        "UPDATE loom.tasks SET reason = '', outcome = '{}', item_set_id = 0, kept_person = '' "
        "WHERE org = $1 AND item_set_id <> 0 AND kept_person = ANY($2::text[])"
    )
    assert [a for sql, a in sent if sql == steps_pg._SCRUB_KEPT_TASKS] == [
        (ORG, ["erin@example.com"])
    ]
    assert [a for sql, a in sent if sql == steps_pg._KEPT_UNSENT] == [
        (ORG, ['"kept_person": "erin@example.com"'])
    ]
    assert order == (["wait 2.5", "mark"] if unsent else ["mark"])


async def test_the_user_census_counts_the_task_lines_kept_up_to_the_erasure() -> None:
    """Fails when the user census of `pg:loom.tasks` counts a line kept for the user on a
    task updated after the second the erasure was recorded in: a person who keeps closing
    tasks stores more behind the step, and the census would fail the saga on them. Fails too
    when a task the caller already counted is counted again for its kept line."""
    from server.erasure.store import mutations

    counted = uuid.uuid4()
    sent: list[tuple[str, tuple[Any, ...]]] = []

    class _Conn:
        async def fetchval(self, sql: str, *args: Any) -> int:
            sent.append((sql, args))
            return 1

    with mutations.recorded_scope(datetime(2030, 1, 2, 3, 4, 5, 600000, tzinfo=UTC)):
        assert (
            await steps_pg._count_kept_tasks(_Conn(), ORG, ["erin@example.com", "e\x00"], [counted])
            == 2
        )
    (tasks_sql, tasks_args), (unsent_sql, _) = sent
    assert tasks_sql.endswith(
        f"{steps_pg._KEPT_TASK} AND updated_at < $3 AND task_id <> ALL($4::uuid[])"
    )
    # The second the erasure was recorded in counts whole.
    assert tasks_args == (
        ORG,
        ["erin@example.com"],
        datetime(2030, 1, 2, 3, 4, 6, tzinfo=UTC),
        [counted],
    )
    assert unsent_sql == steps_pg._KEPT_UNSENT


def test_an_unsent_event_kept_for_the_user_is_matched_whatever_a_note_quotes() -> None:
    """Fails when the outbox needle misses the encoded line, or matches a note that quotes
    it, whose quotes the event's JSON escapes."""
    from server.tasks.store.pg_task_outbox import encode

    def row(**kw: Any) -> str:
        return encode({"task_id": uuid.uuid4(), "ts": datetime(2026, 1, 1, tzinfo=UTC), **kw})

    (needle,) = steps_pg._kept_needles(["erin@example.com"])
    assert needle in row(note="done", item_set_id=7, kept_person="erin@example.com")
    assert needle not in row(note=needle, item_set_id=0, kept_person="")
    assert needle not in row(note="", item_set_id=7, kept_person="erin@example.com.au")

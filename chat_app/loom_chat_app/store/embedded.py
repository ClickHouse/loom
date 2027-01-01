"""The turn store in one SQLite file, for exactly one replica.

Every method is one `BEGIN IMMEDIATE` transaction running the Postgres store's
statements, with the time passed in from `clock`. The transaction holds the file's write
lock, so a pick needs no `SKIP LOCKED`. One connection serves every call, on one worker
thread: calls run one at a time, and a caller that is cancelled never leaves a call
running beside the next one. The replica that serves from the file holds an exclusive
lock on `<file>.owner` for its life (`take_owner`), so a second process on the same file
never takes its events.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import socket
import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

from loom_chat_app.store import migration_files
from loom_chat_app.store.base import (
    DAILY_LEASE_S,
    POSTED_MAX,
    PROMPT_KEEP,
    REPLAYED,
    TURN_COLUMNS,
    VERIFIER_KEEP,
    Delivery,
    DueTurns,
    FeedbackValue,
    MarkKey,
    NewTurn,
    PersonVerdict,
    State,
    StoreCounts,
    StoreUnavailable,
    Turn,
)

T = TypeVar("T")

# Fixed width, so comparing two of them as strings compares the times.
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
_TIME_COLUMNS = frozenset(
    {
        "posted_at",
        "next_attempt_at",
        "queued_since",
        "lease_until",
        "created_at",
        "updated_at",
        "stop_requested_at",
    }
)
# STRICT tables need 3.37 (RETURNING, 3.35).
_SQLITE_MIN = (3, 37)
# The file cannot be reached or written. Any other error, such as a statement SQLite
# refuses, is a fault of this build and is raised as it is.
_UNAVAILABLE_CODES = frozenset(
    {
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
        sqlite3.SQLITE_READONLY,
        sqlite3.SQLITE_IOERR,
        sqlite3.SQLITE_FULL,
        sqlite3.SQLITE_CANTOPEN,
    }
)

_PUT = """
INSERT INTO chat_turns (turn_id, platform, workspace, conversation, thread_key, message_key,
                        requester, event_kind, state, posted_at, next_attempt_at,
                        queued_since, created_at, updated_at)
VALUES (:turn_id, :platform, :workspace, :conversation, :thread_key, :message_key,
        :requester, :event_kind, 'stored', :posted_at, :now, :now, :now, :now)
ON CONFLICT (turn_id) DO NOTHING
RETURNING turn_id
"""

_STORED_DUE = """
SELECT turn_id FROM chat_turns
WHERE state = 'stored' AND next_attempt_at <= :now
ORDER BY posted_at, turn_id
LIMIT 1
"""

_ADMITTED_DUE = """
SELECT t.turn_id FROM chat_turns t
WHERE t.state = 'admitted'
  AND t.next_attempt_at <= :now
  AND NOT EXISTS (
      SELECT 1 FROM chat_turns e
      WHERE e.platform = t.platform AND e.workspace = t.workspace
        AND e.conversation = t.conversation AND e.thread_key = t.thread_key
        AND e.requester = t.requester
        AND e.state IN ('stored', 'admitted', 'running')
        AND (e.posted_at, e.turn_id) < (t.posted_at, t.turn_id))
ORDER BY t.posted_at, t.turn_id
LIMIT 1
"""

_LEASE = """
UPDATE chat_turns SET state = 'running', lease_holder = :holder, lease_until = :until,
    attempts = attempts + 1, updated_at = :now
WHERE turn_id = :turn_id
RETURNING *
"""

_MARK_ADMITTED = """
UPDATE chat_turns SET state = 'admitted', lease_holder = '', lease_until = NULL,
    attempts = max(attempts - 1, 0), next_attempt_at = :now, updated_at = :now
WHERE turn_id = :turn_id AND lease_holder = :holder AND state = 'running'
RETURNING turn_id
"""

_EARLIER_OPEN = """
SELECT 1 FROM chat_turns
WHERE platform = :platform AND workspace = :workspace AND conversation = :conversation
  AND thread_key = :thread_key AND requester = :requester
  AND state IN ('stored', 'admitted', 'running')
  AND (posted_at, turn_id) < (:posted_at, :turn_id)
LIMIT 1
"""

_RESTART_FOLLOWERS = """
UPDATE chat_turns SET queued_since = :now, updated_at = :now
WHERE platform = :platform AND workspace = :workspace AND conversation = :conversation
  AND thread_key = :thread_key AND requester = :requester AND state IN ('stored', 'admitted')
  AND (posted_at, turn_id) > (:posted_at, :turn_id)
"""

_ORDER_KEY = "platform, workspace, conversation, thread_key, requester, posted_at, turn_id"

_REQUEST_STOP = """
UPDATE chat_turns SET stop_requested_at = coalesce(stop_requested_at, :now), updated_at = :now
WHERE turn_id = :turn_id AND state IN ('stored', 'admitted', 'running')
RETURNING state
"""

_STOPS_FOR = """
SELECT turn_id FROM chat_turns
WHERE state = 'running' AND lease_holder = :holder AND stop_requested_at IS NOT NULL
"""

_OPEN_IN_SESSION = """
SELECT * FROM chat_turns
WHERE platform = :platform AND workspace = :workspace AND conversation = :conversation
  AND requester = :requester AND state IN ('stored', 'admitted', 'running')
  AND json_extract(marks, '$.open.status.thread') = :thread
ORDER BY posted_at, turn_id
LIMIT 1
"""

_TURN_BY_DM = """
SELECT * FROM chat_turns
WHERE platform = :platform AND workspace = :workspace
  AND dm_conversation = :dm_conversation AND dm_message_key = :dm_message_key
  AND dm_message_key <> ''
LIMIT 1
"""

_OTHER_SESSION_OWNER = """
SELECT 1 FROM chat_turns
WHERE platform = :platform AND workspace = :workspace AND conversation = :conversation
  AND state = 'running' AND turn_id <> :turn_id
  AND json_extract(marks, '$.open.status.thread') = :thread
LIMIT 1
"""

# As the Postgres store picks: the predicate is the partial index's, and an ended turn
# waits 5 seconds after it ended (`:ended`), then until next_attempt_at, its backoff.
_UNSETTLED_DUE = """
SELECT turn_id, coalesce(json_extract(marks, '$.settle_attempts'), 0) FROM chat_turns
WHERE state IN ('posted', 'failed', 'dead') AND json_extract(marks, '$.open') <> '{}'
  AND coalesce(json_extract(marks, '$.settle_attempts'), 0) < :max_attempts
  AND next_attempt_at <= :now AND updated_at < :ended
ORDER BY next_attempt_at
LIMIT :limit
"""

_CLAIM_UNSETTLED = """
UPDATE chat_turns
   SET marks = json_set(marks, '$.settle_attempts', :attempts), next_attempt_at = :next
 WHERE turn_id = :turn_id
"""

_ABANDON_UNSETTLED = """
UPDATE chat_turns SET marks = json_set(marks, '$.open', json('{}'))
WHERE state IN ('posted', 'failed', 'dead') AND json_extract(marks, '$.open') <> '{}'
  AND coalesce(json_extract(marks, '$.settle_attempts'), 0) >= :max_attempts
RETURNING turn_id
"""

_SET_REQUEST_ID = """
UPDATE chat_turns SET request_id = :request_id, updated_at = :now
WHERE turn_id = :turn_id AND request_id = ''
RETURNING request_id
"""

_SET_DELIVERY = """
UPDATE chat_turns SET delivery = :delivery,
    dm_conversation = coalesce(nullif(:dm_conversation, ''), dm_conversation),
    dm_message_key = coalesce(nullif(:dm_message_key, ''), dm_message_key), updated_at = :now
WHERE turn_id = :turn_id AND lease_holder = :holder AND state = 'running'
RETURNING turn_id
"""

_RENEW = """
UPDATE chat_turns SET lease_until = :until, updated_at = :now
WHERE turn_id IN (SELECT value FROM json_each(:turn_ids))
  AND lease_holder = :holder AND state = 'running'
RETURNING turn_id
"""

_FENCE = """
UPDATE chat_turns SET state = 'running', lease_holder = :holder, lease_until = :until,
    updated_at = :now
WHERE turn_id = :turn_id AND state IN ('stored', 'admitted', 'running')
  AND (lease_holder = :holder OR lease_holder = '' OR lease_until IS NULL OR lease_until < :now)
RETURNING turn_id
"""

_TAKE_WAITING = """
UPDATE chat_turns SET state = 'running', lease_holder = :holder, lease_until = :until,
    updated_at = :now
WHERE turn_id = :turn_id AND state IN ('stored', 'admitted')
RETURNING turn_id
"""

_SETTLE = f"""
UPDATE chat_turns SET state = :state, outcome = :outcome, reason = :reason, run_id = :run_id,
    request_id = :request_id, marks = :marks, queued_since = NULL, lease_holder = '',
    lease_until = NULL, updated_at = :now
WHERE turn_id = :turn_id AND lease_holder = :holder AND state = 'running'
RETURNING {_ORDER_KEY}
"""

_REQUEUE = f"""
UPDATE chat_turns SET
    state = CASE WHEN :counted AND attempts >= :max_attempts THEN 'dead' ELSE :to END,
    attempts = CASE WHEN :counted THEN attempts ELSE max(attempts - 1, 0) END,
    reason = CASE WHEN :counted AND attempts >= :max_attempts THEN 'max_attempts' ELSE :reason END,
    next_attempt_at = :due, queued_since = :due,
    lease_holder = '', lease_until = NULL, updated_at = :now
WHERE turn_id = :turn_id AND lease_holder = :holder AND state = 'running'
RETURNING state, {_ORDER_KEY}
"""

# As the Postgres store counts: the earlier questions in the window, and any notice.
_PERSON_COUNT = """
SELECT count(*) FILTER (WHERE (posted_at, turn_id) < (:posted_at, :turn_id)) AS asked,
       count(*) FILTER (WHERE reason = 'limited_notice') AS noticed
FROM chat_turns
WHERE platform = :platform AND workspace = :workspace AND requester = :requester
  AND created_at > :cutoff AND turn_id <> :turn_id
"""

_REQUEUE_KEPT = """
UPDATE chat_turns SET state = 'admitted', lease_holder = '', lease_until = NULL,
    attempts = max(attempts - 1, 0), reason = :reason, next_attempt_at = :due,
    updated_at = :now
WHERE turn_id = :turn_id AND lease_holder = :holder AND state = 'running'
  AND queued_since >= :waited_from
RETURNING turn_id
"""

# A waiting turn `t` no earlier open turn of its requester in its thread holds back: the
# turns `_QUEUED_TOO_LONG` takes and `_SLOT_WAITING_SINCE` reads, so the two read one set.
_NOT_HELD_BACK = """NOT EXISTS (
      SELECT 1 FROM chat_turns e
      WHERE e.platform = t.platform AND e.workspace = t.workspace
        AND e.conversation = t.conversation AND e.thread_key = t.thread_key
        AND e.requester = t.requester
        AND e.state IN ('stored', 'admitted', 'running')
        AND (e.posted_at, e.turn_id) < (t.posted_at, t.turn_id))"""

_QUEUED_TOO_LONG = f"""
SELECT t.turn_id FROM chat_turns t
WHERE t.state IN ('stored', 'admitted') AND t.queued_since < :cutoff
  AND {_NOT_HELD_BACK}
ORDER BY t.queued_since
LIMIT 1
"""

# The oldest start of a wait for a slot, of the turns `_QUEUED_TOO_LONG` takes; a retry's
# wait starts at its next attempt.
_SLOT_WAITING_SINCE = f"""
SELECT min(t.queued_since) FROM chat_turns t
WHERE t.state IN ('stored', 'admitted') AND t.queued_since <= :now
  AND {_NOT_HELD_BACK}
"""

_EXPIRE = """
UPDATE chat_turns SET state = 'running', lease_holder = :holder, lease_until = :until,
    updated_at = :now
WHERE turn_id = :turn_id
RETURNING *
"""

_REAP = f"""
UPDATE chat_turns SET
    state = CASE WHEN attempts >= :max_attempts THEN 'dead' ELSE 'stored' END,
    reason = CASE WHEN attempts >= :max_attempts THEN 'max_attempts' ELSE 'lease_lapsed' END,
    lease_holder = '', lease_until = NULL, next_attempt_at = :now, queued_since = :now,
    updated_at = :now
WHERE turn_id IN (SELECT turn_id FROM chat_turns
                  WHERE state = 'running' AND lease_until < :now
                  ORDER BY lease_until LIMIT :limit)
RETURNING state, {_ORDER_KEY}
"""

# A replay starts afresh, as in the Postgres store.
_REPLAY = """
UPDATE chat_turns SET state = 'stored', attempts = 0, reason = :reason, outcome = '',
    next_attempt_at = :now, queued_since = :now, lease_holder = '', lease_until = NULL,
    stop_requested_at = NULL,
    marks = json_set(json_remove(marks, '$.open.end'), '$.settle_attempts', 0,
        '$.open.replayed',
        json_object('conversation', conversation, 'key', message_key, 'mark', 'failed')),
    updated_at = :now
WHERE turn_id = :turn_id AND state = 'dead'
RETURNING turn_id
"""

_META_CLAIM = """
INSERT INTO chat_app_meta (key, value, updated_at) VALUES (:key, '', :now)
ON CONFLICT (key) DO NOTHING
RETURNING key
"""

_META_DELETE = "DELETE FROM chat_app_meta WHERE key IN (SELECT value FROM json_each(:keys))"

_META_RELEASE = """
DELETE FROM chat_app_meta
WHERE substr(key, 1, length(:prefix)) = :prefix
  AND key NOT IN (SELECT value FROM json_each(:keep))
  AND updated_at <= :cutoff
"""

_META_LEASE = """
INSERT INTO chat_app_meta (key, value, updated_at) VALUES (:key, :holder, :now)
ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
WHERE chat_app_meta.updated_at < :cutoff
RETURNING key
"""

_META_RENEW = """
UPDATE chat_app_meta SET updated_at = :now WHERE key = :key AND value = :holder RETURNING key
"""

_META_LEASE_HELD = "SELECT 1 FROM chat_app_meta WHERE key = :key AND updated_at >= :cutoff"

_META_RELEASE_LEASE = "DELETE FROM chat_app_meta WHERE key = :key AND value = :holder"

_META_PUT = """
INSERT INTO chat_app_meta (key, value, updated_at) VALUES (:key, :value, :now)
ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
"""

# The lock's holder, for a person to read; the lock itself decides.
_OWNER = """
INSERT INTO chat_app_meta (key, value, updated_at) VALUES ('embedded_owner', :holder, :now)
ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
"""

_SWEEP_TURNS = """
DELETE FROM chat_turns WHERE turn_id IN (
    SELECT turn_id FROM chat_turns WHERE created_at < :cutoff LIMIT :batch)
"""

_FEEDBACK_FALLBACK = """
INSERT INTO chat_feedback_fallback (run_id, voter, platform, workspace, value, created_at)
VALUES (:run_id, :voter, :platform, :workspace, :value, :now)
ON CONFLICT (run_id, voter) DO UPDATE SET value = excluded.value, created_at = excluded.created_at
"""

_SWEEP_FEEDBACK = """
DELETE FROM chat_feedback_fallback WHERE (run_id, voter) IN (
    SELECT run_id, voter FROM chat_feedback_fallback WHERE created_at < :cutoff LIMIT :batch)
"""

_SWEEP_PROMPTS = """
DELETE FROM chat_prompts WHERE (platform, requester, workspace, kind, target) IN (
    SELECT platform, requester, workspace, kind, target FROM chat_prompts
    WHERE sent_at < :cutoff LIMIT :batch)
"""

_SWEEP_VERIFIERS = """
DELETE FROM chat_delegation WHERE (platform, requester, workspace, key) IN (
    SELECT platform, requester, workspace, key FROM chat_delegation
    WHERE key LIKE 'verifier:%' AND updated_at < :cutoff LIMIT :batch)
"""

# A member's rows: forget --person, with or without --workspace.
_MEMBER = (
    "platform = :platform AND requester = :person "
    "AND (:workspace IS NULL OR workspace = :workspace)"
)

_GRANT_GET = """
SELECT key, value FROM chat_delegation
WHERE platform = :platform AND workspace = :workspace AND requester = :requester
  AND key IN (SELECT value FROM json_each(:keys))
"""

_GRANT_PUT = """
INSERT INTO chat_delegation (platform, workspace, requester, key, value, updated_at)
VALUES (:platform, :workspace, :requester, :key, :value, :now)
ON CONFLICT (platform, requester, workspace, key)
DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
"""

_GRANT_DROP = """
DELETE FROM chat_delegation
WHERE platform = :platform AND workspace = :workspace AND requester = :requester
  AND key IN (SELECT value FROM json_each(:keys))
"""

# As the Postgres store claims; the transaction holds the file's write lock.
_CLAIM_PROMPT = """
INSERT INTO chat_prompts (platform, workspace, requester, kind, target, sent_at)
VALUES (:platform, :workspace, :requester, :kind, :target, :now)
ON CONFLICT (platform, requester, workspace, kind, target)
DO UPDATE SET sent_at = excluded.sent_at WHERE chat_prompts.sent_at <= :cutoff
RETURNING 1
"""

_PROMPT_LIVE = """
SELECT 1 FROM chat_prompts
WHERE platform = :platform AND workspace = :workspace AND requester = :requester
  AND kind = :kind AND target = :target AND sent_at > :cutoff
"""

_RELEASE_PROMPT = """
DELETE FROM chat_prompts
WHERE platform = :platform AND workspace = :workspace AND requester = :requester
  AND kind = :kind AND target = :target AND sent_at = :now
"""


def iso(t: datetime) -> str:
    """A time as the store keeps it."""
    return t.astimezone(UTC).strftime(_TIME_FORMAT)


def _time(text: str | None) -> datetime | None:
    return None if text is None else datetime.strptime(text, _TIME_FORMAT).replace(tzinfo=UTC)


def _turn(row: sqlite3.Row, was: State | None = None) -> Turn:
    values: dict[str, Any] = {}
    for name in TURN_COLUMNS:
        value = row[name]
        if name in _TIME_COLUMNS:
            value = _time(value)
        elif name == "marks":
            value = json.loads(value)
        values[name] = value
    return Turn(**values, was=was)


def _statements(script: str) -> list[str]:
    """A migration file's statements, split where SQLite reads one as complete."""
    found, pending = [], ""
    for line in script.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            found.append(pending)
            pending = ""
    return found


def _restart_followers(conn: sqlite3.Connection, ended: sqlite3.Row, now: str) -> None:
    """The requester's later open turns in the thread waited for the ended turn, not for
    a slot: their wait for a slot starts now."""
    conn.execute(_RESTART_FOLLOWERS, {**dict(ended), "now": now})


def _line(
    platform: str,
    workspace: str,
    requester: str,
    kind: str,
    target: str,
    interval: timedelta,
    now: datetime,
) -> dict[str, str]:
    """One private line to one member, at `now`, and the start of its interval."""
    return {
        "platform": platform,
        "workspace": workspace,
        "requester": requester,
        "kind": kind,
        "target": target,
        "now": iso(now),
        "cutoff": iso(now - interval),
    }


def _system_clock() -> datetime:
    return datetime.now(UTC)


class EmbeddedStore:
    def __init__(self, path: Path, *, clock: Callable[[], datetime] = _system_clock) -> None:
        self._path = path
        self._clock = clock
        self._db: sqlite3.Connection | None = None
        self._thread: ThreadPoolExecutor | None = None
        self._owner: int | None = None  # the descriptor holding the owner lock

    async def open(self) -> None:
        if sqlite3.sqlite_version_info < _SQLITE_MIN:
            raise StoreUnavailable("embedded_sqlite_too_old")
        self._thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="chat-store")
        await self._call(self._connect)
        await self._run(self._migrate)

    async def close(self) -> None:
        if self._owner is not None:
            os.close(self._owner)
            self._owner = None
        if self._thread is None:
            return
        await self._call(self._disconnect)
        self._thread.shutdown()
        self._thread = None

    async def ping(self) -> None:
        def select() -> None:
            if self._db is None:
                raise StoreUnavailable("not_open")
            self._db.execute("SELECT 1").fetchone()

        await self._call(select)

    async def take_owner(self) -> bool:
        """Take the exclusive lock on `<file>.owner`, kept until `close`; False while
        another process holds it. The lock ends with the process that held it, so a
        restarted replica takes it at once."""
        if self._owner is not None:
            return True
        fd = os.open(f"{self._path}.owner", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        self._owner = fd
        await self._rows(_OWNER, {"holder": socket.gethostname()})
        return True

    def _connect(self) -> None:
        db = sqlite3.connect(self._path, isolation_level=None)
        db.row_factory = sqlite3.Row
        for pragma in (
            "journal_mode=WAL",
            "synchronous=FULL",
            "busy_timeout=5000",
            "foreign_keys=ON",
        ):
            db.execute(f"PRAGMA {pragma}")
        self._db = db

    def _disconnect(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    def _migrate(self, db: sqlite3.Connection, now: datetime) -> None:
        version = 0
        if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'chat_app_meta'").fetchone():
            row = db.execute("SELECT value FROM chat_app_meta WHERE key = 'schema_version'")
            stored = row.fetchone()
            version = int(stored[0]) if stored else 0
        pending = [(number, sql) for number, sql in migration_files("embedded") if number > version]
        for _number, sql in pending:
            for statement in _statements(sql):
                db.execute(statement)
        if pending:
            db.execute(
                "INSERT INTO chat_app_meta (key, value, updated_at) "
                "VALUES ('schema_version', :version, :now) ON CONFLICT (key) "
                "DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                {"version": str(pending[-1][0]), "now": iso(now)},
            )

    async def _call(self, fn: Callable[[], T]) -> T:
        if self._thread is None:
            raise StoreUnavailable("not_open")
        try:
            return await asyncio.get_running_loop().run_in_executor(self._thread, fn)
        except sqlite3.OperationalError as e:
            # The primary result code is the low byte of an extended one.
            if e.sqlite_errorcode & 0xFF in _UNAVAILABLE_CODES:
                raise StoreUnavailable(e.sqlite_errorname) from e
            raise

    async def _run(self, fn: Callable[[sqlite3.Connection, datetime], T]) -> T:
        """`fn(db, now)` in one write transaction."""

        def transaction() -> T:
            db = self._db
            if db is None:
                raise StoreUnavailable("not_open")
            db.execute("BEGIN IMMEDIATE")
            try:
                result = fn(db, self._clock())
                db.execute("COMMIT")
            except BaseException:
                # A failed COMMIT can leave the transaction open, and the next BEGIN
                # would then fail.
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
            return result

        return await self._call(transaction)

    async def _rows(
        self, sql: str, args: Mapping[str, Any], *, ttl_s: float = 0
    ) -> list[sqlite3.Row]:
        """One statement in its own transaction, with `:now` and a lease's `:until` bound."""

        def run(db: sqlite3.Connection, now: datetime) -> list[sqlite3.Row]:
            times = {"now": iso(now), "until": iso(now + timedelta(seconds=ttl_s))}
            return db.execute(sql, {**args, **times}).fetchall()

        return await self._run(run)

    async def _found(self, sql: str, args: Mapping[str, Any]) -> bool:
        """Whether one statement, bound to `args` alone, answers a row."""
        return await self._run(lambda db, _now: db.execute(sql, args).fetchone() is not None)

    async def put(self, new: NewTurn) -> bool:
        return bool(await self._rows(_PUT, {**asdict(new), "posted_at": iso(new.posted_at)}))

    async def _lease(self, due: str, was: State, holder: str, ttl_s: int) -> Turn | None:
        def lease(db: sqlite3.Connection, now: datetime) -> Turn | None:
            found = db.execute(due, {"now": iso(now)}).fetchone()
            if found is None:
                return None
            args = {
                "turn_id": found[0],
                "holder": holder,
                "until": iso(now + timedelta(seconds=ttl_s)),
                "now": iso(now),
            }
            return _turn(db.execute(_LEASE, args).fetchone(), was)

        return await self._run(lease)

    async def pick_stored(self, holder: str, ttl_s: int) -> Turn | None:
        return await self._lease(_STORED_DUE, "stored", holder, ttl_s)

    async def pick(self, holder: str, ttl_s: int) -> Turn | None:
        return await self._lease(_ADMITTED_DUE, "admitted", holder, ttl_s)

    async def mark_admitted(self, turn_id: str, holder: str) -> bool:
        return bool(await self._rows(_MARK_ADMITTED, {"turn_id": turn_id, "holder": holder}))

    async def earlier_open(self, turn: Turn) -> bool:
        key = {name: getattr(turn, name) for name in _ORDER_KEY.split(", ")}
        return bool(await self._rows(_EARLIER_OPEN, {**key, "posted_at": iso(turn.posted_at)}))

    async def add_posted(self, turn_id: str, item: Mapping[str, str]) -> None:
        def add(db: sqlite3.Connection, now: datetime) -> None:
            found = db.execute("SELECT marks FROM chat_turns WHERE turn_id = ?", (turn_id,))
            row = found.fetchone()
            if row is None:
                return
            marks = json.loads(row[0])
            posted = marks.get("posted", [])
            if len(posted) >= POSTED_MAX or any(p.get("key") == item["key"] for p in posted):
                return
            marks["posted"] = [*posted, dict(item)]
            db.execute(
                "UPDATE chat_turns SET marks = ?, updated_at = ? WHERE turn_id = ?",
                (json.dumps(marks), iso(now), turn_id),
            )

        await self._run(add)

    async def clear_posted(self, turn_id: str, keys: Collection[str]) -> None:
        def clear(db: sqlite3.Connection, now: datetime) -> None:
            found = db.execute("SELECT marks FROM chat_turns WHERE turn_id = ?", (turn_id,))
            row = found.fetchone()
            if row is None:
                return
            marks = json.loads(row[0])
            marks["posted"] = [p for p in marks.get("posted", []) if p.get("key") not in keys]
            db.execute(
                "UPDATE chat_turns SET marks = ?, updated_at = ? WHERE turn_id = ?",
                (json.dumps(marks), iso(now), turn_id),
            )

        await self._run(clear)

    async def record_feedback_fallback(
        self, *, run_id: str, voter: str, platform: str, workspace: str, value: FeedbackValue
    ) -> None:
        vote = {"run_id": run_id, "voter": voter, "platform": platform, "workspace": workspace}
        await self._rows(_FEEDBACK_FALLBACK, {**vote, "value": value})

    async def turn(self, turn_id: str) -> Turn | None:
        rows = await self._rows("SELECT * FROM chat_turns WHERE turn_id = :id", {"id": turn_id})
        return _turn(rows[0]) if rows else None

    async def _change_open(self, turn_id: str, change: Callable[[dict[str, Any]], bool]) -> bool:
        """Apply `change` to the turn's open signals in one transaction, written back when
        it answers True; whether it did. As in the Postgres store, `updated_at` stays."""

        def apply(db: sqlite3.Connection, _now: datetime) -> bool:
            row = db.execute("SELECT marks FROM chat_turns WHERE turn_id = ?", (turn_id,))
            found = row.fetchone()
            if found is None:
                return False
            marks = json.loads(found[0])
            opened = dict(marks.get("open") or {})
            if not change(opened):
                return False
            db.execute(
                "UPDATE chat_turns SET marks = ? WHERE turn_id = ?",
                (json.dumps({**marks, "open": opened}), turn_id),
            )
            return True

        return await self._run(apply)

    async def claim_mark(self, turn_id: str, key: MarkKey, value: Mapping[str, str]) -> bool:
        def claim(opened: dict[str, Any]) -> bool:
            if key in opened:
                return False
            opened[key] = dict(value)
            return True

        return await self._change_open(turn_id, claim)

    async def replace_mark(self, turn_id: str, key: MarkKey, value: Mapping[str, str]) -> None:
        def replace(opened: dict[str, Any]) -> bool:
            if key not in opened:
                return False
            opened[key] = dict(value)
            return True

        await self._change_open(turn_id, replace)

    async def drop_mark(self, turn_id: str, key: MarkKey) -> None:
        await self._change_open(turn_id, lambda opened: opened.pop(key, None) is not None)

    async def request_stop(self, turn_id: str) -> State | None:
        rows = await self._rows(_REQUEST_STOP, {"turn_id": turn_id})
        return cast(State, rows[0]["state"]) if rows else None

    async def stops_for(self, holder: str) -> list[str]:
        return [row[0] for row in await self._rows(_STOPS_FOR, {"holder": holder})]

    async def turn_by_dm(
        self, platform: str, workspace: str, dm_conversation: str, dm_message_key: str
    ) -> Turn | None:
        args = {
            "platform": platform,
            "workspace": workspace,
            "dm_conversation": dm_conversation,
            "dm_message_key": dm_message_key,
        }
        rows = await self._rows(_TURN_BY_DM, args)
        return _turn(rows[0]) if rows else None

    async def open_in_session(
        self, platform: str, workspace: str, conversation: str, thread: str, requester: str
    ) -> Turn | None:
        args = {
            "platform": platform,
            "workspace": workspace,
            "conversation": conversation,
            "thread": thread,
            "requester": requester,
        }
        rows = await self._rows(_OPEN_IN_SESSION, args)
        return _turn(rows[0]) if rows else None

    async def other_session_owner(self, turn: Turn, thread: str) -> bool:
        args = {
            "platform": turn.platform,
            "workspace": turn.workspace,
            "conversation": turn.conversation,
            "turn_id": turn.turn_id,
            "thread": thread,
        }
        return bool(await self._rows(_OTHER_SESSION_OWNER, args))

    async def claim_unsettled(self, *, limit: int, max_attempts: int) -> list[str]:
        def claim(db: sqlite3.Connection, now: datetime) -> list[str]:
            ended = iso(now - timedelta(seconds=5))
            args = {"limit": limit, "max_attempts": max_attempts, "now": iso(now), "ended": ended}
            claimed = []
            for turn_id, attempts in db.execute(_UNSETTLED_DUE, args).fetchall():
                wait = timedelta(seconds=min(600, 5 * 2 ** (attempts + 1)))
                args = {"turn_id": turn_id, "attempts": attempts + 1, "next": iso(now + wait)}
                db.execute(_CLAIM_UNSETTLED, args)
                claimed.append(turn_id)
            return claimed

        return await self._run(claim)

    async def abandon_unsettled(self, *, max_attempts: int) -> list[str]:
        rows = await self._rows(_ABANDON_UNSETTLED, {"max_attempts": max_attempts})
        return [row[0] for row in rows]

    async def set_request_id(self, turn_id: str, request_id: str) -> str:
        def set_id(db: sqlite3.Connection, now: datetime) -> str:
            args = {"turn_id": turn_id, "request_id": request_id, "now": iso(now)}
            stored = (
                db.execute(_SET_REQUEST_ID, args).fetchone()
                or db.execute(
                    "SELECT request_id FROM chat_turns WHERE turn_id = ?", (turn_id,)
                ).fetchone()
            )
            return str(stored[0] if stored else request_id)

        return await self._run(set_id)

    async def set_delivery(
        self,
        turn_id: str,
        holder: str,
        delivery: Delivery,
        *,
        dm_conversation: str = "",
        dm_message_key: str = "",
    ) -> bool:
        args = {
            "turn_id": turn_id,
            "holder": holder,
            "delivery": delivery,
            "dm_conversation": dm_conversation,
            "dm_message_key": dm_message_key,
        }
        return bool(await self._rows(_SET_DELIVERY, args))

    async def renew(self, turn_ids: Sequence[str], holder: str, ttl_s: int) -> set[str]:
        if not turn_ids:
            return set()
        args = {"turn_ids": json.dumps(list(turn_ids)), "holder": holder}
        return {row[0] for row in await self._rows(_RENEW, args, ttl_s=ttl_s)}

    async def fence(self, turn_id: str, holder: str, ttl_s: int) -> bool:
        args = {"turn_id": turn_id, "holder": holder}
        return bool(await self._rows(_FENCE, args, ttl_s=ttl_s))

    async def take_waiting(self, turn_id: str, holder: str, ttl_s: int) -> bool:
        args = {"turn_id": turn_id, "holder": holder}
        return bool(await self._rows(_TAKE_WAITING, args, ttl_s=ttl_s))

    async def settle(
        self,
        turn_id: str,
        holder: str,
        *,
        state: Literal["posted", "failed"],
        outcome: str,
        reason: str,
        run_id: str,
        request_id: str,
        marks: Mapping[str, Any],
    ) -> bool:
        def settle(db: sqlite3.Connection, now: datetime) -> bool:
            held = db.execute(
                "SELECT marks FROM chat_turns "
                "WHERE turn_id = ? AND lease_holder = ? AND state = 'running'",
                (turn_id, holder),
            ).fetchone()
            if held is None:
                return False
            args = {
                "turn_id": turn_id,
                "holder": holder,
                "state": state,
                "outcome": outcome,
                "reason": reason,
                "run_id": run_id,
                "request_id": request_id,
                # Top-level keys merged, as Postgres' `jsonb || jsonb` merges them.
                "marks": json.dumps({**json.loads(held[0]), **marks}),
                "now": iso(now),
            }
            _restart_followers(db, db.execute(_SETTLE, args).fetchone(), iso(now))
            return True

        return await self._run(settle)

    async def requeue(
        self,
        turn_id: str,
        holder: str,
        *,
        to: Literal["stored", "admitted"],
        counted: bool,
        delay_s: float,
        reason: str,
        max_attempts: int,
    ) -> State | None:
        def requeue(db: sqlite3.Connection, now: datetime) -> State | None:
            args = {
                "turn_id": turn_id,
                "holder": holder,
                "to": to,
                "counted": counted,
                "max_attempts": max_attempts,
                "reason": reason,
                "due": iso(now + timedelta(seconds=delay_s)),
                "now": iso(now),
            }
            row = db.execute(_REQUEUE, args).fetchone()
            if row is None:
                return None
            if row["state"] == "dead":
                _restart_followers(db, row, iso(now))
            return cast(State, row["state"])

        return await self._run(requeue)

    async def per_person(self, turn: Turn, *, questions: int, window_s: int) -> PersonVerdict:
        # The transaction holds the file's write lock: one count at a time.
        def count(db: sqlite3.Connection, now: datetime) -> PersonVerdict:
            args = {
                "platform": turn.platform,
                "workspace": turn.workspace,
                "requester": turn.requester,
                "cutoff": iso(now - timedelta(seconds=window_s)),
                "turn_id": turn.turn_id,
                "posted_at": iso(turn.posted_at),
            }
            row = db.execute(_PERSON_COUNT, args).fetchone()
            if row["asked"] < questions:
                return "ok"
            verdict: PersonVerdict = "notice" if row["noticed"] == 0 else "mark"
            db.execute(
                "UPDATE chat_turns SET reason = ?, updated_at = ? WHERE turn_id = ?",
                ("limited_notice" if verdict == "notice" else "per_person", iso(now), turn.turn_id),
            )
            return verdict

        return await self._run(count)

    async def requeue_kept(
        self, turn_id: str, holder: str, *, retry_after_s: float, queue_wait_s: int, reason: str
    ) -> bool:
        def requeue(db: sqlite3.Connection, now: datetime) -> bool:
            due = now + timedelta(seconds=retry_after_s)
            args = {
                "turn_id": turn_id,
                "holder": holder,
                "reason": reason,
                "due": iso(due),
                "now": iso(now),
                # queued_since + queue_wait_s >= due
                "waited_from": iso(due - timedelta(seconds=queue_wait_s)),
            }
            return db.execute(_REQUEUE_KEPT, args).fetchone() is not None

        return await self._run(requeue)

    async def expire_queued(self, holder: str, *, queue_wait_s: int, ttl_s: int) -> Turn | None:
        def expire(db: sqlite3.Connection, now: datetime) -> Turn | None:
            cutoff = iso(now - timedelta(seconds=queue_wait_s))
            found = db.execute(_QUEUED_TOO_LONG, {"cutoff": cutoff}).fetchone()
            if found is None:
                return None
            args = {
                "turn_id": found[0],
                "holder": holder,
                "until": iso(now + timedelta(seconds=ttl_s)),
                "now": iso(now),
            }
            return _turn(db.execute(_EXPIRE, args).fetchone())

        return await self._run(expire)

    async def reap(self, max_attempts: int, limit: int = 500) -> list[tuple[str, State]]:
        def reap(db: sqlite3.Connection, now: datetime) -> list[tuple[str, State]]:
            args = {"max_attempts": max_attempts, "limit": limit, "now": iso(now)}
            rows = db.execute(_REAP, args).fetchall()
            for row in rows:
                if row["state"] == "dead":
                    _restart_followers(db, row, iso(now))
            return [(row["turn_id"], cast(State, row["state"])) for row in rows]

        return await self._run(reap)

    async def replay(self, turn_id: str) -> bool:
        return bool(await self._rows(_REPLAY, {"turn_id": turn_id, "reason": REPLAYED}))

    async def dead(self, limit: int) -> list[Turn]:
        rows = await self._rows(
            "SELECT * FROM chat_turns WHERE state = 'dead' ORDER BY updated_at DESC LIMIT :n",
            {"n": limit},
        )
        return [_turn(row) for row in rows]

    async def forget(
        self, platform: str, person: str, workspace: str | None
    ) -> tuple[int, int, int, int]:
        statements = (
            f"DELETE FROM chat_turns WHERE {_MEMBER}",
            "DELETE FROM chat_feedback_fallback WHERE platform = :platform "
            "AND voter = :person AND (:workspace IS NULL OR workspace = :workspace)",
            f"DELETE FROM chat_delegation WHERE {_MEMBER}",
            f"DELETE FROM chat_prompts WHERE {_MEMBER}",
        )

        def forget(db: sqlite3.Connection, now: datetime) -> tuple[int, int, int, int]:
            args = {"platform": platform, "person": person, "workspace": workspace}
            turns, feedback, grants, prompts = [
                db.execute(sql, args).rowcount for sql in statements
            ]
            return turns, feedback, grants, prompts

        return await self._run(forget)

    async def claim_daily(self, name: str, holder: str) -> bool:
        return await self.meta_lease(name, holder, DAILY_LEASE_S)

    async def meta_claim(self, key: str) -> bool:
        return bool(await self._rows(_META_CLAIM, {"key": key}))

    async def meta_delete(self, keys: Collection[str]) -> None:
        await self._rows(_META_DELETE, {"keys": json.dumps(list(keys))})

    async def meta_release(
        self, prefix: str, keep: Collection[str] = (), *, older_than_s: float = 0
    ) -> None:
        def release(db: sqlite3.Connection, now: datetime) -> None:
            cutoff = iso(now - timedelta(seconds=older_than_s))
            args = {"prefix": prefix, "keep": json.dumps(list(keep)), "cutoff": cutoff}
            db.execute(_META_RELEASE, args)

        await self._run(release)

    async def meta_lease(self, key: str, holder: str, period_s: int) -> bool:
        def lease(db: sqlite3.Connection, now: datetime) -> bool:
            cutoff = iso(now - timedelta(seconds=period_s))
            args = {"key": key, "holder": holder, "now": iso(now), "cutoff": cutoff}
            return bool(db.execute(_META_LEASE, args).fetchall())

        return await self._run(lease)

    async def meta_renew(self, key: str, holder: str) -> bool:
        return bool(await self._rows(_META_RENEW, {"key": key, "holder": holder}))

    async def meta_lease_held(self, key: str, period_s: int) -> bool:
        def held(db: sqlite3.Connection, now: datetime) -> bool:
            cutoff = iso(now - timedelta(seconds=period_s))
            return bool(db.execute(_META_LEASE_HELD, {"key": key, "cutoff": cutoff}).fetchall())

        return await self._run(held)

    async def meta_release_lease(self, key: str, holder: str) -> None:
        await self._rows(_META_RELEASE_LEASE, {"key": key, "holder": holder})

    async def meta_get(self, key: str) -> str | None:
        rows = await self._rows("SELECT value FROM chat_app_meta WHERE key = :key", {"key": key})
        return str(rows[0][0]) if rows else None

    async def meta_put(self, key: str, value: str) -> None:
        await self._rows(_META_PUT, {"key": key, "value": value})

    async def sweep(self, retention_days: int, batch: int = 1000) -> tuple[int, int, int, int]:
        retention = timedelta(days=retention_days)
        turns = await self._delete_old(_SWEEP_TURNS, retention, batch)
        feedback = await self._delete_old(_SWEEP_FEEDBACK, retention, batch)
        prompts = await self._delete_old(_SWEEP_PROMPTS, PROMPT_KEEP, batch)
        verifiers = await self._delete_old(_SWEEP_VERIFIERS, VERIFIER_KEEP, batch)
        return turns, feedback, prompts, verifiers

    async def _delete_old(self, statement: str, age: timedelta, batch: int) -> int:
        """Batches, each its own transaction, so the sweep never holds the file long."""

        def delete(db: sqlite3.Connection, now: datetime) -> int:
            return db.execute(statement, {"cutoff": iso(now - age), "batch": batch}).rowcount

        total = 0
        while (deleted := await self._run(delete)) == batch:
            total += deleted
        return total + deleted

    async def grant_get(
        self, platform: str, workspace: str, requester: str, keys: Sequence[str]
    ) -> dict[str, str]:
        args = {
            "platform": platform,
            "workspace": workspace,
            "requester": requester,
            "keys": json.dumps(list(keys)),
        }
        return {row["key"]: row["value"] for row in await self._rows(_GRANT_GET, args)}

    async def grant_put(
        self,
        platform: str,
        workspace: str,
        requester: str,
        values: Mapping[str, str],
        dropped: Collection[str],
        now: datetime,
    ) -> None:
        member = {"platform": platform, "workspace": workspace, "requester": requester}

        def put(db: sqlite3.Connection, _now: datetime) -> None:
            written = [{**member, "key": k, "value": v, "now": iso(now)} for k, v in values.items()]
            db.executemany(_GRANT_PUT, written)
            if dropped:
                db.execute(_GRANT_DROP, {**member, "keys": json.dumps(list(dropped))})

        await self._run(put)

    async def claim_prompt(
        self,
        platform: str,
        workspace: str,
        requester: str,
        kind: str,
        target: str,
        interval: timedelta,
        now: datetime,
    ) -> bool:
        line = _line(platform, workspace, requester, kind, target, interval, now)
        return await self._found(_CLAIM_PROMPT, line)

    async def release_prompt(
        self,
        platform: str,
        workspace: str,
        requester: str,
        kind: str,
        target: str,
        sent_at: datetime,
    ) -> None:
        line = _line(platform, workspace, requester, kind, target, timedelta(0), sent_at)
        await self._found(_RELEASE_PROMPT, line)

    async def prompt_live(
        self,
        platform: str,
        workspace: str,
        requester: str,
        kind: str,
        target: str,
        interval: timedelta,
        now: datetime,
    ) -> bool:
        line = _line(platform, workspace, requester, kind, target, interval, now)
        return await self._found(_PROMPT_LIVE, line)

    async def counts(self) -> StoreCounts:
        def counts(db: sqlite3.Connection, now: datetime) -> StoreCounts:
            rows = db.execute("SELECT state, count(*) FROM chat_turns GROUP BY state").fetchall()
            return StoreCounts({row[0]: row[1] for row in rows})

        return await self._run(counts)

    async def due(self) -> DueTurns:
        def due(db: sqlite3.Connection, now: datetime) -> DueTurns:
            turns, oldest = db.execute(
                "SELECT count(*), min(next_attempt_at) FROM chat_turns "
                "WHERE state IN ('stored', 'admitted') AND next_attempt_at <= ?",
                (iso(now),),
            ).fetchone()
            first = _time(oldest)
            return DueTurns(turns, 0.0 if first is None else (now - first).total_seconds())

        return await self._run(due)

    async def slot_wait(self) -> float:
        def slot_wait(db: sqlite3.Connection, now: datetime) -> float:
            since = _time(db.execute(_SLOT_WAITING_SINCE, {"now": iso(now)}).fetchone()[0])
            return 0.0 if since is None else (now - since).total_seconds()

        return await self._run(slot_wait)

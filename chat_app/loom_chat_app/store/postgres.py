"""The shared turn store on Postgres, for two or more replicas.

Each pick takes one row with `FOR UPDATE SKIP LOCKED`, so replicas never wait on each
other. A turn one replica has picked stays open (`running`), so every other replica's
order rule still holds back the requester's later turns in that thread.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

import asyncpg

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

# The database cannot be reached, refuses connections or is shutting down.
_UNAVAILABLE = (
    OSError,
    asyncpg.PostgresConnectionError,
    asyncpg.exceptions.OperatorInterventionError,
    asyncpg.exceptions.InsufficientResourcesError,
)

_MIGRATION_LOCK = "SELECT pg_advisory_xact_lock(hashtext('loom-chat-app-store'))"

_PUT = """
INSERT INTO chat_turns (turn_id, platform, workspace, conversation, thread_key, message_key,
                        requester, event_kind, state, posted_at, queued_since)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 'stored', $9, now())
ON CONFLICT (turn_id) DO NOTHING
RETURNING turn_id
"""

# The admission pass: no slot and no order rule, since it only checks and signals.
_PICK_STORED = """
WITH picked AS (
    SELECT turn_id FROM chat_turns
    WHERE state = 'stored' AND next_attempt_at <= now()
    ORDER BY posted_at, turn_id
    LIMIT 1
    FOR UPDATE SKIP LOCKED)
UPDATE chat_turns c
SET state = 'running', lease_holder = $1, lease_until = now() + make_interval(secs => $2),
    attempts = c.attempts + 1, updated_at = now()
FROM picked
WHERE c.turn_id = picked.turn_id
RETURNING c.*
"""

# The answering pass: only once no earlier turn of the requester in the thread is open.
_PICK = """
WITH picked AS (
    SELECT t.turn_id
    FROM chat_turns t
    WHERE t.state = 'admitted'
      AND t.next_attempt_at <= now()
      AND NOT EXISTS (
          SELECT 1 FROM chat_turns e
          WHERE e.platform = t.platform AND e.workspace = t.workspace
            AND e.conversation = t.conversation AND e.thread_key = t.thread_key
            AND e.requester = t.requester
            AND e.state IN ('stored', 'admitted', 'running')
            AND (e.posted_at, e.turn_id) < (t.posted_at, t.turn_id))
    ORDER BY t.posted_at, t.turn_id
    LIMIT 1
    FOR UPDATE OF t SKIP LOCKED)
UPDATE chat_turns c
SET state = 'running', lease_holder = $1, lease_until = now() + make_interval(secs => $2),
    attempts = c.attempts + 1, updated_at = now()
FROM picked
WHERE c.turn_id = picked.turn_id
RETURNING c.*
"""

# The admission pass is not an attempt.
_MARK_ADMITTED = """
UPDATE chat_turns SET state = 'admitted', lease_holder = '', lease_until = NULL,
    attempts = greatest(attempts - 1, 0), next_attempt_at = now(), updated_at = now()
WHERE turn_id = $1 AND lease_holder = $2 AND state = 'running'
RETURNING turn_id
"""

_EARLIER_OPEN = """
SELECT 1 FROM chat_turns
WHERE platform = $1 AND workspace = $2 AND conversation = $3 AND thread_key = $4
  AND requester = $5 AND state IN ('stored', 'admitted', 'running')
  AND (posted_at, turn_id) < ($6, $7)
LIMIT 1
"""

# The requester's later open turns in the thread waited for the turn that just ended,
# not for a slot: their wait for a slot starts now.
_RESTART_FOLLOWERS = """
UPDATE chat_turns SET queued_since = now(), updated_at = now()
WHERE platform = $1 AND workspace = $2 AND conversation = $3 AND thread_key = $4
  AND requester = $5 AND state IN ('stored', 'admitted')
  AND (posted_at, turn_id) > ($6, $7)
"""

# The columns `_RESTART_FOLLOWERS` takes, of the turn that ended.
_ORDER_KEY = "platform, workspace, conversation, thread_key, requester, posted_at, turn_id"

_ADD_POSTED = """
UPDATE chat_turns
   SET marks = marks || jsonb_build_object('posted',
                 COALESCE(marks->'posted', '[]'::jsonb) || jsonb_build_array($2::jsonb)),
       updated_at = now()
 WHERE turn_id = $1 AND jsonb_array_length(COALESCE(marks->'posted', '[]'::jsonb)) < $3
   AND NOT COALESCE(marks->'posted', '[]'::jsonb)
           @> jsonb_build_array(jsonb_build_object('key', $2::jsonb->>'key'))
"""

_CLEAR_POSTED = """
UPDATE chat_turns
   SET marks = jsonb_set(marks, '{posted}', COALESCE((
         SELECT jsonb_agg(e) FROM jsonb_array_elements(COALESCE(marks->'posted', '[]'::jsonb)) e
          WHERE NOT (e->>'key' = ANY($2::text[]))), '[]'::jsonb)),
       updated_at = now()
 WHERE turn_id = $1
"""

_FEEDBACK_FALLBACK = """
INSERT INTO chat_feedback_fallback (run_id, voter, platform, workspace, value, created_at)
VALUES ($1, $2, $3, $4, $5, now())
ON CONFLICT (run_id, voter) DO UPDATE SET value = EXCLUDED.value, created_at = EXCLUDED.created_at
"""

# Sets open[key] only when it is absent. `jsonb_set` never creates a missing parent, so
# the open object is merged instead. Recording, replacing or dropping a signal leaves
# updated_at alone: a dead turn keeps the time it died, which `dead` lists by.
_CLAIM_MARK = """
UPDATE chat_turns
   SET marks = marks || jsonb_build_object('open',
                 COALESCE(marks->'open', '{}'::jsonb) || jsonb_build_object($2::text, $3::jsonb))
 WHERE turn_id = $1 AND NOT (COALESCE(marks->'open', '{}'::jsonb) ? $2)
RETURNING turn_id
"""

_REPLACE_MARK = """
UPDATE chat_turns SET marks = jsonb_set(marks, ARRAY['open', $2::text], $3::jsonb)
 WHERE turn_id = $1 AND marks->'open' ? $2
"""

_DROP_MARK = """
UPDATE chat_turns
   SET marks = marks || jsonb_build_object('open', COALESCE(marks->'open', '{}'::jsonb) - $2::text)
 WHERE turn_id = $1
"""

_REQUEST_STOP = """
UPDATE chat_turns SET stop_requested_at = COALESCE(stop_requested_at, now()), updated_at = now()
WHERE turn_id = $1 AND state IN ('stored', 'admitted', 'running')
RETURNING state
"""

_STOPS_FOR = """
SELECT turn_id FROM chat_turns
WHERE state = 'running' AND lease_holder = $1 AND stop_requested_at IS NOT NULL
"""

_OPEN_IN_SESSION = """
SELECT * FROM chat_turns
WHERE platform = $1 AND workspace = $2 AND conversation = $3 AND requester = $5
  AND state IN ('stored', 'admitted', 'running') AND marks->'open'->'status'->>'thread' = $4
ORDER BY posted_at, turn_id
LIMIT 1
"""

# The predicate on dm_message_key repeats the partial index's, so a generic plan of the
# prepared statement still reads the index.
_TURN_BY_DM = """
SELECT * FROM chat_turns
WHERE platform = $1 AND workspace = $2 AND dm_conversation = $3 AND dm_message_key = $4
  AND dm_message_key <> ''
LIMIT 1
"""

_OTHER_SESSION_OWNER = """
SELECT 1 FROM chat_turns
WHERE platform = $1 AND workspace = $2 AND conversation = $3 AND state = 'running'
  AND turn_id <> $4 AND marks->'open'->'status'->>'thread' = $5
LIMIT 1
"""

# The predicate is the partial index's. An ended turn waits 5 seconds after it ended, for
# its own replica's settle, then next_attempt_at, which no pick reads once a turn ended,
# holds the sweep's backoff. The claim moves it and the attempt count, then commits: no
# platform call runs under the row lock.
_CLAIM_UNSETTLED = """
UPDATE chat_turns t
   SET marks = jsonb_set(t.marks, '{settle_attempts}',
                         to_jsonb(COALESCE((t.marks->>'settle_attempts')::int, 0) + 1)),
       next_attempt_at = now() + make_interval(secs => LEAST(600,
           5 * power(2, COALESCE((t.marks->>'settle_attempts')::int, 0) + 1)))
 WHERE t.turn_id IN (
       SELECT turn_id FROM chat_turns
        WHERE state IN ('posted', 'failed', 'dead') AND marks->'open' <> '{}'::jsonb
          AND COALESCE((marks->>'settle_attempts')::int, 0) < $2
          AND next_attempt_at <= now() AND updated_at < now() - interval '5 seconds'
        ORDER BY next_attempt_at
        LIMIT $1
        FOR UPDATE SKIP LOCKED)
RETURNING t.turn_id
"""

_ABANDON_UNSETTLED = """
UPDATE chat_turns SET marks = jsonb_set(marks, '{open}', '{}'::jsonb)
WHERE state IN ('posted', 'failed', 'dead') AND marks->'open' <> '{}'::jsonb
  AND COALESCE((marks->>'settle_attempts')::int, 0) >= $1
RETURNING turn_id
"""

# A concurrent setter's id wins: the turn keeps the first one.
_SET_REQUEST_ID = """
UPDATE chat_turns SET request_id = $2, updated_at = now()
WHERE turn_id = $1 AND request_id = ''
RETURNING request_id
"""

_SET_DELIVERY = """
UPDATE chat_turns SET delivery = $3,
    dm_conversation = coalesce(nullif($4, ''), dm_conversation),
    dm_message_key = coalesce(nullif($5, ''), dm_message_key), updated_at = now()
WHERE turn_id = $1 AND lease_holder = $2 AND state = 'running'
RETURNING turn_id
"""

_RENEW = """
UPDATE chat_turns SET lease_until = now() + make_interval(secs => $3), updated_at = now()
WHERE turn_id = ANY($1::text[]) AND lease_holder = $2 AND state = 'running'
RETURNING turn_id
"""

# Keep or take back the lease unless another replica holds a live one.
_FENCE = """
UPDATE chat_turns SET state = 'running', lease_holder = $2,
    lease_until = now() + make_interval(secs => $3), updated_at = now()
WHERE turn_id = $1 AND state IN ('stored', 'admitted', 'running')
  AND (lease_holder = $2 OR lease_holder = '' OR lease_until IS NULL OR lease_until < now())
RETURNING turn_id
"""

# A turn that waits holds no lease, and the first caller's update makes it `running`.
_TAKE_WAITING = """
UPDATE chat_turns SET state = 'running', lease_holder = $2,
    lease_until = now() + make_interval(secs => $3), updated_at = now()
WHERE turn_id = $1 AND state IN ('stored', 'admitted')
RETURNING turn_id
"""

_SETTLE = f"""
UPDATE chat_turns SET state = $3, outcome = $4, reason = $5, run_id = $6, request_id = $7,
    marks = marks || $8::jsonb, queued_since = NULL, lease_holder = '', lease_until = NULL,
    updated_at = now()
WHERE turn_id = $1 AND lease_holder = $2 AND state = 'running'
RETURNING {_ORDER_KEY}
"""

# A retry waits from its new next_attempt_at; a counted attempt at the limit goes dead.
_REQUEUE = f"""
UPDATE chat_turns SET
    state = CASE WHEN $4 AND attempts >= $5 THEN 'dead' ELSE $3 END,
    attempts = CASE WHEN $4 THEN attempts ELSE greatest(attempts - 1, 0) END,
    reason = CASE WHEN $4 AND attempts >= $5 THEN 'max_attempts' ELSE $7 END,
    next_attempt_at = now() + make_interval(secs => $6),
    queued_since = now() + make_interval(secs => $6),
    lease_holder = '', lease_until = NULL, updated_at = now()
WHERE turn_id = $1 AND lease_holder = $2 AND state = 'running'
RETURNING state, {_ORDER_KEY}
"""

# One requester's count at a time, across replicas: the lock ends with the transaction.
_PERSON_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended($1 || ':' || $2 || ':' || $3, 0))"

# The person's questions in the window posted before this one, and whether any of their
# questions in it, before or after, got the notice: a burst stored at once is counted in
# the order it was posted, and one notice is posted whichever replica counts first.
_PERSON_COUNT = """
SELECT count(*) FILTER (WHERE (posted_at, turn_id) < ($6, $5)) AS asked,
       count(*) FILTER (WHERE reason = 'limited_notice') AS noticed
FROM chat_turns
WHERE platform = $1 AND workspace = $2 AND requester = $3
  AND created_at > now() - make_interval(secs => $4) AND turn_id <> $5
"""

_PERSON_LIMITED = "UPDATE chat_turns SET reason = $2, updated_at = now() WHERE turn_id = $1"

# Loom had no room: the turn waits again, unless the retry would end past its wait.
_REQUEUE_KEPT = """
UPDATE chat_turns SET state = 'admitted', lease_holder = '', lease_until = NULL,
    attempts = greatest(attempts - 1, 0), reason = $5,
    next_attempt_at = now() + make_interval(secs => $3), updated_at = now()
WHERE turn_id = $1 AND lease_holder = $2 AND state = 'running'
  AND queued_since + make_interval(secs => $4) >= now() + make_interval(secs => $3)
RETURNING turn_id
"""

# A waiting turn `t` no earlier open turn of its requester in its thread holds back: the
# turns `_EXPIRE_QUEUED` takes and `_SLOT_WAIT` reads, so the two read one set.
_NOT_HELD_BACK = """NOT EXISTS (
          SELECT 1 FROM chat_turns e
          WHERE e.platform = t.platform AND e.workspace = t.workspace
            AND e.conversation = t.conversation AND e.thread_key = t.thread_key
            AND e.requester = t.requester
            AND e.state IN ('stored', 'admitted', 'running')
            AND (e.posted_at, e.turn_id) < (t.posted_at, t.turn_id))"""

# The turn that waited longest past its wait for a slot; one held back by its
# requester's earlier turn in the thread waits for that turn, not for a slot.
_EXPIRE_QUEUED = f"""
UPDATE chat_turns SET state = 'running', lease_holder = $1,
    lease_until = now() + make_interval(secs => $3), updated_at = now()
WHERE turn_id IN (
    SELECT t.turn_id FROM chat_turns t
    WHERE t.state IN ('stored', 'admitted')
      AND t.queued_since < now() - make_interval(secs => $2)
      AND {_NOT_HELD_BACK}
    ORDER BY t.queued_since
    LIMIT 1
    FOR UPDATE OF t SKIP LOCKED)
RETURNING *
"""

_REAP = f"""
UPDATE chat_turns SET
    state = CASE WHEN attempts >= $1 THEN 'dead' ELSE 'stored' END,
    reason = CASE WHEN attempts >= $1 THEN 'max_attempts' ELSE 'lease_lapsed' END,
    lease_holder = '', lease_until = NULL, next_attempt_at = now(), queued_since = now(),
    updated_at = now()
WHERE turn_id IN (SELECT turn_id FROM chat_turns
                  WHERE state = 'running' AND lease_until < now()
                  ORDER BY lease_until LIMIT $2 FOR UPDATE SKIP LOCKED)
RETURNING state, {_ORDER_KEY}
"""

# A replay starts afresh: no Stop, no settle attempts, and the replay's own end mark in
# place of one the dead turn had still to place. The mark a dead turn ends on, `failed`,
# is recorded for the replay's start mark to replace.
_REPLAY = """
UPDATE chat_turns SET state = 'stored', attempts = 0, reason = $2, outcome = '',
    next_attempt_at = now(), queued_since = now(), lease_holder = '', lease_until = NULL,
    stop_requested_at = NULL,
    marks = marks || jsonb_build_object(
        'settle_attempts', 0,
        'open', (COALESCE(marks->'open', '{}'::jsonb) - 'end') || jsonb_build_object(
            'replayed', jsonb_build_object(
                'conversation', conversation, 'key', message_key, 'mark', 'failed'))),
    updated_at = now()
WHERE turn_id = $1 AND state = 'dead'
RETURNING turn_id
"""

# A key exactly one of any claims made at once writes.
_META_CLAIM = """
INSERT INTO chat_app_meta (key, value) VALUES ($1, '') ON CONFLICT (key) DO NOTHING RETURNING key
"""

_META_RELEASE = """
DELETE FROM chat_app_meta WHERE starts_with(key, $1) AND NOT key = ANY($2::text[])
  AND updated_at <= now() - make_interval(secs => $3)
"""

_META_LEASE = """
INSERT INTO chat_app_meta (key, value, updated_at) VALUES ($1, $2, now())
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
WHERE chat_app_meta.updated_at < now() - make_interval(secs => $3)
RETURNING key
"""

_META_RENEW = """
UPDATE chat_app_meta SET updated_at = now() WHERE key = $1 AND value = $2 RETURNING key
"""

_META_LEASE_HELD = """
SELECT EXISTS (
    SELECT 1 FROM chat_app_meta
     WHERE key = $1 AND updated_at >= now() - make_interval(secs => $2))
"""

_META_RELEASE_LEASE = "DELETE FROM chat_app_meta WHERE key = $1 AND value = $2"

_META_PUT = """
INSERT INTO chat_app_meta (key, value, updated_at) VALUES ($1, $2, now())
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
"""

_SWEEP_TURNS = """
DELETE FROM chat_turns WHERE turn_id IN (
    SELECT turn_id FROM chat_turns WHERE created_at < now() - make_interval(days => $1) LIMIT $2)
"""

_SWEEP_FEEDBACK = """
DELETE FROM chat_feedback_fallback WHERE (run_id, voter) IN (
    SELECT run_id, voter FROM chat_feedback_fallback
    WHERE created_at < now() - make_interval(days => $1) LIMIT $2)
"""

# A member's rows: forget --person, with or without --workspace.
_MEMBER = "platform = $1 AND requester = $2 AND ($3::text IS NULL OR workspace = $3)"

_SWEEP_PROMPTS = """
DELETE FROM chat_prompts WHERE (platform, requester, workspace, kind, target) IN (
    SELECT platform, requester, workspace, kind, target FROM chat_prompts
    WHERE sent_at < now() - make_interval(secs => $1) LIMIT $2)
"""

# The predicate is the partial index's.
_SWEEP_VERIFIERS = """
DELETE FROM chat_delegation WHERE (platform, requester, workspace, key) IN (
    SELECT platform, requester, workspace, key FROM chat_delegation
    WHERE key LIKE 'verifier:%' AND updated_at < now() - make_interval(secs => $1) LIMIT $2)
"""

_GRANT_GET = """
SELECT key, value FROM chat_delegation
WHERE platform = $1 AND workspace = $2 AND requester = $3 AND key = ANY($4::text[])
"""

_GRANT_PUT = """
INSERT INTO chat_delegation (platform, workspace, requester, key, value, updated_at)
SELECT $1::text, $2::text, $3::text, k, v, $6::timestamptz
FROM unnest($4::text[], $5::text[]) AS t(k, v)
ON CONFLICT (platform, requester, workspace, key)
DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
"""

_GRANT_DROP = """
DELETE FROM chat_delegation
WHERE platform = $1 AND workspace = $2 AND requester = $3 AND key = ANY($4::text[])
"""

# One statement: of two replicas claiming at once, the second waits on the first's row
# and then finds it within the interval, so exactly one gets a row back.
_CLAIM_PROMPT = """
INSERT INTO chat_prompts (platform, workspace, requester, kind, target, sent_at)
VALUES ($1, $2, $3, $4, $5, $6)
ON CONFLICT (platform, requester, workspace, kind, target)
DO UPDATE SET sent_at = excluded.sent_at
WHERE chat_prompts.sent_at <= excluded.sent_at - make_interval(secs => $7)
RETURNING 1
"""

_PROMPT_LIVE = """
SELECT 1 FROM chat_prompts
WHERE platform = $1 AND workspace = $2 AND requester = $3 AND kind = $4 AND target = $5
  AND sent_at > $6::timestamptz - make_interval(secs => $7)
"""

_RELEASE_PROMPT = """
DELETE FROM chat_prompts
WHERE platform = $1 AND workspace = $2 AND requester = $3 AND kind = $4 AND target = $5
  AND sent_at = $6
"""

_DUE = """
SELECT count(*) AS turns,
       coalesce(extract(epoch FROM now() - min(next_attempt_at)), 0)::float8 AS oldest
FROM chat_turns
WHERE state IN ('stored', 'admitted') AND next_attempt_at <= now()
"""

# The longest wait for a slot, of the turns `_EXPIRE_QUEUED` takes; a retry's wait starts
# at its next attempt.
_SLOT_WAIT = f"""
SELECT coalesce(extract(epoch FROM now() - min(t.queued_since)), 0)::float8
FROM chat_turns t
WHERE t.state IN ('stored', 'admitted') AND t.queued_since <= now()
  AND {_NOT_HELD_BACK}
"""


def _turn(row: Mapping[str, Any], was: State | None = None) -> Turn:
    return Turn(**{name: row[name] for name in TURN_COLUMNS}, was=was)


def _deleted(status: str) -> int:
    """The row count of a `DELETE n` command status."""
    return int(status.rsplit(" ", 1)[-1])


async def _with_codecs(conn: Any) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


class PostgresStore:
    def __init__(self, dsn_file: Path, *, pool_size: int) -> None:
        self._dsn_file = dsn_file
        self._pool_size = pool_size
        self._pool: Any = None

    async def open(self) -> None:
        # Read at open, so a rotated DSN is picked up by the next start.
        dsn = self._dsn_file.read_text(encoding="utf-8").strip()
        try:
            self._pool = await asyncpg.create_pool(
                dsn, min_size=1, max_size=self._pool_size, init=_with_codecs
            )
        except _UNAVAILABLE as e:
            raise StoreUnavailable(type(e).__name__) from e
        async with self._conn(tx=True) as conn:
            await self._migrate(conn)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def _migrate(self, conn: Any) -> None:
        # Two replicas starting together apply each file once. A store a newer build
        # migrated is used as it is: its changes are additive.
        await conn.execute(_MIGRATION_LOCK)
        version = 0
        if await conn.fetchval("SELECT to_regclass('chat_app_meta') IS NOT NULL"):
            stored = await conn.fetchval(
                "SELECT value FROM chat_app_meta WHERE key = 'schema_version'"
            )
            version = int(stored or 0)
        pending = [(number, sql) for number, sql in migration_files("postgres") if number > version]
        for _number, sql in pending:
            await conn.execute(sql)
        if pending:
            await conn.execute(
                "INSERT INTO chat_app_meta (key, value) VALUES ('schema_version', $1) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
                str(pending[-1][0]),
            )

    async def ping(self) -> None:
        async with self._conn() as conn:
            await conn.fetchval("SELECT 1")

    async def take_owner(self) -> bool:
        return True  # every replica shares the store

    @contextlib.asynccontextmanager
    async def _conn(self, *, tx: bool = False) -> AsyncIterator[Any]:
        if self._pool is None:
            raise StoreUnavailable("not_open")
        try:
            async with self._pool.acquire() as conn:
                if not tx:
                    yield conn
                    return
                async with conn.transaction():
                    yield conn
        except _UNAVAILABLE as e:
            raise StoreUnavailable(type(e).__name__) from e

    async def put(self, new: NewTurn) -> bool:
        async with self._conn() as conn:
            row = await conn.fetchrow(
                _PUT,
                new.turn_id,
                new.platform,
                new.workspace,
                new.conversation,
                new.thread_key,
                new.message_key,
                new.requester,
                new.event_kind,
                new.posted_at,
            )
        return row is not None

    async def pick_stored(self, holder: str, ttl_s: int) -> Turn | None:
        async with self._conn() as conn:
            row = await conn.fetchrow(_PICK_STORED, holder, float(ttl_s))
        return None if row is None else _turn(row, "stored")

    async def pick(self, holder: str, ttl_s: int) -> Turn | None:
        async with self._conn() as conn:
            row = await conn.fetchrow(_PICK, holder, float(ttl_s))
        return None if row is None else _turn(row, "admitted")

    async def mark_admitted(self, turn_id: str, holder: str) -> bool:
        async with self._conn() as conn:
            return await conn.fetchval(_MARK_ADMITTED, turn_id, holder) is not None

    async def earlier_open(self, turn: Turn) -> bool:
        async with self._conn() as conn:
            found = await conn.fetchval(
                _EARLIER_OPEN,
                turn.platform,
                turn.workspace,
                turn.conversation,
                turn.thread_key,
                turn.requester,
                turn.posted_at,
                turn.turn_id,
            )
        return found is not None

    async def add_posted(self, turn_id: str, item: Mapping[str, str]) -> None:
        async with self._conn() as conn:
            await conn.execute(_ADD_POSTED, turn_id, dict(item), POSTED_MAX)

    async def clear_posted(self, turn_id: str, keys: Collection[str]) -> None:
        async with self._conn() as conn:
            await conn.execute(_CLEAR_POSTED, turn_id, list(keys))

    async def record_feedback_fallback(
        self, *, run_id: str, voter: str, platform: str, workspace: str, value: FeedbackValue
    ) -> None:
        async with self._conn() as conn:
            await conn.execute(_FEEDBACK_FALLBACK, run_id, voter, platform, workspace, value)

    async def turn(self, turn_id: str) -> Turn | None:
        async with self._conn() as conn:
            row = await conn.fetchrow("SELECT * FROM chat_turns WHERE turn_id = $1", turn_id)
        return None if row is None else _turn(row)

    async def claim_mark(self, turn_id: str, key: MarkKey, value: Mapping[str, str]) -> bool:
        async with self._conn() as conn:
            return await conn.fetchval(_CLAIM_MARK, turn_id, key, dict(value)) is not None

    async def replace_mark(self, turn_id: str, key: MarkKey, value: Mapping[str, str]) -> None:
        async with self._conn() as conn:
            await conn.execute(_REPLACE_MARK, turn_id, key, dict(value))

    async def drop_mark(self, turn_id: str, key: MarkKey) -> None:
        async with self._conn() as conn:
            await conn.execute(_DROP_MARK, turn_id, key)

    async def request_stop(self, turn_id: str) -> State | None:
        async with self._conn() as conn:
            return cast(State | None, await conn.fetchval(_REQUEST_STOP, turn_id))

    async def stops_for(self, holder: str) -> list[str]:
        async with self._conn() as conn:
            rows = await conn.fetch(_STOPS_FOR, holder)
        return [row["turn_id"] for row in rows]

    async def turn_by_dm(
        self, platform: str, workspace: str, dm_conversation: str, dm_message_key: str
    ) -> Turn | None:
        async with self._conn() as conn:
            row = await conn.fetchrow(
                _TURN_BY_DM, platform, workspace, dm_conversation, dm_message_key
            )
        return None if row is None else _turn(row)

    async def open_in_session(
        self, platform: str, workspace: str, conversation: str, thread: str, requester: str
    ) -> Turn | None:
        async with self._conn() as conn:
            row = await conn.fetchrow(
                _OPEN_IN_SESSION, platform, workspace, conversation, thread, requester
            )
        return None if row is None else _turn(row)

    async def other_session_owner(self, turn: Turn, thread: str) -> bool:
        async with self._conn() as conn:
            found = await conn.fetchval(
                _OTHER_SESSION_OWNER,
                turn.platform,
                turn.workspace,
                turn.conversation,
                turn.turn_id,
                thread,
            )
        return found is not None

    async def claim_unsettled(self, *, limit: int, max_attempts: int) -> list[str]:
        async with self._conn() as conn:
            rows = await conn.fetch(_CLAIM_UNSETTLED, limit, max_attempts)
        return [row["turn_id"] for row in rows]

    async def abandon_unsettled(self, *, max_attempts: int) -> list[str]:
        async with self._conn() as conn:
            rows = await conn.fetch(_ABANDON_UNSETTLED, max_attempts)
        return [row["turn_id"] for row in rows]

    async def set_request_id(self, turn_id: str, request_id: str) -> str:
        async with self._conn() as conn:
            stored = await conn.fetchval(_SET_REQUEST_ID, turn_id, request_id)
            if stored is None:
                stored = await conn.fetchval(
                    "SELECT request_id FROM chat_turns WHERE turn_id = $1", turn_id
                )
        return str(stored or request_id)

    async def set_delivery(
        self,
        turn_id: str,
        holder: str,
        delivery: Delivery,
        *,
        dm_conversation: str = "",
        dm_message_key: str = "",
    ) -> bool:
        async with self._conn() as conn:
            found = await conn.fetchval(
                _SET_DELIVERY, turn_id, holder, delivery, dm_conversation, dm_message_key
            )
        return found is not None

    async def renew(self, turn_ids: Sequence[str], holder: str, ttl_s: int) -> set[str]:
        if not turn_ids:
            return set()
        async with self._conn() as conn:
            rows = await conn.fetch(_RENEW, list(turn_ids), holder, float(ttl_s))
        return {row["turn_id"] for row in rows}

    async def fence(self, turn_id: str, holder: str, ttl_s: int) -> bool:
        async with self._conn() as conn:
            return await conn.fetchval(_FENCE, turn_id, holder, float(ttl_s)) is not None

    async def take_waiting(self, turn_id: str, holder: str, ttl_s: int) -> bool:
        async with self._conn() as conn:
            return await conn.fetchval(_TAKE_WAITING, turn_id, holder, float(ttl_s)) is not None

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
        async with self._conn(tx=True) as conn:
            ended = await conn.fetchrow(
                _SETTLE, turn_id, holder, state, outcome, reason, run_id, request_id, dict(marks)
            )
            if ended is not None:
                await conn.execute(_RESTART_FOLLOWERS, *ended.values())
        return ended is not None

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
        async with self._conn(tx=True) as conn:
            row = await conn.fetchrow(
                _REQUEUE, turn_id, holder, to, counted, max_attempts, float(delay_s), reason
            )
            if row is None:
                return None
            if row["state"] == "dead":
                await conn.execute(_RESTART_FOLLOWERS, *list(row.values())[1:])
        return cast(State, row["state"])

    async def per_person(self, turn: Turn, *, questions: int, window_s: int) -> PersonVerdict:
        async with self._conn(tx=True) as conn:
            who = (turn.platform, turn.workspace, turn.requester)
            await conn.execute(_PERSON_LOCK, *who)
            row = await conn.fetchrow(
                _PERSON_COUNT, *who, float(window_s), turn.turn_id, turn.posted_at
            )
            if row["asked"] < questions:
                return "ok"
            verdict: PersonVerdict = "notice" if row["noticed"] == 0 else "mark"
            reason = "limited_notice" if verdict == "notice" else "per_person"
            await conn.execute(_PERSON_LIMITED, turn.turn_id, reason)
        return verdict

    async def requeue_kept(
        self, turn_id: str, holder: str, *, retry_after_s: float, queue_wait_s: int, reason: str
    ) -> bool:
        async with self._conn() as conn:
            kept = await conn.fetchval(
                _REQUEUE_KEPT, turn_id, holder, float(retry_after_s), float(queue_wait_s), reason
            )
        return kept is not None

    async def expire_queued(self, holder: str, *, queue_wait_s: int, ttl_s: int) -> Turn | None:
        async with self._conn() as conn:
            row = await conn.fetchrow(_EXPIRE_QUEUED, holder, float(queue_wait_s), float(ttl_s))
        return None if row is None else _turn(row)

    async def reap(self, max_attempts: int, limit: int = 500) -> list[tuple[str, State]]:
        async with self._conn(tx=True) as conn:
            rows = await conn.fetch(_REAP, max_attempts, limit)
            for row in rows:
                if row["state"] == "dead":
                    await conn.execute(_RESTART_FOLLOWERS, *list(row.values())[1:])
        return [(row["turn_id"], cast(State, row["state"])) for row in rows]

    async def replay(self, turn_id: str) -> bool:
        async with self._conn() as conn:
            return await conn.fetchval(_REPLAY, turn_id, REPLAYED) is not None

    async def dead(self, limit: int) -> list[Turn]:
        async with self._conn() as conn:
            rows = await conn.fetch(
                "SELECT * FROM chat_turns WHERE state = 'dead' ORDER BY updated_at DESC LIMIT $1",
                limit,
            )
        return [_turn(row) for row in rows]

    async def forget(
        self, platform: str, person: str, workspace: str | None
    ) -> tuple[int, int, int, int]:
        statements = (
            f"DELETE FROM chat_turns WHERE {_MEMBER}",
            "DELETE FROM chat_feedback_fallback WHERE platform = $1 AND voter = $2 "
            "AND ($3::text IS NULL OR workspace = $3)",
            f"DELETE FROM chat_delegation WHERE {_MEMBER}",
            f"DELETE FROM chat_prompts WHERE {_MEMBER}",
        )
        async with self._conn(tx=True) as conn:
            turns, feedback, grants, prompts = [
                _deleted(await conn.execute(sql, platform, person, workspace)) for sql in statements
            ]
        return turns, feedback, grants, prompts

    async def claim_daily(self, name: str, holder: str) -> bool:
        return await self.meta_lease(name, holder, DAILY_LEASE_S)

    async def meta_claim(self, key: str) -> bool:
        async with self._conn() as conn:
            return await conn.fetchval(_META_CLAIM, key) is not None

    async def meta_delete(self, keys: Collection[str]) -> None:
        async with self._conn() as conn:
            await conn.execute("DELETE FROM chat_app_meta WHERE key = ANY($1::text[])", list(keys))

    async def meta_release(
        self, prefix: str, keep: Collection[str] = (), *, older_than_s: float = 0
    ) -> None:
        async with self._conn() as conn:
            await conn.execute(_META_RELEASE, prefix, list(keep), float(older_than_s))

    async def meta_lease(self, key: str, holder: str, period_s: int) -> bool:
        async with self._conn() as conn:
            return await conn.fetchval(_META_LEASE, key, holder, float(period_s)) is not None

    async def meta_renew(self, key: str, holder: str) -> bool:
        async with self._conn() as conn:
            return await conn.fetchval(_META_RENEW, key, holder) is not None

    async def meta_lease_held(self, key: str, period_s: int) -> bool:
        async with self._conn() as conn:
            return bool(await conn.fetchval(_META_LEASE_HELD, key, float(period_s)))

    async def meta_release_lease(self, key: str, holder: str) -> None:
        async with self._conn() as conn:
            await conn.execute(_META_RELEASE_LEASE, key, holder)

    async def meta_get(self, key: str) -> str | None:
        async with self._conn() as conn:
            value = await conn.fetchval("SELECT value FROM chat_app_meta WHERE key = $1", key)
        return None if value is None else str(value)

    async def meta_put(self, key: str, value: str) -> None:
        async with self._conn() as conn:
            await conn.execute(_META_PUT, key, value)

    async def sweep(self, retention_days: int, batch: int = 1000) -> tuple[int, int, int, int]:
        # Batches, each its own statement, so no sweep holds many row locks at once.
        totals = []
        for statement, age in (
            (_SWEEP_TURNS, retention_days),
            (_SWEEP_FEEDBACK, retention_days),
            (_SWEEP_PROMPTS, PROMPT_KEEP.total_seconds()),
            (_SWEEP_VERIFIERS, VERIFIER_KEEP.total_seconds()),
        ):
            total = 0
            while True:
                async with self._conn() as conn:
                    deleted = _deleted(await conn.execute(statement, age, batch))
                total += deleted
                if deleted < batch:
                    break
            totals.append(total)
        turns, feedback, prompts, verifiers = totals
        return turns, feedback, prompts, verifiers

    async def grant_get(
        self, platform: str, workspace: str, requester: str, keys: Sequence[str]
    ) -> dict[str, str]:
        async with self._conn() as conn:
            rows = await conn.fetch(_GRANT_GET, platform, workspace, requester, list(keys))
        return {row["key"]: row["value"] for row in rows}

    async def grant_put(
        self,
        platform: str,
        workspace: str,
        requester: str,
        values: Mapping[str, str],
        dropped: Collection[str],
        now: datetime,
    ) -> None:
        member = (platform, workspace, requester)
        async with self._conn(tx=True) as conn:
            if values:
                await conn.execute(_GRANT_PUT, *member, list(values), list(values.values()), now)
            if dropped:
                await conn.execute(_GRANT_DROP, *member, list(dropped))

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
        line = (platform, workspace, requester, kind, target, now, interval.total_seconds())
        async with self._conn() as conn:
            return await conn.fetchval(_CLAIM_PROMPT, *line) is not None

    async def release_prompt(
        self,
        platform: str,
        workspace: str,
        requester: str,
        kind: str,
        target: str,
        sent_at: datetime,
    ) -> None:
        async with self._conn() as conn:
            await conn.execute(
                _RELEASE_PROMPT, platform, workspace, requester, kind, target, sent_at
            )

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
        line = (platform, workspace, requester, kind, target, now, interval.total_seconds())
        async with self._conn() as conn:
            return await conn.fetchval(_PROMPT_LIVE, *line) is not None

    async def counts(self) -> StoreCounts:
        async with self._conn() as conn:
            rows = await conn.fetch("SELECT state, count(*) AS n FROM chat_turns GROUP BY state")
        return StoreCounts({row["state"]: row["n"] for row in rows})

    async def due(self) -> DueTurns:
        async with self._conn() as conn:
            row = await conn.fetchrow(_DUE)
        return DueTurns(int(row["turns"]), float(row["oldest"]))

    async def slot_wait(self) -> float:
        async with self._conn() as conn:
            return float(await conn.fetchval(_SLOT_WAIT))

"""loom.run_reads: which namespaces each run read (`server.memory.domain.run_reads`).

A record is one waited insert every replica can read: acknowledged once a majority of the
table's replicas hold it within `RECORD_WAIT_S`, never buffered. The table takes such
inserts one at a time, so one refused while another is still open is sent again
(`insert`), stamped anew by the sending process's clock. The earliest begin row
(`first_read_at`, then `family`) names the family that owns a run. Stamps follow the order
rows were stored in only within the clock skew between processes plus an insert's time:
two families that begin one id inside that window can each take the run as their own,
when one reads its begin row back before the other's is stored. A marker that a run lost
reads is a plain insert (`insert_marker`), which lands while the quorum is lost. The chain
reads run with sequential consistency, which caps each partition at the last
quorum-written block, so the markers are read on their own without it (`incomplete_of`).
Every read decides a write's label, so each runs as a decision statement. A failed
statement, an insert's too, raises `RunReadsUnavailable`. Both reads bind the start of the
writer identity window: a row or marker under a writer identity key (`wid:`) older than it
is neither returned nor counted.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final, Literal

from server.core import ch, ch_errors, control_state, label_scope
from server.core.ch_names import database
from server.core.datetimes import naive_utc_now_ms
from server.memory.domain.run_reads import (
    BEGIN,
    INCOMPLETE,
    ITEM,
    ITEM_INCOMPLETE,
    PARENT,
    WRITER_KEY_PREFIX,
    BeginRow,
)

TABLE: Final = "loom.run_reads"
# The record waits for this migration on every live replica (the label-write gate).
MIGRATION: Final = label_scope.LABEL_MIGRATION
# The deployment's record that a process once found every live replica at `MIGRATION`: a
# control key (`server.core.control_state`) that process creates and none deletes.
GATE_KEY: Final = "run_reads:gate_opened"
# A read row's insert: a majority of the replicas hold it before the reply leaves. Not
# parallel, so a sequential read on any replica sees it. Each attempt waits for its
# majority only until the record's wait ends (`insert_quorum_timeout`, `RECORD_WAIT_S`).
_RECORD_SETTINGS: Final = {"async_insert": 0, "insert_quorum": "auto", "insert_quorum_parallel": 0}
# A marker's insert: any replica that takes a write takes it.
_MARKER_SETTINGS: Final = {"async_insert": 0}
# A record's insert refused, before it wrote anything, because another quorum insert into
# the table still waits for its replicas: 286 UNSATISFIED_QUORUM_FOR_PREVIOUS_WRITE.
_QUORUM_BUSY_CODE: Final = 286
# not a setting: how long a record waits for the replicas, the quorum inserts ahead of it and
# its own majority both, before it counts as not stored. A reply's budget is spent by its
# handler, so it cannot bound this wait, and the server's own quorum wait is ten minutes.
RECORD_WAIT_S: Final = 3.0
# not a setting: the pause before the first resend, doubled up to the second, jittered
_BUSY_PAUSE_S: Final = (0.005, 0.05)

# How the table is stored, for the doctor line and Health: `postgres` (the Postgres
# authority holds the record), `shared` (a shared engine), `single` (not replicated),
# `quorum` (three or more replicas) or `two_replicas`, where one replica down refuses the
# reads of every bot that can write.
Shape = Literal["postgres", "shared", "single", "quorum", "two_replicas"]
# Each system table filtered to the one table, so the replica status of no other is read.
REPLICA_SHAPE_SQL: Final = (
    "SELECT engine, (SELECT max(total_replicas) FROM system.replicas "
    "WHERE database = {db:String} AND table = 'run_reads') AS replicas "
    "FROM system.tables WHERE database = {db:String} AND name = 'run_reads'"
)

_BEGIN_SQL: Final = f"""
SELECT family, first_read_at
FROM {TABLE}
WHERE org = {{org:String}} AND run_key = {{key:String}} AND kind = '{BEGIN}' AND expires_at > now()
ORDER BY first_read_at, family
LIMIT 1
"""
# A writer identity's rows count within the window that starts at `since`; a run's at any
# age while they are kept.
_IN_WINDOW: Final = (
    f"(NOT startsWith(run_key, '{WRITER_KEY_PREFIX}') OR first_read_at >= {{since:DateTime64(3)}})"
)
# The item entries, with their markers, and the other rows are bounded apart, so item reads
# never crowd out the namespaces a write's label is computed from.
_LEVEL_SQL: Final = f"""
SELECT run_key, kind, namespace, incarnation, audience, item, reader_person, delegator,
       min(first_read_at) AS first_at, max(first_read_at) AS last_at
FROM {TABLE}
WHERE org = {{org:String}} AND run_key IN {{keys:Array(String)}} AND kind != '{BEGIN}'
  AND expires_at > now() AND {_IN_WINDOW}
GROUP BY run_key, kind, namespace, incarnation, audience, item, reader_person, delegator
ORDER BY first_at
LIMIT {{limit:UInt32}} BY kind IN ('{ITEM}', '{ITEM_INCOMPLETE}')
"""
_INCOMPLETE_SQL: Final = f"""
SELECT DISTINCT run_key, kind
FROM {TABLE}
WHERE org = {{org:String}} AND run_key IN {{keys:Array(String)}}
  AND kind IN ('{INCOMPLETE}', '{ITEM_INCOMPLETE}') AND expires_at > now() AND {_IN_WINDOW}
LIMIT {{limit:UInt32}}
"""
# The newest item incomplete marker of one writer identity key within its window.
_ITEM_LOST_AT_SQL: Final = f"""
SELECT maxOrNull(first_read_at) AS at
FROM {TABLE}
WHERE org = {{org:String}} AND run_key = {{key:String}} AND kind = '{ITEM_INCOMPLETE}'
  AND expires_at > now() AND first_read_at >= {{since:DateTime64(3)}}
"""
_PARENTS_SQL: Final = f"""
SELECT namespace AS parent, min(first_read_at) AS first_at
FROM {TABLE}
WHERE org = {{org:String}} AND run_key IN {{keys:Array(String)}} AND kind = '{PARENT}'
  AND expires_at > now()
GROUP BY namespace
ORDER BY first_at
LIMIT {{limit:UInt32}}
"""


class RunReadsUnavailable(Exception):
    """A statement of the run's record failed; nothing was decided from it."""


async def insert(rows: Sequence[dict[str, Any]]) -> None:
    """Write a reply's rows in one waited insert, each stamped `first_read_at` as it is
    sent. One refused while another quorum insert into the table is still open is sent
    again after a short jittered pause; every attempt, and its wait for its majority, ends
    within `RECORD_WAIT_S`."""
    deadline = time.monotonic() + RECORD_WAIT_S
    pause, longest = _BUSY_PAUSE_S
    while True:
        at = naive_utc_now_ms()
        batch = [{**r, "first_read_at": at} for r in rows]
        left_ms = max(1, int((deadline - time.monotonic()) * 1000))
        settings = {**_RECORD_SETTINGS, "insert_quorum_timeout": left_ms}
        try:
            await ch.get_client().insert(TABLE, batch, settings=settings)
            return
        except Exception as e:
            wait = pause * random.uniform(0.5, 1.5)
            if ch_errors.error_code(e) != _QUORUM_BUSY_CODE or time.monotonic() + wait > deadline:
                raise RunReadsUnavailable(type(e).__name__) from e
        await asyncio.sleep(wait)
        pause = min(pause * 2, longest)


async def gate_opened() -> bool:
    """Whether `GATE_KEY` is held. Raises `RunReadsUnavailable` when it cannot be read."""
    try:
        return await control_state.control_state().read(GATE_KEY) is not None
    except Exception as e:
        raise RunReadsUnavailable(type(e).__name__) from e


async def note_gate_opened() -> None:
    """Create `GATE_KEY`; one already held stays. Raises `RunReadsUnavailable`."""
    try:
        await control_state.control_state().create(GATE_KEY, {})
    except Exception as e:
        raise RunReadsUnavailable(type(e).__name__) from e


async def insert_marker(rows: Sequence[dict[str, Any]]) -> None:
    """Write incomplete markers with a plain insert, which needs no quorum."""
    try:
        await ch.get_client().insert(TABLE, list(rows), settings=dict(_MARKER_SETTINGS))
    except Exception as e:
        raise RunReadsUnavailable(type(e).__name__) from e


async def begin_of(org: str, key: str) -> BeginRow | None:
    """The run's earliest begin row, read with sequential consistency; None for none."""
    rows = await _read(_BEGIN_SQL, {"org": org, "key": key}, sequential=True)
    if not rows:
        return None
    return BeginRow(str(rows[0]["family"]), rows[0]["first_read_at"])


async def read_level(
    org: str, keys: Sequence[str], limit: int, since: datetime
) -> list[dict[str, Any]]:
    """The rows of one level of a chain, every kind but begin, grouped: at most `limit`
    item entries and `limit` other rows; a writer identity's only from `since`."""
    params = {"org": org, "keys": list(keys), "limit": limit, "since": since}
    return await _read(_LEVEL_SQL, params, sequential=True)


async def incomplete_of(
    org: str, keys: Sequence[str], limit: int, since: datetime
) -> set[tuple[str, str]]:
    """The `(run key, kind)` of each incomplete and item incomplete marker of `keys`, a
    writer identity's only from `since`, read without sequential consistency: a marker
    written while the quorum was lost sits past the last quorum block, which a sequential
    read does not see."""
    params = {"org": org, "keys": list(keys), "limit": limit, "since": since}
    rows = await _read(_INCOMPLETE_SQL, params, sequential=False)
    return {(str(r["run_key"]), str(r["kind"])) for r in rows}


async def item_lost_at(org: str, key: str, since: datetime) -> datetime | None:
    """When `key`, a writer identity key, last marked lost item reads from `since` on: the
    newest such marker's time, None for none. Read without sequential consistency, as
    `incomplete_of` reads the markers."""
    params = {"org": org, "key": key, "since": since}
    rows = await _read(_ITEM_LOST_AT_SQL, params, sequential=False)
    at = rows[0].get("at") if rows else None
    return at if isinstance(at, datetime) else None


async def parents_of(org: str, keys: Sequence[str], limit: int) -> list[str]:
    """The run keys the runs of `keys` continue, earliest linked first, at most `limit`:
    their `parent` rows alone."""
    params = {"org": org, "keys": list(keys), "limit": limit}
    return [str(r["parent"]) for r in await _read(_PARENTS_SQL, params, sequential=True)]


async def _read(sql: str, params: dict[str, Any], *, sequential: bool) -> list[dict[str, Any]]:
    consistency = ch.sequential_reads() if sequential else ch.plain_reads()
    try:
        with ch.decision_reads(), consistency:
            return await ch.get_client().query_all(sql, params)
    except Exception as e:
        raise RunReadsUnavailable(type(e).__name__) from e


def shape(engine: str, replicas: int) -> Shape:
    """The shape of a table stored under `engine` with `replicas` replicas."""
    if engine.startswith("Shared"):
        return "shared"
    if not engine.startswith("Replicated") or replicas <= 1:
        return "single"
    return "quorum" if replicas >= 3 else "two_replicas"


async def replica_shape() -> Shape:
    """The table's shape in ClickHouse; `single` when the table is not there."""
    rows = await ch.get_client().query_all(REPLICA_SHAPE_SQL, {"db": database()})
    if not rows:
        return "single"
    return shape(str(rows[0]["engine"]), int(rows[0]["replicas"] or 0))

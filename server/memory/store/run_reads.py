"""loom.run_reads: which namespaces each run read (`server.memory.domain.run_reads`).

A record is one waited insert every replica can read: acknowledged once a majority of the
table's replicas hold it, never buffered. A marker that a run lost reads is a plain insert
(`insert_marker`), which lands while the quorum is lost. The chain reads run with
sequential consistency, which caps each partition at the last quorum-written block, so the
markers are read on their own without it (`incomplete_of`). Every read decides a write's
label, so each runs as a decision statement. A failed statement raises
`RunReadsUnavailable`. Both reads bind the start of the writer identity window: a row or
marker under a writer identity key (`wid:`) older than it is neither returned nor counted.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final, Literal

from server.core import ch, label_scope
from server.core.ch_names import database
from server.memory.domain.run_reads import (
    BEGIN,
    INCOMPLETE,
    ITEM,
    ITEM_INCOMPLETE,
    WRITER_KEY_PREFIX,
    BeginRow,
)

TABLE: Final = "loom.run_reads"
# The record waits for this migration on every live replica (the label-write gate).
MIGRATION: Final = label_scope.LABEL_MIGRATION
# A read row's insert: a majority of the replicas hold it before the reply leaves. Not
# parallel, so a sequential read on any replica sees it.
_RECORD_SETTINGS: Final = {"async_insert": 0, "insert_quorum": "auto", "insert_quorum_parallel": 0}
# A marker's insert: any replica that takes a write takes it.
_MARKER_SETTINGS: Final = {"async_insert": 0}

# How the table is stored, for the doctor line and Health: `postgres` (the Postgres
# authority holds the record), `shared` (a shared engine), `single` (not replicated),
# `quorum` (three or more replicas) or `two_replicas`, where one replica down refuses the
# reads of every bot that can write.
Shape = Literal["postgres", "shared", "single", "quorum", "two_replicas"]
REPLICA_SHAPE_SQL: Final = (
    "SELECT t.engine AS engine, ifNull(max(r.total_replicas), 0) AS replicas "
    "FROM system.tables AS t "
    "LEFT JOIN system.replicas AS r ON r.database = t.database AND r.table = t.name "
    "WHERE t.database = {db:String} AND t.name = 'run_reads' "
    "GROUP BY t.engine"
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
# The item entries and the other rows are bounded apart, so item reads never crowd out the
# namespaces a write's label is computed from.
_LEVEL_SQL: Final = f"""
SELECT run_key, kind, namespace, incarnation, audience, item, reader_person, delegator,
       min(first_read_at) AS first_at, max(first_read_at) AS last_at
FROM {TABLE}
WHERE org = {{org:String}} AND run_key IN {{keys:Array(String)}} AND kind != '{BEGIN}'
  AND expires_at > now() AND {_IN_WINDOW}
GROUP BY run_key, kind, namespace, incarnation, audience, item, reader_person, delegator
ORDER BY first_at
LIMIT {{limit:UInt32}} BY kind = '{ITEM}'
"""
_INCOMPLETE_SQL: Final = f"""
SELECT DISTINCT run_key, kind
FROM {TABLE}
WHERE org = {{org:String}} AND run_key IN {{keys:Array(String)}}
  AND kind IN ('{INCOMPLETE}', '{ITEM_INCOMPLETE}') AND expires_at > now() AND {_IN_WINDOW}
LIMIT {{limit:UInt32}}
"""


class RunReadsUnavailable(Exception):
    """A statement of the run's record failed; nothing was decided from it."""


async def insert(rows: Sequence[dict[str, Any]]) -> None:
    """Write a reply's rows in one waited insert."""
    await ch.get_client().insert(TABLE, list(rows), settings=dict(_RECORD_SETTINGS))


async def insert_marker(rows: Sequence[dict[str, Any]]) -> None:
    """Write incomplete markers with a plain insert, which needs no quorum."""
    await ch.get_client().insert(TABLE, list(rows), settings=dict(_MARKER_SETTINGS))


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

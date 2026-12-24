"""loom.run_reads under the Postgres memory authority, as `run_reads` keeps it in
ClickHouse: one statement a reply, which stores nothing for a row already held. Item
entries and their markers go to `loom.run_read_items`, whose key holds the item, the person
read as and the delegator: a repeated one moves its read time and expiry forward
(`insert_items`), so the stored time is the newest read. Every committed row is seen by
every read, so the markers need no read of their own beyond the same `SELECT`. A writer
identity's rows and markers count only within the window that starts at `since`.
`pg_retention_sweep` deletes the rows past `expires_at`.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

from server.core import pg
from server.core.datetimes import as_aware_utc
from server.memory.domain.run_reads import (
    BEGIN,
    INCOMPLETE,
    ITEM,
    ITEM_INCOMPLETE,
    WRITER_KEY_PREFIX,
    BeginRow,
)
from server.memory.store.run_reads import RunReadsUnavailable

# The columns of an inserted row, in the statement's order.
COLUMNS: Final = (
    "org",
    "run_key",
    "kind",
    "namespace",
    "incarnation",
    "audience",
    "principal_set",
    "family",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "subjects",
    "first_read_at",
    "expires_at",
)
_TEXT: Final = frozenset(COLUMNS) - {"incarnation", "subjects", "first_read_at", "expires_at"}
# The columns of an item entry, in the statement's order, and the key a repeat of it hits.
ITEM_COLUMNS: Final = (
    "org",
    "run_key",
    "kind",
    "namespace",
    "item",
    "reader_person",
    "delegator",
    "incarnation",
    "audience",
    "family",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "subjects",
    "first_read_at",
    "expires_at",
)
ITEM_KEY: Final = (
    "org",
    "run_key",
    "kind",
    "namespace",
    "item",
    "reader_person",
    "delegator",
    "incarnation",
    "audience",
)
_ITEM_TEXT: Final = frozenset(ITEM_COLUMNS) - {
    "incarnation",
    "subjects",
    "first_read_at",
    "expires_at",
}

# unnest flattens a two-dimensional array, so each row's subjects travel as one JSON array.
_INSERT: Final = f"""
INSERT INTO loom.run_reads ({", ".join(COLUMNS)})
SELECT t.org, t.run_key, t.kind, t.namespace, t.incarnation, t.audience, t.principal_set,
       t.family, t.agent, t.user_id, t.session_id, t.actor,
       ARRAY(SELECT jsonb_array_elements_text(t.subjects::jsonb)), t.first_read_at, t.expires_at
FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::bigint[], $6::text[],
            $7::text[], $8::text[], $9::text[], $10::text[], $11::text[], $12::text[],
            $13::text[], $14::timestamptz[], $15::timestamptz[])
     AS t({", ".join(COLUMNS)})
ON CONFLICT DO NOTHING
"""
_INSERT_ITEMS: Final = f"""
INSERT INTO loom.run_read_items ({", ".join(ITEM_COLUMNS)})
SELECT t.org, t.run_key, t.kind, t.namespace, t.item, t.reader_person, t.delegator,
       t.incarnation, t.audience, t.family, t.agent, t.user_id, t.session_id, t.actor,
       ARRAY(SELECT jsonb_array_elements_text(t.subjects::jsonb)), t.first_read_at, t.expires_at
FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::text[], $6::text[],
            $7::text[], $8::bigint[], $9::text[], $10::text[], $11::text[], $12::text[],
            $13::text[], $14::text[], $15::text[], $16::timestamptz[], $17::timestamptz[])
     AS t({", ".join(ITEM_COLUMNS)})
ON CONFLICT ({", ".join(ITEM_KEY)}) DO UPDATE SET
    first_read_at = GREATEST(run_read_items.first_read_at, EXCLUDED.first_read_at),
    expires_at = GREATEST(run_read_items.expires_at, EXCLUDED.expires_at)
"""
_BEGIN: Final = f"""
SELECT family, first_read_at FROM loom.run_reads
WHERE org = $1 AND run_key = $2 AND kind = '{BEGIN}' AND expires_at > now()
ORDER BY first_read_at, family
LIMIT 1
"""
# A writer identity's rows count within the window that starts at $4.
_IN_WINDOW: Final = f"(NOT starts_with(run_key, '{WRITER_KEY_PREFIX}') OR first_read_at >= $4)"
# An item entry is one row: its read time is the newest read. The item entries and the
# other rows are bounded apart, as in ClickHouse; the item markers are read by `_INCOMPLETE`.
_LEVEL: Final = f"""
(SELECT run_key, kind, namespace, incarnation, audience, '' AS item, '' AS reader_person,
        '' AS delegator, min(first_read_at) AS first_at, max(first_read_at) AS last_at
 FROM loom.run_reads
 WHERE org = $1 AND run_key = ANY($2::text[]) AND kind <> '{BEGIN}' AND expires_at > now()
   AND {_IN_WINDOW}
 GROUP BY run_key, kind, namespace, incarnation, audience
 ORDER BY first_at
 LIMIT $3)
UNION ALL
(SELECT run_key, kind, namespace, incarnation, audience, item, reader_person, delegator,
        first_read_at AS first_at, first_read_at AS last_at
 FROM loom.run_read_items
 WHERE org = $1 AND run_key = ANY($2::text[]) AND kind = '{ITEM}' AND expires_at > now()
   AND {_IN_WINDOW}
 ORDER BY first_at
 LIMIT $3)
ORDER BY first_at
"""
_INCOMPLETE: Final = f"""
SELECT DISTINCT run_key, kind FROM loom.run_reads
WHERE org = $1 AND run_key = ANY($2::text[]) AND kind = '{INCOMPLETE}' AND expires_at > now()
  AND {_IN_WINDOW}
UNION
SELECT DISTINCT run_key, kind FROM loom.run_read_items
WHERE org = $1 AND run_key = ANY($2::text[]) AND kind = '{ITEM_INCOMPLETE}'
  AND expires_at > now() AND {_IN_WINDOW}
LIMIT $3
"""


async def insert(rows: Sequence[dict[str, Any]]) -> None:
    """Write a reply's rows in one statement; a row already held stays as it is. A row
    holding text Postgres cannot store is refused (422) before any statement."""
    if rows:
        await pg.execute(_INSERT, *_columns(rows))


async def insert_items(rows: Sequence[dict[str, Any]]) -> None:
    """Write item entries or their markers in one statement: a row already held takes the
    later of the two read times and expiries. Rows that repeat a key go as one, with the
    latest times, since one statement may not update a row twice: the recorder sends
    each key once, a direct caller may not. Refused (422) before any statement for text
    Postgres cannot store."""
    if rows:
        await pg.execute(_INSERT_ITEMS, *_item_columns(rows))


async def record(rows: Sequence[dict[str, Any]], items: Sequence[dict[str, Any]]) -> None:
    """A reply's namespace rows and item entries in one transaction."""
    if not items:
        await insert(rows)
        return
    run_columns = _columns(rows) if rows else None
    item_columns = _item_columns(items)
    async with pg.transaction() as conn:
        if run_columns is not None:
            await conn.execute(_INSERT, *run_columns)
        await conn.execute(_INSERT_ITEMS, *item_columns)


def _columns(rows: Sequence[dict[str, Any]]) -> list[list[Any]]:
    for row in rows:
        pg.refuse_unstorable({c: row[c] for c in _TEXT} | {"subjects": row["subjects"]})
    columns: list[list[Any]] = [[r[c] for r in rows] for c in COLUMNS]
    columns[COLUMNS.index("incarnation")] = [int(r["incarnation"]) for r in rows]
    columns[COLUMNS.index("subjects")] = [json.dumps(list(r["subjects"])) for r in rows]
    for at in ("first_read_at", "expires_at"):
        columns[COLUMNS.index(at)] = [as_aware_utc(r[at]) for r in rows]
    return columns


def _item_columns(rows: Sequence[dict[str, Any]]) -> list[list[Any]]:
    for row in rows:
        pg.refuse_unstorable({c: row[c] for c in _ITEM_TEXT} | {"subjects": row["subjects"]})
    latest: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in rows:
        key = tuple(row[c] for c in ITEM_KEY)
        held = latest.get(key)
        latest[key] = (
            row
            if held is None
            else {
                **held,
                "first_read_at": max(held["first_read_at"], row["first_read_at"]),
                "expires_at": max(held["expires_at"], row["expires_at"]),
            }
        )
    unique = list(latest.values())
    columns: list[list[Any]] = [[r[c] for r in unique] for c in ITEM_COLUMNS]
    columns[ITEM_COLUMNS.index("incarnation")] = [int(r["incarnation"]) for r in unique]
    columns[ITEM_COLUMNS.index("subjects")] = [json.dumps(list(r["subjects"])) for r in unique]
    for at in ("first_read_at", "expires_at"):
        columns[ITEM_COLUMNS.index(at)] = [as_aware_utc(r[at]) for r in unique]
    return columns


async def begin_of(org: str, key: str) -> BeginRow | None:
    """The run's earliest begin row; None for none."""
    if pg.unstorable((org, key)):
        return None
    row = await _read(pg.fetchrow, _BEGIN, org, key)
    return None if row is None else BeginRow(str(row["family"]), row["first_read_at"])


async def read_level(
    org: str, keys: Sequence[str], limit: int, since: datetime
) -> list[dict[str, Any]]:
    """The rows of one level of a chain, every kind but begin, grouped, and its item
    entries: at most `limit` of each; a writer identity's only from `since`."""
    held = pg.storable(keys)
    if pg.unstorable(org) or not held:
        return []
    rows = await _read(pg.fetch, _LEVEL, org, held, limit, as_aware_utc(since))
    return [dict(r) for r in rows]


async def incomplete_of(
    org: str, keys: Sequence[str], limit: int, since: datetime
) -> set[tuple[str, str]]:
    """The `(run key, kind)` of each incomplete and item incomplete marker of `keys`, a
    writer identity's only from `since`."""
    held = pg.storable(keys)
    if pg.unstorable(org) or not held:
        return set()
    rows = await _read(pg.fetch, _INCOMPLETE, org, held, limit, as_aware_utc(since))
    return {(str(r["run_key"]), str(r["kind"])) for r in rows}


async def _read(fetch: Any, sql: str, *args: Any) -> Any:
    try:
        return await fetch(sql, *args)
    except Exception as e:
        raise RunReadsUnavailable(type(e).__name__) from e


async def sweep_expired(limit: int, after: datetime | None = None) -> tuple[int, datetime | None]:
    """Delete up to `limit` rows past their expiry, oldest first from `after` (the retention
    worker's cursor). Returns how many, and the latest expiry deleted."""
    return await _sweep("loom.run_reads", limit, after)


async def expired_age(after: datetime | None = None) -> float:
    """Seconds since the first row `sweep_expired` would delete from `after` expired; 0 for
    none."""
    return await _expired_age("loom.run_reads", after)


async def sweep_expired_items(
    limit: int, after: datetime | None = None
) -> tuple[int, datetime | None]:
    """`sweep_expired` over the item entries."""
    return await _sweep("loom.run_read_items", limit, after)


async def expired_items_age(after: datetime | None = None) -> float:
    """`expired_age` over the item entries."""
    return await _expired_age("loom.run_read_items", after)


async def _sweep(table: str, limit: int, after: datetime | None) -> tuple[int, datetime | None]:
    row = await pg.fetchrow(
        f"WITH gone AS (DELETE FROM {table} WHERE ctid IN ("
        f"  SELECT ctid FROM {table} WHERE expires_at < now() "
        "  AND expires_at >= coalesce($2::timestamptz, '-infinity') "
        "  ORDER BY expires_at LIMIT $1 FOR UPDATE SKIP LOCKED) RETURNING expires_at) "
        "SELECT count(*), max(expires_at) FROM gone",
        limit,
        after,
    )
    return int(row[0]), row[1]


async def _expired_age(table: str, after: datetime | None) -> float:
    age = await pg.fetchval(
        f"SELECT extract(epoch FROM now() - expires_at) FROM {table} "
        "WHERE expires_at < now() AND expires_at >= coalesce($1::timestamptz, '-infinity') "
        "ORDER BY expires_at LIMIT 1",
        after,
    )
    return float(age or 0)

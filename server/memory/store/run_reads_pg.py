"""loom.run_reads under the Postgres memory authority, as `run_reads` keeps it in
ClickHouse: one transaction a reply, which stores nothing for a row already held. Item
entries and their markers go to `loom.run_read_items`, whose key holds the item, the person
read as, the delegator and the reader: a repeated one moves its read time and expiry
forward (`record`), so the stored time is the newest read. Every committed row is seen by
every read, so the markers need no read of their own beyond the same `SELECT`. A writer
identity's rows and markers count only within the window that starts at `since`.
`pg_retention_sweep` deletes the rows past `expires_at`; a reply that writes a run key
again deletes that key's expired rows first, so a row the sweep has not reached yet never
stands in for a new one: a run begun again keeps one begin row, the new one.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from server.core import governance_journal, naming, org_registry, pg
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.core.errors import ValidationError
from server.memory.domain.run_reads import (
    BEGIN,
    INCOMPLETE,
    ITEM,
    ITEM_INCOMPLETE,
    PARENT,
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
    "session_namespace",
    "actor",
    "subjects",
    "first_read_at",
    "expires_at",
)
_TEXT: Final = frozenset(COLUMNS) - {"incarnation", "subjects", "first_read_at", "expires_at"}
# The text columns of the primary key beside `subjects`. Every index of the table draws on
# them, so a key within `pg.KEY_MAX_BYTES` fits each.
_KEY: Final = ("org", "run_key", "kind", "namespace", "audience", "session_namespace", "session_id")
# The most UTF-8 bytes of a namespace name, which a read row names once its reply answered.
NAMESPACE_ROOM: Final = naming.NAMESPACE_MAX_LEN * 4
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
    "session_namespace",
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
    "session_namespace",
    "session_id",
    "subjects",
)
_ITEM_TEXT: Final = frozenset(ITEM_COLUMNS) - {
    "incarnation",
    "subjects",
    "first_read_at",
    "expires_at",
}
# The text columns of an item entry's primary key beside `subjects`: the widest index of the
# table, so a key within `pg.KEY_MAX_BYTES` fits each.
_ITEM_KEY_TEXT: Final = tuple(c for c in ITEM_KEY if c not in ("incarnation", "subjects"))

# unnest flattens a two-dimensional array, so each row's subjects travel as one JSON array.
_INSERT: Final = f"""
INSERT INTO loom.run_reads ({", ".join(COLUMNS)})
SELECT t.org, t.run_key, t.kind, t.namespace, t.incarnation, t.audience, t.principal_set,
       t.family, t.agent, t.user_id, t.session_id, t.session_namespace, t.actor,
       ARRAY(SELECT jsonb_array_elements_text(t.subjects::jsonb)), t.first_read_at, t.expires_at
FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::bigint[], $6::text[],
            $7::text[], $8::text[], $9::text[], $10::text[], $11::text[], $12::text[],
            $13::text[], $14::text[], $15::timestamptz[], $16::timestamptz[])
     AS t({", ".join(COLUMNS)})
ON CONFLICT DO NOTHING
"""
_INSERT_ITEMS: Final = f"""
INSERT INTO loom.run_read_items ({", ".join(ITEM_COLUMNS)})
SELECT t.org, t.run_key, t.kind, t.namespace, t.item, t.reader_person, t.delegator,
       t.incarnation, t.audience, t.family, t.agent, t.user_id, t.session_id,
       t.session_namespace, t.actor, ARRAY(SELECT jsonb_array_elements_text(t.subjects::jsonb)),
       t.first_read_at, t.expires_at
FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::text[], $6::text[],
            $7::text[], $8::bigint[], $9::text[], $10::text[], $11::text[], $12::text[],
            $13::text[], $14::text[], $15::text[], $16::text[], $17::timestamptz[],
            $18::timestamptz[])
     AS t({", ".join(ITEM_COLUMNS)})
ON CONFLICT ({", ".join(ITEM_KEY)}) DO UPDATE SET
    first_read_at = GREATEST(run_read_items.first_read_at, EXCLUDED.first_read_at),
    expires_at = GREATEST(run_read_items.expires_at, EXCLUDED.expires_at)
"""
# The expired rows of the run keys a reply writes, which every read already takes as gone.
_DROP_EXPIRED: Final = """
DELETE FROM loom.run_reads AS r
USING unnest($1::text[], $2::text[]) AS k(org, run_key)
WHERE r.org = k.org AND r.run_key = k.run_key AND r.expires_at <= now()
"""
_BEGIN: Final = f"""
SELECT family, first_read_at FROM loom.run_reads
WHERE org = $1 AND run_key = $2 AND kind = '{BEGIN}' AND expires_at > now()
ORDER BY first_read_at, family
LIMIT 1
"""
# A writer identity's rows count within the window that starts at $4.
_IN_WINDOW: Final = f"(NOT starts_with(run_key, '{WRITER_KEY_PREFIX}') OR first_read_at >= $4)"
# An item entry is its rows of every reader, grouped as in ClickHouse: its read time is the
# newest read. The item entries, with their markers, and the other rows are bounded apart:
# a level sees every committed marker, as `_INCOMPLETE` does.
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
        min(first_read_at) AS first_at, max(first_read_at) AS last_at
 FROM loom.run_read_items
 WHERE org = $1 AND run_key = ANY($2::text[]) AND kind IN ('{ITEM}', '{ITEM_INCOMPLETE}')
   AND expires_at > now() AND {_IN_WINDOW}
 GROUP BY run_key, kind, namespace, incarnation, audience, item, reader_person, delegator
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
# The newest item incomplete marker of one writer identity key within its window.
_ITEM_LOST_AT: Final = f"""
SELECT max(first_read_at) FROM loom.run_read_items
WHERE org = $1 AND run_key = $2 AND kind = '{ITEM_INCOMPLETE}' AND expires_at > now()
  AND first_read_at >= $3
"""
_PARENTS: Final = f"""
SELECT namespace AS parent, min(first_read_at) AS first_at FROM loom.run_reads
WHERE org = $1 AND run_key = ANY($2::text[]) AND kind = '{PARENT}' AND expires_at > now()
GROUP BY namespace
ORDER BY first_at
LIMIT $3
"""


def refuse_unstorable(row: Mapping[str, Any], *, room: int = 0) -> None:
    """ValidationError (422) when the row holds text Postgres cannot store, or a key over
    `pg.KEY_MAX_BYTES` with `room` bytes more for text it names later: Postgres refuses an
    index entry past its limit, and nothing caps the session or the subjects a request
    names."""
    pg.refuse_unstorable({c: row[c] for c in _TEXT} | {"subjects": row["subjects"]})
    size = sum(len(str(row[c]).encode()) for c in _KEY)
    if size + sum(len(s.encode()) for s in row["subjects"]) + room > pg.KEY_MAX_BYTES:
        raise ValidationError(
            "the session, user and token subjects this request reads as make a run record "
            f"key over the {pg.KEY_MAX_BYTES} bytes Postgres can index"
        )


def unindexable_item(row: Mapping[str, Any]) -> bool:
    """Whether Postgres cannot store or index an item entry: text it cannot store, or a key
    over `pg.KEY_MAX_BYTES`, as a long source URI makes one. The recorder marks such a read
    lost under its key instead (`record` refuses the row)."""
    texts = [*(str(row[c]) for c in _ITEM_TEXT), *row["subjects"]]
    if pg.unstorable(texts):
        return True
    keyed = [*(str(row[c]) for c in _ITEM_KEY_TEXT), *row["subjects"]]
    return sum(len(t.encode()) for t in keyed) > pg.KEY_MAX_BYTES


async def insert(rows: Sequence[dict[str, Any]]) -> None:
    """Write rows that carry no item in one transaction (`record` without item rows): the
    begin and parent rows a run's start writes, as `store.insert` does in ClickHouse."""
    await record(rows, ())


async def record(rows: Sequence[dict[str, Any]], items: Sequence[dict[str, Any]]) -> None:
    """A reply's namespace rows and its item entries or their markers in one transaction,
    after deleting the expired rows of the namespace rows' run keys. A namespace row
    already held stays as it is; an item row already held takes the later of the two read
    times and expiries, and item rows that repeat a key go as one, with the latest times,
    since one statement may not update a row twice. A row holding text Postgres cannot
    store, or a key it cannot index, is refused (422) before any statement
    (`refuse_unstorable`, `unindexable_item`); a failed statement raises
    `RunReadsUnavailable`."""
    if not rows and not items:
        return
    columns = _columns(rows) if rows else None
    item_columns = _item_columns(items) if items else None
    keys = sorted({(str(r["org"]), str(r["run_key"])) for r in rows})
    try:
        async with pg.transaction() as conn:
            if columns is not None:
                # Rows past their expiry, as the retention sweep drops them.
                with governance_journal.not_journalled("pg.retention_sweep"):
                    await conn.execute(_DROP_EXPIRED, [o for o, _ in keys], [k for _, k in keys])
                await conn.execute(_INSERT, *columns)
            if item_columns is not None:
                await conn.execute(_INSERT_ITEMS, *item_columns)
    except Exception as e:
        raise RunReadsUnavailable(type(e).__name__) from e


def _columns(rows: Sequence[dict[str, Any]]) -> list[list[Any]]:
    for row in rows:
        refuse_unstorable(row)
    columns: list[list[Any]] = [[r[c] for r in rows] for c in COLUMNS]
    columns[COLUMNS.index("incarnation")] = [int(r["incarnation"]) for r in rows]
    columns[COLUMNS.index("subjects")] = [json.dumps(list(r["subjects"])) for r in rows]
    for at in ("first_read_at", "expires_at"):
        columns[COLUMNS.index(at)] = [as_aware_utc(r[at]) for r in rows]
    return columns


def _item_columns(rows: Sequence[dict[str, Any]]) -> list[list[Any]]:
    if any(unindexable_item(row) for row in rows):
        raise ValidationError(
            "an item read holds text Postgres cannot store, or a key over the "
            f"{pg.KEY_MAX_BYTES} bytes it can index"
        )
    latest: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in rows:
        key = tuple(tuple(row[c]) if c == "subjects" else row[c] for c in ITEM_KEY)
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
    row = await _statement(pg.fetchrow, _BEGIN, org, key)
    return None if row is None else BeginRow(str(row["family"]), row["first_read_at"])


async def read_level(
    org: str, keys: Sequence[str], limit: int, since: datetime
) -> list[dict[str, Any]]:
    """The rows of one level of a chain, every kind but begin, grouped, and its item
    entries: at most `limit` of each; a writer identity's only from `since`."""
    held = pg.storable(keys)
    if pg.unstorable(org) or not held:
        return []
    rows = await _statement(pg.fetch, _LEVEL, org, held, limit, as_aware_utc(since))
    return [dict(r) for r in rows]


async def incomplete_of(
    org: str, keys: Sequence[str], limit: int, since: datetime
) -> set[tuple[str, str]]:
    """The `(run key, kind)` of each incomplete and item incomplete marker of `keys`, a
    writer identity's only from `since`."""
    held = pg.storable(keys)
    if pg.unstorable(org) or not held:
        return set()
    rows = await _statement(pg.fetch, _INCOMPLETE, org, held, limit, as_aware_utc(since))
    return {(str(r["run_key"]), str(r["kind"])) for r in rows}


async def item_lost_at(org: str, key: str, since: datetime) -> datetime | None:
    """When `key`, a writer identity key, last marked lost item reads from `since` on: the
    newest such marker's time in naive UTC, None for none."""
    if pg.unstorable(org) or not pg.storable([key]):
        return None
    at = await _statement(pg.fetchval, _ITEM_LOST_AT, org, key, as_aware_utc(since))
    return None if at is None else to_naive_utc(at)


async def parents_of(org: str, keys: Sequence[str], limit: int) -> list[str]:
    """The run keys the runs of `keys` continue, earliest linked first, at most `limit`."""
    held = pg.storable(keys)
    if pg.unstorable(org) or not held:
        return []
    return [str(r["parent"]) for r in await _statement(pg.fetch, _PARENTS, org, held, limit)]


async def _statement(run: Any, sql: str, *args: Any) -> Any:
    try:
        return await run(sql, *args)
    except Exception as e:
        raise RunReadsUnavailable(type(e).__name__) from e


async def sweep_expired(limit: int, after: datetime | None = None) -> tuple[int, datetime | None]:
    """Delete up to `limit` rows past their expiry, oldest first from `after` (the retention
    worker's cursor). Returns how many, and the latest expiry deleted."""
    return await _sweep_expired_rows("loom.run_reads", limit, after)


async def expired_age(after: datetime | None = None) -> float:
    """Seconds since the first row `sweep_expired` would delete from `after` expired; 0 for
    none."""
    return await _expired_age("loom.run_reads", after)


async def sweep_expired_items(
    limit: int, after: datetime | None = None
) -> tuple[int, datetime | None]:
    """`sweep_expired` over the item entries."""
    return await _sweep_expired_rows("loom.run_read_items", limit, after)


async def expired_items_age(after: datetime | None = None) -> float:
    """`expired_age` over the item entries."""
    return await _expired_age("loom.run_read_items", after)


# Named apart from every other module's `_sweep`: the removal paths scan resolves a delete
# helper's calls by name alone.
async def _sweep_expired_rows(
    table: str, limit: int, after: datetime | None
) -> tuple[int, datetime | None]:
    row = await pg.fetchrow(
        f"WITH gone AS (DELETE FROM {table} WHERE ctid IN ("
        f"  SELECT ctid FROM {table} WHERE expires_at < now() "
        "  AND expires_at >= coalesce($2::timestamptz, '-infinity') "
        f"  AND {_unfenced(table)} "
        "  ORDER BY expires_at LIMIT $1 FOR UPDATE SKIP LOCKED) RETURNING expires_at) "
        "SELECT count(*), max(expires_at) FROM gone",
        limit,
        after,
    )
    return int(row[0]), row[1]


def _unfenced(table: str) -> str:
    """`org_registry.pg_unfenced_sql` for `table`'s org column."""
    return org_registry.pg_unfenced_sql(f"{table.removeprefix('loom.')}.org")


async def _expired_age(table: str, after: datetime | None) -> float:
    age = await pg.fetchval(
        f"SELECT extract(epoch FROM now() - expires_at) FROM {table} "
        "WHERE expires_at < now() AND expires_at >= coalesce($1::timestamptz, '-infinity') "
        f"AND {_unfenced(table)} ORDER BY expires_at LIMIT 1",
        after,
    )
    return float(age or 0)

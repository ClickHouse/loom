"""loom.run_reads under the Postgres memory authority, as `run_reads` keeps it in
ClickHouse: one statement a reply, which stores nothing for a row already held. Every
committed row is seen by every read, so the markers need no read of their own beyond the
same `SELECT`. `pg_retention_sweep` deletes the rows past `expires_at`.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

from server.core import pg
from server.core.datetimes import as_aware_utc
from server.memory.domain.run_reads import BEGIN, INCOMPLETE, BeginRow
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
_BEGIN: Final = f"""
SELECT family, first_read_at FROM loom.run_reads
WHERE org = $1 AND run_key = $2 AND kind = '{BEGIN}' AND expires_at > now()
ORDER BY first_read_at, family
LIMIT 1
"""
_LEVEL: Final = f"""
SELECT run_key, kind, namespace, incarnation, audience, min(first_read_at) AS first_at
FROM loom.run_reads
WHERE org = $1 AND run_key = ANY($2::text[]) AND kind <> '{BEGIN}' AND expires_at > now()
GROUP BY run_key, kind, namespace, incarnation, audience
ORDER BY first_at
LIMIT $3
"""
_INCOMPLETE: Final = f"""
SELECT DISTINCT run_key FROM loom.run_reads
WHERE org = $1 AND run_key = ANY($2::text[]) AND kind = '{INCOMPLETE}' AND expires_at > now()
LIMIT $3
"""


async def insert(rows: Sequence[dict[str, Any]]) -> None:
    """Write a reply's rows in one statement; a row already held stays as it is. A row
    holding text Postgres cannot store is refused (422) before any statement."""
    if not rows:
        return
    for row in rows:
        pg.refuse_unstorable({c: row[c] for c in _TEXT} | {"subjects": row["subjects"]})
    columns: list[list[Any]] = [[r[c] for r in rows] for c in COLUMNS]
    columns[COLUMNS.index("incarnation")] = [int(r["incarnation"]) for r in rows]
    columns[COLUMNS.index("subjects")] = [json.dumps(list(r["subjects"])) for r in rows]
    for at in ("first_read_at", "expires_at"):
        columns[COLUMNS.index(at)] = [as_aware_utc(r[at]) for r in rows]
    await pg.execute(_INSERT, *columns)


async def begin_of(org: str, key: str) -> BeginRow | None:
    """The run's earliest begin row; None for none."""
    if pg.unstorable((org, key)):
        return None
    row = await _read(pg.fetchrow, _BEGIN, org, key)
    return None if row is None else BeginRow(str(row["family"]), row["first_read_at"])


async def read_level(org: str, keys: Sequence[str], limit: int) -> list[dict[str, Any]]:
    """The rows of one level of a chain, every kind but begin, grouped, at most `limit`."""
    held = pg.storable(keys)
    if pg.unstorable(org) or not held:
        return []
    return [dict(r) for r in await _read(pg.fetch, _LEVEL, org, held, limit)]


async def incomplete_of(org: str, keys: Sequence[str], limit: int) -> set[str]:
    """The run keys of `keys` that hold an incomplete marker."""
    held = pg.storable(keys)
    if pg.unstorable(org) or not held:
        return set()
    return {str(r["run_key"]) for r in await _read(pg.fetch, _INCOMPLETE, org, held, limit)}


async def _read(fetch: Any, sql: str, *args: Any) -> Any:
    try:
        return await fetch(sql, *args)
    except Exception as e:
        raise RunReadsUnavailable(type(e).__name__) from e


async def sweep_expired(limit: int, after: datetime | None = None) -> tuple[int, datetime | None]:
    """Delete up to `limit` rows past their expiry, oldest first from `after` (the retention
    worker's cursor). Returns how many, and the latest expiry deleted."""
    row = await pg.fetchrow(
        "WITH gone AS (DELETE FROM loom.run_reads WHERE ctid IN ("
        "  SELECT ctid FROM loom.run_reads WHERE expires_at < now() "
        "  AND expires_at >= coalesce($2::timestamptz, '-infinity') "
        "  ORDER BY expires_at LIMIT $1 FOR UPDATE SKIP LOCKED) RETURNING expires_at) "
        "SELECT count(*), max(expires_at) FROM gone",
        limit,
        after,
    )
    return int(row[0]), row[1]


async def expired_age(after: datetime | None = None) -> float:
    """Seconds since the first row `sweep_expired` would delete from `after` expired; 0 for
    none."""
    age = await pg.fetchval(
        "SELECT extract(epoch FROM now() - expires_at) FROM loom.run_reads "
        "WHERE expires_at < now() AND expires_at >= coalesce($1::timestamptz, '-infinity') "
        "ORDER BY expires_at LIMIT 1",
        after,
    )
    return float(age or 0)

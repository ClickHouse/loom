"""loom.run_reads under the Postgres memory authority, as `run_reads` keeps it in
ClickHouse: one transaction a reply, which stores nothing for a row already held. Every
committed row is seen by every read, so the markers need no read of their own beyond the
same `SELECT`. `pg_retention_sweep` deletes the rows past `expires_at`; a reply that writes
a run key again deletes that key's expired rows first, so a row the sweep has not reached
yet never stands in for a new one: a run begun again keeps one begin row, the new one.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from server.core import governance_journal, naming, pg
from server.core.datetimes import as_aware_utc
from server.core.errors import ValidationError
from server.memory.domain.run_reads import BEGIN, INCOMPLETE, PARENT, BeginRow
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


async def insert(rows: Sequence[dict[str, Any]]) -> None:
    """Write a reply's rows in one transaction, after deleting the expired rows of their
    run keys; a row already held stays as it is. A row holding text Postgres cannot store,
    or a key it cannot index, is refused (422) before any statement (`refuse_unstorable`);
    a failed statement raises `RunReadsUnavailable`."""
    if not rows:
        return
    for row in rows:
        refuse_unstorable(row)
    columns: list[list[Any]] = [[r[c] for r in rows] for c in COLUMNS]
    columns[COLUMNS.index("incarnation")] = [int(r["incarnation"]) for r in rows]
    columns[COLUMNS.index("subjects")] = [json.dumps(list(r["subjects"])) for r in rows]
    for at in ("first_read_at", "expires_at"):
        columns[COLUMNS.index(at)] = [as_aware_utc(r[at]) for r in rows]
    keys = sorted({(str(r["org"]), str(r["run_key"])) for r in rows})
    try:
        async with pg.transaction() as conn:
            # Rows past their expiry, as the retention sweep drops them.
            with governance_journal.not_journalled("pg.retention_sweep"):
                await conn.execute(_DROP_EXPIRED, [o for o, _ in keys], [k for _, k in keys])
            await conn.execute(_INSERT, *columns)
    except Exception as e:
        raise RunReadsUnavailable(type(e).__name__) from e


async def begin_of(org: str, key: str) -> BeginRow | None:
    """The run's earliest begin row; None for none."""
    if pg.unstorable((org, key)):
        return None
    row = await _statement(pg.fetchrow, _BEGIN, org, key)
    return None if row is None else BeginRow(str(row["family"]), row["first_read_at"])


async def read_level(org: str, keys: Sequence[str], limit: int) -> list[dict[str, Any]]:
    """The rows of one level of a chain, every kind but begin, grouped, at most `limit`."""
    held = pg.storable(keys)
    if pg.unstorable(org) or not held:
        return []
    return [dict(r) for r in await _statement(pg.fetch, _LEVEL, org, held, limit)]


async def incomplete_of(org: str, keys: Sequence[str], limit: int) -> set[str]:
    """The run keys of `keys` that hold an incomplete marker."""
    held = pg.storable(keys)
    if pg.unstorable(org) or not held:
        return set()
    return {str(r["run_key"]) for r in await _statement(pg.fetch, _INCOMPLETE, org, held, limit)}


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

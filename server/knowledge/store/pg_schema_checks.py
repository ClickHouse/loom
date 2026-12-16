"""The schema checks' definitions under the Postgres authority: loom.knowledge_schema_checks
in Postgres, one row per target holding its newest `define` or `remove` event, beside the
ClickHouse table of the same name, which keeps every run's `result` row
(`server/knowledge/store/schema_checks.py` branches here).

A set decides and writes in one transaction holding the namespace's lock and the org's
writer lock shared (`turn`); an erasure takes the writer lock exclusive, so a set commits
before it or after it, never across it. A set that finds either lock held answers 503
rather than wait on a pooled connection. A read binding text Postgres cannot store answers
as for no row, since no row holds it, and a write refuses it with 422 before any statement
(`refuse_unstorable`).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any

from server.core import pg
from server.core.datetimes import as_aware_utc
from server.core.errors import OverloadedError, ValidationError
from server.knowledge.domain.schema_checks import writer_lease_name

TABLE = "loom.knowledge_schema_checks"
# A row's columns, in the order the upsert binds them; the key first.
KEY = ("org", "namespace", "target_kind", "target_key", "agent")
_COLUMNS = (
    *KEY,
    "user_id",
    "session_id",
    "event",
    "event_id",
    "definition_id",
    "at",
    "target_sha256",
    "target_version",
    "source_name",
    "objects",
    "actor",
    "source_class",
)
# What a `remove` row, which holds no definition, stores in the definition's columns, as
# the ClickHouse table's defaults.
_DEFAULTS = {
    "user_id": "-",
    "session_id": "-",
    "target_sha256": "",
    "target_version": 0,
    "source_name": "",
    "objects": "[]",
}
_PUT = (
    f"INSERT INTO {TABLE} ({', '.join(_COLUMNS)}) "
    f"VALUES ({', '.join(f'${i}' for i in range(1, len(_COLUMNS) + 1))}) "
    f"ON CONFLICT ({', '.join(KEY)}) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in _COLUMNS if c not in KEY)
)
_NEWEST = (
    "SELECT event, event_id, definition_id, at, target_sha256, target_version, source_name, "
    f"objects, actor FROM {TABLE} WHERE org = $1 AND namespace = $2 AND target_kind = $3 "
    "AND target_key = $4 AND agent = $5"
)
_ATTACHED = (
    "SELECT target_kind, target_key, agent, event, event_id, at, target_sha256, "
    f"target_version, source_name FROM {TABLE} "
    "WHERE org = $1 AND namespace = $2 AND event = 'define' "
    "ORDER BY target_kind, target_key, agent LIMIT $3"
)
_ATTACHED_COUNT = (
    f"SELECT count(*) FROM (SELECT 1 FROM {TABLE} "
    "WHERE org = $1 AND namespace = $2 AND event = 'define' LIMIT $3) AS attached"
)
_DROP = (
    f"DELETE FROM {TABLE} WHERE org = $1 AND namespace = $2 AND target_kind = $3 "
    "AND target_key = $4 AND agent = $5"
)
# Neither lock is waited for: a busy namespace answers 503 at once, as its lease did, so
# no request holds a pooled connection while it waits.
_TRY_LOCKS = (
    "SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0)) AND "
    "pg_try_advisory_xact_lock_shared(hashtextextended($2, 0))"
)


def set_lock_name(org: str, namespace: str) -> str:
    """The lock one set of the namespace holds to its commit."""
    return f"schema_checks.set/{org}/{namespace}"


def refuse_unstorable(row: Mapping[str, Any]) -> None:
    """ValidationError (422) when a text value of `row` is one Postgres cannot store."""
    for col, val in row.items():
        if pg.unstorable(val):
            raise ValidationError(
                f"{col} holds a NUL character or a lone surrogate, which Postgres cannot store"
            )


def storable(row: Mapping[str, Any]) -> bool:
    return not any(pg.unstorable(row.get(c)) for c in _COLUMNS)


def _key(org: str, namespace: str, target: tuple[str, str, str]) -> tuple[str, ...]:
    return (org, namespace, *target)


def _values(row: Mapping[str, Any]) -> tuple[Any, ...]:
    values = {c: row[c] if c in row else _DEFAULTS[c] for c in _COLUMNS}
    # A row's naive time is UTC; asyncpg would read it as the host's local time.
    values["at"] = as_aware_utc(values["at"])
    return tuple(values.values())


@asynccontextmanager
async def turn(org: str, namespace: str) -> AsyncIterator[Any]:
    """One transaction holding the namespace's set lock and the org's writer lock shared,
    committed when the block ends; 503 when another set of the namespace or an erasure of
    the org holds either."""
    async with pg.transaction() as conn:
        if not await conn.fetchval(
            _TRY_LOCKS, set_lock_name(org, namespace), writer_lease_name(org)
        ):
            raise OverloadedError(
                "schema checks of this namespace are being changed", retry_after_s=1
            )
        yield conn


async def newest(
    org: str, namespace: str, target: tuple[str, str, str], *, conn: Any = None
) -> dict[str, Any] | None:
    """The target's newest `define` or `remove` event, as the ClickHouse read answers it;
    None for a target no check was ever attached to."""
    key = _key(org, namespace, target)
    if pg.unstorable(key):
        return None
    row = await (conn.fetchrow(_NEWEST, *key) if conn is not None else pg.fetchrow(_NEWEST, *key))
    return None if row is None else dict(row)


async def attached(org: str, namespace: str, cap: int) -> list[dict[str, Any]]:
    """The newest definition of each target of the namespace whose newest event is a
    `define`, in (target_kind, target_key, agent) order, at most `cap`."""
    if pg.unstorable((org, namespace)):
        return []
    return [dict(r) for r in await pg.fetch(_ATTACHED, org, namespace, cap)]


async def attached_count(conn: Any, org: str, namespace: str, cap: int) -> int:
    """How many targets of the namespace have a check attached, counted up to `cap`."""
    return int(await conn.fetchval(_ATTACHED_COUNT, org, namespace, cap))


async def put(conn: Any, row: Mapping[str, Any]) -> None:
    """Make `row`, a `define` or a `remove` event, its target's newest."""
    await conn.execute(_PUT, *_values(row))


async def copy(conn: Any, rows: Sequence[Mapping[str, Any]], dropped: Sequence[Any]) -> int:
    """The boot's copy of one page: each row its target's newest so far, and no row for a
    target in `dropped` (each key `(org, namespace, target_kind, target_key, agent)`),
    whose newest event Postgres cannot store. The rows written."""
    if rows:
        await conn.executemany(_PUT, [_values(r) for r in rows])
    if dropped:
        await conn.executemany(_DROP, [tuple(k) for k in dropped])
    return len(rows)

"""The document sources' retirement queue under the Postgres authority:
loom.knowledge_source_retirements, one row per pending retirement of a removed source's
copies (`server/knowledge/store/source_retirements.py` branches here). A finished
retirement deletes its row, so every row is pending.

Rows come back in ClickHouse's shape, so `source_retirements.from_row` reads either store's:
the home as `namespace`, the source id under the queue's key prefix as `state_key`, the
entry's other fields as the JSON text of `detail`, and `org_cursor`. A read binding text
Postgres cannot store answers as for no row; a write refuses it with 422 before any
statement.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

from server.core import pg
from server.core.datetimes import as_aware_utc
from server.core.errors import ValidationError
from server.knowledge.store.pg_sources import org_cursor

if TYPE_CHECKING:
    from server.knowledge.store.source_retirements import Retirement

TABLE = "loom.knowledge_source_retirements"
# The columns an entry fills, `org_cursor` aside.
_COLUMNS = ("org", "home", "source_id", "namespace", "name", "kind", "reason", "queued_at")
_KEY = "org = $1 AND home = $2 AND source_id = $3"
_PUT = (
    f"INSERT INTO {TABLE} ({', '.join(_COLUMNS)}, org_cursor) "
    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) "
    "ON CONFLICT (org, home, source_id) DO UPDATE SET namespace = EXCLUDED.namespace, "
    "name = EXCLUDED.name, kind = EXCLUDED.kind, reason = EXCLUDED.reason, "
    "queued_at = EXCLUDED.queued_at"
)


def _texts(item: Retirement) -> dict[str, str]:
    return {c: getattr(item, c) for c in _COLUMNS if c != "queued_at"}


def _values(item: Retirement) -> list[Any]:
    """The statement's values for `item`: 422 for text Postgres cannot store, ValueError
    for a queue time that is no ISO time."""
    for col, value in _texts(item).items():
        if pg.unstorable(value):
            raise ValidationError(
                f"{col} holds a NUL character or a lone surrogate, which Postgres cannot store"
            )
    queued_at = as_aware_utc(datetime.fromisoformat(item.queued_at)) if item.queued_at else None
    return [*_texts(item).values(), queued_at, org_cursor(item.org)]


def storable(item: Retirement) -> bool:
    """Whether a row can hold `item`: its texts, and its queue time as a time."""
    try:
        _values(item)
    except (ValidationError, ValueError):
        return False
    return True


async def put(item: Retirement, *, conn: Any = None) -> None:
    """Queue `item`, over a pending entry of its key: on `conn`, inside its transaction,
    when given."""
    values = _values(item)
    if conn is None:
        await pg.execute(_PUT, *values)
    else:
        await conn.execute(_PUT, *values)


async def finish(item: Retirement) -> None:
    if pg.unstorable([item.org, item.home, item.source_id]):
        return
    await pg.execute(f"DELETE FROM {TABLE} WHERE {_KEY}", item.org, item.home, item.source_id)


async def pending(item: Retirement) -> bool:
    if pg.unstorable([item.org, item.home, item.source_id]):
        return False
    found = await pg.fetchval(
        f"SELECT 1 FROM {TABLE} WHERE {_KEY}", item.org, item.home, item.source_id
    )
    return found is not None


def _ch_row(record: Any) -> dict[str, Any]:
    queued_at = record["queued_at"]
    detail = {
        "namespace": record["namespace"],
        "name": record["name"],
        "source_id": record["source_id"],
        "kind": record["kind"],
        "reason": record["reason"],
        "queued_at": queued_at.isoformat() if queued_at else "",
    }
    return {
        "org": record["org"],
        "namespace": record["home"],
        "state_key": record["state_key"],
        "detail": json.dumps(detail, sort_keys=True),
        "org_cursor": record["org_cursor"],
    }


async def page(prefix: str, after: tuple[str, str], limit: int) -> list[dict[str, Any]]:
    """The entries past `after` (a state key and an org hash, the ClickHouse walk's
    position), in that walk's order: by source id, then by the org's hash."""
    key, org_hash = after
    if key.startswith(prefix):
        key = key.removeprefix(prefix)
    elif key > prefix:
        return []  # past every key of the queue
    else:
        key, org_hash = "", ""  # before every key of the queue
    if pg.unstorable([key, org_hash]):
        return []
    rows = await pg.fetch(
        f"SELECT org, home, source_id, namespace, name, kind, reason, queued_at, org_cursor, "
        f"$1 || source_id AS state_key FROM {TABLE} WHERE (source_id, org_cursor) > ($2, $3) "
        "ORDER BY source_id, org_cursor LIMIT $4",
        prefix,
        key,
        org_hash,
        limit,
    )
    return [_ch_row(r) for r in rows]


async def copy(conn: Any, found: Sequence[Retirement]) -> int:
    """Entries Postgres does not hold yet."""
    if not found:
        return 0
    columns = [list(c) for c in zip(*(_values(item) for item in found), strict=True)]
    types = ["text"] * 7 + ["timestamptz", "text"]
    unnest = ", ".join(f"${n}::{t}[]" for n, t in enumerate(types, start=1))
    inserted = await conn.fetch(
        f"INSERT INTO {TABLE} ({', '.join(_COLUMNS)}, org_cursor) SELECT * FROM unnest({unnest}) "
        "ON CONFLICT (org, home, source_id) DO NOTHING RETURNING 1",
        *columns,
    )
    return len(inserted)


__all__ = ["TABLE", "copy", "finish", "page", "pending", "put", "storable"]

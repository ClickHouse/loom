"""loom.publication_requests under the Postgres memory authority: one row per request,
updated in place as its state moves (`publication_requests` keeps the ClickHouse twin)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Final
from uuid import UUID

from server.core import pg
from server.core.datetimes import as_aware_utc
from server.core.set_ids import pg_int64
from server.memory.store.publication_requests import Request, request_of

_COLUMNS: Final = (
    "request_id, namespace, memory_id::text AS memory_id, label_set_id, content_sha256,"
    " target, requester, holders, state, opened_at, closed_at"
)
_INSERT: Final = """
INSERT INTO loom.publication_requests
    (org, request_id, namespace, memory_id, label_set_id, content_sha256, target, requester,
     holders, state, opened_at)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::text[], $10, $11)
ON CONFLICT (org, request_id) DO NOTHING
"""
_CLOSE: Final = """
UPDATE loom.publication_requests AS r SET state = c.state, closed_at = $4
FROM unnest($2::text[], $3::text[]) AS c(request_id, state)
WHERE r.org = $1 AND r.request_id = c.request_id AND r.state = 'open'
"""
_OF_ROW: Final = f"""
SELECT {_COLUMNS} FROM loom.publication_requests
WHERE org = $1 AND memory_id = $2
ORDER BY opened_at DESC, request_id
LIMIT $3
"""
_BY_ID: Final = f"""
SELECT {_COLUMNS} FROM loom.publication_requests WHERE org = $1 AND request_id = $2
"""
_DECLINED: Final = f"""
SELECT {_COLUMNS} FROM (
    SELECT DISTINCT ON (memory_id, target) *
    FROM loom.publication_requests
    WHERE org = $1 AND requester = ANY($2::text[])
    ORDER BY memory_id, target, opened_at DESC
) newest
WHERE state = 'declined'
ORDER BY closed_at DESC, request_id
LIMIT $3
"""


async def insert(org: str, r: Request) -> None:
    await pg.execute_in_transaction(
        _INSERT,
        org,
        r.request_id,
        r.namespace,
        UUID(r.memory_id),
        pg_int64(r.label_set_id),
        r.content_sha256,
        r.target,
        r.requester,
        list(r.holders),
        r.state,
        as_aware_utc(r.opened_at),
    )


async def close(org: str, states: Mapping[str, str], at: datetime) -> None:
    ids = sorted(states)
    await pg.execute_in_transaction(_CLOSE, org, ids, [states[i] for i in ids], as_aware_utc(at))


async def of_row(org: str, memory_id: str, cap: int) -> list[Request]:
    rows = await pg.fetch_rows(_OF_ROW, org, UUID(memory_id), cap)
    return [request_of(r) for r in rows]


async def by_id(org: str, request_id: str) -> Request | None:
    rows = await pg.fetch_rows(_BY_ID, org, request_id)
    return request_of(rows[0]) if rows else None


async def declined_for(org: str, spellings: Sequence[str], limit: int) -> list[Request]:
    rows = await pg.fetch_rows(_DECLINED, org, list(spellings), limit)
    return [request_of(r) for r in rows]

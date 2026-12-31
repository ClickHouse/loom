"""Each org's embedding route under the Postgres authority: `loom.org_embedding_endpoints`
is a Postgres table (`server.core.embedding_routes` branches on `pg.enabled()`), one row
per (org, role) replaced in place, copied once from the ClickHouse table of the same name
(`boot.COPY_ROUTES`)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from server.core import boot_copies, pg

COLUMNS = (
    "org",
    "role",
    "base_url",
    "key_enc",
    "fallback",
    "concurrency",
    "spaces",
    "generation",
    "last_error",
    "admitted_host",
    "admitted_private",
    "admitted_ranges",
    "held",
    "platform_by",
    "updated_by",
    "updated_at",
)
_SELECT = ", ".join(COLUMNS)
_UPSERT = (
    f"INSERT INTO loom.org_embedding_endpoints ({_SELECT}) VALUES "
    "($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16) "
    "ON CONFLICT (org, role) DO UPDATE SET " + ", ".join(f"{c} = EXCLUDED.{c}" for c in COLUMNS[2:])
)
_ROW = f"SELECT {_SELECT} FROM loom.org_embedding_endpoints WHERE org = $1 AND role = $2"
_ROUTES = (
    f"SELECT {_SELECT} FROM loom.org_embedding_endpoints "
    "WHERE base_url <> '' OR admitted_host <> ''"
)
# A row Postgres already holds stays. An address range list is carried as one JSON array.
_COPY = (
    f"INSERT INTO loom.org_embedding_endpoints ({_SELECT}) "
    "SELECT c1, c2, c3, c4, c5, c6, c7, c8, c9, c10, c11, "
    "ARRAY(SELECT json_array_elements_text(c12::json)), c13, c14, c15, c16 "
    "FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::boolean[], "
    "$6::integer[], $7::text[], $8::bigint[], $9::text[], $10::text[], $11::boolean[], "
    "$12::text[], $13::boolean[], $14::text[], $15::text[], $16::timestamptz[]) "
    "AS t(c1, c2, c3, c4, c5, c6, c7, c8, c9, c10, c11, c12, c13, c14, c15, c16) "
    "ON CONFLICT (org, role) DO NOTHING"
)
_TEXT = (
    "org",
    "role",
    "base_url",
    "key_enc",
    "spaces",
    "last_error",
    "admitted_host",
    "platform_by",
    "updated_by",
)


def _utc(at: datetime) -> datetime:
    """A naive time as UTC, as ClickHouse returns it and the handler builds it."""
    return at if at.tzinfo else at.replace(tzinfo=UTC)


async def write(row: dict[str, Any]) -> None:
    """Store one (org, role)'s row. Text Postgres cannot store is refused (422) before the
    statement."""
    pg.refuse_unstorable({k: row[k] for k in _TEXT})
    await pg.execute_in_transaction(
        _UPSERT,
        *(row[c] for c in COLUMNS[:4]),
        bool(row["fallback"]),
        int(row["concurrency"]),
        row["spaces"],
        int(row["generation"]),
        row["last_error"],
        row["admitted_host"],
        bool(row["admitted_private"]),
        list(row["admitted_ranges"]),
        bool(row["held"]),
        row["platform_by"],
        row["updated_by"],
        _utc(row["updated_at"]),
    )


async def row(org: str, role: str) -> dict[str, Any] | None:
    found = await pg.fetch_rows(_ROW, org, role)
    return found[0] if found else None


async def routes() -> list[dict[str, Any]]:
    return await pg.fetch_rows(_ROUTES)


async def copy_rows(conn: Any, found: list[dict[str, Any]]) -> int:
    """Insert a page of the upgrade's copy (`boot.COPY_ROUTES`). Free text Postgres cannot
    store is mended rather than the row left out (`boot_copies.storable_text`): a route left
    out would send a fallback-off org's text to the deployment's embedder."""
    if not found:
        return 0
    text = boot_copies.storable_text
    rows = [
        (
            text(str(r["org"])),
            text(str(r["role"])),
            text(str(r["base_url"])),
            str(r["key_enc"]),
            bool(r["fallback"]),
            int(r["concurrency"]),
            text(str(r["spaces"])),
            int(r["generation"]),
            text(str(r["last_error"])),
            text(str(r["admitted_host"])),
            bool(r["admitted_private"]),
            json.dumps([str(x) for x in r["admitted_ranges"] or ()]),
            bool(r["held"]),
            text(str(r["platform_by"])),
            text(str(r["updated_by"])),
            _utc(r["updated_at"]),
        )
        for r in found
    ]
    status = await conn.execute(_COPY, *(list(c) for c in zip(*rows, strict=True)))
    return int(status.split()[-1])

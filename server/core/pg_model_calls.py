"""The org model-call switch under the Postgres authority: `loom.org_model_calls` is a
Postgres table (`server.identity.store.model_calls`, `server.llm.customer` and
`server.memory.app.extraction_queue` branch on `pg.enabled()`). The upgrade's one-time step
copies the ClickHouse table of the same name into it, and that table stays as it was: no
Postgres-mode statement reads it again.

No generation guards the reads: each process reads the orgs switched off at its own
refresh interval, a few rows on a partial index, which a generation read would not make
cheaper.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from server.core import pg

_COLUMNS = "org, enabled, reason, updated_by, updated_at, locked, locked_by, version"
# A copied row's version is the floor of its next write, which takes Postgres's clock in
# nanoseconds, the unit of the ClickHouse versions.
_UPSERT = (
    f"INSERT INTO loom.org_model_calls AS m ({_COLUMNS}) "
    "VALUES ($1, $2, $3, $4, $5, $6, $7, (extract(epoch FROM clock_timestamp()) * 1e9)::bigint) "
    "ON CONFLICT (org) DO UPDATE SET enabled = EXCLUDED.enabled, reason = EXCLUDED.reason, "
    "updated_by = EXCLUDED.updated_by, updated_at = EXCLUDED.updated_at, "
    "locked = EXCLUDED.locked, locked_by = EXCLUDED.locked_by, "
    "version = GREATEST(m.version + 1, EXCLUDED.version)"
)
_ROW = (
    "SELECT enabled, reason, updated_by, updated_at, locked, locked_by "
    "FROM loom.org_model_calls WHERE org = $1"
)
_OFF = "SELECT org FROM loom.org_model_calls WHERE NOT enabled"
_LONG_OFF = (
    "SELECT org FROM loom.org_model_calls "
    "WHERE NOT enabled AND updated_at < now() - make_interval(days => $1)"
)
_COPY = (
    f"INSERT INTO loom.org_model_calls ({_COLUMNS}) "
    "SELECT * FROM unnest($1::text[], $2::boolean[], $3::text[], $4::text[], "
    "$5::timestamptz[], $6::boolean[], $7::text[], $8::bigint[]) "
    "ON CONFLICT (org) DO NOTHING"
)


def _utc(at: datetime) -> datetime:
    """A naive time as UTC, as ClickHouse returns it and the handler builds it."""
    return at if at.tzinfo else at.replace(tzinfo=UTC)


async def write(row: dict[str, Any]) -> None:
    """Store the org's setting; its version is Postgres's, not the row's. Text Postgres
    cannot store is refused (422) before the statement."""
    text = {k: row[k] for k in ("org", "reason", "updated_by", "locked_by")}
    pg.refuse_unstorable(text)
    await pg.execute(
        _UPSERT,
        text["org"],
        bool(row["enabled"]),
        text["reason"],
        text["updated_by"],
        _utc(row["updated_at"]),
        bool(row["locked"]),
        text["locked_by"],
    )


async def row(org: str) -> dict[str, Any] | None:
    """The org's setting, its time naive UTC as ClickHouse's; None when it was never set."""
    found = await pg.fetch_rows(_ROW, org)
    return found[0] if found else None


async def switched_off() -> list[str]:
    """Every org switched off."""
    return [str(r["org"]) for r in await pg.fetch(_OFF)]


async def long_off(days: int) -> list[str]:
    """The orgs switched off more than `days` ago, by Postgres's clock."""
    return [str(r["org"]) for r in await pg.fetch(_LONG_OFF, days)]


async def copy_rows(conn: Any, found: list[dict[str, Any]]) -> int:
    """Insert a page of the upgrade's copy (`model_calls.copy_step`), each org not stored
    yet. Free text Postgres cannot store loses its NUL characters rather than the row: a
    switch left out would let the org's model calls through."""
    if not found:
        return 0
    rows = [
        (
            str(r["org"]),
            bool(r["enabled"]),
            pg.storable_text(str(r["reason"])),
            pg.storable_text(str(r["updated_by"])),
            _utc(r["updated_at"]),
            bool(r["locked"]),
            pg.storable_text(str(r["locked_by"])),
            int(r["version"]),
        )
        for r in found
    ]
    status = await conn.execute(_COPY, *(list(c) for c in zip(*rows, strict=True)))
    return int(status.split()[-1])

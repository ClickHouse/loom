"""Each org's default retention under the Postgres authority: `loom.org_retention` is a
Postgres table (`server.identity.store.retention` and the retention passes branch on
`pg.enabled()`). The upgrade's one-time step copies the ClickHouse table of the same name
into it, and that table stays as it was: no Postgres-mode statement reads it again.

No ClickHouse mirror is kept. The cell-wide retention passes, the only statements that read
the defaults inside ClickHouse, bind the rows they need (`source`). No generation guards the
reads: the stamper caches its own, and the rest are point reads or leader passes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from server.core import ch_params, pg

# The ClickHouse type of each column a pass may bind (`source`).
TYPES = {
    "org": "String",
    "retention_days": "UInt16",
    "retention_changed_at": "DateTime64(3)",
    "retention_lowered_at": "DateTime64(3)",
    "retention_lengthened_at": "DateTime64(3)",
}
# `source`'s parameters, a number after each.
PARAM = "org_retention"

_COLUMNS = (
    "org, retention_days, retention_changed_at, retention_lowered_at, "
    "retention_lengthened_at, updated_by, updated_at, version"
)
# A copied row's version is the floor of its next write, which takes Postgres's clock in
# nanoseconds, the unit of the ClickHouse versions.
_UPSERT = (
    f"INSERT INTO loom.org_retention AS o ({_COLUMNS}) "
    "VALUES ($1, $2, $3, $4, $5, $6, $7, (extract(epoch FROM clock_timestamp()) * 1e9)::bigint) "
    "ON CONFLICT (org) DO UPDATE SET retention_days = EXCLUDED.retention_days, "
    "retention_changed_at = EXCLUDED.retention_changed_at, "
    "retention_lowered_at = EXCLUDED.retention_lowered_at, "
    "retention_lengthened_at = EXCLUDED.retention_lengthened_at, "
    "updated_by = EXCLUDED.updated_by, updated_at = EXCLUDED.updated_at, "
    "version = GREATEST(o.version + 1, EXCLUDED.version)"
)
_ROW = (
    "SELECT retention_days, retention_changed_at, retention_lowered_at, "
    "retention_lengthened_at, updated_by, updated_at FROM loom.org_retention WHERE org = $1"
)
_DAYS = "SELECT org, retention_days FROM loom.org_retention WHERE org = ANY($1::text[])"
_DEFAULTS = "SELECT org, retention_days FROM loom.org_retention WHERE retention_days > 0"
_PAGE = (
    "SELECT org, retention_days, retention_changed_at FROM loom.org_retention "
    "WHERE org >= $1 AND (retention_days <> 0 OR retention_changed_at > 'epoch')"
)
_COPY = (
    f"INSERT INTO loom.org_retention ({_COLUMNS}) "
    "SELECT * FROM unnest($1::text[], $2::integer[], $3::timestamptz[], $4::timestamptz[], "
    "$5::timestamptz[], $6::text[], $7::timestamptz[], $8::bigint[]) "
    "ON CONFLICT (org) DO NOTHING"
)


def _utc(at: datetime) -> datetime:
    """A naive time as UTC, as ClickHouse returns it and the handler builds it, to the
    millisecond its column keeps."""
    aware = at if at.tzinfo else at.replace(tzinfo=UTC)
    return aware.replace(microsecond=aware.microsecond // 1000 * 1000)


def _ch_time(at: datetime) -> str:
    """`at` as DateTime64(3) text: the driver binds a datetime to the second."""
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


async def write(row: Mapping[str, Any]) -> None:
    """Store the org's default; its version is Postgres's, not the row's. Text Postgres
    cannot store is refused (422) before the statement."""
    text = {k: str(row[k]) for k in ("org", "updated_by")}
    pg.refuse_unstorable(text)
    await pg.execute(
        _UPSERT,
        text["org"],
        int(row["retention_days"]),
        _utc(row["retention_changed_at"]),
        _utc(row["retention_lowered_at"]),
        _utc(row["retention_lengthened_at"]),
        text["updated_by"],
        _utc(row["updated_at"]),
    )


async def row(org: str) -> dict[str, Any] | None:
    """The org's default row, its times naive UTC as ClickHouse's; None when never set."""
    found = await pg.fetch_rows(_ROW, org)
    return found[0] if found else None


async def days(orgs: Sequence[str]) -> dict[str, int]:
    """The default retention_days of each of `orgs` that set one."""
    stored = [o for o in orgs if not pg.unstorable(o)]  # the table holds no such name
    return {str(r["org"]): int(r["retention_days"]) for r in await pg.fetch(_DAYS, stored)}


async def defaults() -> dict[str, int]:
    """Each org's default retention above 0."""
    return {str(r["org"]): int(r["retention_days"]) for r in await pg.fetch(_DEFAULTS)}


async def page(lo: str, hi: tuple[str, str] | None, limit: int) -> list[dict[str, Any]]:
    """The defaults with a value or a change from org `lo` on and, with `hi`, whose
    (org, '') is below it, in org order: a page of the backfill's walk."""
    sql, args = _PAGE, [lo]
    if hi is not None:
        sql += " AND (org, ''::text) < ($2, $3)"
        args += hi
    return await pg.fetch_rows(f"{sql} ORDER BY org LIMIT ${len(args) + 1}", *args, limit)


async def source(params: dict[str, Any], columns: Sequence[str], where: str) -> str:
    """What a ClickHouse statement reads in place of `loom.org_retention FINAL`: `columns`
    of the rows matching `where` (a predicate on the table's columns, no arguments), bound
    in `params` as `PARAM` and a number, a parameter per form field's worth, since
    ClickHouse refuses a field past 128 KiB. With no row, one empty parameter."""
    names = ", ".join(columns)
    rows = await pg.fetch(f"SELECT {names} FROM loom.org_retention WHERE {where} ORDER BY org")
    values = [
        tuple(_ch_time(r[c]) if isinstance(r[c], datetime) else r[c] for c in columns) for r in rows
    ]
    types = ", ".join(TYPES[c] for c in columns)
    picks = ", ".join(f"tupleElement(p, {i}) AS {c}" for i, c in enumerate(columns, 1))
    parts = []
    for n, some in enumerate(list(ch_params.chunks(values)) or [[]]):
        key = f"{PARAM}{n}"
        params[key] = some
        parts.append(
            f"SELECT {picks} FROM (SELECT arrayJoin({{{key}:Array(Tuple({types}))}}) AS p)"
        )
    return "(" + " UNION ALL ".join(parts) + ")"


async def copy_rows(conn: Any, found: Sequence[Mapping[str, Any]]) -> int:
    """Insert a page of the upgrade's copy (`retention.copy_step`), each org not stored
    yet. Who set a default loses its NUL characters rather than the row: a default left out
    would let the org's rows follow the table's retention."""
    if not found:
        return 0
    rows = [
        (
            str(r["org"]),
            int(r["retention_days"]),
            _utc(r["retention_changed_at"]),
            _utc(r["retention_lowered_at"]),
            _utc(r["retention_lengthened_at"]),
            pg.storable_text(str(r["updated_by"])),
            _utc(r["updated_at"]),
            int(r["version"]),
        )
        for r in found
    ]
    status = await conn.execute(_COPY, *(list(c) for c in zip(*rows, strict=True)))
    return int(status.split()[-1])

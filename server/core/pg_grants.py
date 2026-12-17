"""Namespace grants under the Postgres authority: `loom.namespace_grants` is a Postgres
head. The first boot of this build copies the ClickHouse table of the same name into it and
then empties that table, which no Postgres-mode statement reads again (rolling-upgrades rule
375 in docs/architecture/rolling-upgrades.md).

Every write is one `grant_cache.writing` transaction: the rows, each versioned by Postgres
under its row lock above the row it replaces, then the org's `grants` generation and its
policy, so every process drops the grant maps the write made stale and a memory write
admitted under the old grants starts over. A row is written whole, as an insert replaces it
in ClickHouse: a column it leaves out takes the table's default.

The SQL fragments of `server.core.grant_sql` read the same here but for the ones spelled
below (`RANK`, `rank_sql`): `LIVE_GRANT` is plain SQL. ClickHouse-only deployments never
send these statements: each caller branches on `pg.enabled()`.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from server.core import grant_cache, mode_steps, pg
from server.core.errors import ValidationError, caller_text
from server.core.logging_config import log_value

log = logging.getLogger(__name__)

TABLE = "loom.namespace_grants"

# Every column of the ClickHouse table, in its order, with its ClickHouse type. The Postgres
# table has the same columns (tests/unit/test_pg_grants.py checks both).
COLUMNS: tuple[tuple[str, str], ...] = (
    ("org", "LowCardinality(String)"),
    ("namespace", "LowCardinality(String)"),
    ("subject", "String"),
    ("role", "LowCardinality(String)"),
    ("granted_at", "DateTime"),
    ("granted_by", "String"),
    ("revoked_at", "Nullable(DateTime)"),
    ("version", "UInt64"),
    ("status", "LowCardinality(String)"),
    ("pending_role", "LowCardinality(Nullable(String))"),
    ("pending_since", "Nullable(DateTime)"),
)
NAMES = tuple(c for c, _ in COLUMNS)
# The columns a writer sets: Postgres sets `version`.
_WRITTEN = tuple(c for c in NAMES if c != "version")
_TIMES = frozenset({"granted_at", "revoked_at", "pending_since"})
_KEY = ("org", "namespace", "subject")
# What a writer leaves out takes the ClickHouse table's default.
_DEFAULTS: dict[str, Any] = {
    "role": "",
    "granted_by": "",
    "revoked_at": None,
    "status": "active",
    "pending_role": None,
    "pending_since": None,
}
_VERSION_MAX = 2**63 - 1
# Nanoseconds since the epoch on the Postgres clock, as the writers' `time.time_ns()`.
_NOW_NS = "(extract(epoch FROM clock_timestamp()) * 1000000000)::bigint"


def rank_sql(column: str) -> str:
    """`grant_sql.grant_rank_sql` in Postgres: the highest grant role in `column` first."""
    return f"CASE {column} WHEN 'admin' THEN 3 WHEN 'writer' THEN 2 WHEN 'viewer' THEN 1 ELSE 0 END"


RANK = rank_sql("role")


def head_values(row: Mapping[str, Any]) -> dict[str, Any]:
    """A grant row as a writer builds it for ClickHouse, as the head's values: every column
    but `version`, a left-out one at its default, times aware UTC in whole seconds. A column
    the table lacks or text Postgres cannot store is refused (ValidationError), before
    anything is written."""
    out: dict[str, Any] = {**_DEFAULTS, "granted_at": datetime.now(UTC)}
    for column, value in row.items():
        if column not in NAMES:
            raise ValidationError(f"loom.namespace_grants has no column {column!r}")
        if pg.unstorable(value):
            raise ValidationError(
                f"{column} holds a NUL character or a lone surrogate, which Postgres cannot store"
            )
        if column != "version":
            out[column] = value
    for column in _TIMES:
        out[column] = _time(column, out[column])
    for column in ("role", "granted_by", "status"):
        out[column] = str(out[column] or _DEFAULTS[column])
    if not all(out.get(c) for c in _KEY):
        raise ValidationError("a grant row names its org, namespace and subject")
    return {c: out[c] for c in _WRITTEN}


def _time(column: str, value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        raise ValidationError(f"{column} is not a time")
    return utc(value)


def utc(value: datetime) -> datetime:
    """A time as the head compares it: aware UTC, in whole seconds (a naive one is UTC)."""
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return aware.astimezone(UTC).replace(microsecond=0)


def as_row(record: Mapping[str, Any]) -> dict[str, Any]:
    """A head row as a ClickHouse read returns it: times naive UTC."""
    out = dict(record)
    for column, value in out.items():
        if isinstance(value, datetime):
            out[column] = value.astimezone(UTC).replace(tzinfo=None)
    return out


# -- reads --------------------------------------------------------------------------------


async def rows(sql: str, *args: Any) -> list[dict[str, Any]]:
    """The rows of `sql`, a statement on the head, as a ClickHouse read returns them. Each
    caller's predicate matches rows on its arguments, so an argument holding text Postgres
    cannot store, which no row holds (`head_values`), matches none."""
    if pg.unstorable(args):
        return []
    return [as_row(r) for r in await pg.fetch(sql, *args)]


async def exists(where: str, *args: Any) -> bool:
    """Whether a head row matches `where` (its arguments `$1`...), as `rows` reads it."""
    if pg.unstorable(args):
        return False
    sql = f"SELECT EXISTS (SELECT 1 FROM loom.namespace_grants WHERE {where})"
    return bool(await pg.fetchval(sql, *args))


async def count(where: str, *args: Any) -> int:
    """How many head rows match `where`, as `rows` reads it."""
    if pg.unstorable(args):
        return 0
    sql = f"SELECT count(*) FROM loom.namespace_grants WHERE {where}"
    return int(await pg.fetchval(sql, *args))


async def granted_namespaces(org: str, subjects: Sequence[str], where: str = "true") -> list[str]:
    """The namespaces of `org` where one of `subjects`, in any case, holds a row matching
    `where` (a predicate with no arguments of its own), in name order. Both sides fold
    ASCII letters alone, as ClickHouse's lower() does."""
    found = await rows(
        "SELECT DISTINCT namespace FROM loom.namespace_grants WHERE org = $1"
        ' AND lower(subject) = ANY(SELECT lower(s COLLATE "C") FROM unnest($2::text[]) AS s)'
        f" AND ({where}) ORDER BY namespace",
        org,
        list(subjects),
    )
    return [str(r["namespace"]) for r in found]


# -- writes -------------------------------------------------------------------------------

_VALUES = ", ".join(f"${i}" for i in range(1, len(_WRITTEN) + 1))
_UPSERT = (
    f"INSERT INTO loom.namespace_grants AS g ({', '.join(_WRITTEN)}, version) "
    f"VALUES ({_VALUES}, {_NOW_NS}) "
    "ON CONFLICT (org, namespace, subject) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in _WRITTEN if c not in _KEY)
    + ", version = GREATEST(g.version + 1, EXCLUDED.version)"
)


async def put(w: grant_cache.Writing, rows: Sequence[Mapping[str, Any]]) -> None:
    """Write `rows` whole in the `writing` transaction `w`, in key order (the lock order),
    each recording its change: the last write of a row under its lock wins."""
    heads = sorted((head_values(r) for r in rows), key=lambda h: tuple(h[c] for c in _KEY))
    for head in heads:
        await w.conn.execute(_UPSERT, *head.values())
    for org in sorted({h["org"] for h in heads}):
        w.changing(org, [h["subject"] for h in heads if h["org"] == org])


async def write(rows: Sequence[Mapping[str, Any]]) -> None:
    """Write grant rows whole, in one transaction that moves each org's grants generation."""
    if not rows:
        return
    async with grant_cache.writing() as w:
        await put(w, rows)


async def delete_subject(org: str, subject: str) -> int:
    """Delete every row naming `subject` in `org` (a user erasure, once their grants are
    revoked); how many."""
    if pg.unstorable((org, subject)):
        return 0
    async with grant_cache.writing() as w:
        gone = await w.conn.fetch(
            "DELETE FROM loom.namespace_grants WHERE org = $1 AND subject = $2 RETURNING namespace",
            org,
            subject,
        )
        if gone:
            w.changing(org, [subject])
    return len(gone)


# -- the boot's copy ----------------------------------------------------------------------

_COPY_PAGE = 1000  # not a setting: rows a page of the copy reads and inserts
EMPTY_CLICKHOUSE = "TRUNCATE TABLE loom.namespace_grants SYNC SETTINGS max_table_size_to_drop = 0"


def copy_step(ch: Any) -> mode_steps.Step:
    """The one-time step that copies ClickHouse's grant rows into the head, revoked and
    pending ones too, a page at a time in key order (`server.core.mode_steps`), at the
    first boot of this build, and then empties the ClickHouse table: nothing reads it under
    Postgres, and a row left there would keep a user an erasure took off the head. A row
    already copied is left as it is."""

    async def page(after: Any) -> mode_steps.Page:
        # The cursor holds the key as JSON text, escaped: a jsonb value holds no NUL, and
        # the subject of a row the copy skips may.
        org, namespace, subject = json.loads(after) if after else ("", "", "")
        found = await ch.query_all(
            "SELECT * FROM loom.namespace_grants FINAL "
            "WHERE (org, namespace, subject) > ({org:String}, {ns:String}, {sub:String}) "
            "ORDER BY org, namespace, subject LIMIT {n:UInt32}",
            params={"org": org, "ns": namespace, "sub": subject, "n": _COPY_PAGE},
        )
        if not found:
            return mode_steps.Page(None, None)
        last = json.dumps([str(found[-1][c]) for c in _KEY])

        async def insert(conn: Any) -> int:
            return await _copy_page(conn, found)

        return mode_steps.Page(insert, last)

    async def clear() -> None:
        await empty_clickhouse(ch)

    return mode_steps.Step(page, clear)


async def empty_clickhouse(ch: Any) -> None:
    """Empty the ClickHouse table, whose rows the head holds: after the copy, and after a
    restore of ClickHouse brings rows back."""
    await ch.execute(EMPTY_CLICKHOUSE)


async def _copy_page(conn: Any, found: list[dict[str, Any]]) -> int:
    copied = 0
    for source in found:
        where = "/".join(str(source[c]) for c in _KEY)
        if pg.unstorable([source[c] for c in _KEY]):
            # The access it gave is lost: closed.
            log.warning("the grant copy skips %s: Postgres cannot store its key", log_value(where))
            continue
        version = int(source.get("version") or 0)
        if version > _VERSION_MAX:
            raise ValidationError(
                f"loom.namespace_grants {where}: version {version} is past what Postgres stores"
            )
        clean = {c: source.get(c) for c in _WRITTEN}
        if pg.unstorable(clean["granted_by"]):
            clean["granted_by"] = ""
            log.warning("the grant copy stored %s with no issuer", log_value(where))
        try:
            head = head_values(clean)
        except ValidationError as e:
            raise ValidationError(f"loom.namespace_grants {where}: {caller_text(e)}") from e
        got = await conn.fetchval(
            f"INSERT INTO loom.namespace_grants ({', '.join(_WRITTEN)}, version) "
            f"VALUES ({_VALUES}, ${len(_WRITTEN) + 1}) "
            "ON CONFLICT (org, namespace, subject) DO NOTHING RETURNING subject",
            *head.values(),
            version,
        )
        copied += got is not None
    return copied

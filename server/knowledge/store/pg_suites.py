"""The Postgres statements of a namespace's regression suites under the Postgres
authority: `loom.suite_revisions`, `loom.suite_result_sets` and `loom.suite_drafts`, the
copy's marker `loom.suites_backfill` (schemas/pg_migrations/028_suites.sql).

Every suite read and write is Postgres's alone. A write runs one transaction holding the
namespace's lock (`writing`), which an erasure and the build before this one take too
(docs/architecture/rolling-upgrades.md, "The regression suites in Postgres"). At boot
this build copies the suite rows a ClickHouse-only build left
(`server/knowledge/app/suites_boot.py`): `copy`, `marker` and `close_boot`."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg

from server.core import pg
from server.core.errors import OverloadedError
from server.knowledge.domain.suites import MAX_SUITES

# How long a suite write waits for its namespace's lock before it answers 503.
SUITES_LOCK_WAIT_MS = 2000  # not a setting: a request's wait, as a busy claim's
# Every statement of a suite write's transaction has this server bound, and the client
# waits a second past it.
_STATEMENT_MS = SUITES_LOCK_WAIT_MS + 1000
_CLIENT_S = _STATEMENT_MS / 1000 + 1
# How far before the marker the copy at boot starts: past the longest an insert of a
# ClickHouse-only build lands after its send, and the hosts' clock skew, since those
# rows carry their writer's clock.
BACKFILL_MARGIN_S = 3600  # not a setting: the build before this one reads it too


async def _fetch(conn: Any | None, sql: str, *args: Any) -> list[Any]:
    """On `conn` (a write's transaction) with its client bound, else on the pool."""
    if conn is None:
        return await pg.fetch(sql, *args)
    return list(await conn.fetch(sql, *args, timeout=_CLIENT_S))


def edge_of(copied_through: datetime) -> datetime:
    """`copied_through` less the margin, cut to the millisecond: the rows carry
    millisecond stamps and ClickHouse keeps a `DateTime64(3)` parameter's milliseconds
    alone, so both stores compare against the same instant."""
    at = copied_through - timedelta(seconds=BACKFILL_MARGIN_S)
    return at.replace(microsecond=at.microsecond // 1000 * 1000)


# --- revisions ------------------------------------------------------------------------


def _heads_sql(columns: Sequence[str], *, one_suite: bool, at_revision: bool) -> str:
    """Each suite's highest revision, with `columns` of that row, and the newest at or
    below it that states a requirement (`required_revision`, 0 for none, and
    `required`). The suites are found by a skip over the key, and each head
    by one index probe: no read covers every revision of a suite."""
    picked = ", ".join(f"r.{c}" for c in columns)
    taken = ", ".join(f"h.{c}" for c in columns)
    scope = "r.org = $1 AND r.namespace = $2 AND r.suite = n.suite"
    if one_suite:
        names = "names(suite) AS (SELECT $3::text)"
    else:
        names = (
            "RECURSIVE names(suite) AS ((SELECT suite FROM loom.suite_revisions "
            "WHERE org = $1 AND namespace = $2 ORDER BY suite LIMIT 1) UNION ALL "
            "SELECT (SELECT r.suite FROM loom.suite_revisions r WHERE r.org = $1 "
            "AND r.namespace = $2 AND r.suite > n.suite ORDER BY r.suite LIMIT 1) "
            "FROM names n WHERE n.suite IS NOT NULL)"
        )
    upto = " AND r.revision <= $4" if at_revision else ""
    return (
        f"WITH {names} "
        f"SELECT h.suite, h.revision, {taken}, coalesce(q.revision, 0) AS required_revision, "
        "coalesce(q.required, 0) AS required FROM names n "
        f"CROSS JOIN LATERAL (SELECT r.suite, r.revision, {picked} FROM loom.suite_revisions r "
        f"WHERE {scope}{upto} ORDER BY r.revision DESC LIMIT 1) h "
        "LEFT JOIN LATERAL (SELECT r.revision, r.required FROM loom.suite_revisions r "
        f"WHERE {scope} AND r.revision <= h.revision AND r.required >= 0 "
        "ORDER BY r.revision DESC LIMIT 1) q ON true "
        f"ORDER BY h.suite LIMIT {MAX_SUITES}"
    )


async def heads(
    org: str,
    namespace: str,
    columns: Sequence[str],
    *,
    suite: str = "",
    revision: int = 0,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    """The head of every suite of the namespace, or of `suite` alone, at or below
    `revision` when one is named, with `columns`."""
    args: list[Any] = [org, namespace]
    if suite:
        args.append(suite)
        if revision:
            args.append(revision)
    sql = _heads_sql(columns, one_suite=bool(suite), at_revision=bool(suite and revision))
    return [dict(r) for r in await _fetch(conn, sql, *args)]


# --- result sets ----------------------------------------------------------------------

# The deciding set's order among one group's, as `suite_results._DECIDES`.
_DECIDES = "recorded_at DESC, ('fail' = ANY(candidate)) DESC, ('unavailable' = ANY(candidate)) DESC"


async def newest_counts(
    org: str,
    namespace: str,
    keys: list[str],
    lim: int,
    *,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    """Per group of `keys`' sets (memory key, suite, content hash, revision): how many
    sets it holds and its deciding set's outcomes and `recorded_at` (`newest_at`), at
    most `lim` groups."""
    sql = (
        "SELECT memory_key, suite, content_sha256, suite_revision, sets, candidate, "
        "recorded_at AS newest_at FROM (SELECT DISTINCT ON "
        "(memory_key, suite, content_sha256, suite_revision) memory_key, suite, "
        "content_sha256, suite_revision, count(*) OVER w AS sets, candidate, recorded_at "
        "FROM loom.suite_result_sets r WHERE r.org = $1 AND r.namespace = $2 "
        "AND r.memory_key = ANY($3::text[]) "
        "WINDOW w AS (PARTITION BY memory_key, suite, content_sha256, suite_revision) "
        f"ORDER BY memory_key, suite, content_sha256, suite_revision, {_DECIDES}) g LIMIT $4"
    )
    rows = await _fetch(conn, sql, org, namespace, keys, lim)
    return [_with_counts(dict(r)) for r in rows]


async def sets_for(
    org: str,
    namespace: str,
    memory_key: str,
    suite: str,
    content_sha256: str,
    revision: int,
    *,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    """The groups of one key's sets under one suite as `suite_results.sets_for` reads
    them: the asked group first, then at most one other."""
    sql = (
        "SELECT * FROM (SELECT DISTINCT ON (content_sha256, suite_revision) content_sha256, "
        "suite_revision, count(*) OVER w AS sets, "
        "count(*) FILTER (WHERE 'fail' = ANY(candidate)) OVER w AS failed_sets, "
        "case_ids, candidate, baseline, config, runner, recorded_at "
        "FROM loom.suite_result_sets r WHERE r.org = $1 AND r.namespace = $2 "
        "AND r.memory_key = $3 AND r.suite = $4 "
        "WINDOW w AS (PARTITION BY content_sha256, suite_revision) "
        f"ORDER BY content_sha256, suite_revision, {_DECIDES}) g "
        "ORDER BY (content_sha256 = $5 AND suite_revision = $6) DESC LIMIT 2"
    )
    args = (org, namespace, memory_key, suite, content_sha256, revision)
    return [_with_counts(dict(r), "candidate") for r in await _fetch(conn, sql, *args)]


def _with_counts(row: dict[str, Any], keep: str = "") -> dict[str, Any]:
    """`row` with its deciding set's cases by outcome; its `candidate` kept by `keep`."""
    candidate = list(row["candidate"]) if keep else list(row.pop("candidate"))
    for outcome, name in (("pass", "passed"), ("fail", "failed"), ("unavailable", "unavailable")):
        row[name] = candidate.count(outcome)
    return row


# --- drafts ---------------------------------------------------------------------------


def _pending_sql(*, one_suite: bool, narrowed: bool, columns: str) -> str:
    """The drafts that no row dismisses and no revision of their suite holds. `$3` the
    suite, `$4` the ids asked."""
    where = "d.org = $1 AND d.namespace = $2"
    if one_suite:
        where += " AND d.suite = $3"
    if narrowed:
        where += " AND d.case_id = ANY($4::text[])"
    return (
        f"SELECT d.suite, d.case_id{columns} FROM loom.suite_drafts d WHERE {where} "
        "AND d.content <> '' AND NOT EXISTS ("
        "SELECT 1 FROM loom.suite_drafts x WHERE x.org = $1 AND x.namespace = $2 "
        "AND x.suite = d.suite AND x.case_id = d.case_id AND x.content = '') "
        "AND NOT EXISTS (SELECT 1 FROM loom.suite_revisions r "
        "WHERE r.case_ids @> ARRAY[d.case_id::text] "
        "AND r.org = $1 AND r.namespace = $2 AND r.suite = d.suite)"
    )


async def pending(
    org: str,
    namespace: str,
    suite: str,
    lim: int,
    case_ids: Sequence[str] | None = None,
    *,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    """The suite's pending drafts, or those of them `case_ids` names, oldest first, at
    most `lim`: each with its case as stored, who filed it and when."""
    sql = _pending_sql(
        one_suite=True,
        narrowed=case_ids is not None,
        columns=", d.content, d.drafted_by, d.drafted_at",
    )
    args: list[Any] = [org, namespace, suite]
    if case_ids is not None:
        args.append(list(case_ids))
    rows = await _fetch(conn, f"{sql} ORDER BY d.drafted_at, d.case_id LIMIT {int(lim)}", *args)
    return [dict(r) for r in rows]


async def pending_counts(
    org: str, namespace: str, suite: str, *, conn: Any | None = None
) -> dict[str, int]:
    """How many drafts of each suite (or `suite` alone) are pending."""
    inner = _pending_sql(one_suite=bool(suite), narrowed=False, columns="")
    sql = f"SELECT suite, count(*) AS pending FROM ({inner}) p GROUP BY suite"
    rows = await _fetch(conn, sql, org, namespace, *([suite] if suite else []))
    return {str(r["suite"]): int(r["pending"]) for r in rows}


# --- writes ---------------------------------------------------------------------------


@asynccontextmanager
async def writing(org: str, namespace: str, *, exclusive: bool) -> AsyncIterator[Any]:
    """One transaction on a short dedicated session holding the namespace's lock
    (`pg.lock_suites`), waited for `SUITES_LOCK_WAIT_MS` (503 past it), committed when the
    block ends and rolled back by closing the session when it raises. Every statement
    has a server bound and a client one past it."""
    async with pg.dedicated(session_class="short") as conn:
        try:
            await conn.execute("BEGIN", timeout=_CLIENT_S)
            await conn.execute(
                "SELECT set_config('lock_timeout', $1, true), "
                "set_config('statement_timeout', $2, true)",
                f"{SUITES_LOCK_WAIT_MS}ms",
                f"{_STATEMENT_MS}ms",
                timeout=_CLIENT_S,
            )
            await pg.lock_suites(conn, org, [namespace], exclusive=exclusive, client_s=_CLIENT_S)
        except asyncpg.LockNotAvailableError:
            raise OverloadedError(
                f"another write to the regression suites of {namespace!r} is being saved; "
                "retry shortly"
            ) from None
        except Exception as e:
            if pg.is_outage(e):
                raise pg.PostgresUnavailableError("Postgres did not answer") from e
            raise
        yield conn
        await conn.execute("COMMIT", timeout=_CLIENT_S)


REVISION_COLUMNS = (
    "org",
    "namespace",
    "suite",
    "revision",
    "memory_keys",
    "memory_key_prefixes",
    "case_ids",
    "case_kinds",
    "cases",
    "required",
    "written_by",
    "written_at",
)
RESULT_COLUMNS = (
    "org",
    "namespace",
    "suite",
    "memory_key",
    "content_sha256",
    "suite_revision",
    "case_ids",
    "candidate",
    "baseline",
    "config",
    "runner",
    "recorded_at",
)
DRAFT_COLUMNS = ("org", "namespace", "suite", "case_id", "content", "drafted_by", "drafted_at")
TABLES = {
    "loom.suite_revisions": REVISION_COLUMNS,
    "loom.suite_result_sets": RESULT_COLUMNS,
    "loom.suite_drafts": DRAFT_COLUMNS,
}


def _stored(value: Any) -> Any:
    """A ClickHouse row's value as Postgres stores it: a naive time is UTC."""
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    if isinstance(value, tuple):
        return list(value)
    return value


def _insert_sql(table: str) -> str:
    columns = (*TABLES[table], "id", "copied")
    marks = ", ".join(f"${i}" for i in range(1, len(columns) + 1))
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({marks})"


def _values(table: str, row: dict[str, Any], *, copied: bool) -> list[Any]:
    return [*(_stored(row[c]) for c in TABLES[table]), uuid.UUID(str(row["id"])), copied]


async def insert(conn: Any, table: str, rows: Sequence[dict[str, Any]]) -> None:
    """Insert a write's `rows`, each with its `id`, into `table`, each statement bounded."""
    sql = _insert_sql(table)
    for row in rows:
        await conn.execute(sql, *_values(table, row, copied=False), timeout=_CLIENT_S)


async def copy(conn: Any, table: str, org: str, namespace: str, rows: list[dict[str, Any]]) -> int:
    """Insert into `table` the copies of one namespace's `rows` (one page of the
    copy at boot, each with its derived `id`), marked `copied`, skipping the ids the
    namespace already holds. How many were new."""
    if not rows:
        return 0
    values = [_values(table, row, copied=True) for row in rows]
    held = await conn.fetch(
        f"SELECT id FROM {table} WHERE org = $1 AND namespace = $2 AND id = ANY($3::uuid[])",
        org,
        namespace,
        [v[-2] for v in values],
    )
    stored = {r["id"] for r in held}
    fresh = [v for v in values if v[-2] not in stored]
    if fresh:
        await conn.executemany(_insert_sql(table) + " ON CONFLICT DO NOTHING", fresh)
    return len(fresh)


async def next_namespace(after: tuple[str, str]) -> tuple[str, str] | None:
    """The first `(org, namespace)` past `after` that holds a suite row, in key order;
    None past the last. Each table answers with one step of its primary key."""
    steps = " UNION ALL ".join(
        f"(SELECT org, namespace FROM {t} WHERE (org, namespace) > ($1, $2) "
        "ORDER BY org, namespace LIMIT 1)"
        for t in TABLES
    )
    rows = await pg.fetch(
        f"SELECT org, namespace FROM ({steps}) n ORDER BY org, namespace LIMIT 1", *after
    )
    return (str(rows[0]["org"]), str(rows[0]["namespace"])) if rows else None


async def stored_ids(conn: Any, table: str, org: str, namespace: str) -> set[str]:
    """Every id `table` holds in the namespace."""
    rows = await conn.fetch(
        f"SELECT id::text AS id FROM {table} WHERE org = $1 AND namespace = $2", org, namespace
    )
    return {str(r["id"]) for r in rows}


async def delete_ids(conn: Any, table: str, org: str, namespace: str, ids: list[str]) -> int:
    """Delete the namespace's rows of `table` with these ids; how many."""
    status = await conn.execute(
        f"DELETE FROM {table} WHERE org = $1 AND namespace = $2 AND id = ANY($3::uuid[])",
        org,
        namespace,
        ids,
    )
    return int(status.split()[-1])


# --- the copy at boot -------------------------------------------------------------------


async def marker(conn: Any) -> tuple[datetime | None, datetime | None]:
    """The copy's `copied_through` and `pg_only_since`, None while unset."""
    row = await conn.fetchrow("SELECT copied_through, pg_only_since FROM loom.suites_backfill")
    return (None, None) if row is None else (row["copied_through"], row["pg_only_since"])


async def close_boot(conn: Any, started: datetime) -> None:
    """Every ClickHouse-only row is copied up to `started`: the marker moves there, never
    lower, and `pg_only_since` is set to now unless a boot set it before."""
    await conn.execute(
        "INSERT INTO loom.suites_backfill (id, copied_through, pg_only_since) "
        "VALUES (true, $1, clock_timestamp()) ON CONFLICT (id) DO UPDATE SET "
        "copied_through = greatest(loom.suites_backfill.copied_through, $1), "
        "pg_only_since = coalesce(loom.suites_backfill.pg_only_since, clock_timestamp())",
        started,
    )

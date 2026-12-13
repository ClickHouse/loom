"""The Postgres statements of a namespace's regression suites under the Postgres
authority: `loom.suite_revisions`, `loom.suite_result_sets` and `loom.suite_drafts`, the
backfill's marker `loom.suites_backfill` and the send rows `loom.suite_sends`
(schemas/pg_migrations/037_suites.sql).

While builds that write ClickHouse alone may serve, every suite write commits to both
stores in one transaction holding the namespace's lock (`writing`), and every read takes
from here every row but the copies stamped at or after the backfill's boundary
(`boundary`), and from ClickHouse the rows of those builds stamped at or after it. The
two sides share no row, so `server/knowledge/app/suite_stores.py` adds them up without
deduplicating. Every read takes its boundary as `$3`: None before the first backfill
pass, when no copy is read here."""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import asyncpg

from server.core import pg, rmt_carry
from server.core.datetimes import to_whole_ms
from server.core.errors import OverloadedError
from server.knowledge.domain.suites import MAX_SUITES, PG_TABLES
from server.settings import settings

# How long a suite write waits for its namespace's lock before it answers 503.
SUITES_LOCK_WAIT_MS = 2000  # not a setting: a request's wait, as a busy claim's
# Every statement of a suite write's transaction has this server bound, and the client
# waits a second past it.
_STATEMENT_MS = SUITES_LOCK_WAIT_MS + 1000
_CLIENT_S = _STATEMENT_MS / 1000 + 1
# How far before the backfill's last pass its boundary lies: past the longest an insert
# of a ClickHouse-only build lands after its send, and the hosts' clock skew, since those
# rows carry their writer's clock.
BACKFILL_MARGIN_S = 3600  # not a setting: a booting build reads it too
# A write sends its ClickHouse insert at most this long after it read the clock for its
# send row, so the insert lands before the row's `until`.
SEND_START_S = 10.0  # not a setting: a bound in the send row's deadline


def _visible(alias: str, stamp: str) -> str:
    """The rows of `alias` this side reads: all but the copies at or after `$3`."""
    return f"NOT ({alias}.copied AND ($3::timestamptz IS NULL OR {alias}.{stamp} >= $3))"


async def _fetch(conn: Any | None, sql: str, *args: Any) -> list[Any]:
    """On `conn` (a write's transaction) with its client bound, else on the pool."""
    if conn is None:
        return await pg.fetch(sql, *args)
    return list(await conn.fetch(sql, *args, timeout=_CLIENT_S))


async def boundary(conn: Any | None = None) -> datetime | None:
    """The backfill's boundary: its last walk's start less `BACKFILL_MARGIN_S`, None
    before its first walk ended. Every ClickHouse-only row stamped before it is here."""
    rows = await _fetch(conn, "SELECT copied_through FROM loom.suites_backfill")
    at = rows[0]["copied_through"] if rows else None
    return None if at is None else edge_of(at)


def edge_of(copied_through: datetime) -> datetime:
    """`copied_through` less the margin, cut to the millisecond: the rows carry
    millisecond stamps and ClickHouse keeps a `DateTime64(3)` parameter's milliseconds
    alone, so both stores compare against the same instant."""
    return to_whole_ms(copied_through - timedelta(seconds=BACKFILL_MARGIN_S))


# --- revisions ------------------------------------------------------------------------


def _stated(name: str, columns: str, condition: str) -> str:
    """The newest revision at or below the head that this side reads and that states
    what `condition` tests, with `columns` of it, as the lateral join `name`."""
    scope = "r.org = $1 AND r.namespace = $2 AND r.suite = n.suite"
    return (
        f"LEFT JOIN LATERAL (SELECT r.revision, {columns} FROM loom.suite_revisions r "
        f"WHERE {scope} AND r.revision <= h.revision AND {condition} "
        f"AND {_visible('r', 'written_at')} ORDER BY r.revision DESC LIMIT 1) {name} ON true "
    )


def _heads_sql(columns: Sequence[str], *, one_suite: bool, at_revision: bool) -> str:
    """Each suite's highest revision this side reads, with `columns` of that row, the
    newest at or below it that states a requirement (`required_revision`, 0 for none,
    and `required`) and the newest that states a document selection
    (`documents_revision`, 0 for none, `source_uris` and `source_uri_prefixes`). The
    suites are found by a skip over the key, and each head by one index probe: no read
    covers every revision of a suite."""
    picked = ", ".join(f"r.{c}" for c in columns)
    taken = ", ".join(f"h.{c}" for c in columns)
    scope = "r.org = $1 AND r.namespace = $2 AND r.suite = n.suite"
    if one_suite:
        names = "names(suite) AS (SELECT $4::text)"
    else:
        names = (
            "RECURSIVE names(suite) AS ((SELECT suite FROM loom.suite_revisions "
            "WHERE org = $1 AND namespace = $2 ORDER BY suite LIMIT 1) UNION ALL "
            "SELECT (SELECT r.suite FROM loom.suite_revisions r WHERE r.org = $1 "
            "AND r.namespace = $2 AND r.suite > n.suite ORDER BY r.suite LIMIT 1) "
            "FROM names n WHERE n.suite IS NOT NULL)"
        )
    upto = " AND r.revision <= $5" if at_revision else ""
    return (
        f"WITH {names} "
        f"SELECT h.suite, h.revision, {taken}, coalesce(q.revision, 0) AS required_revision, "
        "coalesce(q.required, 0) AS required, coalesce(d.revision, 0) AS documents_revision, "
        "coalesce(d.source_uris, '{}') AS source_uris, "
        "coalesce(d.source_uri_prefixes, '{}') AS source_uri_prefixes FROM names n "
        f"CROSS JOIN LATERAL (SELECT r.suite, r.revision, {picked} FROM loom.suite_revisions r "
        f"WHERE {scope}{upto} AND {_visible('r', 'written_at')} "
        "ORDER BY r.revision DESC LIMIT 1) h "
        + _stated("q", "r.required", "r.required >= 0")
        + _stated("d", "r.source_uris, r.source_uri_prefixes", "r.documents_stated >= 0")
        + f"ORDER BY h.suite LIMIT {MAX_SUITES}"
    )


async def heads(
    org: str,
    namespace: str,
    edge: datetime | None,
    columns: Sequence[str],
    *,
    suite: str = "",
    revision: int = 0,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    """The head of every suite of the namespace, or of `suite` alone, at or below
    `revision` when one is named, with `columns`."""
    args: list[Any] = [org, namespace, edge]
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
    edge: datetime | None,
    keys: list[str],
    target_kind: str,
    lim: int,
    *,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    """Per group of the sets of kind `target_kind` that name one of `keys` (memory key or
    address, suite, content hash, revision): how many sets it holds and its deciding
    set's outcomes and `recorded_at` (`newest_at`), at most `lim` groups."""
    sql = (
        "SELECT memory_key, suite, content_sha256, suite_revision, sets, candidate, "
        "recorded_at AS newest_at FROM (SELECT DISTINCT ON "
        "(memory_key, suite, content_sha256, suite_revision) memory_key, suite, "
        "content_sha256, suite_revision, count(*) OVER w AS sets, candidate, recorded_at "
        "FROM loom.suite_result_sets r WHERE r.org = $1 AND r.namespace = $2 "
        "AND r.memory_key = ANY($4::text[]) AND r.target_kind = $5 "
        f"AND {_visible('r', 'recorded_at')} "
        "WINDOW w AS (PARTITION BY memory_key, suite, content_sha256, suite_revision) "
        f"ORDER BY memory_key, suite, content_sha256, suite_revision, {_DECIDES}) g LIMIT $6"
    )
    rows = await _fetch(conn, sql, org, namespace, edge, keys, target_kind, lim)
    return [_with_counts(dict(r)) for r in rows]


async def sets_for(
    org: str,
    namespace: str,
    edge: datetime | None,
    memory_key: str,
    suite: str,
    content_sha256: str,
    revision: int,
    target_kind: str,
    *,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    """The groups of the sets of kind `target_kind` that name one key or address under
    one suite, as `suite_results.sets_for` reads them: the asked group first, then at
    most one other."""
    sql = (
        "SELECT * FROM (SELECT DISTINCT ON (content_sha256, suite_revision) content_sha256, "
        "suite_revision, count(*) OVER w AS sets, "
        "count(*) FILTER (WHERE 'fail' = ANY(candidate)) OVER w AS failed_sets, "
        "case_ids, candidate, baseline, config, runner, recorded_at "
        "FROM loom.suite_result_sets r WHERE r.org = $1 AND r.namespace = $2 "
        "AND r.memory_key = $4 AND r.target_kind = $8 AND r.suite = $5 "
        f"AND {_visible('r', 'recorded_at')} "
        "WINDOW w AS (PARTITION BY content_sha256, suite_revision) "
        f"ORDER BY content_sha256, suite_revision, {_DECIDES}) g "
        "ORDER BY (content_sha256 = $6 AND suite_revision = $7) DESC LIMIT 2"
    )
    args = (org, namespace, edge, memory_key, suite, content_sha256, revision, target_kind)
    return [_with_counts(dict(r), "candidate") for r in await _fetch(conn, sql, *args)]


def _with_counts(row: dict[str, Any], keep: str = "") -> dict[str, Any]:
    """`row` with its deciding set's cases by outcome; its `candidate` kept by `keep`."""
    candidate = list(row["candidate"]) if keep else list(row.pop("candidate"))
    for outcome, name in (("pass", "passed"), ("fail", "failed"), ("unavailable", "unavailable")):
        row[name] = candidate.count(outcome)
    return row


# --- drafts ---------------------------------------------------------------------------


def _pending_sql(*, one_suite: bool, narrowed: bool, columns: str) -> str:
    """The drafts whose own row this side reads and that no row here dismisses, no
    revision here holds and no `(suite, case_id)` of `$4`/`$5` marks. `$6` the suite,
    `$7` the ids asked."""
    where = "d.org = $1 AND d.namespace = $2"
    if one_suite:
        where += " AND d.suite = $6"
    if narrowed:
        where += " AND d.case_id = ANY($7::text[])"
    return (
        f"SELECT d.suite, d.case_id{columns} FROM loom.suite_drafts d WHERE {where} "
        f"AND d.content <> '' AND {_visible('d', 'drafted_at')} AND NOT EXISTS ("
        "SELECT 1 FROM loom.suite_drafts x WHERE x.org = $1 AND x.namespace = $2 "
        "AND x.suite = d.suite AND x.case_id = d.case_id AND x.content = '' "
        f"AND {_visible('x', 'drafted_at')}) AND NOT EXISTS ("
        "SELECT 1 FROM loom.suite_revisions r WHERE r.case_ids @> ARRAY[d.case_id::text] "
        "AND r.org = $1 AND r.namespace = $2 AND r.suite = d.suite "
        f"AND {_visible('r', 'written_at')}) AND NOT EXISTS ("
        "SELECT 1 FROM unnest($4::text[], $5::text[]) AS m(suite, case_id) "
        "WHERE m.suite = d.suite AND m.case_id = d.case_id)"
    )


def _args(
    org: str,
    namespace: str,
    edge: datetime | None,
    marks: Sequence[tuple[str, str]],
    suite: str,
    case_ids: Sequence[str] | None,
) -> list[Any]:
    args: list[Any] = [org, namespace, edge, [m[0] for m in marks], [m[1] for m in marks]]
    if suite:
        args.append(suite)
    if case_ids is not None:
        if not suite:
            raise ValueError("case ids are asked of one suite")
        args.append(list(case_ids))
    return args


async def pending(
    org: str,
    namespace: str,
    edge: datetime | None,
    suite: str,
    marks: Sequence[tuple[str, str]],
    lim: int,
    case_ids: Sequence[str] | None = None,
    *,
    conn: Any | None = None,
) -> list[dict[str, Any]]:
    """The suite's drafts pending on this side and left pending by `marks` (the other
    side's dismissals and taken ids), oldest first, at most `lim`: each with its case as
    stored, who filed it and when."""
    sql = _pending_sql(
        one_suite=True,
        narrowed=case_ids is not None,
        columns=", d.content, d.drafted_by, d.drafted_at",
    )
    args = _args(org, namespace, edge, marks, suite, case_ids)
    rows = await _fetch(conn, f"{sql} ORDER BY d.drafted_at, d.case_id LIMIT {int(lim)}", *args)
    return [dict(r) for r in rows]


async def pending_counts(
    org: str,
    namespace: str,
    edge: datetime | None,
    suite: str,
    marks: Sequence[tuple[str, str]],
    *,
    conn: Any | None = None,
) -> dict[str, int]:
    """How many drafts of each suite (or `suite` alone) are pending on this side and
    left pending by `marks`."""
    inner = _pending_sql(one_suite=bool(suite), narrowed=False, columns="")
    sql = f"SELECT suite, count(*) AS pending FROM ({inner}) p GROUP BY suite"
    rows = await _fetch(conn, sql, *_args(org, namespace, edge, marks, suite, None))
    return {str(r["suite"]): int(r["pending"]) for r in rows}


async def taken_or_dismissed(
    org: str,
    namespace: str,
    edge: datetime | None,
    pairs: Sequence[tuple[str, str]],
    *,
    conn: Any | None = None,
) -> set[tuple[str, str]]:
    """The `(suite, case_id)` of `pairs` (the other side's pending drafts) that a row here
    dismisses or a revision here holds."""
    if not pairs:
        return set()
    sql = (
        "SELECT m.suite, m.case_id FROM unnest($4::text[], $5::text[]) AS m(suite, case_id) "
        "WHERE EXISTS (SELECT 1 FROM loom.suite_drafts x WHERE x.org = $1 "
        "AND x.namespace = $2 AND x.suite = m.suite AND x.case_id = m.case_id "
        f"AND x.content = '' AND {_visible('x', 'drafted_at')}) OR EXISTS ("
        "SELECT 1 FROM loom.suite_revisions r WHERE r.case_ids @> ARRAY[m.case_id] "
        "AND r.org = $1 AND r.namespace = $2 AND r.suite = m.suite "
        f"AND {_visible('r', 'written_at')})"
    )
    rows = await _fetch(conn, sql, *_args(org, namespace, edge, pairs, "", None))
    return {(str(r["suite"]), str(r["case_id"])) for r in rows}


# --- writes ---------------------------------------------------------------------------


def _idle_ms() -> int:
    """How long a suite write's transaction may sit idle between two of its statements.
    A result or draft write waits longest: one ClickHouse read and its send row's pooled
    statement before its Postgres insert, its ClickHouse insert alone after it. A
    publish runs every ClickHouse statement of its claim within the statement bound of
    the claim's TTL (`_CLAIM_TTL_S` in `server/knowledge/app/suites.py`), the take
    before its first read (its `wait_s` and one more attempt) and the release after its
    insert (one statement) included. The larger of the read's allowance
    (`pg.idle_across_ch_read_ms`) with a pooled statement, and an insert's send bound
    with 10 s for its reconnects; 0 (none) when reads are unbounded."""
    read_ms = pg.idle_across_ch_read_ms()
    if read_ms == 0:
        return 0
    insert_ms = int((rmt_carry.send_bound_s() + 10) * 1000)
    # A pooled statement: the wait for a place, opening a connection, and the statement
    # up to the pool's client bound, a second past the server's.
    statement_ms = settings.pg_statement_timeout_ms
    pooled_ms = int(pg.acquire_wait_s() * 1000) + 2 * statement_ms + 1000
    return max(read_ms + pooled_ms, insert_ms)


@asynccontextmanager
async def writing(org: str, namespace: str, *, exclusive: bool) -> AsyncIterator[Any]:
    """One transaction on a short dedicated session holding the namespace's lock
    (`pg.lock_suites`), waited for `SUITES_LOCK_WAIT_MS` (503 past it), committed when the
    block ends and rolled back by closing the session when it raises. The transaction
    may sit idle across a ClickHouse read or insert (`_idle_ms`); every other statement
    has a server bound and a client one past it. A Postgres error in the block or the
    commit that a retry may clear answers 503 POSTGRES_UNAVAILABLE, `outcome_unknown`
    when it was the commit's."""
    async with pg.dedicated(session_class="short") as conn:
        committing = False
        try:
            await conn.execute("BEGIN", timeout=_CLIENT_S)
            await conn.execute(
                "SELECT set_config('idle_in_transaction_session_timeout', $1, true), "
                "set_config('lock_timeout', $2, true), set_config('statement_timeout', $3, true)",
                f"{_idle_ms()}ms",
                f"{SUITES_LOCK_WAIT_MS}ms",
                f"{_STATEMENT_MS}ms",
                timeout=_CLIENT_S,
            )
            await pg.lock_suites(conn, org, [namespace], exclusive=exclusive, client_s=_CLIENT_S)
            yield conn
            committing = True
            await conn.execute("COMMIT", timeout=_CLIENT_S)
        except asyncpg.LockNotAvailableError:
            raise OverloadedError(
                f"another write to the regression suites of {namespace!r} is being saved; "
                "retry shortly"
            ) from None
        except Exception as e:
            # A lost or failed Postgres answer is 503, as pg.transaction's; a lost COMMIT
            # answer may have committed, and the ClickHouse rows were already sent.
            pg.raise_if_unavailable_on(conn, e, committing=committing)
            raise


class SendRow:
    """A committed `loom.suite_sends` row: an insert of this write may land in
    ClickHouse until its `until`. `started` is the clock reading before it."""

    def __init__(self, token: uuid.UUID, started: float) -> None:
        self.token = token
        self.started = started

    def may_send(self) -> bool:
        """Whether the insert may still be sent: less than `SEND_START_S` since the
        reading, so it lands before the row's `until`."""
        return time.monotonic() - self.started < SEND_START_S


async def open_send(org: str, namespace: str, bound_s: float) -> SendRow:
    """Commit a send row whose `until` is `SEND_START_S` plus `bound_s` (the insert's send
    bound) past the Postgres clock, on a pool connection outside the write's transaction,
    deleting the namespace's expired ones."""
    started = time.monotonic()
    token = uuid.uuid4()
    await pg.execute(
        "WITH gone AS (DELETE FROM loom.suite_sends WHERE org = $1 AND namespace = $2 "
        "AND until < clock_timestamp()) INSERT INTO loom.suite_sends "
        "(org, namespace, token, until) VALUES "
        "($1, $2, $3, clock_timestamp() + make_interval(secs => $4))",
        org,
        namespace,
        token,
        SEND_START_S + bound_s,
    )
    return SendRow(token, started)


async def close_send(conn: Any, org: str, namespace: str, send: SendRow) -> None:
    """Delete the write's own send row in its transaction: a committed write leaves none."""
    await conn.execute(
        "DELETE FROM loom.suite_sends WHERE org = $1 AND namespace = $2 AND token = $3",
        org,
        namespace,
        send.token,
        timeout=_CLIENT_S,
    )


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
    "source_uris",
    "source_uri_prefixes",
    "documents_stated",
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
    "target_kind",
)
DRAFT_COLUMNS = ("org", "namespace", "suite", "case_id", "content", "drafted_by", "drafted_at")
# The columns each Postgres table takes from its ClickHouse twin's rows, by Postgres table.
TABLES = {
    PG_TABLES["loom.knowledge_suites"]: REVISION_COLUMNS,
    PG_TABLES["loom.knowledge_suite_results"]: RESULT_COLUMNS,
    PG_TABLES["loom.knowledge_suite_drafts"]: DRAFT_COLUMNS,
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
    backfill, each with its derived `id`), marked `copied`, skipping the ids the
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


# --- backfill and the erasure re-verify -----------------------------------------------


async def marker(conn: Any) -> tuple[datetime | None, datetime | None]:
    """The backfill's `copied_through` and `pg_only_since`, None while unset."""
    row = await conn.fetchrow("SELECT copied_through, pg_only_since FROM loom.suites_backfill")
    return (None, None) if row is None else (row["copied_through"], row["pg_only_since"])


class Walk(NamedTuple):
    """The backfill's walk over the namespaces: when it started, the tail's start (None
    before the first walk ended: every row) and the last namespace it copied."""

    started: datetime
    start: datetime | None
    after: tuple[str, str]


async def open_walk(conn: Any) -> Walk:
    """The walk in progress, or a new one started at the Postgres clock."""
    row = await conn.fetchrow(
        "INSERT INTO loom.suites_backfill (id, walk_started) VALUES (true, clock_timestamp()) "
        "ON CONFLICT (id) DO UPDATE SET walk_started = "
        "coalesce(loom.suites_backfill.walk_started, EXCLUDED.walk_started) "
        "RETURNING copied_through, walk_started, walk_org, walk_namespace"
    )
    through = row["copied_through"]
    return Walk(
        row["walk_started"],
        None if through is None else edge_of(through),
        (row["walk_org"], row["walk_namespace"]),
    )


async def advance_walk(conn: Any, walk: Walk, org: str, namespace: str) -> None:
    """Record that the walk copied every namespace up to `(org, namespace)`. A second
    pass running beside this one never moves it back."""
    await conn.execute(
        "UPDATE loom.suites_backfill SET walk_org = $2, walk_namespace = $3 "
        "WHERE walk_started = $1 AND (walk_org, walk_namespace) < ($2, $3)",
        walk.started,
        org,
        namespace,
    )


async def end_walk(conn: Any, walk: Walk) -> None:
    """Move the marker to the walk's start, never lower, and close the walk."""
    await conn.execute(
        "UPDATE loom.suites_backfill SET copied_through = greatest(copied_through, $1), "
        "walk_started = NULL, walk_org = '', walk_namespace = '' WHERE walk_started = $1",
        walk.started,
    )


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

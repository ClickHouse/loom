"""The read receipts of both receipt tables as `audit.reads` pages them, newest first in
month slices (`read_page`), and as a file of receipts reads them, in each table's key order
(`read_export_page`). Both read the same rows for the same scope, filters and window. The
evidence pack's summary groups the same rows by day (`summary_page`).

Every value is bound and every identifier is a constant. The tables are partitioned by
month and carry no projection, so a statement prunes a window by its months' partitions
and each part's `ts` range alone: `org` and the `ts` bounds stay in PREWHERE, and each
branch sorts and limits itself, so ClickHouse reads its wide columns only for the rows it
returns.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

from server.core.ch import CHClient
from server.core.naming import mirror_name_sql, reserved_name_sql
from server.core.repo_base import _CHClient

Store = Literal["ordinary", "private"]
TABLES: dict[Store, str] = {
    "ordinary": "loom.read_receipts",
    "private": "loom.read_receipts_private",
}

PAGE_COLUMNS = (
    "ts, toString(receipt_id) AS receipt_id, request_id, operation, namespace, kind, item_key, "
    "version, content_sha256, chunk_idx, source_id, leg, credential_mode, op_digest, rows, bytes, "
    "actor, bot, person, audience, agent, user_id, session_id, run_id, token_id, consumer"
)
# The upper bound of a page's first slice, until (`hi`), and of every later slice, where
# the slice above began.
UPPER_SLICE = "ts < {hi:DateTime}"
# A continuation's first slice reads no later than its position.
UPPER_NEXT = "ts <= {before_ts:DateTime}"
# Below the position: `toString(receipt_id)` compares the text the cursor carries.
KEYSET = (
    " AND (ts < {before_ts:DateTime} OR (ts = {before_ts:DateTime}"
    " AND toString(receipt_id) < {before_id:String}))"
)

# Each table's sort key after org, with the type each binds as. A file's page ends at a
# key, ties included, so a read in key order stops near its LIMIT: a column past the key
# would have it read the rest of the window.
EXPORT_KEYS: dict[Store, tuple[tuple[str, str], ...]] = {
    "ordinary": (
        ("namespace", "String"),
        ("kind", "String"),
        ("item_key", "String"),
        ("ts", "DateTime"),
    ),
    "private": (
        ("namespace", "String"),
        ("ts", "DateTime"),
        ("item_key", "String"),
    ),
}
# not a setting: the receipt tables' index_granularity (schema.sql). A read in key order
# runs each part on to the end of its block, by default max_block_size rows (about 65,000),
# and reads whole granules: blocks of one granule, with no read-ahead, stop it within a
# granule or two of its LIMIT in each part.
GRANULE_ROWS = 8192

# The step of `ts`, which holds whole seconds.
TS_STEP = timedelta(seconds=1)


@dataclass(frozen=True)
class ReadsScope:
    """The receipts a caller reads: a fragment on the column `namespace` (` AND ...`) with
    its parameters, and whether the org's private store joins the page."""

    where: str
    params: dict[str, Any] = field(default_factory=dict)
    private: bool = False


@dataclass(frozen=True)
class ExportPosition:
    """Where a file's walk stands: the store of the last row read and its
    `EXPORT_KEYS` values."""

    store: Store
    key: tuple[Any, ...]


def filter_where(
    *,
    actor: Sequence[str] | None = None,
    bot: str | None = None,
    person: Sequence[str] | None = None,
    source_id: str | None = None,
    item: tuple[str, str] | None = None,
    request_id: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """One bound term for each filter set, ANDed onto the scope, so a filter narrows and
    never widens. `person` holds the person's lower-cased spellings, matched as the
    reader, the person read for and an audience member. Each person and actor term
    compares the lower-cased column with `IN`, the expression its bloom index is on."""
    sql = ""
    params: dict[str, Any] = {}
    if actor is not None:
        # The lower-cased term uses the index; the exact one keeps the match exact.
        sql += (
            " AND lowerUTF8(actor) IN {f_actor_lc:Array(String)}"
            " AND actor IN {f_actor:Array(String)}"
        )
        params |= {"f_actor_lc": [a.lower() for a in actor], "f_actor": list(actor)}
    if bot is not None:
        sql += " AND bot = {f_bot:String}"
        params["f_bot"] = bot
    if person is not None:
        sql += (
            " AND (lowerUTF8(person) IN {f_person:Array(String)}"
            " OR lowerUTF8(actor) IN {f_person:Array(String)}"
            " OR lowerUTF8(user_id) IN {f_person:Array(String)}"
            " OR hasAny(arrayMap(a -> lowerUTF8(a), audience), {f_audience:Array(String)}))"
        )
        params |= {"f_person": list(person), "f_audience": [f"user:{s}" for s in person]}
    if source_id is not None:
        sql += " AND source_id = {f_source:String}"
        params["f_source"] = source_id
    if item is not None:
        sql += " AND kind = {f_kind:String} AND item_key = {f_key:String}"
        params |= {"f_kind": item[0], "f_key": item[1]}
    if request_id is not None:
        sql += " AND request_id = {f_request:String}"
        params["f_request"] = request_id
    return sql, params


def _prewhere(store: Store, scope: ReadsScope) -> str:
    """The scope's term of a branch: the private store keeps a mirror's or a code store's
    rows, which no scope fragment admits, and a row under any other name only where the
    ordinary branch's fragment admits it."""
    if store == "private":
        return f" AND ({reserved_name_sql('namespace')} OR (1 = 1{scope.where}))"
    return scope.where


def _branch(store: Store, scope: ReadsScope, where: str, *, upper: str, keyset: str) -> str:
    return (
        f"(SELECT '{store}' AS store, {PAGE_COLUMNS} FROM {TABLES[store]}"
        f" PREWHERE org = {{org:String}} AND ts >= {{lo:DateTime}} AND {upper}"
        f"{_prewhere(store, scope)}"
        f" WHERE 1 = 1{where}{keyset}"
        " ORDER BY ts DESC, receipt_id DESC LIMIT {limit:UInt32})"
    )


def page_sql(scope: ReadsScope, where: str, *, upper: str, keyset: str = "") -> str:
    """One slice's statement: each store's branch sorted and limited by itself, merged in
    the one keyset order, so a continuation resumes across both stores."""
    stores: tuple[Store, ...] = ("ordinary", "private") if scope.private else ("ordinary",)
    branches = " UNION ALL ".join(
        _branch(s, scope, where, upper=upper, keyset=keyset) for s in stores
    )
    return f"SELECT * FROM ({branches}) ORDER BY ts DESC, receipt_id DESC LIMIT {{limit:UInt32}}"


def _month_start(at: datetime) -> datetime:
    return at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _months_before(month: datetime, n: int) -> datetime:
    """The first second of the month `n` months before `month`, itself a month's start."""
    index = month.year * 12 + month.month - 1 - n
    return month.replace(year=index // 12, month=index % 12 + 1)


async def read_page(
    org: str,
    scope: ReadsScope,
    where: str,
    params: dict[str, Any],
    *,
    since: datetime,
    until: datetime,
    before: tuple[datetime, str] | None,
    limit: int,
    ch: _CHClient,
) -> list[dict[str, Any]]:
    """Rows of [since, top] newest first, top = until (exclusive, a first page) or the
    cursor's position (before = (ts, receipt_id)). Slice k covers 2**k calendar months
    (UTC): slice 0 runs from max(since, the first second of top's month) to top, and slice
    k+1 ends where slice k began, never before since. It stops once the page holds `limit`
    rows or a slice reached `since`; each statement asks LIMIT (limit - rows held). Only
    the continuation's first slice carries the keyset: every later one lies below it."""
    bound = {**scope.params, **params, "org": org}
    # The newest second the page may hold; `ts` holds whole seconds.
    month = _month_start(before[0] if before is not None else until - TS_STEP)
    rows: list[dict[str, Any]] = []
    hi: datetime | None = None  # where the slice above began; None on the first slice
    k = 0
    while len(rows) < limit:
        lo = max(since, _months_before(month, 2 ** (k + 1) - 2))
        if hi is None and before is not None:
            sql = page_sql(scope, where, upper=UPPER_NEXT, keyset=KEYSET)
            upper = {"before_ts": before[0], "before_id": before[1]}
        else:
            sql = page_sql(scope, where, upper=UPPER_SLICE)
            upper = {"hi": until if hi is None else hi}
        rows += await ch.query_all(
            sql, params={**bound, **upper, "lo": lo, "limit": limit - len(rows)}
        )
        if lo <= since:
            break
        hi, k = lo, k + 1
    return rows


def export_keyset(store: Store) -> str:
    """The rows after a position in `store`'s key order, as nested ORs over its
    `EXPORT_KEYS` (`a > x0 OR (a = x0 AND (b > x1 OR ...))`), so the primary index starts
    the read at the position."""
    term = ""
    for i, (column, kind) in reversed(list(enumerate(EXPORT_KEYS[store]))):
        value = f"{{a{i}:{kind}}}"
        term = f"{column} > {value}" + (f" OR ({column} = {value} AND ({term}))" if term else "")
    return f" AND ({term})"


def export_sql(store: Store, scope: ReadsScope, where: str, *, resume: bool) -> str:
    keys = ", ".join(column for column, _ in EXPORT_KEYS[store])
    return (
        f"SELECT '{store}' AS store, {PAGE_COLUMNS} FROM {TABLES[store]}"
        " PREWHERE org = {org:String} AND ts >= {lo:DateTime} AND ts < {hi:DateTime}"
        f"{_prewhere(store, scope)}"
        f" WHERE 1 = 1{where}{export_keyset(store) if resume else ''}"
        f" ORDER BY {keys} LIMIT {{limit:UInt32}} WITH TIES"
    )


def _key_of(store: Store, row: dict[str, Any]) -> tuple[Any, ...]:
    """A returned row's `EXPORT_KEYS` values."""
    return tuple(row[column] for column, _ in EXPORT_KEYS[store])


async def read_export_page(
    org: str,
    scope: ReadsScope,
    where: str,
    params: dict[str, Any],
    *,
    since: datetime,
    until: datetime,
    after: ExportPosition | None,
    limit: int,
    ch: _CHClient,
) -> tuple[list[dict[str, Any]], ExportPosition | None]:
    """Rows of [since, until): the ordinary table in its key order, then (scope.private)
    the private table in its key order. `after` is the last row's store and key values, or
    None. One statement a page in the store `after` names, and one in the next store once
    that one is exhausted. A page holds `limit` rows, more where receipts tie on the key at
    its end, so the next page starts past every receipt of that key. Returns the rows and
    the position after the last one (None after the last page).

    A statement reads its rows and a few granules more in each part the window touches,
    whatever `limit` is: the rest of the granule its position falls in, and the block that
    runs past the page's end. A page smaller than a granule reads them all the same, so a
    walk reads each receipt about once only when its pages hold several granules for each
    part the window touches; smaller pages read those granules again on every page."""
    stores: list[Store] = ["ordinary", "private"] if scope.private else ["ordinary"]
    if after is not None:
        if after.store not in stores:
            # A walk past the ordinary store, in a scope that no longer reads the private
            # one: none of its rows are left.
            return [], None
        stores = stores[stores.index(after.store) :]
    bound = {**scope.params, **params, "org": org, "lo": since, "hi": until}
    rows: list[dict[str, Any]] = []
    for store in stores:
        # The walk resumes past `after` in its store; a later store starts at its first key.
        keyset: dict[str, Any] = {}
        if after is not None and after.store == store:
            keyset = {f"a{i}": v for i, v in enumerate(after.key)}
        want = limit - len(rows)
        got = await ch.query_all(
            export_sql(store, scope, where, resume=bool(keyset)),
            params={**bound, **keyset, "limit": want},
            settings={"max_block_size": GRANULE_ROWS, "read_in_order_use_buffering": 0},
        )
        rows += got
        if len(got) >= want:
            return rows, ExportPosition(store, _key_of(store, got[-1]))
    return rows, None


# The summary's groups: a receipt's day (UTC) and who read what through which leg, for whom.
SUMMARY_GROUP = "day, namespace, operation, bot, leg, person"
SUMMARY_PAGE = 1000  # not a setting: groups per page the summary hands its file


def _summary_branch(store: Store, scope: ReadsScope) -> str:
    """One store's rows of [lo, hi) in the scope, with the namespace as the page shows it:
    a private receipt's as `mirror` or `private`. The union takes its column names from
    the ordinary branch, so the private one aliases nothing a PREWHERE could mistake for
    the stored column."""
    shown = (
        f"if({mirror_name_sql('namespace')}, 'mirror', 'private')"
        if store == "private"
        else "namespace"
    )
    return (
        f"SELECT ts, {shown}, operation, bot, leg, person, request_id FROM {TABLES[store]}"
        " PREWHERE org = {org:String} AND ts >= {lo:DateTime} AND ts < {hi:DateTime}"
        f"{_prewhere(store, scope)}"
    )


def _summary_rows(scope: ReadsScope) -> str:
    stores: tuple[Store, ...] = ("ordinary", "private") if scope.private else ("ordinary",)
    return " UNION ALL ".join(_summary_branch(s, scope) for s in stores)


def summary_sql(scope: ReadsScope) -> str:
    """One month's groups of receipts, oldest day first, as JSON lines: each receipt counted
    once, with the distinct requests that read it."""
    return (
        "SELECT toDate(ts, 'UTC') AS day, namespace, operation, bot, leg, person,"
        " count() AS receipts, uniqExact(request_id) AS requests"
        f" FROM ({_summary_rows(scope)})"
        f" GROUP BY {SUMMARY_GROUP} ORDER BY {SUMMARY_GROUP}"
        " FORMAT JSONEachRow"
    )


def months(since: datetime, until: datetime) -> list[tuple[datetime, datetime]]:
    """[since, until) cut at each calendar month's start (UTC), oldest first."""
    out: list[tuple[datetime, datetime]] = []
    lo = since
    while lo < until:
        hi = min(_months_before(_month_start(lo), -1), until)
        out.append((lo, hi))
        lo = hi
    return out


async def _json_lines(body: AsyncIterator[bytes]) -> AsyncIterator[dict[str, Any]]:
    pending = b""
    async for block in body:
        lines = (pending + block).split(b"\n")
        pending = lines.pop()
        for line in lines:
            if line:
                yield json.loads(line)
    if pending.strip():
        yield json.loads(pending)


async def summary_page(
    org: str,
    scope: ReadsScope,
    *,
    since: datetime,
    until: datetime,
    ch: CHClient,
    limit: int = SUMMARY_PAGE,
) -> AsyncIterator[list[dict[str, Any]]]:
    """The summary of [since, until), one calendar month at a time, oldest first, in pages
    of at most `limit` groups. A month is a partition, so one statement per month reads
    each receipt once; its groups are streamed, so the process holds one page."""
    for lo, hi in months(since, until):
        params = {**scope.params, "org": org, "lo": lo, "hi": hi}
        page: list[dict[str, Any]] = []
        async with ch.raw_stream(summary_sql(scope), params) as body:
            async for group in _json_lines(body):
                page.append(group)
                if len(page) >= limit:
                    yield page
                    page = []
        if page:
            yield page


async def summary_estimate(
    org: str, scope: ReadsScope, *, since: datetime, until: datetime, ch: _CHClient
) -> int:
    """How many groups the summary of [since, until) holds, the person included."""
    found = await ch.query_one(
        f"SELECT uniqExact((toDate(ts, 'UTC'), namespace, operation, bot, leg, person)) AS n"
        f" FROM ({_summary_rows(scope)})",
        params={**scope.params, "org": org, "lo": since, "hi": until},
    )
    return int((found or {}).get("n") or 0)


async def count_window(
    org: str, scope: ReadsScope, *, since: datetime, until: datetime, ch: _CHClient
) -> int:
    """How many receipts of [since, until) the scope reads in both stores."""
    stores: tuple[Store, ...] = ("ordinary", "private") if scope.private else ("ordinary",)
    counts = " UNION ALL ".join(
        f"SELECT count() AS n FROM {TABLES[s]}"
        " PREWHERE org = {org:String} AND ts >= {lo:DateTime} AND ts < {hi:DateTime}"
        f"{_prewhere(s, scope)}"
        for s in stores
    )
    found = await ch.query_one(
        f"SELECT sum(n) AS n FROM ({counts})",
        params={**scope.params, "org": org, "lo": since, "hi": until},
    )
    return int((found or {}).get("n") or 0)

"""The pages of cut live results (`loom.live_handles`).

Every read here decides what a caller is served, so each is a decision statement, and a
page read never serves a row past its expiry: only `head` reads an expired handle's first
page, within the grace the TTL keeps it, for the call that makes it again. A handle's
pages are read right after the request that stored them, often on another replica of the
pool, so `pages`, `page_rows`, `head`, `meta_rows` and `reduce_rows` read with
sequential consistency, as `ch.own_write_reads` explains.

A reduction reads a handle's rows here and nowhere else: one grouped statement over the
stored pages (`reduce_statement`), whose text holds no name or value of its plan.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final

from server.core.ch import decision_reads, decision_settings, sequential_reads
from server.core.repo_base import _CHClient, _default_client
from server.live.domain.reduce import Resolved, ResolvedAggregate, ResolvedGroup

TABLE: Final = "loom.live_handles"

# Only the principal that stored the handle reads a row, so another caller's id loads
# nothing, and no read serves a row past its expiry.
_OWNED: Final = (
    "org = {org:String} AND handle_id = {id:String} AND principal = {principal:String}"
    " AND expires_at > now64(3)"
)
# Page 0 is read for its header whatever the window, the columns from it alone, and no
# page's rows: a reader asks the process for a page's bytes before it reads them
# (`_ROWS`). Each page holds at least one row, so the window's rows span at most
# `end - offset` pages, and page 0 is one more.
_IN_WINDOW: Final = "first_row < {end:UInt64} AND first_row + row_count > {offset:UInt64}"
_PAGES: Final = f"""
SELECT namespace, page, principal, audience, op_address,
       if(page = 0, columns, '') AS page_columns, ({_IN_WINDOW}) AS in_window,
       first_row, row_count, bytes, rows_total, total_exact, expires_at
FROM {TABLE}
WHERE {_OWNED} AND (page = 0 OR ({_IN_WINDOW}))
ORDER BY page
LIMIT {{pages:UInt32}}
"""

_ROWS: Final = f"""
SELECT rows
FROM {TABLE}
WHERE {_OWNED} AND page IN {{pages:Array(UInt32)}}
ORDER BY page
"""

_HEAD: Final = f"""
SELECT namespace, principal, audience, call
FROM {TABLE}
WHERE org = {{org:String}} AND handle_id = {{id:String}} AND page = 0
  AND expires_at > now64(3) - toIntervalSecond({{grace_s:UInt32}})
LIMIT 1
"""

# A handle's pages without their rows, one line per namespace and operation audience they
# are filed under, with page 0's header (`head_*`) on the line that holds it: what a
# reduction checks before it reads the rows. `shapes` counts the column lists the line's
# pages hold, and `line_columns` is one of them; `end_row` is the row after the line's
# last, as rows are numbered across the handle. No alias is a column's name, which a
# WHERE would read as the aggregate.
_META: Final = f"""
SELECT namespace, audience, min(page) AS first_page, uniqExact(columns) AS shapes,
       sum(bytes) AS held_bytes, any(columns) AS line_columns,
       max(first_row + row_count) AS end_row,
       anyIf(rows_total, page = 0) AS head_total,
       anyIf(total_exact, page = 0) AS head_exact, anyIf(op_address, page = 0) AS head_op,
       anyIf(source_id, page = 0) AS head_source_id,
       anyIf(source_name, page = 0) AS head_source_name, anyIf(digest, page = 0) AS head_digest,
       anyIf(call, page = 0) AS head_call, min(expires_at) AS head_expires_at
FROM {TABLE}
WHERE {_OWNED}
GROUP BY namespace, audience
ORDER BY first_page
LIMIT {{scopes:UInt32}}
"""
# not a setting: the namespace and audience pairs one handle's pages span, at most; a
# handle holds the rows of the live sources one read reaches
_SCOPES_MAX: Final = 1024

# The extraction type of a value of each kind; `other` is read as raw JSON text alone.
_EXTRACT: Final = {
    "int": "Nullable(Int64)",
    "uint": "Nullable(UInt64)",
    "float": "Nullable(Float64)",
    "string": "Nullable(String)",
}

_ORG_BYTES: Final = f"""
SELECT sum(bytes) AS b
FROM {TABLE}
WHERE org = {{org:String}} AND expires_at > now64(3)
"""


async def insert_pages(
    rows: Sequence[dict[str, Any]], token: str, *, ch: _CHClient | None = None
) -> None:
    """Store the pages of a request's handles in one synchronous insert, which every
    sequentially consistent read sees once it returns; `token` dedupes a resent insert."""
    await (ch or _default_client()).insert(
        TABLE,
        list(rows),
        settings={"async_insert": 0, "insert_deduplication_token": token},
    )


async def pages(
    org: str,
    handle_id: str,
    principal: str,
    offset: int,
    end: int,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Page 0 and the unexpired pages holding rows `[offset, end)` of a handle `principal`
    stored, in page order and without their rows: `page_columns` on page 0 alone, and
    `in_window` set on the pages holding the window."""
    with sequential_reads(), decision_reads():
        return await (ch or _default_client()).query_all(
            _PAGES,
            params={
                "org": org,
                "id": handle_id,
                "principal": principal,
                "offset": offset,
                "end": end,
                "pages": end - offset + 1,
            },
        )


async def page_rows(
    org: str,
    handle_id: str,
    principal: str,
    pages: Sequence[int],
    *,
    ch: _CHClient | None = None,
) -> list[str]:
    """The row JSON of `pages` of a handle `principal` stored, in page order; a page
    expired or erased since it was listed is missing."""
    with sequential_reads(), decision_reads():
        got = await (ch or _default_client()).query_all(
            _ROWS,
            params={"org": org, "id": handle_id, "principal": principal, "pages": list(pages)},
        )
    return [str(r["rows"]) for r in got]


async def head(
    org: str, handle_id: str, grace_s: int, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """A handle's page 0, expired up to `grace_s` seconds ago or not: who stored it and
    the call that made it. TTL drops whole parts, so a row can outlive the grace; it
    is not read past it."""
    with sequential_reads(), decision_reads():
        rows = await (ch or _default_client()).query_all(
            _HEAD, params={"org": org, "id": handle_id, "grace_s": grace_s}
        )
    return rows[0] if rows else None


async def org_bytes(org: str, *, ch: _CHClient | None = None) -> int:
    """Bytes of row JSON the org's unexpired handles hold."""
    rows = await (ch or _default_client()).query_all(
        _ORG_BYTES, params={"org": org}, settings=decision_settings()
    )
    return int(rows[0]["b"] or 0) if rows else 0


async def meta_rows(
    org: str, handle_id: str, principal: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The unexpired pages of a handle `principal` stored, without their rows: one line per
    namespace and operation audience, page 0's header on its line (`first_page` 0)."""
    with sequential_reads(), decision_reads():
        return await (ch or _default_client()).query_all(
            _META,
            params={"org": org, "id": handle_id, "principal": principal, "scopes": _SCOPES_MAX},
        )


def _extracted(kind: str, scale: int | None, at: str) -> str:
    """The value at position `at` read as its kind's type; `at` is a placeholder."""
    if kind == "decimal":
        return f"JSONExtract(r, {at}, 'Nullable(Decimal(38, {int(scale or 0)}))')"
    return f"JSONExtract(r, {at}, '{_EXTRACT[kind]}')"


def _aggregate(a: ResolvedAggregate, at: str) -> str:
    """An aggregate over the value at position `at`. A count of a column counts its
    non-null values and uniq its distinct non-null raw values; a sum of 64-bit integers
    adds in 128 bits, where a plain sum would wrap."""
    if a.position is None:
        return "count()"
    if a.fn == "count":
        return f"countIf(JSONType(r, {at}) != 'Null')"
    if a.fn == "uniq":
        return f"uniqExactIf(JSONExtractRaw(r, {at}), JSONType(r, {at}) != 'Null')"
    if a.fn == "avg":
        return f"avg(JSONExtract(r, {at}, 'Nullable(Float64)'))"
    value = _extracted(a.kind, a.scale, at)
    if a.fn == "sum" and a.kind in ("int", "uint"):
        value = f"to{'U' if a.kind == 'uint' else ''}Int128({value})"
    return f"{a.fn}({value})"


def _group_order(g: ResolvedGroup, i: int, at: str) -> str:
    """What sorts the i-th group: its value read as a number or as text, so numbers do not
    sort as text; the raw key for any other kind. Every row of a group holds the same raw
    key, so `any` is exact."""
    if g.kind == "other":
        return f"g{i}"
    numeric = "string" if g.kind == "string" else "float"
    return f"any({_extracted(numeric, None, at)})"


def reduce_statement(resolved: Resolved) -> tuple[str, dict[str, int]]:
    """The grouped statement of `resolved` over one handle's rows, and the 1-based column
    positions it binds. The text is built from the plan's shape alone: every position and
    the limit are parameters. `LIMIT 1 BY page` counts a page once when an insert retry
    stored it twice. Sorted by the plan's order items, then by every group key ascending;
    nulls sort last. Each row also carries `rows_in`, the rows read across every group."""
    positions: dict[str, int] = {}
    select: list[str] = []
    order: list[str] = []
    group_keys: list[str] = []
    for i, g in enumerate(resolved.groups):
        positions[f"p_g{i}"] = g.position
        select.append(f"JSONExtractRaw(r, {{p_g{i}:Int32}}) AS g{i}")
        group_keys.append(_group_order(g, i, f"{{p_g{i}:Int32}}"))
    for i, a in enumerate(resolved.aggregates):
        if a.position is not None:
            positions[f"p_a{i}"] = a.position
        select.append(f"{_aggregate(a, f'{{p_a{i}:Int32}}')} AS a{i}")
    # A window runs after the grouping and before the limit: every group's rows.
    select.append("sum(count()) OVER () AS rows_in")
    tail = ""
    if resolved.groups:
        for key, desc in resolved.order:
            kind, n = key[0], int(key[1:])
            sort = f"a{n}" if kind == "a" else group_keys[n]
            order.append(f"{sort} {'DESC' if desc else 'ASC'}")
        for i, sort in enumerate(group_keys):
            order.append(f"{sort} ASC")
            if sort != f"g{i}":
                order.append(f"g{i} ASC")
        groups = ", ".join(f"g{i}" for i in range(len(resolved.groups)))
        tail = f"GROUP BY {groups}\nORDER BY {', '.join(order)}\n"
    sql = f"""
SELECT {", ".join(select)}
FROM
(
    SELECT rows
    FROM {TABLE}
    WHERE {_OWNED} AND namespace IN {{namespaces:Array(String)}}
    LIMIT 1 BY page
)
ARRAY JOIN JSONExtractArrayRaw(rows) AS r
{tail}LIMIT {{limit:UInt32}}
"""
    return sql, positions


async def reduce_rows(
    resolved: Resolved,
    *,
    org: str,
    namespaces: Sequence[str],
    handle_id: str,
    principal: str,
    max_execution_s: int,
    max_bytes: int,
    ch: _CHClient | None = None,
) -> tuple[list[tuple[Any, ...]], int]:
    """The reduced rows of a handle `principal` stored, from its pages in `namespaces`: at
    most one past the plan's limit, which proves more groups exist, each the group keys'
    raw JSON text then the aggregates; and the stored rows they reduce, which fall short of
    the handle's when a page expired or was erased since it was listed. The statement stops
    at `max_execution_s` (code 159) and at `max_bytes` of result (code 396). A reduction
    often reads a handle its request stored a moment ago, perhaps on another replica, so it
    reads with sequential consistency."""
    sql, positions = reduce_statement(resolved)
    params: dict[str, Any] = {
        **positions,
        "org": org,
        "namespaces": list(namespaces),
        "id": handle_id,
        "principal": principal,
        "limit": resolved.limit + 1,
    }
    bounds = {
        "max_execution_time": max_execution_s,
        "max_result_bytes": max_bytes,
        "result_overflow_mode": "throw",
    }
    with sequential_reads(), decision_reads():
        rows = await (ch or _default_client()).query_all(sql, params=params, settings=bounds)
    keys = [f"g{i}" for i in range(len(resolved.groups))]
    keys += [f"a{i}" for i in range(len(resolved.aggregates))]
    # Grouped rows over no row are none, so nothing was read.
    rows_in = int(rows[0]["rows_in"]) if rows else 0
    return [tuple(r[k] for k in keys) for r in rows], rows_in

"""The reads a repair walk takes its steps with: the next org that holds memories and the
end of a slice of one org's keys, and the range predicate every slice statement carries.

ClickHouse does not prune the primary key by a tuple comparison such as
`(namespace, agent, user_id, session_id, memory_key) > {after}`: it reads the whole org.
The predicate is written out column by column instead, which the index prunes to the
granules of the slice.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.repair_walk import SLICE_COLUMNS, Key, KeySlice, key_of


def _beyond(columns: Sequence[str], names: Sequence[str], op: str) -> str:
    """`(columns) op (names)` in lexicographic order, column by column: `op` is `>`, `>=`,
    `<` or `<=`, and only the last column takes its equality."""
    column, name = columns[0], names[0]
    if len(columns) == 1:
        return f"{column} {op} {{{name}:String}}"
    rest = _beyond(columns[1:], names[1:], op)
    return f"({column} {op[0]} {{{name}:String}} OR ({column} = {{{name}:String}} AND {rest}))"


def slice_where(
    key_slice: KeySlice,
    params: dict[str, Any],
    *,
    alias: str = "",
    width: int = len(SLICE_COLUMNS),
) -> str:
    """` AND ...` for the rows of `key_slice` (its org, above `after`, up to `upto`), its
    values added to `params`. With a `width` below five, the rows whose first `width` key
    columns fall between the bounds' first `width` columns, both ends included: the
    embedding rows of a slice, whose table sorts scope and model before the memory key."""
    columns = [f"{alias}{c}" for c in SLICE_COLUMNS[:width]]
    narrow = width < len(SLICE_COLUMNS)
    sql = f" AND {alias}org = {{slice_org:String}}"
    params["slice_org"] = key_slice.org
    bounds = (("after", key_slice.after, ">=" if narrow else ">"), ("upto", key_slice.upto, "<="))
    for side, bound, op in bounds:
        if bound is None:
            continue
        names = [f"slice_{side}_{i}" for i in range(width)]
        params.update(zip(names, bound[:width], strict=True))
        sql += f" AND {_beyond(columns, names, op)}"
    return sql


async def next_memory_org(
    after: str,
    *,
    org_filter: str | None = None,
    namespace_filter: str | None = None,
    ch: _CHClient | None = None,
) -> str | None:
    """The first org above `after` that holds a row of `loom.memory`, None when none
    does: one read of the sort key's first column."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"after": after}
    where = "org > {after:String}"
    if org_filter is not None:
        where += " AND org = {org_filter:String}"
        params["org_filter"] = org_filter
    if namespace_filter is not None:
        where += " AND namespace = {ns_filter:String}"
        params["ns_filter"] = namespace_filter
    row = await ch.query_one(
        f"SELECT org FROM loom.memory WHERE {where} ORDER BY org LIMIT 1", params=params
    )
    return str(row["org"]) if row else None


async def slice_end(
    org: str,
    after: Key | None,
    *,
    rows: int,
    namespace_filter: str | None = None,
    ch: _CHClient | None = None,
) -> Key | None:
    """The key `rows` rows past `after` in `org`, the last of the slice that starts there;
    None when the org has fewer, so the slice runs to its end. Without FINAL: a version
    not merged yet counts as a row, which only shortens the slice."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"skip": max(0, int(rows) - 1)}
    where = slice_where(KeySlice(org, after, None), params)
    if namespace_filter is not None:
        where += " AND namespace = {ns_filter:String}"
        params["ns_filter"] = namespace_filter
    columns = ", ".join(SLICE_COLUMNS)
    row = await ch.query_one(
        f"""
        SELECT {columns}
        FROM loom.memory
        WHERE 1{where}
        ORDER BY {columns}
        LIMIT 1 OFFSET {{skip:UInt64}}
        """,
        params=params,
    )
    return key_of(row) if row else None

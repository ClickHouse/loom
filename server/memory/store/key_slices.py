"""The reads a repair walk takes its steps with (the next org that holds memories, the end
of a slice of one org's keys, the count of an agent's keys a step passed and the key a
resumed walk goes on from) and the range predicate every slice statement carries.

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


def _compare_by_column(columns: Sequence[str], names: Sequence[str], op: str) -> str:
    """`(columns) op (names)` in lexicographic order, column by column: `op` is `>`, `<`
    or `<=`, and only the last column takes its equality."""
    column, name = columns[0], names[0]
    if len(columns) == 1:
        return f"{column} {op} {{{name}:String}}"
    rest = _compare_by_column(columns[1:], names[1:], op)
    return f"({column} {op[0]} {{{name}:String}} OR ({column} = {{{name}:String}} AND {rest}))"


def key_range_where(
    columns: Sequence[str],
    org: str,
    after: Sequence[str] | None,
    upto: Sequence[str] | None,
    params: dict[str, Any],
    *,
    alias: str = "",
) -> str:
    """` AND ...` for the rows of `org` whose key `columns` (the sort key after its org) are
    above `after` and up to and including `upto` (None: open on that side), its values
    added to `params`. A UUID column compared with its String value compares as a UUID,
    in the key's own order."""
    names = [f"{alias}{c}" for c in columns]
    sql = f" AND {alias}org = {{slice_org:String}}"
    params["slice_org"] = org
    for side, bound, op in (("after", after, ">"), ("upto", upto, "<=")):
        if bound is None:
            continue
        values = [f"slice_{side}_{i}" for i in range(len(names))]
        params.update(zip(values, bound, strict=True))
        sql += f" AND {_compare_by_column(names, values, op)}"
    return sql


def slice_where(key_slice: KeySlice, params: dict[str, Any], *, alias: str = "") -> str:
    """` AND ...` for the rows of `key_slice` (its org, above `after`, up to `upto`), its
    values added to `params`. It also bounds `loom.memory_embeddings`, which sorts scope
    and model between the session and the memory key: the index prunes a slice's edge
    groups by the memory key within each scope and model."""
    return key_range_where(
        SLICE_COLUMNS, key_slice.org, key_slice.after, key_slice.upto, params, alias=alias
    )


def slice_bounds_where(
    org: str, after: Key | None, upto: Key | None, params: dict[str, Any]
) -> str:
    """`slice_where` from the slice's org and bounds, for a caller outside the memory plane,
    which holds no `KeySlice` (the integrity census)."""
    return slice_where(KeySlice(org, after, upto), params)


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


def slice_end_sql(
    org: str,
    after: Key | None,
    rows: int,
    params: dict[str, Any],
    *,
    namespace_filter: str | None = None,
) -> str:
    """The read of `slice_end`, its values added to `params`: for a caller that holds a
    client of its own (the integrity census reads through the gauges' sync client)."""
    params["skip"] = max(0, int(rows) - 1)
    where = slice_where(KeySlice(org, after, None), params)
    if namespace_filter is not None:
        where += " AND namespace = {ns_filter:String}"
        params["ns_filter"] = namespace_filter
    columns = ", ".join(SLICE_COLUMNS)
    return f"""
        SELECT {columns}
        FROM loom.memory
        WHERE 1{where}
        ORDER BY {columns}
        LIMIT 1 OFFSET {{skip:UInt64}}
        """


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
    params: dict[str, Any] = {}
    sql = slice_end_sql(org, after, rows, params, namespace_filter=namespace_filter)
    row = await ch.query_one(sql, params=params)
    return key_of(row) if row else None


def agent_keys_through_sql(org: str, after: Key | None, upto: Key, params: dict[str, Any]) -> str:
    """The read of `agent_keys_through`, its values added to `params`."""
    params.update(agent_ns=upto[0], agent=upto[1])
    where = slice_where(KeySlice(org, after, upto), params)
    return f"""
        SELECT uniqExact(user_id, session_id, memory_key) AS n
        FROM loom.memory
        WHERE namespace = {{agent_ns:String}} AND agent = {{agent:String}}{where}
        """


async def agent_keys_through(
    org: str, after: Key | None, upto: Key, *, ch: _CHClient | None = None
) -> int:
    """How many distinct keys of `org` above `after` up to `upto` are in the agent of
    `upto`: what a walk step that ends at `upto` adds to its count of the agent's keys
    passed. The read stays within the step's slice."""
    ch = ch or _default_client()
    params: dict[str, Any] = {}
    row = await ch.query_one(agent_keys_through_sql(org, after, upto, params), params=params)
    return int(row["n"]) if row else 0


# The agent's `passed`-th distinct key in key order ({skip} = passed - 1).
AGENT_KEY_AT_SQL = """
SELECT DISTINCT namespace, agent, user_id, session_id, memory_key
FROM loom.memory
WHERE org = {org:String} AND namespace = {ns:String} AND agent = {agent:String}
ORDER BY user_id, session_id, memory_key
LIMIT 1 OFFSET {skip:UInt64}
"""


async def agent_key_at(
    org: str, namespace: str, agent: str, passed: int, *, ch: _CHClient | None = None
) -> Key | None:
    """The agent's `passed`-th distinct key in key order (`passed` > 0), where a walk that
    resumes from a stored cursor goes on; None when the agent has fewer keys now. It reads
    the agent's keys up to that one, once for each resume."""
    ch = ch or _default_client()
    row = await ch.query_one(
        AGENT_KEY_AT_SQL,
        params={"org": org, "ns": namespace, "agent": agent, "skip": int(passed) - 1},
    )
    return key_of(row) if row else None

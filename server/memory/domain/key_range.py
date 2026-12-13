"""The predicate for a range of a table's sort key, which the statements that walk a table
one range at a time carry: the repair walk's slices of `loom.memory`, the usage fold's
ranges and a spelling rebuild's ranges of `loom.memory_embeddings`.

ClickHouse does not prune the primary key by a tuple comparison such as `(namespace, agent,
user_id, session_id, memory_key) > {after}`: it reads the whole org. The predicate is
written out column by column instead, which the index prunes to the granules of the range.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


def _compare_by_column(columns: Sequence[str], names: Sequence[str], op: str) -> str:
    """`(columns) op (names)` in lexicographic order, column by column: `op` is `>`, `<` or
    `<=`, and only the last column takes its equality."""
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
    """` AND ...` for the rows of `org` whose key `columns` (the sort key after its org, or
    after columns the caller fixes) are above `after` and up to and including `upto` (None:
    open on that side), its values added to `params`. A UUID column compared with its String
    value compares as a UUID, in the key's own order."""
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

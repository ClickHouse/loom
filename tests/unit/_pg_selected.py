"""The columns a Postgres statement's outer SELECT returns, for fakes of `pg.fetch` that
answer only those: a fake that returns a column the statement does not select hides a
read of a key the real row lacks, which asyncpg answers with a KeyError."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any


def outer_columns(sql: str) -> set[str]:
    """The name of each item of `sql`'s outer SELECT list, up to its first FROM outside
    parentheses: the alias after AS, else the column a bare or qualified name reads."""
    assert sql.startswith("SELECT "), sql[:40]
    items, depth, start = [], 0, len("SELECT ")
    for i in range(start, len(sql)):
        if sql[i] == "(":
            depth += 1
        elif sql[i] == ")":
            depth -= 1
        elif depth == 0 and sql[i] == ",":
            items.append(sql[start:i])
            start = i + 1
        elif depth == 0 and sql.startswith(" FROM ", i):
            items.append(sql[start:i])
            break
    names = set()
    for item in (i.strip() for i in items):
        named = re.search(r"\bAS (\w+)$", item) or re.fullmatch(r"(?:\w+\.)?(\w+)", item)
        assert named, item
        names.add(named.group(1))
    return names


def selected(sql: str, rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """`rows` as the statement returns them: each holds the columns `sql` selects alone,
    and every one of them."""
    names = outer_columns(sql)
    out = []
    for row in rows:
        assert names <= row.keys(), sorted(names - row.keys())
        out.append({k: v for k, v in row.items() if k in names})
    return out

"""How Postgres plans a statement the server sent, for tests that pin how a read reaches
its rows: the statement is prepared again from the arguments it was sent with and run
under EXPLAIN ANALYZE, with the custom plan or the generic one a cached statement may
move to."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any


def _literal(value: str | Sequence[Any]) -> str:
    """`value` as a SQL literal: text, or an array of text or of bigint."""
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    if value and isinstance(value[0], int):
        return f"ARRAY[{', '.join(str(v) for v in value)}]::bigint[]"
    return f"ARRAY[{', '.join(_literal(v) for v in value)}]::text[]"


def _type(value: str | Sequence[Any]) -> str:
    if isinstance(value, str):
        return "text"
    return "bigint[]" if value and isinstance(value[0], int) else "text[]"


async def plan_nodes(conn: Any, sql: str, args: Sequence[Any], plan: str) -> list[dict[str, Any]]:
    """Every node of the plan Postgres runs `sql` with on `args` (text, or arrays of text
    or of bigint) under `plan` (a `plan_cache_mode`), with its actual rows and loops."""
    await conn.execute(f"SET plan_cache_mode = {plan}")
    await conn.execute(f"PREPARE q({', '.join(_type(a) for a in args)}) AS {sql}")
    (plan_json,) = await conn.fetchval(
        f"EXPLAIN (ANALYZE, FORMAT JSON) EXECUTE q({', '.join(_literal(a) for a in args)})"
    )
    await conn.execute("DEALLOCATE q")
    # a generic plan keeps the parameters; a custom one has the values folded in
    assert ("$1" in json.dumps(plan_json)) == (plan == "force_generic_plan")
    nodes, stack = [], [plan_json["Plan"]]
    while stack:
        node = stack.pop()
        nodes.append(node)
        stack.extend(node.get("Plans", []))
    return nodes

"""The reads of the label item upkeep under the Postgres memory authority, as
`label_item_upkeep` makes them in ClickHouse: the label sets that carry items
(`loom.label_sets`) and the live heads that carry a set (`loom.memory_current`). Ids
alone, never content.

`label_set_id` and `item_set_id` are unsigned 64-bit in ClickHouse and `bigint` (signed)
here (`set_ids.pg_int64`); a head's `label_set_id` is in its row's jsonb as the unsigned
number. The sets are walked in this table's key order, which a cursor keeps.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime
from typing import Final

from server.core import pg
from server.core.set_ids import pg_int64, u64

_ORGS: Final = """
SELECT DISTINCT org FROM loom.label_sets
WHERE item_set_id <> 0 AND NOT org = ANY($1::text[])
LIMIT 100000
"""
_SETS: Final = """
SELECT namespace, label_set_id, item_set_id, item_count
FROM loom.label_sets
WHERE org = $1 AND (namespace, label_set_id) > ($2, $3) AND NOT removed AND item_set_id <> 0
ORDER BY namespace, label_set_id
LIMIT $4
"""
_SET: Final = "coalesce((row->>'label_set_id')::numeric, 0)"
_CREATED: Final = "(row->>'created_at')::timestamp"
_ROWS: Final = f"""
SELECT memory_id::text AS memory_id, {_SET} AS label_set_id, agent, {_CREATED} AS created_at
FROM loom.memory_current
WHERE org = $1 AND namespace = $2 AND {_SET} = ANY($3::numeric[])
  AND row->>'tombstoned_at' IS NULL
ORDER BY created_at, memory_id
LIMIT $4
"""
_COUNT: Final = f"""
SELECT {_SET} AS label_set_id, count(*) AS n,
       (array_agg(memory_id::text ORDER BY {_CREATED}, memory_id))[1] AS oldest_id,
       min({_CREATED}) AS oldest_at
FROM loom.memory_current
WHERE org = $1 AND namespace = $2 AND {_SET} = ANY($3::numeric[])
  AND row->>'tombstoned_at' IS NULL
GROUP BY 1
"""


async def orgs(refused: Collection[str]) -> list[str]:
    rows = await pg.fetch_rows(_ORGS, sorted(refused))
    return [str(r["org"]) for r in rows]


async def carried_sets(
    org: str, after: tuple[str, int], limit: int
) -> list[tuple[str, int, int, int]]:
    """(shadow, label set id, item set id, item count) of the org's live label sets that
    carry items, after `after` in this table's key order, at most `limit`."""
    shadow, last = after
    rows = await pg.fetch_rows(_SETS, org, shadow, pg_int64(last), limit)
    return [
        (
            str(r["namespace"]),
            u64(int(r["label_set_id"])),
            u64(int(r["item_set_id"])),
            int(r["item_count"]),
        )
        for r in rows
    ]


async def rows_carrying(
    org: str, shadow: str, ids: Sequence[int], limit: int
) -> list[tuple[str, int, str, datetime]]:
    rows = await pg.fetch_rows(_ROWS, org, shadow, list(ids), limit)
    return [
        (str(r["memory_id"]), int(r["label_set_id"]), str(r["agent"]), r["created_at"])
        for r in rows
    ]


async def count_carrying(
    org: str, shadow: str, ids: Sequence[int]
) -> dict[int, tuple[int, str, datetime]]:
    rows = await pg.fetch_rows(_COUNT, org, shadow, list(ids))
    return {
        int(r["label_set_id"]): (int(r["n"]), str(r["oldest_id"]), r["oldest_at"]) for r in rows
    }

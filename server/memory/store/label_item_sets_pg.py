"""loom.label_item_sets under the Postgres memory authority, as `label_item_sets` keeps it in
ClickHouse. The primary key holds every column of a set's row, so a set written again keeps
every item it held and stores nothing new.

`item_set_id` is unsigned 64-bit in ClickHouse and `bigint` (signed) here
(`set_ids.pg_int64`).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from server.core import pg
from server.core.label_scope import ItemRef
from server.core.set_ids import pg_int64, u64

_INSERT: Final = """
INSERT INTO loom.label_item_sets (org, item_set_id, mirror, source_uri)
SELECT $1, $2, i.mirror, i.source_uri
FROM unnest($3::text[], $4::text[]) AS i(mirror, source_uri)
ON CONFLICT (org, item_set_id, mirror, source_uri) DO NOTHING
"""
_HOLDING: Final = """
SELECT DISTINCT s.item_set_id
FROM loom.label_item_sets AS s
JOIN unnest($2::text[], $3::text[]) AS i(mirror, source_uri)
  ON s.mirror = i.mirror AND s.source_uri = i.source_uri
WHERE s.org = $1
"""


async def insert_set(org: str, item_set_id: int, items: Iterable[ItemRef]) -> None:
    """Store every item of the set `item_set_id`, sorted and once each, in one
    statement."""
    held = sorted(set(items))
    if not held:
        return
    mirrors, uris = [i.mirror for i in held], [i.source_uri for i in held]
    pg.refuse_unstorable({"mirror": mirrors, "source_uri": uris})
    await pg.execute(_INSERT, org, pg_int64(item_set_id), mirrors, uris)


async def sets_holding(org: str, items: Iterable[ItemRef]) -> list[int]:
    """The ids of the sets that hold one of `items`, sorted, through the item index. An
    item Postgres cannot store is held by no set."""
    wanted = sorted({i for i in items if not pg.unstorable([i.mirror, i.source_uri])})
    if not wanted:
        return []
    rows = await pg.fetch_rows(
        _HOLDING, org, [i.mirror for i in wanted], [i.source_uri for i in wanted]
    )
    return sorted(u64(int(r["item_set_id"])) for r in rows)

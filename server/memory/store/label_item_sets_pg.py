"""loom.label_item_sets under the Postgres memory authority, as `label_item_sets` keeps it in
ClickHouse. The primary key holds every column of a set's row, so a set written again keeps
every item it held and stores nothing new.

`item_set_id` is unsigned 64-bit in ClickHouse and `bigint` (signed) here
(`set_ids.pg_int64`). A set a whole purge retired holds the row of
`label_scope.RETIRED_ITEM` (empty mirror and source URI), which `retired` finds. The first
boot under this authority (`label_state_boot`) inserts the rows ClickHouse holds of the sets
the label sets it copies carry, each as it is (`copy_rows`).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from server.core import pg
from server.core.datetimes import as_aware_utc
from server.core.label_scope import ItemRef
from server.core.set_ids import pg_int64, u64

_INSERT: Final = """
INSERT INTO loom.label_item_sets (org, item_set_id, mirror, source_uri)
SELECT $1, $2, i.mirror, i.source_uri
FROM unnest($3::text[], $4::text[]) AS i(mirror, source_uri)
ON CONFLICT (org, item_set_id, mirror, source_uri) DO NOTHING
"""
_COPY: Final = """
INSERT INTO loom.label_item_sets (org, item_set_id, mirror, source_uri, first_at)
SELECT * FROM unnest($1::text[], $2::bigint[], $3::text[], $4::text[], $5::timestamptz[])
ON CONFLICT DO NOTHING
"""
_HOLDING: Final = """
SELECT DISTINCT s.item_set_id
FROM loom.label_item_sets AS s
JOIN unnest($2::text[], $3::text[]) AS i(mirror, source_uri)
  ON s.mirror = i.mirror AND s.source_uri = i.source_uri
WHERE s.org = $1
"""
_HELD: Final = """
SELECT DISTINCT s.item_set_id, s.mirror, s.source_uri
FROM loom.label_item_sets AS s
JOIN unnest($2::text[], $3::text[]) AS i(mirror, source_uri)
  ON s.mirror = i.mirror AND s.source_uri = i.source_uri
WHERE s.org = $1
"""
_RETIRED: Final = """
SELECT EXISTS (
  SELECT 1 FROM loom.label_item_sets
  WHERE org = $1 AND item_set_id = $2 AND mirror = '' AND source_uri = ''
)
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


async def items_held(org: str, items: Iterable[ItemRef]) -> dict[int, frozenset[ItemRef]]:
    """Each set that holds one of `items`, with those of `items` it holds, through the item
    index. An item Postgres cannot store is held by no set."""
    wanted = sorted({i for i in items if not pg.unstorable([i.mirror, i.source_uri])})
    if not wanted:
        return {}
    rows = await pg.fetch_rows(
        _HELD, org, [i.mirror for i in wanted], [i.source_uri for i in wanted]
    )
    held: defaultdict[int, set[ItemRef]] = defaultdict(set)
    for r in rows:
        held[u64(int(r["item_set_id"]))].add(ItemRef(str(r["mirror"]), str(r["source_uri"])))
    return {set_id: frozenset(found) for set_id, found in held.items()}


async def retired(org: str, item_set_id: int) -> bool:
    """Whether a whole purge retired the set `item_set_id`."""
    return bool(await pg.fetchval(_RETIRED, org, pg_int64(item_set_id)))


async def copy_rows(conn: Any, rows: Sequence[Mapping[str, Any]]) -> int:
    """Insert item set rows read from ClickHouse on `conn`, each kept as it is if its key is
    already stored; the rows inserted. Every text is storable."""
    if not rows:
        return 0
    status = await conn.execute(
        _COPY,
        [str(r["org"]) for r in rows],
        [pg_int64(int(r["item_set_id"])) for r in rows],
        [str(r["mirror"]) for r in rows],
        [str(r["source_uri"]) for r in rows],
        [as_aware_utc(r["first_at"]) for r in rows],
    )
    return int(status.split()[-1])

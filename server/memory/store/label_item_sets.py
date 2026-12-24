"""loom.label_item_sets: the items each per-item label set carries, one row per (set, item),
stored once per distinct set under its id (docs/architecture/labels.md, "Per-item entries").

A set is written before the label set that names it and before any row that carries it, by
a waited insert: acknowledged once a majority of the table's replicas hold it, never
buffered, so every replica's sequentially consistent read sees it. A set is keyed by its
items, so writing it again stores nothing new. A whole purge of a document retires each set
that held it with a row of `label_scope.RETIRED_ITEM` (empty mirror and source URI), which
`retired` finds. `label_item_sets_pg` keeps the sets under the Postgres memory authority;
the read a request takes is `namespace_labels.item_sets`.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from server.core import ch
from server.core.label_scope import ItemRef

TABLE: Final = "loom.label_item_sets"
# A waited insert: a majority of the replicas hold it before the label set that names it.
_WRITE_SETTINGS: Final = {"insert_quorum": "auto", "insert_quorum_parallel": 0, "async_insert": 0}
# The sets that hold one of the items asked, through the two item indexes.
_HOLDING_SQL: Final = f"""
SELECT DISTINCT item_set_id
FROM {TABLE}
WHERE org = {{org:String}} AND (mirror, source_uri) IN {{items:Array(Tuple(String, String))}}
ORDER BY item_set_id
"""
# Whether a set holds the retired marker (`label_scope.RETIRED_ITEM`), on its sort key.
_RETIRED_SQL: Final = f"""
SELECT count() AS n
FROM {TABLE}
WHERE org = {{org:String}} AND item_set_id = {{id:UInt64}} AND mirror = '' AND source_uri = ''
"""


async def insert_set(org: str, item_set_id: int, items: Iterable[ItemRef]) -> None:
    """Store every item of the set `item_set_id`, sorted and once each, in one waited
    insert."""
    rows = [
        {"org": org, "item_set_id": item_set_id, "mirror": i.mirror, "source_uri": i.source_uri}
        for i in sorted(set(items))
    ]
    if rows:
        await ch.get_client().insert(TABLE, rows, settings=dict(_WRITE_SETTINGS))


async def sets_holding(org: str, items: Iterable[ItemRef]) -> list[int]:
    """The ids of the sets that hold one of `items`, sorted, read with sequential
    consistency: what finds the rows whose label carries an item that left."""
    wanted = sorted({(i.mirror, i.source_uri) for i in items})
    if not wanted:
        return []
    with ch.query_tag("labels.sets_holding"), ch.sequential_reads():
        rows = await ch.get_client().query_all(
            _HOLDING_SQL, {"org": org, "items": wanted}, settings=ch.decision_settings()
        )
    return [int(r["item_set_id"]) for r in rows]


async def retired(org: str, item_set_id: int) -> bool:
    """Whether a whole purge retired the set `item_set_id`, read with sequential
    consistency."""
    with ch.query_tag("labels.item_set_retired"), ch.sequential_reads():
        rows = await ch.get_client().query_all(
            _RETIRED_SQL, {"org": org, "id": item_set_id}, settings=ch.decision_settings()
        )
    return bool(rows) and int(rows[0]["n"]) > 0

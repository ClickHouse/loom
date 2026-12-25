"""loom.label_item_sets: the items each per-item label set carries, one row per (set, item),
stored once per distinct set under its id (docs/architecture/labels.md, "Per-item entries").

A set is written before the label set that names it and before any row that carries it, by
a waited insert: acknowledged once a majority of the table's replicas hold it, never
buffered, so every replica's sequentially consistent read sees it. A set is keyed by its
items, so writing it again stores nothing new. A whole purge of a document retires each set
that held it with a row of `label_scope.RETIRED_ITEM` (empty mirror and source URI), which
`retired` finds. `label_item_sets_pg` keeps the sets under the Postgres memory authority,
and the first boot under it copies the sets its label sets carry (`rows_of`); the read a
request takes is `namespace_labels.item_sets`.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from typing import Any, Final

from server.core import ch, ch_params
from server.core.ch_writes import sequential_quorum_insert_settings
from server.core.label_scope import ItemRef

TABLE: Final = "loom.label_item_sets"
# The sets that hold one of the items asked, through the two item indexes.
_HOLDING_SQL: Final = f"""
SELECT DISTINCT item_set_id
FROM {TABLE}
WHERE org = {{org:String}} AND (mirror, source_uri) IN {{items:Array(Tuple(String, String))}}
"""
# The same sets, each with the items asked that it holds.
_HELD_SQL: Final = f"""
SELECT DISTINCT item_set_id, mirror, source_uri
FROM {TABLE}
WHERE org = {{org:String}} AND (mirror, source_uri) IN {{items:Array(Tuple(String, String))}}
"""
# Whether a set holds the retired marker (`label_scope.RETIRED_ITEM`), on its sort key.
_RETIRED_SQL: Final = f"""
SELECT count() AS n
FROM {TABLE}
WHERE org = {{org:String}} AND item_set_id = {{id:UInt64}} AND mirror = '' AND source_uri = ''
"""
# Every row of the sets asked, by (org, set id), on the sort key.
_ROWS_SQL: Final = f"""
SELECT org, item_set_id, mirror, source_uri, first_at
FROM {TABLE} FINAL
WHERE (org, item_set_id) IN {{sets:Array(Tuple(String, UInt64))}}
ORDER BY org, item_set_id, mirror, source_uri
"""


async def insert_set(org: str, item_set_id: int, items: Iterable[ItemRef]) -> None:
    """Store every item of the set `item_set_id`, sorted and once each, in one waited
    insert."""
    rows = [
        {"org": org, "item_set_id": item_set_id, "mirror": i.mirror, "source_uri": i.source_uri}
        for i in sorted(set(items))
    ]
    if rows:
        await ch.get_client().insert(TABLE, rows, settings=sequential_quorum_insert_settings())


async def sets_holding(org: str, items: Iterable[ItemRef]) -> list[int]:
    """The ids of the sets that hold one of `items`, sorted, read with sequential
    consistency, one statement per part of the items that fits a form field: what finds
    the rows whose label carries an item that left."""
    wanted = sorted({(i.mirror, i.source_uri) for i in items})
    held: set[int] = set()
    with ch.query_tag("labels.sets_holding"), ch.sequential_reads():
        for part in ch_params.chunks(wanted):
            rows = await ch.get_client().query_all(
                _HOLDING_SQL, {"org": org, "items": part}, settings=ch.decision_settings()
            )
            held.update(int(r["item_set_id"]) for r in rows)
    return sorted(held)


async def items_held(org: str, items: Iterable[ItemRef]) -> dict[int, frozenset[ItemRef]]:
    """Each set that holds one of `items`, with those of `items` it holds, read as
    `sets_holding` reads the sets: what attributes a row whose label carries one of a
    person's items to the items it carries."""
    wanted = sorted({(i.mirror, i.source_uri) for i in items})
    held: defaultdict[int, set[ItemRef]] = defaultdict(set)
    with ch.query_tag("labels.items_held"), ch.sequential_reads():
        for part in ch_params.chunks(wanted):
            rows = await ch.get_client().query_all(
                _HELD_SQL, {"org": org, "items": part}, settings=ch.decision_settings()
            )
            for r in rows:
                held[int(r["item_set_id"])].add(ItemRef(str(r["mirror"]), str(r["source_uri"])))
    return {set_id: frozenset(found) for set_id, found in held.items()}


async def retired(org: str, item_set_id: int) -> bool:
    """Whether a whole purge retired the set `item_set_id`, read with sequential
    consistency."""
    with ch.query_tag("labels.item_set_retired"), ch.sequential_reads():
        rows = await ch.get_client().query_all(
            _RETIRED_SQL, {"org": org, "id": item_set_id}, settings=ch.decision_settings()
        )
    return bool(rows) and int(rows[0]["n"]) > 0


async def rows_of(client: Any, sets: Iterable[tuple[str, int]]) -> list[dict[str, Any]]:
    """Every row of the item sets `sets` names by (org, set id), the retired marker too,
    read by `client`, one statement per part of the sets that fits a form field."""
    rows: list[dict[str, Any]] = []
    for part in ch_params.chunks(sorted(set(sets))):
        rows += [dict(r) for r in await client.query_all(_ROWS_SQL, params={"sets": part})]
    return rows

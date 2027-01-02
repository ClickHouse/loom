"""loom.label_items_gone and the reads of the label item upkeep (docs/architecture/labels.md,
"When items leave"): the label sets of a derived shadow that carry an item no list can admit
any more, and the live rows that carry those sets.

The worker walks every live label set that carries items in (shadow, id) order, from the
store that keeps the label sets (`label_item_upkeep_pg` under the Postgres memory
authority), and writes a set's row here when its state changes: live when it finds an item
of the set gone, `removed` once each item has a list again or the set is no longer live.
The table is ClickHouse under both authorities: it holds ids alone, and the worker's passes
write it again from the label sets. The worklist reads a shadow's live rows here, the longest
gone first, a page at a time or among one person's kept sets by id, and the memory heads that
carry their sets, from `loom.memory` under FINAL or
from Postgres, the rows of a set before those of the sets after it, so a listing cut at its
bound keeps the longest gone. No read applies a label scope and none reads content: the
rows read for nobody, and the listers name them only to the people who may delete them.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from datetime import datetime
from typing import Final, NamedTuple

from server.core import ch, ch_params, label_scope, pg, set_ids
from server.core.ch_writes import committed_insert_settings
from server.memory.store import label_item_upkeep_pg as pg_store

GONE: Final = "loom.label_items_gone"
# The migration that made the table: a build before it has no erasure step for it, so the
# upkeep writes it only once every live replica runs this one
# (`tests/unit/test_label_item_upkeep.py` ties the number to the file).
GONE_MIGRATION: Final = 498
# not a setting: the orgs one read takes, as the other label upkeep reads take them
ORGS_MAX: Final = 100_000
# not a setting: the label sets one step of a pass reads and checks
PAGE: Final = 1_000
# The items one step checks: as many as the item rows one request loads. A page ends
# before the set that would pass it, so a page of sets that each carry thousands of items
# reads no more of their mirrors, sources and documents than a read may.
PAGE_ITEMS: Final = label_scope.LABEL_ITEM_ROWS_LOADED_MAX
# not a setting: a shadow's gone sets one listing reads; past it the listing is capped
SETS_LISTED_MAX: Final = 10_000
# not a setting: the rows one listing reads; past it the listing is capped
ROWS_LISTED_MAX: Final = 10_000
# not a setting: the org's stored gone sets one step of a pass checks are still live
STORED_MAX: Final = 10_000

_ORGS_SQL: Final = """
SELECT DISTINCT org FROM loom.label_sets
WHERE item_set_id != 0 AND org NOT IN {refused:Array(String)}
LIMIT {limit:UInt32}
"""
_GONE_ORGS_SQL: Final = f"""
SELECT DISTINCT org FROM {GONE}
WHERE removed = 0 AND org NOT IN {{refused:Array(String)}}
LIMIT {{limit:UInt32}}
"""
# The org's live label sets that carry items, after the cursor, in key order. The cursor is
# spelled out column by column: the primary key prunes on that form, never on a tuple's `>`,
# so a page reads from the cursor on and a walk reads the org's sets once.
_SETS_SQL: Final = """
SELECT namespace, label_set_id, item_set_id, item_count
FROM loom.label_sets FINAL
WHERE org = {org:String}
  AND (namespace > {shadow:String}
       OR (namespace = {shadow:String} AND label_set_id > {after:UInt64}))
  AND removed = 0 AND item_set_id != 0
ORDER BY namespace, label_set_id
LIMIT {limit:UInt32}
"""
_STATES_SQL: Final = f"""
SELECT namespace, label_set_id, removed
FROM {GONE} FINAL
WHERE org = {{org:String}} AND (namespace, label_set_id) IN {{keys:Array(Tuple(String, UInt64))}}
"""
# The org's sets stored as gone after the cursor, in key order, the cursor spelled out as
# `_SETS_SQL` spells it.
_STORED_SQL: Final = f"""
SELECT namespace, label_set_id
FROM {GONE} FINAL
WHERE org = {{org:String}}
  AND (namespace > {{shadow:String}}
       OR (namespace = {{shadow:String}} AND label_set_id > {{after:UInt64}}))
  AND removed = 0
ORDER BY namespace, label_set_id
LIMIT {{limit:UInt32}}
"""
# A shadow's gone sets after the cursor (found_at, label_set_id), the longest gone first.
_GONE_IN_SQL: Final = f"""
SELECT label_set_id, found_at
FROM {GONE} FINAL
WHERE org = {{org:String}} AND namespace = {{shadow:String}} AND removed = 0
  AND (found_at, label_set_id) > ({{at:DateTime64(3)}}, {{after:UInt64}})
ORDER BY found_at, label_set_id
LIMIT {{limit:UInt32}}
"""
# Which of a shadow's sets are stored as gone, on the table's key.
_GONE_AMONG_SQL: Final = f"""
SELECT label_set_id, found_at
FROM {GONE} FINAL
WHERE org = {{org:String}} AND namespace = {{shadow:String}}
  AND label_set_id IN {{ids:Array(UInt64)}} AND removed = 0
LIMIT {{limit:UInt32}}
"""
# Where `gone_in` starts: before every set found gone.
GONE_START: Final = (datetime(1970, 1, 1), 0)
# The live heads of a shadow that carry one of the sets, those of a set before those of the
# sets after it in `ids`, each set's oldest first: ids, never content.
_ROWS_SQL: Final = """
SELECT toString(memory_id) AS memory_id, label_set_id, agent, created_at
FROM loom.memory FINAL
WHERE org = {org:String} AND namespace = {shadow:String}
  AND label_set_id IN {ids:Array(UInt64)} AND tombstoned_at IS NULL
ORDER BY indexOf({ids:Array(UInt64)}, label_set_id), created_at, memory_id
LIMIT {limit:UInt32}
"""


class CarriedSet(NamedTuple):
    """A live label set of a shadow that carries items: its key, its item set and how many
    items the label set counts."""

    shadow: str
    label_set_id: int
    item_set_id: int
    item_count: int


class HeadRow(NamedTuple):
    """A live head that carries a set: its id, its set, its writer agent and when it was
    first written. No content."""

    memory_id: str
    label_set_id: int
    agent: str
    created_at: datetime


async def orgs(*, refused: Collection[str]) -> list[str]:
    """Every org that holds a label set carrying items, or a set stored here as gone, but
    those `refused` names, sorted."""
    out: set[str] = set()
    params = {"refused": sorted(refused), "limit": ORGS_MAX}
    if pg.enabled():
        out.update(await pg_store.orgs(refused, ORGS_MAX))
    else:
        out.update(str(r["org"]) for r in await ch.get_client().query_all(_ORGS_SQL, params))
    out.update(str(r["org"]) for r in await ch.get_client().query_all(_GONE_ORGS_SQL, params))
    return sorted(out)


async def carried_sets(org: str, after: tuple[str, int], limit: int) -> list[CarriedSet]:
    """The org's live label sets that carry items, after `after` (shadow, label set id) in
    the store's key order, at most `limit`."""
    if pg.enabled():
        return [CarriedSet(*r) for r in await pg_store.carried_sets(org, after, limit)]
    shadow, last = after
    rows = await ch.get_client().query_all(
        _SETS_SQL, {"org": org, "shadow": shadow, "after": last, "limit": limit}
    )
    return [
        CarriedSet(
            str(r["namespace"]),
            int(r["label_set_id"]),
            int(r["item_set_id"]),
            int(r["item_count"]),
        )
        for r in rows
    ]


async def states(org: str, keys: Iterable[tuple[str, int]]) -> dict[tuple[str, int], bool]:
    """Each of `keys` (shadow, label set id) stored here, with whether it is stored as gone
    (live) or as back (`removed`). A key never stored is absent."""
    out: dict[tuple[str, int], bool] = {}
    for part in ch_params.chunks(sorted(set(keys))):
        rows = await ch.get_client().query_all(_STATES_SQL, {"org": org, "keys": part})
        out.update(
            ((str(r["namespace"]), int(r["label_set_id"])), not int(r["removed"])) for r in rows
        )
    return out


async def stored_gone(org: str, after: tuple[str, int], limit: int) -> list[tuple[str, int]]:
    """The org's sets stored as gone after `after` (shadow, label set id), in key order, at
    most `limit`."""
    shadow, last = after
    rows = await ch.get_client().query_all(
        _STORED_SQL, {"org": org, "shadow": shadow, "after": last, "limit": limit}
    )
    return [(str(r["namespace"]), int(r["label_set_id"])) for r in rows]


async def write_states(org: str, changes: Sequence[tuple[str, int, bool]]) -> None:
    """Store each (shadow, label set id, gone) of `changes`: a gone set live with the time
    it was found, one back again removed."""
    if not changes:
        return
    rows = [
        {"org": org, "namespace": shadow, "label_set_id": set_id, "removed": 0 if gone else 1}
        for shadow, set_id, gone in changes
    ]
    await ch.get_client().insert(GONE, rows, settings=committed_insert_settings())


async def gone_in(
    org: str,
    shadow: str,
    limit: int = SETS_LISTED_MAX,
    *,
    after: tuple[datetime, int] = GONE_START,
) -> dict[int, datetime]:
    """The sets of `shadow` stored as gone after `after` (when it was found, its id), each
    with when it was found, the longest gone first, at most `limit`: a page, the next one
    read after its last set."""
    at, last = after
    rows = await ch.get_client().query_all(
        _GONE_IN_SQL, {"org": org, "shadow": shadow, "at": at, "after": last, "limit": limit}
    )
    return {int(r["label_set_id"]): r["found_at"] for r in rows}


async def gone_among(org: str, shadow: str, label_set_ids: Iterable[int]) -> dict[int, datetime]:
    """Those of `label_set_ids`, sets of `shadow`, stored as gone, each with when it was
    found, the longest gone first: one statement per part of the ids that fits a form
    field, on the table's key."""
    found: list[tuple[datetime, int]] = []
    for part in ch_params.chunks(sorted({set_ids.u64(i) for i in label_set_ids if i})):
        rows = await ch.get_client().query_all(
            _GONE_AMONG_SQL, {"org": org, "shadow": shadow, "ids": part, "limit": len(part)}
        )
        found += [(r["found_at"], int(r["label_set_id"])) for r in rows]
    return {i: at for at, i in sorted(found)}


async def rows_carrying(
    org: str, shadow: str, label_set_ids: Iterable[int], limit: int = ROWS_LISTED_MAX
) -> list[HeadRow]:
    """The live heads of `shadow` that carry one of `label_set_ids`, at most `limit`: those
    of a set before those of the sets after it in `label_set_ids`, each set's oldest first,
    so a cut at `limit` keeps the rows of the first sets. From Postgres under its memory
    authority, else `loom.memory` under FINAL, one statement per part of the ids that fits a
    form field until `limit` rows are read. No label scope: the caller names them only to
    who may delete them."""
    ids = list(dict.fromkeys(set_ids.u64(i) for i in label_set_ids if i))
    if not ids:
        return []
    if pg.enabled():
        return [HeadRow(*r) for r in await pg_store.rows_carrying(org, shadow, ids, limit)]
    out: list[HeadRow] = []
    for part in ch_params.chunks(ids):
        rows = await ch.get_client().query_all(
            _ROWS_SQL, {"org": org, "shadow": shadow, "ids": part, "limit": limit - len(out)}
        )
        out += [
            HeadRow(str(r["memory_id"]), int(r["label_set_id"]), str(r["agent"]), r["created_at"])
            for r in rows
        ]
        if len(out) >= limit:
            break
    return out

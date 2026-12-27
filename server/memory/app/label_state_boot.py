"""The one-time steps `heads_copied:label_sets` and `heads_copied:label_removals` of the
first boot under the Postgres authority (`boot.MODE_STEPS`, `server/core/mode_steps.py`).

Under the Postgres authority the label state is Postgres's
(`server/memory/store/label_sets_pg.py`). A deployment moved from the ClickHouse authority
holds what its labelled writes stored before the move in ClickHouse's `loom.label_sets` and
`loom.label_removals`, which are not partitioned. Without it, a shadow row stored before the
move would be served to no one, since its label set is not found, and a row that carries a
removal entry the summary lacks would reach the readers the removal keeps it from. Each step
copies its table a page at a time in its key order (`boot_copies.walk`), every row as it is,
a removed set and a cleared entry too, so an entry stored again keeps its estimate. A page of
label sets brings the rows of the item sets its sets carry (`loom.label_item_sets`) in the
same transaction: a set copied without them would load short and be read by no one. The last
page also brings the copy of its items each disclosure's audit row names, which no label set
carries (`labels.record_opaque_item_set`): the Disclosures list reads a disclosure's items
through it, and would count them as erased without it.

A row of a namespace an unfinished erasure will erase is left out: a namespace erasure
names each target's shadow too, so a label set goes by its shadow's target. So is a label
set that holds the person entry of a user an unfinished erasure will erase, and an item of
a mirror an unfinished erasure will erase (an item belongs to its mirror's namespace). A
row whose key or entries Postgres cannot store is left out, since no request under the
Postgres authority can address it; an actor it cannot store is copied with U+FFFD in its
place. Both are counted in the log. A set left without an item either way loads short and
is read by no one.

The steps clear nothing: the ClickHouse rows stay, and the sagas' ClickHouse steps
(`server/erasure/store/steps_labels.py`) and an org's deletion still delete them there. A
Postgres restore to a point before a step passed runs it again from them.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from server.core import boot_copies, label_scope, mode_steps, naming, pg
from server.erasure.domain.scopes import Unfinished
from server.memory.store import declassify as declassify_store
from server.memory.store import label_item_sets, label_item_sets_pg, label_sets_pg

log = logging.getLogger("loom.memory.label_state_boot")

SETS = "heads_copied:label_sets"
REMOVALS = "heads_copied:label_removals"


def _erased_set(unfinished: Unfinished, row: Mapping[str, Any]) -> bool:
    """Whether an unfinished erasure reaches a label set: its shadow's target, or a user
    whose person entry it holds."""
    target = naming.target_of(str(row["namespace"]))
    users = [
        e.removeprefix(label_scope.PERSON_ENTRY_PREFIX)
        for e in row["input_namespaces"]
        if label_scope.is_person_entry(e)
    ]
    return any(unfinished.covers(row["org"], target, user) for user in ("-", *users))


def _step(
    ch: Any,
    unfinished: Unfinished,
    table: str,
    key: Sequence[str],
    texts: Sequence[str],
    columns: Sequence[str],
    erased: Callable[[Mapping[str, Any]], bool],
    copy: Callable[[Any, list[dict[str, Any]]], Awaitable[int]],
    items: Callable[[list[dict[str, Any]]], Awaitable[list[dict[str, Any]]]] | None = None,
) -> mode_steps.Step:
    """The step that copies `table`'s rows that no unfinished erasure reaches (`erased`)
    and whose key's text columns (`texts`) and entries Postgres can store, by `copy`, after
    the item set rows `items` reads for them. Refused by `Unfinished.refuse_unread` while
    the ledger holds a scope it cannot read: left out, that org's rows would be lost for
    good. A session scope reaches no row, nor does a speaker scope (`Unfinished`)."""
    unfinished.refuse_unread()

    async def page(after: Any) -> mode_steps.Page:
        rows, last = await boot_copies.walk(ch, table, key, columns, after)
        kept = [r for r in rows if not erased(r)]
        storable = [
            r
            for r in kept
            if not pg.unstorable_key([str(r[c]) for c in texts])
            and not pg.unstorable(list(r.get("input_namespaces") or ()))
        ]
        if len(storable) < len(kept):
            log.warning(
                "%s copy: %d row(s) whose key or entries Postgres cannot store left out",
                table,
                len(kept) - len(storable),
            )
        if replaced := sum(1 for r in storable if pg.unstorable(str(r["actor"]))):
            log.warning(
                "%s copy: %d row(s) copied with U+FFFD for an actor Postgres cannot store",
                table,
                replaced,
            )
        copied = [{**r, "actor": boot_copies.storable_text(str(r["actor"]))} for r in storable]
        carried = await items(copied) if items is not None else []

        async def insert(conn: Any) -> int:
            await label_item_sets_pg.copy_rows(conn, carried)
            return await copy(conn, copied)

        return mode_steps.Page(insert, last)

    return mode_steps.Step(page)


async def _carried_items(
    ch: Any, unfinished: Unfinished, sets: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The rows of the item sets `sets` carry (`_item_rows`)."""
    wanted = {(str(r["org"]), int(r["item_set_id"])) for r in sets if int(r["item_set_id"])}
    return await _item_rows(ch, unfinished, wanted)


async def _item_rows(
    ch: Any, unfinished: Unfinished, wanted: set[tuple[str, int]]
) -> list[dict[str, Any]]:
    """The rows of the item sets `wanted` names by (org, set id) that no unfinished erasure
    reaches and whose texts Postgres can store."""
    if not wanted:
        return []
    rows = await label_item_sets.rows_of(ch, wanted)
    kept = [r for r in rows if not unfinished.covers(r["org"], r["mirror"], "-")]
    storable = [r for r in kept if not pg.unstorable([str(r["mirror"]), str(r["source_uri"])])]
    if len(storable) < len(kept):
        log.warning(
            "loom.label_item_sets copy: %d item(s) Postgres cannot store left out",
            len(kept) - len(storable),
        )
    return storable


def sets_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """`heads_copied:label_sets`, with the item sets the copied sets carry, and on its last
    page the copies of items the disclosures name (`declassify_store.disclosed_sets`)."""
    step = _step(
        ch,
        unfinished,
        "loom.label_sets",
        label_sets_pg.SET_KEY,
        label_sets_pg.SET_TEXT_KEY,
        label_sets_pg.SET_COLUMNS,
        lambda row: _erased_set(unfinished, row),
        label_sets_pg.copy_sets,
        lambda sets: _carried_items(ch, unfinished, sets),
    )

    async def page(after: Any) -> mode_steps.Page:
        sets = await step.page(after)
        if sets.last is not None:
            return sets
        disclosed = await _item_rows(ch, unfinished, await declassify_store.disclosed_sets(ch))

        async def insert(conn: Any) -> int:
            await label_item_sets_pg.copy_rows(conn, disclosed)
            return await sets.insert(conn) if sets.insert is not None else 0

        return mode_steps.Page(insert, None)

    return mode_steps.Step(page)


def removals_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """`heads_copied:label_removals`. An entry names a namespace, never a person, so only
    its target's erasure reaches it."""
    return _step(
        ch,
        unfinished,
        "loom.label_removals",
        label_sets_pg.REMOVAL_KEY,
        label_sets_pg.REMOVAL_TEXT_KEY,
        label_sets_pg.REMOVAL_COLUMNS,
        lambda row: unfinished.covers(row["org"], row["namespace"], "-"),
        label_sets_pg.copy_removals,
    )

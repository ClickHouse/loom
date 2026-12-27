"""Rows that read for nobody once an item of their label left Loom, in this process over HTTP
(`disclosure_world`).

Bot w's two rows in `eng` carry `P`, and x keeps a row drawn from `P`. Once `P`'s document
is gone (`supersede_p`), one check of the org's label sets, as the upkeep's pass makes it,
stores their sets as gone: the worklist lists x's kept row to x, and the labelled rows to
x, an admin of `eng`, never to r, who reads `eng`. `memory.delete_unreadable` deletes each
for who may, refuses a row whose items are all still there, and answers any other caller,
and any other id, as for a missing row. The cases read the stored rows from ClickHouse, so
they skip under the Postgres authority, as `served` does.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from server.memory.app import items_gone
from server.memory.store import label_item_upkeep as upkeep_store
from tests.integration.disclosure_world import (  # noqa: F401 — fixture reuse
    ENG,
    SHADOW,
    Disclosing,
    disclosing,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

GONE = "label_item_gone"


async def _check(d: Disclosing) -> dict[str, int]:
    """One walk of the org's label sets that carry items, as a pass of the upkeep makes it."""
    sets = await upkeep_store.carried_sets(d.w.org, ("", 0), upkeep_store.PAGE)
    return dict(await items_gone.check_sets(d.w.org, sets))


async def _listed(d: Disclosing, who: str) -> dict[str, dict[str, Any]]:
    """The `label_item_gone` entries `who` is listed in `eng`, by memory id."""
    r = await d.call(who, "namespace.worklist", {"namespace": ENG, "kinds": [GONE], "limit": 100})
    assert r.status_code == 200, r.text
    return {e["ref"]: e for e in r.json()["entries"] if e["kind"] == GONE}


async def _delete(d: Disclosing, who: str, memory_id: str) -> dict[str, Any]:
    r = await d.call(who, "memory.delete_unreadable", {"namespace": ENG, "memory_id": memory_id})
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _bot_rows(d: Disclosing) -> list[str]:
    """The ids of bot w's live rows in the shadow, by key."""
    rows = await d.w.store.query_all(
        "SELECT toString(memory_id) AS id FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {shadow:String}"
        " AND memory_key IN ('pricing', 'roadmap') AND tombstoned_at IS NULL"
        " ORDER BY memory_key SETTINGS select_sequential_consistency = 1",
        {"org": d.w.org, "shadow": SHADOW},
    )
    return [str(r["id"]) for r in rows]


async def _live(d: Disclosing, memory_id: str) -> bool:
    rows = await d.w.store.query_all(
        "SELECT count() AS n FROM loom.memory FINAL WHERE org = {org:String}"
        " AND toString(memory_id) = {id:String} AND tombstoned_at IS NULL"
        " SETTINGS select_sequential_consistency = 1",
        {"org": d.w.org, "id": memory_id},
    )
    return int(rows[0]["n"]) > 0


async def test_the_rows_whose_item_left_are_listed_to_who_may_delete_them(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    d, w = disclosing, disclosing.w
    kept = await d.kept("kept-plan", w.item_p)
    labelled = await _bot_rows(d)
    assert len(labelled) == 2, labelled
    # While `P` is there, nothing is gone and no row is deleted.
    assert (await _check(d))["gone"] == 0
    assert await _listed(d, "xd") == {}
    assert await _delete(d, "xd", labelled[0]) == {"deleted": False}
    assert await _live(d, labelled[0])

    await w.supersede_p()
    found = await _check(d)
    assert found["gone"] == 2, found  # the bot rows' set and x's kept set
    # A second check stores nothing again.
    assert (await _check(d))["gone"] == 0

    listed = await _listed(d, "xd")
    assert set(listed) == {kept, *labelled}, listed
    assert (listed[kept]["state"], listed[kept]["label"]) == ("kept", "kept in your own scope")
    for memory_id in labelled:
        assert (listed[memory_id]["state"], listed[memory_id]["label"]) == ("labelled", "")
        assert listed[memory_id]["target_key"] == memory_id
    # Neither row is r's to delete: r reads `eng` and keeps nothing there.
    assert await _listed(d, "r") == {}

    assert await _delete(d, "xd", labelled[0]) == {"deleted": True}
    assert await _delete(d, "xd", kept) == {"deleted": True}
    assert not await _live(d, labelled[0]) and not await _live(d, kept)
    assert await _live(d, labelled[1])
    # A delete again finds no row.
    assert await _delete(d, "xd", kept) == {"deleted": False}
    assert set(await _listed(d, "xd")) == {labelled[1]}


async def test_memory_delete_unreadable_out_of_reach_answers_as_missing(
    disclosing: Disclosing,  # noqa: F811
) -> None:
    """A reader of `eng` that may not delete a row is answered as for an id no row holds,
    and the row stays."""
    d, w = disclosing, disclosing.w
    kept = await d.kept("kept-plan", w.item_p)
    labelled = await _bot_rows(d)
    await w.supersede_p()
    await _check(d)
    missing = str(uuid.uuid4())
    for who in ("r", "l"):
        answers = [await _delete(d, who, i) for i in (kept, labelled[0], missing)]
        assert answers == [{"deleted": False}] * 3, (who, answers)
    assert await _live(d, kept) and await _live(d, labelled[0])
    # An id that is no UUID is answered the same.
    assert await _delete(d, "r", "not-a-memory-id") == {"deleted": False}

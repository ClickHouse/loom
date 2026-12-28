"""A label re-pointed from a retired item to its survivor, in this process over HTTP
(`per_item_world`).

Bot w's two rows of `eng~derived` carry `P`, whose list names x and l. Re-pointing `P` to
`Q`, whose list names x alone, stores their label set again with `Q` in place of `P`, and a
version of each row under it: the rows then read for x alone. A mapping of an item to
itself re-points nothing, and a second call finds nothing left to re-point. The cases read
the stored rows from ClickHouse, so they skip under the Postgres authority, as `served`
does.
"""

from __future__ import annotations

import pytest

from server.core.label_scope import ItemRef
from server.memory.app import labels
from tests.integration.per_item_world import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    ROWS,
    SHADOW,
    PerItemWorld,
    per_item,
    served,
)

pytestmark = pytest.mark.asyncio


async def _got(w: PerItemWorld, who: str) -> set[str]:
    """The rows `memory.get` serves `who`, by key."""
    found = set()
    for key in ROWS:
        body = {"namespace": ENG, "agent": AGENT, "memory_key": key, "include_per_item": True}
        if (await w.ok(who, "memory.get", body))["found"]:
            found.add(key)
    return found


async def _carried(w: PerItemWorld) -> set[ItemRef]:
    """The items the live rows of the shadow carry, through their label sets."""
    rows = await w.store.query_all(
        "SELECT i.mirror AS mirror, i.source_uri AS source_uri"
        " FROM loom.memory AS m FINAL"
        " INNER JOIN loom.label_sets AS s FINAL"
        " ON s.org = m.org AND s.namespace = m.namespace AND s.label_set_id = m.label_set_id"
        " INNER JOIN loom.label_item_sets AS i FINAL"
        " ON i.org = s.org AND i.item_set_id = s.item_set_id"
        " WHERE m.org = {org:String} AND m.namespace = {shadow:String}"
        " AND m.tombstoned_at IS NULL"
        " SETTINGS select_sequential_consistency = 1",
        {"org": w.org, "shadow": SHADOW},
    )
    return {ItemRef(str(r["mirror"]), str(r["source_uri"])) for r in rows}


async def _set_writers(w: PerItemWorld) -> set[str]:
    """The actors stamped on the label sets the live rows of the shadow carry."""
    rows = await w.store.query_all(
        "SELECT DISTINCT s.actor AS actor"
        " FROM loom.memory AS m FINAL"
        " INNER JOIN loom.label_sets AS s FINAL"
        " ON s.org = m.org AND s.namespace = m.namespace AND s.label_set_id = m.label_set_id"
        " WHERE m.org = {org:String} AND m.namespace = {shadow:String}"
        " AND m.tombstoned_at IS NULL"
        " SETTINGS select_sequential_consistency = 1",
        {"org": w.org, "shadow": SHADOW},
    )
    return {str(r["actor"]) for r in rows}


async def test_a_repointed_label_reads_under_the_survivors_list(
    per_item: PerItemWorld,  # noqa: F811
) -> None:
    w = per_item
    assert await _got(w, "l") == set(ROWS)
    assert await labels.repoint_items(w.org, {w.item_p: w.item_p}) == 0

    assert await labels.repoint_items(w.org, {w.item_p: w.item_q}) == len(ROWS)
    assert await _carried(w) == {w.item_q}
    # The set the pass stored names no principal as its writer.
    assert await _set_writers(w) == {labels.REPOINT_ACTOR}
    assert await _got(w, "x") == set(ROWS)
    assert await _got(w, "l") == set()
    # The rows carry the old set no more.
    assert await labels.repoint_items(w.org, {w.item_p: w.item_q}) == 0

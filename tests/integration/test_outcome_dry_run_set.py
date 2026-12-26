"""A dry run of a write drawn from per-item reads answers its outcome and stores nothing, in
this process over HTTP (`per_item_writes`): x read the copy `Q`, whose list names x alone.

The dry run answers the write kept for x, as the write itself then is, and leaves no row,
no label set and no item set behind.
"""

from __future__ import annotations

import pytest

from server.core import label_scope
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    ENG,
    SHADOW,
    Writes,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

TEXT = "The export screen ships first."


async def _count(at: Writes, sql: str, **params: object) -> int:
    row = await at.w.store.query_one(
        f"{sql} SETTINGS select_sequential_consistency = 1", {"org": at.w.org, **params}
    )
    return int(row["n"]) if row else 0


async def test_a_dry_run_answers_the_outcome_and_stores_nothing(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    item_set = label_scope.item_set_id([w.item_q])
    sets = "SELECT count() AS n FROM loom.label_sets FINAL WHERE org = {org:String}"
    before = await _count(writes, sets)
    await writes.read(w.item_q)
    dry = await writes.ok("dry", TEXT, dry_run=True)
    assert dry["withheld"]["reason"] == "derived_from_mirror", dry
    assert dry["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}
    assert await writes.heads("dry") == []
    assert await _count(writes, sets) == before
    items = (
        "SELECT count() AS n FROM loom.label_item_sets FINAL"
        " WHERE org = {org:String} AND item_set_id = {id:UInt64}"
    )
    assert await _count(writes, items, id=item_set) == 0
    out = await writes.ok("dry", TEXT)
    assert out["withheld"] == dry["withheld"], out
    (head,) = await writes.heads("dry")
    assert (head["namespace"], int(head["item_set_id"])) == (SHADOW, item_set)
    assert await _count(writes, items, id=item_set) == 1

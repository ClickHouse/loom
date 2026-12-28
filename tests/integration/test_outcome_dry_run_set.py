"""A dry run of a write drawn from per-item reads answers its outcome and stores nothing, in
this process over HTTP (`per_item_writes`): x read the copy `Q`, whose list names x alone.

The dry run answers the write kept for x, as the write itself then is, and leaves no row,
no label set and no item set behind. A dry run is checked as if no row whose label carries
items were there: x's dry run of the text of x's kept note, its only close row, names no
peer and no duplicate and records no read, while the write itself names the note. A dry
run of x's second sign-in, which read nothing per-item, still names a close row that
carries no item.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.core import label_scope
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    R1,
    SHADOW,
    Writes,
    labelled_reads,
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


NOTE = "Vendor invoices settle on the fifth business day of each month."
PLAIN = "Badge photos are retaken every spring at the front desk."


async def test_a_dry_run_is_checked_against_no_row_whose_label_carries_items(
    writes: Writes,  # noqa: F811
    mint_test_token: Any,
) -> None:
    w = writes.w
    await writes.read(w.item_q)
    sure = {"memory_type": "semantic", "wait_for_verdict": True}
    note = await writes.ok("kept-invoices", NOTE, **sure)
    assert note["withheld"]["kept_in"] is not None, note

    reads = "SELECT count() AS n FROM loom.run_reads WHERE org = {org:String}"
    before = await _count(writes, reads)
    dry = await writes.ok("probe", NOTE, dry_run=True, **sure)
    assert dry["withheld"]["kept_in"] == note["withheld"]["kept_in"], dry
    assert (dry["conflict_verdict"], dry["peers"], dry["duplicate_of"]) == ("clear", [], ""), dry
    shown = json.dumps(dry)
    assert note["memory_id"] not in shown and "kept-invoices" not in shown
    assert await _count(writes, reads) == before
    assert await writes.heads("probe") == []

    w.tokens["x2"] = mint_test_token(
        org=w.org,
        namespaces=[ENG, R1],
        roles=["writer"],
        subject="x",
        is_service_account=False,
        session_id="s-per-item-second",
        first_party=True,
    )

    async def save(key: str, value: str, **more: Any) -> dict[str, Any]:
        body = {"namespace": ENG, "agent": AGENT, "memory_key": key, "value": value}
        return dict(await w.ok("x2", "memory.set", {**body, **sure, **more}))

    plain = await save("plain-badges", PLAIN)
    assert plain["withheld"] is None, plain
    near = await save("probe-badges", PLAIN, dry_run=True)
    assert [p["memory_id"] for p in near["peers"]] == [plain["memory_id"]], near

    out = await writes.ok("probe", NOTE, **sure)
    assert note["memory_id"] in [p["memory_id"] for p in out["peers"]], out

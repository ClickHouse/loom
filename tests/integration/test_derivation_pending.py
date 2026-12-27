"""A write drawn from per-item reads whose items cannot be known or stored is refused 503
`derivation_pending` and stores nothing, in this process over HTTP (`per_item_writes`).

x's writer identity key lost item reads: the write cannot tell what it drew on. The item
set of a write cannot be stored: neither the row nor its label set is.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.store import label_item_sets
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    SHADOW,
    Writes,
    detail,
    labelled_reads,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio


async def _shadow_sets(at: Writes) -> int:
    row = await at.w.store.query_one(
        "SELECT count() AS n FROM loom.label_sets FINAL"
        " WHERE org = {org:String} AND namespace = {shadow:String}"
        " SETTINGS select_sequential_consistency = 1",
        {"org": at.w.org, "shadow": SHADOW},
    )
    return int(row["n"]) if row else 0


async def test_a_key_that_lost_item_reads_holds_the_write(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    await writes.read(w.item_p)
    await writes.lose_reads()
    r = await writes.set("pending", "Drawn on reads the record lost.")
    assert (r.status_code, detail(r)["reason"]) == (503, "derivation_pending"), r.text
    assert await writes.heads("pending") == []


async def test_an_item_set_that_cannot_be_stored_stores_nothing(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = writes.w
    before = await _shadow_sets(writes)

    async def refuse(*_: Any, **__: Any) -> None:
        raise RuntimeError("the item sets cannot be written")

    monkeypatch.setattr(label_item_sets, "insert_set", refuse)
    await writes.read(w.item_q)
    r = await writes.set("unstored", "Drawn on the roadmap.")
    assert (r.status_code, detail(r)["reason"]) == (503, "derivation_pending"), r.text
    assert await writes.heads("unstored") == []
    assert await _shadow_sets(writes) == before

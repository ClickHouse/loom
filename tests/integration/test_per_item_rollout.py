"""A write drawn from per-item reads waits for every live replica to run the build that
keeps a row's items on each write over it, and the one that leaves a person's kept version
beside the shared one, in this process over HTTP (`per_item_writes`).

While a replica runs below `label_scope.PER_ITEM_WRITE_MIGRATION`, or below
`label_scope.KEPT_SIDES_MIGRATION`, x's write after a restricted read is refused 503
`rollout_incomplete` and stores nothing, while a write drawn from no item is stored; once
the fleet runs both, the same write is kept for x.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.core import instances
from server.core.label_scope import KEPT_SIDES_MIGRATION, PER_ITEM_WRITE_MIGRATION
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    ENG,
    SHADOW,
    Writes,
    detail,
    labelled_reads,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio


def _fleet(monkeypatch: pytest.MonkeyPatch, *, below: int) -> None:
    """Every live replica runs each migration below `below`, and none at or above it."""

    async def state(ch: Any, migration: int) -> bool | None:
        return migration < below

    monkeypatch.setattr(instances, "fleet_state", state)
    instances._fleet.clear()


@pytest.mark.parametrize("gate", [PER_ITEM_WRITE_MIGRATION, KEPT_SIDES_MIGRATION])
async def test_an_attributed_write_waits_for_the_write_gates(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    gate: int,
) -> None:
    w = writes.w
    _fleet(monkeypatch, below=gate)
    # Before any restricted read, x's write is attributed to no item.
    assert (await writes.ok("plain", "No item read."))["withheld"] is None
    await writes.read(w.item_p)
    r = await writes.set("gated", "Drawn on the price list.")
    assert r.status_code == 503, r.text
    assert (detail(r)["code"], detail(r)["reason"]) == ("OVERLOADED", "rollout_incomplete")
    assert await writes.heads("gated") == []
    _fleet(monkeypatch, below=KEPT_SIDES_MIGRATION + 1)
    out = await writes.ok("gated", "Drawn on the price list.")
    assert out["withheld"]["kept_in"] == {"namespace": ENG, "user_id": "x"}, out
    (head,) = await writes.heads("gated")
    assert head["namespace"] == SHADOW

"""A disclosure waits for every live replica to run the build that keeps a row's items on
each write over it, and the one that leaves a person's kept version beside the shared one,
in this process over HTTP (`disclosure_world`).

While a live replica runs neither build, or the first and not the second, the preview and
the confirm answer 503 `OVERLOADED`, reason `rollout_incomplete`, with a retry in 30
seconds, and store, audit and journal nothing; once every replica runs both, the same
confirm is stored.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.core import instances
from server.core.label_scope import KEPT_SIDES_MIGRATION, PER_ITEM_WRITE_MIGRATION
from tests.integration.disclosure_world import (  # noqa: F401 — fixture reuse
    Disclosing,
    detail,
    disclosing,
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


async def test_a_disclosure_waits_for_the_fleet(
    disclosing: Disclosing,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d, w = disclosing, disclosing.w
    memory_id = await d.labelled("gated-note", w.item_p)
    r = await d.preview(memory_id)
    assert r.status_code == 200, r.text
    preview = r.json()["disclosure_preview"]
    # A fleet below the first mark, then one that runs it and not the second: a gate that
    # read the first mark alone would store under the second fleet.
    for below in (PER_ITEM_WRITE_MIGRATION, KEPT_SIDES_MIGRATION):
        _fleet(monkeypatch, below=below)
        for refused in (await d.preview(memory_id), await d.confirm(memory_id, preview)):
            assert refused.status_code == 503, (below, refused.text)
            got = detail(refused)
            assert (got["code"], got["reason"]) == ("OVERLOADED", "rollout_incomplete")
            assert refused.headers.get("Retry-After") == "30"
        assert not await d.writes.served("r", "gated-note"), below
        assert await d.audit_rows() == [] and await d.journal_rows() == [], below
    _fleet(monkeypatch, below=KEPT_SIDES_MIGRATION + 1)
    done = await d.confirm(memory_id, preview)
    assert done.status_code == 200 and done.json()["updated"] is True, done.text
    assert await d.writes.served("r", "gated-note")

"""A kept row past `write_label_max_items`, in this process over HTTP
(`disclosure_world`): x read the copies `P` and `Q`, so x's write is kept for x however it
asks to be stored. The row's label offers its disclosure to `eng` and no share, and the
disclosure's preview names both items; its confirm publishes the row to every reader of
`eng`.
"""

from __future__ import annotations

import pytest

from server.settings import settings
from tests.integration.disclosure_world import (  # noqa: F401 — fixture reuse
    ENG,
    TEXT,
    Disclosing,
    disclosing,
    item_id,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio


async def test_a_row_past_the_item_width_is_disclosed_with_every_item(
    disclosing: Disclosing,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d, w = disclosing, disclosing.w
    monkeypatch.setattr(settings, "write_label_max_items", 1)
    await d.writes.read(w.item_p, w.item_q)
    out = await d.writes.ok("wide-note", TEXT, per_item_outcome="labelled")
    assert out["withheld"]["reason"] == "per_item_label_too_wide", out
    memory_id = str(out["memory_id"])
    got = await d.call("xd", "memory.get_by_id", {"memory_id": memory_id})
    assert got.status_code == 200, got.text
    label = got.json()["label"]
    assert (label["can_disclose"], label["disclosure_target"]) == (True, ENG), label
    assert label.get("can_share", False) is False, label
    preview = await d.disclose(memory_id)
    assert sorted(preview["items"]) == sorted([item_id(w.item_p), item_id(w.item_q)])
    assert preview["item_count"] == 2
    for who in ("l", "r"):
        assert await d.writes.served(who, "wide-note", user_id="x"), who

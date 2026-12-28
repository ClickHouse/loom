"""The bounds on a write drawn from per-item reads, in this process over HTTP
(`per_item_writes`): x read the copies `P` and `Q`.

Past `write_label_max_items` the write is kept for x, with the reason that names the
width. Past `kept_label_max_items` it is refused 422 `per_item_label_over_limit`, cause
`kept_limit`, with the text and next step the reference pins, which the Python SDK raises
as `LabelRefused` naming no namespace, and the key's current version is unchanged.
"""

from __future__ import annotations

from typing import Any

import pytest
from loom.errors import LabelRefused, from_response

from server.core.errors import PER_ITEM_OVER_KEPT_LIMIT_NEXT, PER_ITEM_OVER_KEPT_LIMIT_TEXT
from server.settings import settings
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    ENG,
    SHADOW,
    Writes,
    detail,
    kept_entries,
    labelled_reads,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio


async def test_a_write_past_the_item_width_is_kept_for_its_person(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = writes.w
    monkeypatch.setattr(settings, "write_label_max_items", 1)
    await writes.read(w.item_p, w.item_q)
    out = await writes.ok("wide", "Both documents agree on the date.", per_item_outcome="labelled")
    held = out["withheld"]
    assert held["reason"] == "per_item_label_too_wide", out
    assert held["kept_in"] == {"namespace": ENG, "user_id": "x"}
    (head,) = await writes.heads("wide")
    assert (head["namespace"], kept_entries(head["entries"])) == (SHADOW, ["user:x#kept"])
    assert await writes.items_of(int(head["item_set_id"])) == {w.item_p, w.item_q}


async def test_past_the_kept_limit_nothing_is_stored(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = writes.w
    first: dict[str, Any] = await writes.ok("limited", "Before any restricted read.")
    assert first["withheld"] is None
    monkeypatch.setattr(settings, "kept_label_max_items", 1)
    await writes.read(w.item_p, w.item_q)
    r = await writes.set("limited", "After reading both documents.")
    assert r.status_code == 422, r.text
    got = detail(r)
    assert (got["reason"], got["cause"]) == ("per_item_label_over_limit", "kept_limit")
    assert (got["message"], got["next_step"]) == (
        PER_ITEM_OVER_KEPT_LIMIT_TEXT,
        PER_ITEM_OVER_KEPT_LIMIT_NEXT,
    )
    err = from_response(r.json(), r.status_code)
    assert type(err) is LabelRefused
    assert (err.reason, err.namespaces, err.detail["cause"]) == (
        "per_item_label_over_limit",
        (),
        "kept_limit",
    )
    (head,) = await writes.heads("limited")
    assert (head["namespace"], head["value"]) == (ENG, "Before any restricted read.")

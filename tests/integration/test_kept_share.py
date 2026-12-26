"""A person shares a row kept in their own scope with `memory.update_by_id` and
`per_item_outcome: labelled`, in this process over HTTP (`per_item_writes`): x read the
copy `P`, whose list names x and l, and keeps a row in `eng`, which r reads too.

The share stores the row's next version without x's kept entry and with `P`'s item: l
reads it, r does not, and the answer counts r. Beside a shared version of the key under
x's user, the share becomes the key's one current version. A revision with no option
keeps the row kept. Past `write_label_max_items` the share is refused `share_width` with
nothing stored, and from a token of x's that cannot write `eng` it is refused 403. A share
that also sends a value is refused `share_changes`, and one into `eng` once an agent may
read it, whose readers no list names, answers `withheld` with the labelled message and
counts none.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.core.errors import PER_ITEM_SHARE_TOO_WIDE_NEXT, PER_ITEM_SHARE_TOO_WIDE_TEXT
from server.memory.api.models_labels import WITHHELD_MESSAGES
from server.settings import settings
from tests.integration._resources import grant_rows
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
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

SHARED = "Invoices close on the third working day."
KEPT = "Invoices close on the fifth working day this quarter."


async def _kept(ws: Writes, *, beside: bool = False) -> str:
    """x's kept row of `close` under x's user, beside a shared one written first when
    `beside`; its memory id."""
    if beside:
        await ws.ok("close", SHARED, user_id="x")
    await ws.read(ws.w.item_p)
    out = await ws.ok("close", KEPT, user_id="x")
    assert out["withheld"]["reason"] == "derived_from_mirror", out
    return str(out["memory_id"])


async def _share(ws: Writes, memory_id: str, who: str = "xw", **more: Any) -> Any:
    body = {"memory_id": memory_id, "per_item_outcome": "labelled", **more}
    return await ws.w.http.post(
        "/v1/memory.update_by_id",
        json={"org": ws.w.org, **body},
        headers={"Authorization": f"Bearer {ws.w.tokens[who]}"},
    )


async def _sides(ws: Writes) -> list[tuple[str, str, bool]]:
    rows = await ws.heads("close")
    return sorted((r["namespace"], r["value"], bool(kept_entries(r["entries"]))) for r in rows)


async def _value(ws: Writes, who: str) -> str | None:
    body = {"namespace": ENG, "agent": AGENT, "memory_key": "close", "user_id": "x"}
    got = await ws.w.ok(who, "memory.get", body)
    return str(got["value"]) if got["found"] else None


async def test_a_share_serves_the_readers_its_items_admit_and_counts_the_rest(
    writes: Writes,  # noqa: F811
) -> None:
    memory_id = await _kept(writes)
    r = await _share(writes, memory_id)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["updated"] and (out["withheld"], out["withheld_from_readers"]) == (None, 1), out
    (head,) = await writes.heads("close")
    assert (head["namespace"], head["user_id"]) == (SHADOW, "x")
    assert kept_entries(head["entries"]) == []
    assert await writes.items_of(int(head["item_set_id"])) == {writes.w.item_p}
    assert await _value(writes, "l") == KEPT
    assert await _value(writes, "r") is None


async def test_a_shared_kept_revision_is_the_keys_one_current_version(
    writes: Writes,  # noqa: F811
) -> None:
    memory_id = await _kept(writes, beside=True)
    assert await _value(writes, "r") == SHARED
    r = await _share(writes, memory_id)
    assert r.status_code == 200, r.text
    assert await _sides(writes) == [(SHADOW, KEPT, False)]
    assert await _value(writes, "l") == KEPT
    assert await _value(writes, "r") is None


async def test_a_revision_with_no_option_keeps_the_row_kept(
    writes: Writes,  # noqa: F811
) -> None:
    memory_id = await _kept(writes, beside=True)
    body = {"memory_id": memory_id, "value": f"{KEPT} Checked."}
    assert (await writes.w.ok("xw", "memory.update_by_id", body))["updated"]
    assert await _sides(writes) == sorted(
        [(ENG, SHARED, False), (SHADOW, f"{KEPT} Checked.", True)]
    )
    assert await _value(writes, "r") == SHARED


async def test_a_share_past_its_width_is_refused_and_stores_nothing(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    memory_id = await _kept(writes, beside=True)
    before = await _sides(writes)
    monkeypatch.setattr(settings, "write_label_max_items", 0)
    r = await _share(writes, memory_id)
    assert r.status_code == 422, r.text
    got = detail(r)
    assert (got["reason"], got["cause"]) == ("per_item_label_over_limit", "share_width")
    assert got["next_step"] == PER_ITEM_SHARE_TOO_WIDE_NEXT
    assert PER_ITEM_SHARE_TOO_WIDE_TEXT in r.text and writes.w.item_p.source_uri not in r.text
    assert await _sides(writes) == before
    assert await _value(writes, "r") == SHARED


async def test_a_share_from_a_token_that_cannot_write_the_target_is_refused(
    writes: Writes,  # noqa: F811
) -> None:
    """x's viewer token reads the kept row and cannot write `eng`: the share is refused 403,
    names no item and stores nothing; r's is answered as for a missing row."""
    memory_id = await _kept(writes, beside=True)
    before = await _sides(writes)
    r = await _share(writes, memory_id, who="x")
    assert (r.status_code, detail(r)["reason"]) == (403, "writer_required"), r.text
    assert writes.w.item_p.source_uri not in r.text
    r = await _share(writes, memory_id, who="r")
    assert r.status_code == 200 and r.json()["updated"] is False, r.text
    assert await _sides(writes) == before


async def test_a_share_that_also_sends_a_value_is_refused_and_stores_nothing(
    writes: Writes,  # noqa: F811
) -> None:
    memory_id = await _kept(writes, beside=True)
    before = await _sides(writes)
    r = await _share(writes, memory_id, value=f"{KEPT} Checked.")
    assert r.status_code == 422, r.text
    assert (detail(r)["reason"], detail(r)["field"]) == ("share_changes", "value")
    assert writes.w.item_p.source_uri not in r.text
    assert await _sides(writes) == before
    assert await _value(writes, "r") == SHARED


async def test_a_share_whose_readers_cannot_be_counted_answers_withheld(
    writes: Writes,  # noqa: F811
) -> None:
    """An agent's grant on `eng` leaves its readers uncounted: the share is stored for the
    readers `P`'s list admits and answers the labelled `withheld`, with no count."""
    memory_id = await _kept(writes)
    granted = {"status": "active", "granted_at": naive_utc_now(), "granted_by": "ops"}
    agent = {"namespace": ENG, "subject": "agent:helper", "role": "viewer", "version": 1}
    await grant_rows(
        writes.w.store, [{"org": writes.w.org, **agent, **granted, "revoked_at": None}]
    )
    r = await _share(writes, memory_id)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["updated"] and out["withheld_from_readers"] is None, out
    held = out["withheld"]
    assert held["message"] == WITHHELD_MESSAGES[("labelled", "derived_from_mirror")], out
    assert held["kept_in"] is None
    assert await _sides(writes) == [(SHADOW, KEPT, False)]
    assert await _value(writes, "l") == KEPT
    assert await _value(writes, "r") is None

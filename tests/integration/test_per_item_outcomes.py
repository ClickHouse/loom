"""A person's `memory.set` after reading restricted items, settled by the outcome table, in
this process over HTTP (`per_item_writes`): x read the copy `P`, whose list names x and l,
and writes into `eng`, which r reads too.

Asked for nothing, the write is kept for x: stored in `eng~derived` under x's user, its
label holding x's kept entry and carrying `P`'s item set, its answer saying where and why,
and x reads it back. Asked for `labelled`, it is stored for the readers `P`'s list admits,
the answer counting the one it leaves out. A kept write that names another user is
refused and stores nothing. A revision of x's kept row asked for `labelled` keeps its items
and drops the kept entry.
"""

from __future__ import annotations

import pytest

from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    SHADOW,
    Writes,
    detail,
    kept_entries,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

TEXT = "The list price rises four percent next quarter."


async def test_a_write_a_reader_is_left_out_of_is_kept_for_its_person(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    await writes.read(w.item_p)
    out = await writes.ok("kept-note", TEXT)
    held = out["withheld"]
    assert held["reason"] == "derived_from_mirror", out
    assert held["kept_in"] == {"namespace": ENG, "user_id": "x"}
    assert held["items"] == [f"knowledge:{w.item_p.mirror}/{w.item_p.source_uri}"]
    assert out["withheld_from_readers"] is None and out["applied"] is None
    (head,) = await writes.heads("kept-note")
    assert (head["namespace"], head["user_id"]) == (SHADOW, "x")
    assert kept_entries(head["entries"]) == ["user:x#kept"]
    assert await writes.items_of(int(head["item_set_id"])) == {w.item_p}
    body = {"namespace": ENG, "agent": AGENT, "user_id": "x", "memory_key": "kept-note"}
    got = await w.ok("xw", "memory.get", body)
    assert got["found"] and got["value"] == TEXT


async def test_a_labelled_request_is_stored_for_the_readers_every_list_admits(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    await writes.read(w.item_p)
    out = await writes.ok("labelled-note", TEXT, per_item_outcome="labelled")
    # r reads `eng` and `P`'s list leaves r out.
    assert (out["withheld"], out["withheld_from_readers"]) == (None, 1), out
    (head,) = await writes.heads("labelled-note")
    assert (head["namespace"], head["user_id"]) == (SHADOW, "-")
    assert kept_entries(head["entries"]) == []
    assert await writes.items_of(int(head["item_set_id"])) == {w.item_p}


async def test_a_kept_write_that_names_another_user_is_refused(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    await writes.read(w.item_p)
    r = await writes.set("for-l", TEXT, user_id="l")
    assert (r.status_code, detail(r)["reason"]) == (422, "person_entry_user"), r.text
    assert await writes.heads("for-l") == []


async def test_a_labelled_revision_of_a_kept_row_drops_its_kept_entry(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    await writes.read(w.item_p)
    await writes.ok("revised-note", TEXT)
    out = await writes.ok(
        "revised-note", f"{TEXT} Confirmed.", user_id="x", per_item_outcome="labelled"
    )
    assert out["withheld"] is None, out
    (head,) = await writes.heads("revised-note")
    assert (head["namespace"], head["user_id"]) == (SHADOW, "x")
    assert kept_entries(head["entries"]) == []
    assert await writes.items_of(int(head["item_set_id"])) == {w.item_p}

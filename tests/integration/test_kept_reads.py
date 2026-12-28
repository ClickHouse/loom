"""A kept row is served only to its person and, while a publication request is open, to
the people it names, in this process over HTTP (`publication_world`): any other person,
one who administers the namespace included, gets the answer of a missing row, and once the
row's item no longer admits its person the person no longer reads it either. A namespace
admin's snapshot counts the row among those it leaves out, and holds none of it.
"""

from __future__ import annotations

import uuid

import pytest

from tests.integration.publication_world import (  # noqa: F401 — fixture reuse
    ENG,
    TEXT,
    Requesting,
    per_item,
    requesting,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio


async def test_a_kept_row_is_its_persons_and_its_requests_holders(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    missing = await d.read("r", str(uuid.uuid4()))
    assert (await d.read("xw", memory_id))["found"]
    for who in ("r", "ld"):
        assert await d.read(who, memory_id) == missing, who

    await d.opened(memory_id)
    assert (await d.read("ld", memory_id))["found"]
    assert await d.read("r", memory_id) == missing

    await w.supersede_p()
    assert not (await d.read("xw", memory_id))["found"]
    assert not (await d.read("ld", memory_id))["found"]


async def test_a_namespace_admin_counts_a_kept_row_and_holds_none_of_it(
    requesting: Requesting,  # noqa: F811
) -> None:
    d, w = requesting, requesting.w
    memory_id = await d.kept("kept-plan", w.item_p)
    r = await d.call("ld", "namespace.snapshot", {"namespace": ENG, "include_audit_tail_n": 0})
    assert r.status_code == 200, r.text
    assert r.json()["kept_left_out"] == 1, r.text
    assert memory_id not in r.text and TEXT not in r.text

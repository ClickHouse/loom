"""A read sent with `include_per_item: false` serves a person the shared version of a key
they keep a version of, and names nothing of the kept one, in this process over HTTP
(`per_item_writes`)."""

from __future__ import annotations

import pytest

from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    Writes,
    labelled_reads,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

SHARED = "Invoices close on the third working day."
KEPT = "Invoices close on the fifth working day this quarter."


async def test_a_read_of_no_per_item_rows_serves_the_shared_version(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    shared = await writes.ok("close", SHARED, user_id="x")
    await writes.read(w.item_p)
    kept = await writes.ok("close", KEPT, user_id="x")
    key = {"namespace": ENG, "agent": AGENT, "memory_key": "close", "user_id": "x"}
    assert (await w.ok("xw", "memory.get", key))["value"] == KEPT
    r = await w.http.post(
        "/v1/memory.get",
        json={"org": w.org, **key, "include_per_item": False},
        headers={"Authorization": f"Bearer {w.tokens['xw']}"},
    )
    assert r.status_code == 200, r.text
    got = r.json()
    assert (got["value"], got["version"]) == (SHARED, shared["version"])
    assert str(kept["version"]) not in r.text and KEPT not in r.text

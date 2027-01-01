"""A writer whose scope does not admit a person's kept entry never removes that person's
kept version, in this process over HTTP (`per_item_writes`): x keeps a version of a key
beside the shared one under x's own user, and bot w's token, which writes `eng` and is
served the shared version alone, writes and deletes the key under x's identity."""

from __future__ import annotations

import pytest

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
KEY = {"namespace": ENG, "agent": AGENT, "memory_key": "close", "user_id": "x"}


async def _sides(ws: Writes) -> list[tuple[str, str, bool]]:
    rows = await ws.heads("close")
    return sorted((r["namespace"], r["value"], bool(kept_entries(r["entries"]))) for r in rows)


async def test_a_writer_the_kept_version_is_hidden_from_never_removes_it(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    await writes.ok("close", SHARED, user_id="x")
    await writes.read(w.item_p)
    await writes.ok("close", KEPT, user_id="x")
    both = [(ENG, SHARED, False), (SHADOW, KEPT, True)]
    assert await _sides(writes) == both
    # w's write after reading `r1` is stored under the shadow, where x's kept version holds
    # the key's row: it is refused, naming nothing of a version w does not read, and both
    # versions stay as they were.
    sent = await writes.bot_run("hidden-write")
    r = await w.http.post(
        "/v1/memory.set",
        json={"org": w.org, **KEY, "value": "Invoices close on the first day."},
        headers={"Authorization": f"Bearer {w.tokens['wr']}", **sent},
    )
    assert (r.status_code, detail(r)["reason"]) == (422, "row_key_held"), r.text
    assert "kept" not in detail(r)["message"], r.text
    assert await _sides(writes) == both
    # w's delete is served the shared version, and removes it alone.
    assert (await w.ok("wr", "memory.delete", KEY))["tombstoned"]
    assert await _sides(writes) == [(SHADOW, KEPT, True)]
    got = await w.ok("xw", "memory.get", KEY)
    assert got["found"] and got["value"] == KEPT

"""An earlier client's code lessons, namespace check and tracker check, over HTTP on a
server that requires a token (`per_item_world`).

x reads `P` and writes a row drawn from it into `eng`'s shadow; bot w's run reads `P` and
writes one there too. A call that names no build and sends no `include_per_item`, as an
earlier release's plugin hooks make it, is served every item x's check admits and x's own
labelled rows alone, and its answer counts `P`, whose other writers' rows it left out. The
same call with `include_per_item: true` is served w's row too.

A defect these fail on: an earlier client served w's lesson or sample, not served its own,
or told nothing of what it left out.
"""

from __future__ import annotations

from functools import partial
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from tests.integration._per_item_entry import per_item_entry, without_unset
from tests.integration._resources import grant_rows
from tests.integration.fixtures.access import expected_per_item
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    SESSION,
    Writes,
    labelled_reads,
    per_item,
    served,
    writes,
)

pytestmark = pytest.mark.asyncio

CODE = "code"
PATH = "src/pricing/quote.py"
NOTE = "Quotes hold the list price until the quarter ends."
BOT_NOTE = "Shipping labels print from the warehouse queue."

_per_item = partial(per_item_entry, unset_dropped=True)
# The entry of an earlier client's call that left out the rows of `P` it did not write.
EARLIER = without_unset(expected_per_item(None, "admitted", "own", 1))


async def _drawn_from_p(writes: Writes, key: str, **more: Any) -> None:  # noqa: F811
    """x's row `key` and bot w's row `bot-<key>` in `eng`, each written after its writer
    read `P`, so each is stored in the shadow under a label that carries `P`."""
    w = writes.w
    await writes.read(w.item_p)
    await writes.ok(key, NOTE, per_item_outcome="labelled", **more)
    sent = await writes.bot_run(f"run-{key}", w.item_p)
    body = {"namespace": ENG, "agent": AGENT, "memory_key": f"bot-{key}", "value": BOT_NOTE}
    held = (await w.ok("wr", "memory.set", {**body, **more}, **sent))["withheld"]
    assert held["reason"] == "derived_from_mirror", held


async def test_an_earlier_clients_code_read_serves_its_own_labelled_lesson(
    writes: Writes,  # noqa: F811
    mint_test_token: Any,
) -> None:
    w = writes.w
    await _drawn_from_p(writes, "quote-lesson", files=[PATH])
    granted = {"status": "active", "granted_at": naive_utc_now(), "granted_by": "ops"}
    grant = {"org": w.org, "namespace": CODE, "subject": "x", "role": "viewer", "version": 1}
    await grant_rows(w.store, [{**grant, "revoked_at": None, **granted}])
    w.tokens["xc"] = mint_test_token(
        org=w.org,
        namespaces=[ENG, CODE],
        roles=["viewer"],
        subject="x",
        is_service_account=False,
        session_id=SESSION,
        first_party=True,
    )
    symbol = {"qualified_name": "quote::hold", "symbol_id": "hold-id", "name": "hold"}
    symbol |= {"kind": "function", "path": PATH, "start_line": 1, "end_line": 5}
    await w.store.insert(
        "loom.code_symbols", [{"org": w.org, "namespace": CODE, "tier": "treesitter", **symbol}]
    )
    body = {"namespace": CODE, "locations": [f"{PATH}:2"], "lesson_namespaces": [ENG]}

    async def lessons(**asked: Any) -> tuple[set[str], Any]:
        answer = await w.ok("xc", "code.enclosing", {**body, **asked})
        return {row["memory_key"] for row in answer.get("lessons", [])}, answer

    own, answer = await lessons()
    assert own == {"quote-lesson"}
    assert _per_item(answer) == EARLIER
    every, _ = await lessons(include_per_item=True)
    assert every == {"quote-lesson", "bot-quote-lesson"}


async def test_an_earlier_clients_namespace_check_samples_its_own_labelled_row(
    writes: Writes,  # noqa: F811
) -> None:
    w = writes.w
    await _drawn_from_p(writes, "unsure-note", confidence=0.3)
    body = {"namespace": ENG, "keys": ["unsure-note", "bot-unsure-note"]}

    async def sampled(**asked: Any) -> tuple[set[str], Any]:
        answer = await w.ok("xw", "namespace.validate", {**body, **asked})
        (found,) = [f for f in answer["findings"] if f["check"] == "unsourced_low_confidence"]
        return {s["memory_key"] for s in found["samples"]}, answer

    own, answer = await sampled()
    assert own == {"unsure-note"}
    assert _per_item(answer) == EARLIER
    every, _ = await sampled(include_per_item=True)
    assert every == {"unsure-note", "bot-unsure-note"}


async def test_an_earlier_clients_duplicate_check_answers_the_entry(
    writes: Writes,  # noqa: F811
) -> None:
    """A tracker record has no writer of its own, so none is the caller's: the check is
    served none of a label that carries items, and its answer says what it served and
    counts what it left out. `eng` is bound to no tracker, so the check reads no record and
    its count is that of the scopes the call loaded: what a tracker read on Loom's store
    serves and counts of a record whose label carries an item is checked in
    `tests/unit/test_earlier_client_reads.py`."""
    w = writes.w
    answer = await w.ok("xw", "tracker.duplicate_check", {"namespace": ENG, "title": NOTE})
    entry = _per_item(answer)
    assert entry is not None and isinstance(entry.pop("left_out"), int), answer
    assert entry == {k: v for k, v in EARLIER.items() if k != "left_out"}

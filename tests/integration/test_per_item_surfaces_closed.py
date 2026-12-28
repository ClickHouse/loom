"""Memory webhooks leave out a derived shadow, where every row whose label carries items
is stored, in this process over HTTP on a server that requires a token
(`per_item_world`).

An admin of every namespace cannot register a webhook on `eng~derived`, a reserved name.
A write stored in the shadow raises no event, even from a registry that names the shadow,
and neither does a person's write drawn from a read of `P`: a labelled note, a note kept
for its person, a row kept beside a shared one, or a labelled revision, whose tombstone of
the key's version in `eng` raises none either. A write stored in `eng` raises its event as
before, and so does a labelled row once its disclosure moves it there
(`disclosure_world`).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core.webhook_secrets import webhook_secret_org_prefix
from server.memory.app import webhooks
from tests.integration.disclosure_world import Disclosing, disclosing  # noqa: F401 — fixture reuse
from tests.integration.per_item_world import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    SHADOW,
    PerItemWorld,
    labelled_reads,
    per_item,
    served,
)
from tests.integration.per_item_writes import (  # noqa: F401 — fixture reuse
    Writes,
    around_a_read,
    writes,
)

pytestmark = pytest.mark.asyncio


# The events a webhook of `eng` and of its shadow takes in the registry the cases name.
EVENTS = frozenset({"memory.written", "memory.revised", "memory.tombstoned"})


def _registry(w: PerItemWorld, monkeypatch: pytest.MonkeyPatch, events: frozenset[str]) -> None:
    """A registry that names a webhook of `eng` and of its shadow taking `events`."""
    hook = (webhooks.Subscription("wh-1", events),)

    async def registry() -> Any:
        return {(w.org, ENG): hook, (w.org, SHADOW): hook}

    monkeypatch.setattr(webhooks, "_fresh_hooks", registry)


async def _outbox(w: PerItemWorld, *, waiting_for: str) -> list[tuple[str, str, str]]:
    """The org's outbox rows, by namespace, key and event, once the row of `waiting_for`
    is in (an event is announced after its row is written)."""
    for _ in range(100):
        rows = await w.store.query_all(
            "SELECT namespace, memory_key, event_type FROM loom.memory_webhook_outbox"
            " WHERE org = {org:String} ORDER BY namespace, memory_key, event_type"
            " SETTINGS select_sequential_consistency = 1",
            {"org": w.org},
        )
        got = [(str(r["namespace"]), str(r["memory_key"]), str(r["event_type"])) for r in rows]
        if any(key == waiting_for for _, key, _ in got):
            return got
        await asyncio.sleep(0.1)
    raise AssertionError(f"no event for {waiting_for}")


async def test_no_webhook_is_registered_on_the_shadow(
    per_item: PerItemWorld,  # noqa: F811
) -> None:
    w = per_item
    body = {
        "org": w.org,
        "namespace": SHADOW,
        "url": "https://hooks.example.com/loom",
        "secret_ref": webhook_secret_org_prefix(w.org) + "HOOK",
        "events": ["memory.written"],
    }
    sent = {"Authorization": f"Bearer {w.tokens['admin']}"}
    refused = await w.http.post("/v1/webhook.register", json=body, headers=sent)
    assert refused.status_code == 403, refused.text[:400]
    assert "reserved" in refused.json()["detail"]["message"]


async def test_a_write_stored_in_the_shadow_raises_no_event(
    per_item: PerItemWorld,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = per_item
    _registry(w, monkeypatch, frozenset({"memory.written"}))
    note = {"namespace": ENG, "agent": AGENT}
    shadowed = {**note, "memory_key": "budget", "value": "The budget review moves to May."}
    wrote = await w.ok("w", "memory.set", shadowed, **{"X-Loom-Run-Id": "w0"})
    assert wrote["input_namespaces"] == ["r1"], wrote
    # `labels: []`: outside its run the bot read nothing but the target.
    plain = {**note, "memory_key": "office", "value": "The office opens at eight.", "labels": []}
    assert (await w.ok("w", "memory.set", plain))["input_namespaces"] == []
    assert await _outbox(w, waiting_for="office") == [(ENG, "office", "memory.written")]


async def test_a_kept_row_and_a_labelled_revision_raise_no_event(
    writes: Writes,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of the writes around x's read (`around_a_read`), only the plain ones raise an event:
    none for the labelled note, the kept note or the row kept beside a shared one, and
    neither the shadow version nor the tombstone in `eng` of the labelled revision."""
    w = writes.w
    _registry(w, monkeypatch, EVENTS)
    await around_a_read(writes)
    assert await _outbox(w, waiting_for="office") == [
        (ENG, "beside", "memory.written"),
        (ENG, "office", "memory.written"),
        (ENG, "revised", "memory.written"),
    ]


async def test_a_disclosed_row_raises_its_event(
    disclosing: Disclosing,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A labelled row a disclosure moves from the shadow to `eng` raises the event of a
    write there: x's labelled revision of a plain key revises the version its receivers
    last heard of, the one the revision deleted unannounced, and x's labelled note, a key
    `eng` never held, is written."""
    d, w = disclosing, disclosing.w
    _registry(w, monkeypatch, EVENTS)
    await d.writes.ok("revised", "The revised note.")
    published = [await d.labelled(key, w.item_p) for key in ("revised", "labelled-note")]
    for memory_id in published:
        await d.disclose(memory_id)
    assert await _outbox(w, waiting_for="labelled-note") == [
        (ENG, "labelled-note", "memory.written"),
        (ENG, "revised", "memory.revised"),
        (ENG, "revised", "memory.written"),
    ]

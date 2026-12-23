"""Who pinned and who verified a memory, and when somebody last confirmed it, through the
writes that follow, in process on the run's storage authority: a tag edit keeps all three,
a new text keeps the two marks and was never confirmed, a retirement and its restore
change none, an unpin clears the pin's mark, and each version row holds what its head
held. No op writes the marks or answers them, so the test stores them as a head's next
version."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_crud import (
    MemoryRestoreInput,
    MemorySetInput,
    MemoryUnpinInput,
    MemoryUpdateByIdInput,
)
from server.memory.app import handlers, restore, update, write
from server.memory.store.rows import MemoryRow, version_over
from tests.integration._eventually import eventually
from tests.integration._in_process import stores
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS, AGENT, KEY = "team", "writer", "refunds/term"
SEEN = datetime(2026, 5, 6, 7, 8, 9)
MARKS = ("pinned_by", "verified_via", "confirmed_at")


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    async with stores() as client:
        yield client


async def _head(org: str) -> MemoryRow:
    row = await memory_repo.get_by_key(
        memory_repo.Identity(org=org, namespace=NS, agent=AGENT, user_id="-", session_id="-"),
        KEY,
        include_tombstoned=True,
        fresh=True,
        strong=True,
        scope=WHOLE_NAMESPACE,
    )
    assert row is not None
    return row


async def _versions(ch: Any, org: str) -> dict[int, tuple[Any, ...]]:
    """The marks of each version row of the key, by version."""
    rows = await ch.query_all(
        f"SELECT version, {', '.join(MARKS)} FROM loom.memory_versions FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}",
        params={"org": org, "ns": NS, "key": KEY},
    )
    return {int(r["version"]): tuple(r[c] for c in MARKS) for r in rows}


async def test_the_marks_follow_the_head_and_each_version(ch: Any) -> None:
    org = unique_org("hold-columns")
    at: dict[str, Any] = {"org": org, "namespace": NS, "agent": AGENT, "memory_key": KEY}
    expected: dict[int, tuple[Any, ...]] = {}

    async def now(*marks: Any) -> MemoryRow:
        """The head, which holds `marks`; its version row must too."""
        head = await _head(org)
        assert tuple(getattr(head, c) for c in MARKS) == marks
        assert head.version not in expected, "no version was written"
        expected[head.version] = marks
        return head

    async def store(head: MemoryRow, **columns: Any) -> None:
        row = memory_repo.build_memory_version_row(head, version=version_over(head), **columns)
        await memory_repo.insert_versions_over_heads([row], [head], ch=ch, exact=True)

    await write.handle_memory_set(MemorySetInput(**at, value="Refunds take five days."))
    head = await now("", "", None)
    pin = {"pinned": 1, "pinned_by": "agent"}
    attested = {"verified_by": "ana@example.com", "verified_at": SEEN, "verified_via": "agent"}
    await store(head, **pin, **attested, verified_sha256=head.content_sha256, confirmed_at=SEEN)
    head = await now("agent", "agent", SEEN)

    tagged = MemoryUpdateByIdInput(org=org, memory_id=str(head.memory_id), tags=["billing"])
    await update.handle_memory_update_by_id(tagged)
    await now("agent", "agent", SEEN)
    text = MemorySetInput(**at, value="Refunds take ten days.", pinned=True)
    await write.handle_memory_set(text)
    head = await now("agent", "agent", None)
    assert head.verified_by == "ana@example.com" and head.pinned

    await store(head, status="superseded", superseded_by=str(uuid.uuid4()))
    await now("agent", "agent", None)
    await restore.handle_memory_restore(MemoryRestoreInput(**at))
    await now("agent", "agent", None)
    await handlers.handle_memory_unpin(MemoryUnpinInput(**at))
    await now("", "agent", None)

    async def copied() -> bool:
        return await _versions(ch, org) == expected

    await eventually(copied, description="each version row with its head's marks")

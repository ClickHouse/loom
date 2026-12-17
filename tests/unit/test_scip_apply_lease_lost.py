"""A SCIP batch whose member's entry lease is lost is left pending, not an error of the pass.

`entry_fence.member_write` renews the lease while the batch applies and raises `LeaseLost`
when it cannot: the batch's writes are idempotent, so the next pass applies it again, as it
does one whose lease another holder keeps."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index.entry_lock import EntryLockHeld
from server.code.app.index.store_control.keeper import fence as entry_fence
from server.code.store.index import CodeRepo
from server.code.workers import scip_apply
from server.core import org_registry
from server.core.leases import LeaseLost


async def test_a_lease_lost_while_a_batch_applies_leaves_it_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    applied: list[str] = []

    @contextlib.asynccontextmanager
    async def member_write(org: str, ns: str) -> AsyncIterator[None]:
        yield
        raise LeaseLost(f"{org}/{ns}")

    async def apply_batch(repo: Any, batch: Any, result: Any, held: Any) -> None:
        applied.append(str(batch["namespace"]))

    batches = [{"org": "o", "namespace": "code-a"}, {"org": "o", "namespace": "code-b"}]
    monkeypatch.setattr(org_registry, "work_refused", AsyncMock(return_value=[]))
    monkeypatch.setattr(CodeRepo, "pending_scip_batches", AsyncMock(return_value=batches))
    monkeypatch.setattr(entry_fence, "member_write", member_write)
    monkeypatch.setattr(scip_apply, "_apply_batch", apply_batch)
    result = scip_apply.CodeScipApplyResult()
    await scip_apply._run(result)
    assert result.batches_held == 2, "each batch stays pending and the pass goes on"
    assert applied == ["code-a", "code-b"]


async def test_a_batch_held_by_an_entry_lease_holds_the_later_batches_of_its_watermark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pass keeps a watermark behind its first held batch: while another process holds
    the entry's lease the later batches of that watermark wait, and the next pass applies
    them all, oldest first."""
    applied: list[str] = []
    lease = {"held_elsewhere": True}

    @contextlib.asynccontextmanager
    async def member_write(org: str, ns: str) -> AsyncIterator[None]:
        if lease["held_elsewhere"]:
            raise EntryLockHeld(org, ns, "entry lease")
        yield

    async def apply_batch(repo: Any, batch: Any, result: Any, held: Any) -> None:
        applied.append(str(batch["batch_id"]))

    batches = [
        {"org": "o", "namespace": "code-a", "batch_id": "b1", "producer": "scip-python"},
        {"org": "o", "namespace": "code-a", "batch_id": "b2", "producer": "scip-python"},
    ]
    monkeypatch.setattr(org_registry, "work_refused", AsyncMock(return_value=[]))
    monkeypatch.setattr(CodeRepo, "pending_scip_batches", AsyncMock(return_value=batches))
    monkeypatch.setattr(entry_fence, "member_write", member_write)
    monkeypatch.setattr(scip_apply, "_apply_batch", apply_batch)
    first = scip_apply.CodeScipApplyResult()
    await scip_apply._run(first)
    assert applied == [] and first.batches_held == 1, "b2 waits behind the held b1"
    lease["held_elsewhere"] = False
    second = scip_apply.CodeScipApplyResult()
    await scip_apply._run(second)
    assert applied == ["b1", "b2"] and second.batches_held == 0

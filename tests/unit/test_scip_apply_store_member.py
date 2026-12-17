"""SCIP apply on a repository's store: a batch applies as the entry's own build, and one
whose store this process cannot read yet stays pending instead of being marked failed."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index.store_control.keeper import fence as entry_fence
from server.code.store.index import CodeRepo, content_store
from server.code.workers import scip_apply
from server.core import org_registry
from server.core.errors import IndexingError

ORG = "o"
PLAIN = "code-w-b1"


def _batch(ns: str = PLAIN) -> dict[str, Any]:
    return {"org": ORG, "namespace": ns, "batch_id": "b1", "producer": "scip-python"}


async def test_a_batch_applies_as_the_entry_s_own_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """A plain member an outside grant has reached waits for `store_move`: until it
    moves, `chunk_source` refuses it unless the task is its own build."""
    seen: list[bool] = []

    async def apply_batch(repo: Any, batch: Any, result: Any, held: Any) -> None:
        seen.append(content_store.is_building(ORG, PLAIN))

    _scip_pass(monkeypatch, [_batch()], apply_batch)
    await scip_apply._run(scip_apply.CodeScipApplyResult())
    assert seen == [True]
    assert not content_store.is_building(ORG, PLAIN)


async def test_a_batch_whose_store_cannot_be_read_stays_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`chunk_source` answers INDEXING (retry shortly) while the member's store is not
    named in this process: the batch is held for the next pass, never marked failed."""
    marked: list[dict[str, Any]] = []

    async def upsert(self: Any, org: str, ns: str, batch_id: str, **kw: Any) -> None:
        marked.append(kw)

    async def scip_parts(self: Any, org: str, ns: str, batch_id: str) -> list[Any]:
        raise IndexingError("retry shortly", retry_after_s=60)

    monkeypatch.setattr(CodeRepo, "upsert_scip_batch", upsert)
    monkeypatch.setattr(CodeRepo, "scip_parts", scip_parts)
    _scip_pass(monkeypatch, [_batch()], scip_apply._apply_batch)
    result = scip_apply.CodeScipApplyResult()
    await scip_apply._run(result)
    assert marked == []
    assert result.batches_failed == 0 and result.batches_held == 1


def _scip_pass(monkeypatch: pytest.MonkeyPatch, batches: list[Any], apply: Any) -> None:
    import contextlib

    @contextlib.asynccontextmanager
    async def member_write(org: str, ns: str) -> Any:
        yield

    monkeypatch.setattr(org_registry, "work_refused", AsyncMock(return_value=[]))
    monkeypatch.setattr(CodeRepo, "pending_scip_batches", AsyncMock(return_value=batches))
    monkeypatch.setattr(entry_fence, "member_write", member_write)
    monkeypatch.setattr(scip_apply, "_apply_batch", apply)

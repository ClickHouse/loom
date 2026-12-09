"""Under the Postgres authority memory.get and memory.bulk_get serve a memory's usage
counters as the head statement reads them, with its counter row
(`pg_memory._counted_pick`), and read no `loom.memory_usage_totals`. memory.get_by_id
serves no counters and reads no totals on either authority."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.auth import authz
from server.core import pg
from server.memory.api.models_bulk import MemoryBulkGetInput
from server.memory.api.models_crud import MemoryGetByIdInput, MemoryGetInput
from server.memory.app import handlers, query
from server.memory.store import pg_memory
from server.observability import audit

MID = "6b47c9b7-0000-0000-0000-000000000001"
RECALLED = datetime(2026, 3, 1, 12, 0, 0)
HEAD = {
    "memory_id": MID,
    "org": "o",
    "namespace": "n",
    "agent": "a",
    "user_id": "-",
    "session_id": "-",
    "memory_key": "k",
    "memory_type": "semantic",
    "value": '"v"',
    "confidence": 1.0,
    "version": 7,
    "created_at": "2026-02-01 00:00:00",
    "status": "active",
    "pinned": False,
    "run_id": "-",
    "source_trace": "",
    "tags": [],
    "entities": [],
    # The counter row's values, as the head statement serves them.
    "evidence_count": 2,
    "recall_count": 5,
    "last_recalled_at": RECALLED,
}


class _CH:
    """Answers every statement empty, but the usage totals with more usage than the
    counter row holds, and records what it was sent."""

    def __init__(self) -> None:
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.sql.append(sql)
        if "memory_usage_totals" in sql:
            return [{"memory_id": MID, "evidence_count": 8, "recall_count": 9,
                     "last_recalled_at": datetime(2026, 4, 1)}]  # fmt: skip
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self.sql.append(sql)
        return None

    async def insert(self, *_: Any, **__: Any) -> None:
        return None


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> _CH:
    ch = _CH()

    async def head(*_: Any, **__: Any) -> dict[str, Any]:
        return dict(HEAD)

    async def heads(*_: Any, **__: Any) -> dict[str, Any]:
        return {"k": dict(HEAD)}

    async def holders(*_: Any, **__: Any) -> list[str]:
        return ["n"]

    async def reach(*_: Any, **__: Any) -> bool:
        return True

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "head_by_key", head)
    monkeypatch.setattr(pg_memory, "head_by_id", head)
    monkeypatch.setattr(pg_memory, "heads_for_identity", heads)
    monkeypatch.setattr(pg_memory, "namespaces_of_id", holders)
    monkeypatch.setattr(authz, "row_reach", reach)
    monkeypatch.setattr(audit, "emit", nothing)
    monkeypatch.setattr(query, "_record_read_exposure", lambda *_: None)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    return ch


async def _get() -> Any:
    return await handlers.handle_memory_get(
        MemoryGetInput(org="o", namespace="n", agent="a", memory_key="k")
    )


async def _bulk_get() -> Any:
    out = await query.handle_memory_bulk_get(
        MemoryBulkGetInput(org="o", namespace="n", agent="a", memory_keys=["k"])
    )
    return out.results["k"]


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [_get, _bulk_get])
async def test_a_head_read_serves_the_counter_row_without_the_usage_totals(
    ch: _CH, read: Any
) -> None:
    out = await read()
    assert (out.recall_count, out.last_recalled_at.replace(tzinfo=None)) == (5, RECALLED)
    assert not [sql for sql in ch.sql if "memory_usage_totals" in sql]


@pytest.mark.asyncio
async def test_a_read_by_id_reads_no_usage_totals(ch: _CH) -> None:
    out = await handlers.handle_memory_get_by_id(MemoryGetByIdInput(org="o", memory_id=MID))
    assert out.found and out.memory_key == "k"
    assert not [sql for sql in ch.sql if "memory_usage_totals" in sql]

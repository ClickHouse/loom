"""memory.promote names its copy's source by the row it read, the identity an erasure
finds the copy by."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory import store as memory_repo
from server.memory.api.models_lifecycle import MemoryPromoteInput
from server.memory.app import promote
from server.memory.store import MemoryRow, shared
from server.memory.store.rows import build_memory_version_row, identity_key
from tests.unit.ch_fake import RecordingCH


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_the_copy_names_the_row_it_was_read_from(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lookup by `agent="*"` reads one row; the copy names that row's identity, by
    which an erasure finds it, not the wildcard."""

    async def _get(*_a: Any, **_k: Any) -> MemoryRow:
        return MemoryRow(
            memory_id="11111111-1111-1111-1111-111111111111",
            org="o",
            namespace="n",
            agent="a",
            user_id="alice",
            session_id="s1",
            memory_key="k",
            memory_type="semantic",
            value="v",
            confidence=1.0,
            version=1,
            pinned=False,
            created_at=datetime(2026, 9, 12, tzinfo=UTC),
            expires_at=None,
        )

    source = await _get()
    ch = (
        RecordingCH()
        .on("FROM loom.memory FINAL", [build_memory_version_row(source)])
        .on("FROM loom.shared FINAL", [])
        .on("SELECT max(version) AS version FROM loom.memory_embeddings", [{"version": 0}])
        .on("FROM loom.memory_refusals", [])
    )
    ch.install(monkeypatch, "server.memory.app.promote")
    monkeypatch.setattr(memory_repo, "get_by_key", _get)
    monkeypatch.setattr(promote, "get_embedder", lambda: None)
    await promote.handle_memory_promote(
        MemoryPromoteInput(org="o", namespace="n", agent="*", memory_key="k")
    )
    rows = ch.inserted("shared")
    assert len(rows) == 1
    assert rows[0]["promoted_from"] == ["o/n/a/alice/s1/k"]
    assert rows[0]["value"] == '"v"'
    assert set(rows[0]) == set(shared.SHARED_PERSISTED_COLS)
    (read,) = ch.statements("FROM loom.memory FINAL")
    assert read.params["keys"] == [identity_key(source)]
    assert "select_sequential_consistency = 1" in read.sql
    for target_read in (
        *ch.statements("FROM loom.shared FINAL"),
        *ch.statements("FROM loom.memory_embeddings"),
    ):
        assert "select_sequential_consistency = 1" in target_read.sql

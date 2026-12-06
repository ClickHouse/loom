"""The conflicts API returns stored, signed capture provenance to reviewers."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest


@pytest.mark.asyncio
async def test_conflicts_list_projects_persisted_capture_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.api.models_conflicts import ConflictsListInput
    from server.memory.app import conflicts_ops
    from server.memory.store import conflicts as conflicts_repo

    monkeypatch.setattr(conflicts_ops, "request_scope", lambda: WHOLE_NAMESPACE)

    async def list_conflicted(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "memory_id": "m1",
                "memory_key": "decision",
                "memory_type": "fact",
                "value": '"the build is green"',
                "version": 7,
                "pinned": False,
                "created_at": datetime(2026, 1, 1),
                "conflict_with": ["m2"],
                "sensitivity": "",
                "capture_origin": "claude-code",
            }
        ]

    monkeypatch.setattr(conflicts_repo, "list_conflicted", list_conflicted)
    output = await conflicts_ops.handle_conflicts_list(ConflictsListInput(org="o", namespace="n"))

    assert output.rows[0].capture_origin == "claude-code"

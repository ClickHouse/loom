"""A consolidation reads no row whose label carries items: its summary's label does not
carry them, so a merged row's text would reach readers an item's list refuses."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app import consolidate


async def test_the_candidates_are_read_under_the_per_item_mode_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the candidate read lets in the per-item rows the request's scope admits:
    a merge would write their text into a summary stored without their items."""
    seen: list[str] = []

    async def filled(sql: str, params: dict[str, Any], **kw: Any) -> str:
        seen.append(kw.get("per_item", "admitted"))
        return sql

    class Client:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return [{"memory_id": "m1", "value": "v"}]

    async def served(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return rows

    monkeypatch.setattr(consolidate.label_scope, "filled", filled)
    monkeypatch.setattr(consolidate.memory_repo, "served_rows", served)
    identity = SimpleNamespace(org="acme", namespace="team", agent="a", user_id="-")
    rows = await consolidate.candidates(
        Client(), identity, age_cutoff=datetime(2030, 1, 1), limit=10, model="m"
    )
    assert seen == ["none"] and [r["memory_id"] for r in rows] == ["m1"]

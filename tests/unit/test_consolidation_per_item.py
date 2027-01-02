"""A consolidation reads no row whose label carries items, nor counts one as left out: its
summary's label does not carry them, so a merged row's text would reach readers an item's
list refuses."""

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
    scope = object()

    async def label_scope_of(org: str, targets: Any) -> object:
        return scope

    def fill(sql: str, label: object, params: dict[str, Any], **kw: Any) -> str:
        assert label is scope
        seen.append(kw.get("per_item", "admitted"))
        return sql

    async def guarded(*_: Any, **__: Any) -> bool:
        return True

    class Client:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            if "FROM loom.conflict_allowlist" in sql or "AS peer_hash" in sql:
                return []
            return [
                {"memory_id": "m1", "memory_key": "k", "content_sha256": "h", "value": "v", "n": 0}
            ]

    async def served(rows: list[dict[str, Any]], *, head_ok: Any) -> list[dict[str, Any]]:
        return [row for row in rows if head_ok(row)]

    async def left_out(ch: Any, sql: str, params: dict[str, Any]) -> int:
        return 0

    monkeypatch.setattr(consolidate.label_scope, "scope", label_scope_of)
    monkeypatch.setattr(consolidate.label_scope, "fill", fill)
    monkeypatch.setattr(consolidate.protection_gate, "of", guarded)
    monkeypatch.setattr(consolidate, "_left_out", left_out)
    monkeypatch.setattr(consolidate.memory_repo, "served_rows", served)
    identity = SimpleNamespace(org="acme", namespace="team", agent="a", user_id="-")
    rows, left = await consolidate.candidates(
        Client(), identity, age_cutoff=datetime(2030, 1, 1), limit=10, model="m"
    )
    # The candidates' read, and the count of the protected rows a merge leaves out.
    assert seen == ["none", "none"] and [r["memory_id"] for r in rows] == ["m1"]
    assert left == 0

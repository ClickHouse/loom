"""Tests for identity service-account storage queries."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.store.service_accounts import has_live_capture_credentials


class StubCH:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        self.calls.append((sql, params or {}))
        return self.row


@pytest.mark.asyncio
async def test_live_capture_credential_probe_is_scoped_and_ignores_revoked_tokens() -> None:
    ch = StubCH({"n": 1})

    assert await has_live_capture_credentials("o", "n", ch=ch)
    sql, params = ch.calls[0]
    assert "FROM loom.service_accounts FINAL" in sql
    assert "has(namespaces, {ns:String})" in sql
    assert "client IN ('claude-code', 'codex')" in sql
    assert "revoked_at IS NULL" in sql
    assert "expires_at > now()" in sql
    assert params == {"org": "o", "ns": "n"}

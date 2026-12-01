"""Unit tests for server/memory/store/blacklist.py."""

from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.store.blacklist import (
    find_active_pattern,
    insert_row,
    list_for_scope,
    tombstone_pattern,
)


class StubCH:
    def __init__(self) -> None:
        self.query_one_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_one_returns: list[dict[str, Any] | None] = []
        self.query_all_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_all_returns: list[list[dict[str, Any]]] = []
        self.execute_calls: list[tuple[str, dict[str, Any]]] = []
        self.insert_calls: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []

    async def query_one(self, sql, params=None):
        self.query_one_calls.append((sql, params or {}))
        return self.query_one_returns.pop(0) if self.query_one_returns else None

    async def query_all(self, sql, params=None):
        self.query_all_calls.append((sql, params or {}))
        return self.query_all_returns.pop(0) if self.query_all_returns else []

    async def execute(self, sql, params=None):
        self.execute_calls.append((sql, params or {}))

    async def insert(self, table, rows, settings=None):
        self.insert_calls.append((table, rows, settings or {}))


@pytest.mark.asyncio
async def test_insert_row_forces_synchronous_visibility() -> None:
    ch = StubCH()
    await insert_row({"pattern_id": "x"}, ch=ch)
    table, _, settings = ch.insert_calls[0]
    assert table == "loom.blacklist"
    assert settings.get("async_insert") == 0


@pytest.mark.asyncio
async def test_list_for_scope_none_returns_all_visible_scopes() -> None:
    """When scope=None, the predicate ORs the three scope shapes so
    a list-without-filter returns namespace + org-wide + global rows."""
    ch = StubCH()
    ch.query_all_returns.append([])
    await list_for_scope("clickhouse", "ns", ch=ch)
    sql, _ = ch.query_all_calls[0]
    assert "namespace = '*'" in sql
    assert "org = '*'" in sql
    assert "tombstoned_at IS NULL" in sql


@pytest.mark.asyncio
async def test_list_for_scope_global_filters_to_scope_field() -> None:
    ch = StubCH()
    ch.query_all_returns.append([])
    await list_for_scope("clickhouse", "ns", scope="global", ch=ch)
    sql, _ = ch.query_all_calls[0]
    assert "scope = 'global'" in sql


@pytest.mark.asyncio
async def test_find_active_pattern_falls_back_to_global() -> None:
    """The blacklist.remove path tries org-scoped lookup first, then
    a global one. Each call here is org-or-not-supplied."""
    ch = StubCH()
    # With org filter
    ch.query_one_returns.append(None)
    await find_active_pattern("pid-1", org="clickhouse", ch=ch)
    sql, params = ch.query_one_calls[0]
    assert "org = {org:String}" in sql
    assert params["org"] == "clickhouse"

    # Without org filter (global fallback)
    ch.query_one_returns.append({"pattern_id": "pid-1"})
    out = await find_active_pattern("pid-1", ch=ch)
    sql2, params2 = ch.query_one_calls[1]
    assert "org = " not in sql2
    assert "org" not in params2
    assert out == {"pattern_id": "pid-1"}


@pytest.mark.asyncio
async def test_tombstone_pattern_uses_mutations_sync() -> None:
    """mutations_sync=2 so the next list call doesn't see the row."""
    ch = StubCH()
    await tombstone_pattern("pid-1", datetime(2026, 5, 17, tzinfo=UTC), ch=ch)
    sql, params = ch.execute_calls[0]
    assert "ALTER TABLE loom.blacklist" in sql
    assert "tombstoned_at = {ts:DateTime}" in sql
    assert "mutations_sync=2" in sql
    assert params["pid"] == "pid-1"


class StreamCH:
    """Answers a bounded read with its rows as ClickHouse's JSONEachRow lines."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.sql: list[str] = []

    @asynccontextmanager
    async def raw_stream(self, sql, params=None, *, settings=None):
        self.sql.append(sql)

        async def chunks():
            for row in self.rows:
                yield (json.dumps(row) + "\n").encode()

        yield chunks()


@pytest.mark.asyncio
async def test_global_list_prints_a_prefix_of_a_long_reason(monkeypatch) -> None:
    """A row's reason and author print as their bounded prefixes, the longest pattern and
    prefixes of control characters (six bytes each in JSON) still fit the row bound."""
    from server.memory.app import blacklist as blacklist_app

    monkeypatch.setattr(blacklist_app, "require_global_authority", lambda verb: None)
    # What ClickHouse answers for a row whose reason and author are longer than the
    # prefixes the projection takes.
    row = {
        "pattern_id": "00000000-0000-4000-8000-000000000001",
        "org": "*",
        "namespace": "*",
        "pattern": "\x01" * 4096,
        "pattern_type": "substring",
        "scope": "global",
        "reason_prefix": "\x01" * 512,
        "reason_truncated": 1,
        "created_by_prefix": "\x01" * 256,
        "created_by_truncated": 1,
        "hit_count": 0,
        "created_at": 0,
        "tombstoned_at": None,
        "last_hit_at": None,
    }
    ch = StreamCH([row])
    out = await blacklist_app.list_global_bounded(5, ch=ch, deadline=time.monotonic() + 2)
    (listed,) = out["rows"]
    assert listed["reason"] == "\x01" * 512 and listed["reason_truncated"] is True
    assert listed["created_by"] == "\x01" * 256 and listed["created_by_truncated"] is True
    assert "substringUTF8(reason, 1, 512) AS reason_prefix" in ch.sql[0]
    assert "lengthUTF8(reason) > 512 AS reason_truncated" in ch.sql[0]

"""Unit tests for server/identity/store/grants.py."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.grant_sql import LIVE_GRANT, UNENDED_GRANT
from server.identity.store.grants import find_active_grant, insert_row, list_active, with_classes


class StubCH:
    def __init__(self) -> None:
        self.query_one_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_one_returns: list[dict[str, Any] | None] = []
        self.query_all_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_all_returns: list[list[dict[str, Any]]] = []
        self.insert_calls: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []

    async def query_one(self, sql, params=None):
        self.query_one_calls.append((sql, params or {}))
        return self.query_one_returns.pop(0) if self.query_one_returns else None

    async def query_all(self, sql, params=None):
        self.query_all_calls.append((sql, params or {}))
        return self.query_all_returns.pop(0) if self.query_all_returns else []

    async def insert(self, table, rows, settings=None):
        self.insert_calls.append((table, rows, settings or {}))


@pytest.mark.asyncio
async def test_insert_row_forces_synchronous_visibility() -> None:
    ch = StubCH()
    await insert_row(
        {
            "org": "clickhouse",
            "namespace": "ns",
            "subject": "alice",
            "role": "writer",
            "granted_at": datetime(2026, 5, 17, tzinfo=UTC),
            "granted_by": "admin",
            "revoked_at": None,
            "expires_at": None,
            "reason": "",
            "version": 1,
        },
        ch=ch,
    )
    table, _, settings = ch.insert_calls[0]
    assert table == "loom.namespace_grants"
    assert settings.get("async_insert") == 0


@pytest.mark.asyncio
async def test_list_active_excludes_revoked() -> None:
    ch = StubCH()
    ch.query_all_returns.append(
        [
            {
                "subject": "alice",
                "role": "writer",
                "granted_at": datetime(2026, 5, 1, tzinfo=UTC),
                "granted_by": "admin",
            },
        ]
    )
    rows = await list_active("clickhouse", "ns", limit=50, ch=ch)
    sql, params = ch.query_all_calls[0]
    assert "revoked_at IS NULL" in sql
    assert "ORDER BY granted_at DESC" in sql
    assert params["lim"] == 50
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_find_active_grant_filters_to_subject() -> None:
    """revoke flow: look up the live grant by (org, ns, subject), use
    its role + granted_by to write a matching revoke row."""
    ch = StubCH()
    ch.query_one_returns.append({"role": "writer", "granted_by": "admin"})
    out = await find_active_grant("clickhouse", "ns", "alice", ch=ch)
    sql, params = ch.query_one_calls[0]
    assert "subject = {sub:String}" in sql
    assert "revoked_at IS NULL" in sql
    assert params["sub"] == "alice"
    assert out is not None and (out.role, out.granted_by) == ("writer", "admin")


@pytest.mark.asyncio
async def test_find_active_grant_returns_none_when_revoked() -> None:
    """If the live row is gone, revoke returns False without writing."""
    ch = StubCH()
    ch.query_one_returns.append(None)
    out = await find_active_grant("clickhouse", "ns", "alice", ch=ch)
    assert out is None


@pytest.mark.asyncio
async def test_lineage_grants_reads_each_live_grant_of_the_lineage_in_clickhouse() -> None:
    """A collection lineage's live grants, one per (namespace, subject) with its rank,
    read at sequential consistency, for the caller to fold."""
    from server.core.ch import sequential_reads_active
    from server.identity.store.grants import lineage_grants

    seen: list[bool] = []

    class Reach(StubCH):
        async def query_all(self, sql, params=None):
            seen.append(sequential_reads_active())
            return await super().query_all(sql, params)

    ch = Reach()
    ch.query_all_returns.append(
        [
            {"namespace": "team/docs", "subject": "user:ada@example.com", "rank": 2},
            {"namespace": "team", "subject": "user:bo@example.com", "rank": 0},
        ]
    )
    grants = await lineage_grants("acme", ["team/docs", "team"], ch=ch)
    assert grants == [("team/docs", "user:ada@example.com", 2), ("team", "user:bo@example.com", 0)]
    sql, params = ch.query_all_calls[0]
    assert "FINAL" in sql and LIVE_GRANT in sql
    assert params == {"org": "acme", "nss": ["team/docs", "team"]}
    assert seen == [True]


@pytest.mark.asyncio
async def test_lineage_grants_reads_the_postgres_head(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.identity.store import grants

    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        calls.append((sql, args))
        return [{"namespace": "team", "subject": "everyone", "rank": 1}]

    monkeypatch.setattr(grants.pg, "enabled", lambda: True)
    monkeypatch.setattr(grants.pg, "fetch_rows", fetch_rows)
    assert await grants.lineage_grants("acme", ["team"]) == [("team", "everyone", 1)]
    ((sql, args),) = calls
    assert "namespace = ANY($2::text[])" in sql
    assert args == ("acme", ["team"])
    assert await grants.lineage_grants("acme", []) == [] and len(calls) == 1


@pytest.mark.asyncio
async def test_a_row_without_classes_keeps_its_live_rows_and_a_revocation_lists_none() -> None:
    """A grant row is written whole: one that does not name its field classes takes those
    of its key's live row (none for a new grant, nor over an expired one) from one read, a
    revocation lists none, and a row that names them keeps them."""
    ch = StubCH()
    ch.query_all_returns = [[{"namespace": "ns", "subject": "alice", "field_classes": ["contact"]}]]
    base = {"org": "acme", "namespace": "ns", "role": "writer", "revoked_at": None, "version": 2}
    revoked = datetime(2030, 1, 2, tzinfo=UTC)
    rows = await with_classes(
        [
            {**base, "subject": "alice"},
            {**base, "subject": "bob"},
            {**base, "subject": "carol", "field_classes": ["customer_id"]},
            {**base, "subject": "dave", "revoked_at": revoked},
        ],
        ch=ch,
    )
    assert [r["field_classes"] for r in rows] == [["contact"], [], ["customer_id"], []]
    ((sql, params),) = ch.query_all_calls
    assert UNENDED_GRANT in sql and "FINAL" in sql
    assert params["org"] == "acme" and sorted(params["keys"]) == [("ns", "alice"), ("ns", "bob")]


@pytest.mark.asyncio
async def test_rows_that_all_name_their_classes_read_nothing() -> None:
    ch = StubCH()
    row = {"org": "acme", "namespace": "ns", "subject": "alice", "field_classes": []}
    assert await with_classes([row], ch=ch) == [row]
    assert ch.query_all_calls == []

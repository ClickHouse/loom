"""List attestation checks use full content without expanding previews."""

import json
from unittest.mock import AsyncMock

import pytest

from server.core.hashing import sha256_value
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryListInput
from server.memory.app import query
from tests.unit.test_memory_list_stored_preview import _list_row


@pytest.mark.parametrize("sort", ["recency", "score"])
@pytest.mark.parametrize("attested", ["full", "projected", "changed", "raced", "missing"])
async def test_truncated_list_checks_full_value_at_sql_boundary(monkeypatch, sort, attested):
    value = {"body": "x" * 3000, "omitted": None}
    full = sha256_value(value)
    projected = sha256_value({"body": value["body"]})
    raw = json.dumps(value)
    row = _list_row(
        value=raw[:2048],
        value_text=raw[:2048],
        value_truncated=True,
        content_sha256=projected,
        verified_by="human:reader",
        verified_sha256=projected if attested == "projected" else full,
    )
    base = row.model_dump()
    calls = []

    class CH:
        async def query_all(self, sql, params=None):
            calls.append((sql, params))
            if "value_preview AS value" in sql:
                return [base]
            assert "FROM loom.memory" in sql and "FINAL" not in sql
            assert params["org"] == "acme" and params["ns"] == "team"
            assert params["rows"] == [(row.memory_id, 1, "a", "-", "-")]
            if attested == "missing":
                return []
            fetched = {**value, "omitted": {}} if attested == "changed" else value
            return [
                {
                    "memory_id": row.memory_id,
                    "version": 2 if attested == "raced" else 1,
                    "value": json.dumps(fetched),
                }
            ]

        async def query_one(self, sql, params=None):
            return {"n": 1}

    monkeypatch.setattr(query, "get_client", lambda: CH())
    monkeypatch.setattr(memory_repo, "namespace_version", AsyncMock(return_value=1))
    monkeypatch.setattr(memory_repo, "list_by_namespace", AsyncMock(return_value=[row]))
    monkeypatch.setattr(memory_repo, "count_by_namespace", AsyncMock(return_value=1))
    monkeypatch.setattr(memory_repo, "served_rows", AsyncMock(side_effect=lambda rows: rows))
    query.reset_list_counts_cache()
    inp = MemoryListInput(
        org="acme",
        namespace="team",
        agent="*",
        sort_by=sort,
        limit=1,
        fields=["value", "value_truncated", "verification"],
    )
    (entry,) = (await query._handle_memory_list(inp)).entries
    assert entry.verification == ("human" if attested == "full" else "stale")
    assert entry.value_truncated and isinstance(entry.value, str)
    assert len(entry.value) <= 2049 and entry.value != value
    assert len(calls) == (2 if sort == "score" else 1)
    query.reset_list_counts_cache()


@pytest.mark.parametrize("sort", ["recency", "score"])
@pytest.mark.parametrize("control", ["high", "unattested", "complete", "omitted"])
async def test_list_skips_full_value_reads_when_verification_cannot_need_them(
    monkeypatch, sort, control
):
    row = _list_row(
        value="preview",
        value_truncated=control != "complete",
        sensitivity="high" if control == "high" else "",
        verified_by="" if control == "unattested" else "human:reader",
        verified_sha256=sha256_value("preview"),
    )
    fields = ["value"] if control == "omitted" else ["value", "verification"]
    monkeypatch.setattr(memory_repo, "namespace_version", AsyncMock(return_value=1))
    monkeypatch.setattr(memory_repo, "list_by_namespace", AsyncMock(return_value=[row, row]))
    monkeypatch.setattr(memory_repo, "count_by_namespace", AsyncMock(return_value=2))
    monkeypatch.setattr(memory_repo, "served_rows", AsyncMock(side_effect=lambda rows: rows))

    class CH:
        async def query_all(self, sql, params=None):
            assert "value_preview AS value" in sql
            return [row.model_dump(), row.model_dump()]

        async def query_one(self, sql, params=None):
            return {"n": 2}

    monkeypatch.setattr(query, "get_client", lambda: CH())
    query.reset_list_counts_cache()
    out = await query._handle_memory_list(
        MemoryListInput(
            org="acme", namespace="team", agent="*", sort_by=sort, limit=1, fields=fields
        )
    )
    assert len(out.entries) == 1 and out.truncated
    assert ("verification" in out.model_dump()["entries"][0]) is (control != "omitted")
    query.reset_list_counts_cache()


async def test_full_value_lookup_scopes_and_bounds_exact_page_versions():
    from server.identity.domain.read_scope import ReadFilters
    from server.memory.store.reads import full_values_by_versions

    selected = [("00000000-0000-0000-0000-000000000001", 7, "a", "u", "s")]

    class CH:
        async def query_all(self, sql, params=None):
            from server.core.ch import _apply_statement_ceilings, caller_shaped_var

            limits = {}
            _apply_statement_ceilings(limits, "read")
            assert limits["max_result_bytes"] == 32 * 1024 * 1024
            assert limits["max_memory_usage"] == 256 * 1024 * 1024
            assert limits["result_overflow_mode"] == "throw"
            assert caller_shaped_var.get()
            assert "FROM loom.memory FINAL" not in sql
            assert "sensitivity != 'high'" in sql
            assert "LIMIT 1 BY memory_id, version" in sql
            assert "LIMIT {limit:UInt32}" in sql
            assert "(memory_id, version, agent, user_id, session_id)" in sql
            assert "user_id = {scope_uid:String}" in sql
            assert "session_id = {scope_sid:String}" in sql
            assert params == {
                "org": "acme",
                "ns": "team",
                "rows": selected,
                "limit": 1,
                "scope_uid": "u",
                "scope_sid": "s",
            }
            return []

    assert (
        await full_values_by_versions(
            "acme", "team", selected, scope=ReadFilters("own_session", "u", "s"), ch=CH()
        )
        == {}
    )


@pytest.mark.parametrize("sort", ["recency", "score"])
@pytest.mark.parametrize("first", ["initial", "network", "replica"])
@pytest.mark.parametrize("transport", ["http", "mcp"])
async def test_list_budget_error_http_and_mcp_suggest_smaller_limit(
    monkeypatch, sort, first, transport
):
    import httpx
    from clickhouse_connect.driver.exceptions import DatabaseError
    from fastapi import FastAPI

    from server.core.ch import CHClient
    from server.core.errors import register_exception_handler
    from server.settings import settings
    from server.transport import http, mcp, mcp_call, post_rows

    row = _list_row(
        value="preview",
        value_truncated=True,
        verified_by="human:reader",
        verified_sha256=sha256_value("whole"),
    )

    class CH:
        async def query_all(self, sql, params=None):
            if "value_preview AS value" in sql:
                return [row.model_dump()]
            failures = []
            if first == "network":
                failures.append(ConnectionResetError("peer reset"))
            elif first == "replica":
                failures.append(DatabaseError("Code: 10. Replica schema is behind"))
            failures.append(DatabaseError("Code: 396. DB::Exception: Limit for result exceeded"))
            driver = CHClient()
            driver._bounded = AsyncMock(side_effect=failures)
            driver._reconnect = AsyncMock()
            try:
                return await driver._retry_ladder("query_all", lambda: None, cls="read")
            finally:
                assert driver._reconnect.await_count == (first != "initial")

    monkeypatch.setattr(query, "get_client", lambda: CH())
    monkeypatch.setattr(memory_repo, "namespace_version", AsyncMock(return_value=1))
    monkeypatch.setattr(memory_repo, "list_by_namespace", AsyncMock(return_value=[row]))
    monkeypatch.setattr(memory_repo, "served_rows", AsyncMock(side_effect=lambda rows: rows))
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "identity_provider", "single-user")
    monkeypatch.setattr(
        mcp_call,
        "_caller_defaults",
        AsyncMock(
            return_value={
                "org": "acme",
                "namespace": "team",
                "agent": "a",
            }
        ),
    )
    monkeypatch.setattr(post_rows, "post_handler_rows", AsyncMock())
    app = FastAPI()
    http.attach(app)
    mcp.attach(app)
    register_exception_handler(app)
    args = {"org": "acme", "namespace": "team", "agent": "a", "sort_by": sort}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        if transport == "http":
            response = await client.post("/v1/memory.list", json=args)
            assert response.status_code == 422, response.text
            detail = response.json()["detail"]
        else:
            response = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "loom_memory_list", "arguments": args},
                },
            )
            assert "result" in response.json(), response.text
            result = response.json()["result"]
            assert result["isError"], result
            detail = result["structuredContent"]
        assert detail["code"] == "VALIDATION_FAILED"
        assert "smaller memory.list limit" in detail["message"]

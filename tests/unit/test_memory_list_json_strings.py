"""List previews preserve the type decoded at the SQL row boundary."""

import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryListInput
from server.memory.app import query
from server.memory.store.reads import _locate_then_preview
from server.memory.store.rows import Identity
from tests.unit.test_memory_list_stored_preview import _listed
from tests.unit.test_memory_stored_null_hash import _stored_row
from tests.unit.test_read_verify_hash_contract import IDENTITY, MID

pytest_plugins = ["tests.unit.test_read_verify_hash_contract"]

VALUES = [
    "null",
    "true",
    "0",
    "[]",
    "{}",
    '"nested"',
    "",
    None,
    True,
    False,
    0,
    [],
    {},
    {"a": None},
    json.dumps(["x" * 100]),
    ["x" * 100],
    json.dumps({"body": "x" * 100}),
    {"body": "x" * 100},
]


async def _sql_list(reads, monkeypatch, value, sort, preview_chars):
    row = _stored_row(reads, value)
    base = row.model_dump(exclude={"value", "value_text"})
    raw = json.dumps(value)

    class RecencyCH:
        def __init__(self):
            self.calls = 0

        async def query_all(self, sql, params=None):
            self.calls += 1
            if self.calls == 1:
                assert "value_len > 2048 AS value_truncated" in sql
                assert "value_preview" not in sql
                return [base]
            assert "SELECT memory_id, version, value_preview" in sql
            assert params["pairs"] == [(MID, base["version"])]
            return [{"memory_id": MID, "version": base["version"], "value_preview": raw}]

    rows = await _locate_then_preview(
        RecencyCH(),
        Identity(**IDENTITY),
        where=["org = {org:String}"],
        order_clause="ORDER BY created_at DESC",
        params={"org": "o", "ns": "ns", "limit": 10, "offset": 0},
    )
    assert rows[0].value == value and type(rows[0].value) is type(value)
    await _listed(monkeypatch, rows, preview_chars=preview_chars)

    class ScoreCH:
        async def query_all(self, sql, params=None):
            assert "value_preview AS value" in sql
            return [{**base, "value": raw}]

        async def query_one(self, sql, params=None):
            return {"n": 1}

    monkeypatch.setattr(query, "get_client", lambda: ScoreCH())
    monkeypatch.setattr(memory_repo, "served_rows", AsyncMock(side_effect=lambda rows: rows))
    return MemoryListInput(**IDENTITY, sort_by=sort, limit=10, preview_chars=preview_chars)


@pytest.mark.parametrize("value", VALUES)
@pytest.mark.parametrize("sort", ["recency", "score"])
@pytest.mark.parametrize("preview_chars", [40, 2048])
async def test_sql_rows_and_http_mcp_list_preserve_value_types(
    reads, monkeypatch, value, sort, preview_chars
):
    from server.settings import settings
    from server.transport import http
    from server.transport.lean_results import mcp_op_result

    inp = await _sql_list(reads, monkeypatch, value, sort, preview_chars)
    text = value if isinstance(value, str) else json.dumps(value)
    cut = sort == "recency" and len(text) > preview_chars
    expected = text[:preview_chars] + "\u2026" if cut else value
    (entry,) = (await query._handle_memory_list(inp)).entries
    assert entry.value == expected and type(entry.value) is type(expected)
    assert entry.value_truncated is cut
    assert entry.verification == "human"

    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(http, "emit_agent_event", Mock())
    app = FastAPI()
    http.attach(app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/v1/memory.list", json=inp.model_dump())
        assert response.status_code == 200, response.text
        data = response.json()
        for shaped in (data, mcp_op_result("memory.list", data, {}, None)):
            (detail,) = shaped["entries"]
            assert "value" in detail
            assert detail["value"] == expected and type(detail["value"]) is type(expected)
            assert detail["value_truncated"] is cut
            assert detail["verification"] == "human"
    query.reset_list_counts_cache()

"""An explicit opt-out blocks reports at each entry point."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from server.core.errors import AnalysisUnavailableError
from server.insights.api.models_analysis import InsightsQueryInput
from server.insights.app import analysis
from server.operations.registry import OPERATIONS_BY_NAME


@pytest.fixture(autouse=True)
def disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(analysis.settings, "ch_analysis_enabled", False)


@pytest.mark.parametrize("sql", ["SELECT 1", "SELECT count() FROM documents"])
async def test_disabled_refuses_even_with_a_ready_analyst(
    monkeypatch: pytest.MonkeyPatch, sql: str
) -> None:
    monkeypatch.setattr(analysis, "_ready", True)
    run = AsyncMock(side_effect=AssertionError("ran a caller's statement"))
    check = AsyncMock(side_effect=AssertionError("started a document read"))
    monkeypatch.setattr(analysis, "_run", run)
    monkeypatch.setattr(analysis.field_masking, "refuse_hidden", check)
    request = InsightsQueryInput(org="o", namespace="n", sql=sql)
    with pytest.raises(AnalysisUnavailableError, match="LOOM_CH_ANALYSIS_ENABLED"):
        await OPERATIONS_BY_NAME["insights.query"].handler(request)
    run.assert_not_awaited()
    check.assert_not_awaited()


def test_disabled_query_is_absent_from_discovery_and_routing() -> None:
    from server.transport import mcp_op
    from tests.unit.mcp_listing import listed_tools

    for toolset in ("assistant", "all", "readonly", "context"):
        tools = listed_tools(toolset)
        assert "loom_insights_query" not in tools
        assert not any("insights.query" in tool["description"] for tool in tools.values())
    rows = mcp_op.catalog("", toolset="context", limit=10_000)["ops"]
    names = {row["op"] for row in rows}
    assert "insights.query" not in names
    assert {"knowledge.query", "insights.catalog"} <= names
    assert not mcp_op.reachable(OPERATIONS_BY_NAME["insights.query"], "context")


def test_http_refuses_sql_and_still_serves_the_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.transport import http

    monkeypatch.setattr(analysis.settings, "auth_required", False)
    monkeypatch.setattr(http, "emit_agent_event", lambda **kw: None)
    app = FastAPI()
    http.attach(app)
    client = TestClient(app)
    scope = {"org": "o", "namespace": "n"}
    refused = client.post("/v1/insights.query", json={**scope, "sql": "SELECT 1"})
    assert refused.status_code == 503, refused.text
    assert refused.json()["detail"]["code"] == "ANALYSIS_UNAVAILABLE"
    catalog = client.post("/v1/insights.catalog", json=scope)
    assert catalog.status_code == 200, catalog.text
    assert catalog.json()["tables"]


@pytest.mark.parametrize("toolset", ["assistant", "context", "all"])
async def test_mcp_refuses_the_tool_by_name(monkeypatch: pytest.MonkeyPatch, toolset: str) -> None:
    from server.transport import mcp_call

    monkeypatch.setattr(mcp_call, "emit_token_refusal", lambda *args, **kw: None)
    params = {"name": "loom_insights_query", "arguments": {"sql": "SELECT 1"}}
    result = (await mcp_call._call_tool(1, params, None, None, "", toolset))["result"]
    assert result["isError"]
    assert result["structuredContent"]["code"] == "OP_NOT_ON_MCP"


@pytest.mark.parametrize("enabled", [False, True])
def test_capabilities_match_mcp_availability(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    from server.operations.capabilities import capability_snapshot
    from server.operations.reach import mcp_reach
    from server.transport import mcp_op

    monkeypatch.setattr(analysis.settings, "ch_analysis_enabled", enabled)
    row = capability_snapshot()["ops"]["insights.query"]
    assert row["toolsets"] == (["all", "assistant"] if enabled else [])
    assert row["mcp_tier"] == ("extended" if enabled else "hidden")
    assert ("mcp_all" in mcp_reach("insights.query")) is enabled
    assert mcp_op.reachable(OPERATIONS_BY_NAME["insights.query"], "context") is enabled

"""The answer audience over MCP: no listed tool schema shows `audience`, so a model is not
led to send one, while `loom_op`'s help rows name it for a content op whose caller must;
`loom_search` says in its text who the answer was kept for and keeps the echo in its
structured result."""

from __future__ import annotations

from typing import Any

import pytest

from server.operations.content import returns_content
from server.operations.registry import ALL_OPERATIONS
from server.transport import mcp_op
from server.transport.mcp_schemas import SCHEMA_PROFILES
from server.transport.mcp_tools import search_answer
from tests.unit.test_mcp_listing_budget import _TOOLSETS, _listing


def _properties(schema: Any) -> set[str]:
    """Every property name `schema` declares, at any depth."""
    found: set[str] = set()
    if isinstance(schema, dict):
        found |= set(schema.get("properties") or {})
        for value in schema.values():
            found |= _properties(value)
    elif isinstance(schema, list):
        for value in schema:
            found |= _properties(value)
    return found


@pytest.mark.parametrize("profile", sorted(SCHEMA_PROFILES))
@pytest.mark.parametrize(("toolset", "code"), _TOOLSETS)
def test_no_listed_schema_shows_the_audience(toolset: str, code: bool, profile: str) -> None:
    """Fails when a listed tool's input schema offers `audience`: a model would fill it
    on its own, and who reads the answer is the caller's to say."""
    for tool in _listing(toolset, code, profile):
        assert "audience" not in _properties(tool.get("inputSchema")), tool["name"]


def test_loom_op_help_names_the_audience_of_every_content_op_it_routes() -> None:
    """Fails when a content op that takes an audience is routed by `loom_op` without its
    help row naming it: a bot that must name an audience learns the argument there."""
    rows = {r["op"]: r for r in mcp_op.catalog("", limit=10_000)["ops"]}
    taking = [
        op.name
        for op in ALL_OPERATIONS
        if returns_content(op) and "audience" in op.input_model.model_fields and op.name in rows
    ]
    assert "search.query" in taking
    for name in taking:
        assert "audience" in rows[name].get("optional", []), name


def _payload(**more: Any) -> dict[str, Any]:
    empty: dict[str, Any] = {"results": []}
    return {"memory": empty, "knowledge": empty, "profile": empty, "conversations": empty, **more}


def test_loom_search_says_who_the_answer_was_kept_for() -> None:
    out = search_answer(_payload(audience="group:g"), {"query": "q"}, "team")
    assert "audience: group:g" in out["content"][0]["text"].splitlines()
    assert out["structuredContent"]["audience"] == "group:g"
    plain = search_answer(_payload(), {"query": "q"}, "team")
    assert "audience:" not in plain["content"][0]["text"]
    assert "audience" not in plain["structuredContent"]

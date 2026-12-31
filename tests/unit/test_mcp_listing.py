"""`listed_tools` reads a listing under the settings it sets and restores them after."""

from __future__ import annotations

import pytest

from server.settings import settings
from server.transport import mcp_tools
from tests.unit.mcp_listing import listed_tools


def test_a_listing_is_read_with_its_own_settings_and_restores_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "mcp_toolset", "context")
    monkeypatch.setattr(settings, "mcp_code_tools", True)
    monkeypatch.setattr(settings, "mcp_schema_profile", "compact")
    tools = listed_tools("core")
    assert all(name == tool["name"] for name, tool in tools.items())
    assert "loom_op" in tools and not [n for n in tools if n.startswith("loom_code_")]
    assert "outputSchema" not in tools["loom_search"], "the standard profile"
    assert "loom_code_search" in listed_tools("core", code=True)
    restored = (settings.mcp_toolset, settings.mcp_code_tools, settings.mcp_schema_profile)
    assert restored == ("context", True, "compact")


def test_a_listing_that_names_a_tool_twice_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _twice(**_: object) -> list[dict]:
        return [{"name": "loom_search"}, {"name": "loom_search"}]

    monkeypatch.setattr(mcp_tools, "_tools_descriptor", _twice)
    with pytest.raises(AssertionError, match="loom_search"):
        listed_tools("context")

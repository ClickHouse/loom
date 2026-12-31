"""The tools `tools/list` sends a connection, read as a test reads a listing."""

from __future__ import annotations

import asyncio
import json

import pytest

from server.settings import settings
from server.transport import mcp_tools
from server.transport.mcp_schemas import DEFAULT_SCHEMA_PROFILE


def listed_tools(
    toolset: str, profile: str | None = None, *, code: bool = False
) -> dict[str, dict]:
    """The tools `tools/list` sends a ``?toolset=`` connection under schema ``profile``, by
    name in listing order, with the code tools on when ``code``. A listing names each tool
    once."""
    monkey = pytest.MonkeyPatch()
    monkey.setattr(settings, "mcp_toolset", "core")
    monkey.setattr(settings, "mcp_code_tools", code)
    monkey.setattr(settings, "mcp_schema_profile", DEFAULT_SCHEMA_PROFILE)
    try:
        tools = asyncio.run(mcp_tools._tools_descriptor(toolset=toolset, schema_profile=profile))
    finally:
        monkey.undo()
    by_name = {t["name"]: t for t in tools}
    assert len(by_name) == len(tools), [t["name"] for t in tools]
    return by_name


def budget_tokens(obj: object) -> int:
    """The tokens the listing budget counts `obj` as: a quarter of its compact JSON, with
    each non-ASCII character written as an escape."""
    return len(json.dumps(obj, separators=(",", ":"))) // 4

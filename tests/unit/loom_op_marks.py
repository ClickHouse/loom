"""What every rendered-text test shares: an op the listing leaves out is marked
"(via loom_op)" once and never inside a parenthesis, the synthetic tools a listing
carries, and the tools a listing serves."""

from __future__ import annotations

import asyncio
import re

import pytest

from server.settings import settings
from server.transport.mcp_op import _MARK_TRAIL, _MARKED

# Every trail the renderer writes the marker after, as the renderer spells it.
_TRAIL = rf"(?:{_MARK_TRAIL})"


def marked(op: str) -> re.Pattern[str]:
    """A mention of ``op`` with its "(via loom_op)" marker."""
    return re.compile(rf"(?<![\w.]){re.escape(op)}{_TRAIL} \(via loom_op\)")


def assert_marked_once_outside_parentheses(text: str, context: object = "") -> None:
    for marker in re.finditer(re.escape("(via loom_op)"), text):
        # code spans do not count as parentheses
        before = re.sub(r"`[^`]*`", "", text[: marker.start()])
        assert before.count("(") == before.count(")"), (context, text)
    # a marker followed by another parenthesis reads as one
    assert "(via loom_op) (" not in text, (context, text)
    mentions = [m.group(1) for m in _MARKED.finditer(text)]
    assert len(mentions) == len(set(mentions)), (context, mentions)


def synthetic_descriptors(toolset: str) -> list[dict]:
    """The synthetic tools a listing on ``toolset`` carries, built as the listing builds them."""
    from server.transport import mcp_tools
    from server.transport.mcp_op import routes_writes

    return mcp_tools._synthetic_tool_descriptors(
        toolset, mcp_tools.listed_tool_names(toolset), writes=routes_writes(toolset)
    )


def listed_tools(
    toolset: str, profile: str | None = None, *, code: bool = False
) -> dict[str, dict]:
    """The tools `tools/list` sends a ``?toolset=`` connection under schema ``profile``, by
    name in listing order, with the code tools on when ``code``. A listing names each tool
    once."""
    from server.transport import mcp_tools
    from server.transport.mcp_schemas import DEFAULT_SCHEMA_PROFILE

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

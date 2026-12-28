"""Tools added to an exact lookup and search by the dashboard's guided setup.

These are projections of existing MCP operations. A token's grants remain the
authority for every call, including calls outside this connection.
"""

from __future__ import annotations

from typing import Any

from server.operations.agent_connection import EXTRA
from server.transport.mcp_tools import _tools_descriptor

_NOTES = {
    "loom_memory_set": "Save a finding on request. Include scope, evidence, outcome and source.",
    "loom_memory_update": "Correct a saved finding on request. Check its current value first.",
}
_CODE = {
    "loom_code_search": "Find a symbol in the selected repository.",
    "loom_code_grep": "Locate a literal in indexed files.",
    "loom_code_read": "Read indexed source. Check the revision against the checkout.",
    "loom_code_symbol": "Read a symbol definition.",
    "loom_code_callers": "Find calls to a symbol.",
    "loom_code_impact": "Check which callers a change can affect.",
}
_DESCRIPTIONS = _NOTES | _CODE


def routing(selection: str, request: dict[str, Any]) -> str:
    """Only a listed addition reaches coding dispatch. The closed reader refuses
    all other names, including the generic router and synthetic tools."""
    params = request.get("params")
    if request.get("method") == "tools/call" and isinstance(params, dict):
        name = params.get("name")
        if isinstance(name, str) and name in EXTRA[selection]:
            return "coding"
    return "recall"


async def additions(selection: str) -> list[dict[str, Any]]:
    names = EXTRA[selection]
    if not names:
        return []
    tools = await _tools_descriptor(toolset="coding", schema_profile="compact", selected=names)
    return [
        {**tool, "description": _DESCRIPTIONS[tool["name"]]}
        for tool in tools
        if tool["name"] in names
    ]


def instructions(selection: str, auth: Any) -> str:
    tools = EXTRA.get(selection, frozenset())
    code = (
        " Use the index for code locations and team memory for past decisions. "
        "If the index is unavailable, inspect local files when available."
        if "loom_code_read" in tools
        else ""
    )
    spaces: tuple[str, ...] = getattr(auth, "namespaces", ())
    if code and len(spaces) == 2 and "*" not in spaces:
        code += f" Use namespace `{spaces[1]}` on code tools and `{spaces[0]}` on memory tools."
    save = (
        " Save or correct confirmed findings only on explicit request. Include the "
        "symptom, scope, decisive evidence, action, outcome and source."
        if "loom_memory_set" in tools
        else " This connection is read-only."
    )
    return code + save

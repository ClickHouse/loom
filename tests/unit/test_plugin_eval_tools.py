"""The plugin eval's mocked tools carry the definitions the MCP transport lists.

The eval serves a mocked tool with the description and input schema its entry in
`mocks/loom/_tools.json` gives, a saved `tools/list` response
(https://code.claude.com/docs/en/plugin-evals#mock-files). A tool with no entry is
served with no description and a schema that accepts anything, so the model under
test picks and fills tools it cannot read. `scripts/codegen/plugin_eval_tools.py`
writes the file from the transport's listings.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from scripts.codegen import plugin_eval_tools as gen
from server.transport.mcp_tools import _tools_descriptor

PLUGIN = Path(__file__).resolve().parents[2] / "integrations" / "claude-code-plugin"
# Mocked tools no toolset lists: the transport has no definition to save for them.
_ON_NO_LISTING = {"loom_knowledge_upsert", "loom_working_memory_get"}


def _saved() -> dict[str, dict[str, Any]]:
    listing = json.loads(gen.TARGET.path.read_text(encoding="utf-8"))
    assert set(listing) == {"tools"}, "a saved tools/list response is {'tools': [...]}"
    return {tool["name"]: tool for tool in listing["tools"]}


def test_the_saved_definitions_are_what_the_transport_lists() -> None:
    """Fails when an op's description or input model changed and the file did not."""
    assert gen.TARGET.is_current(gen.render()), f"stale: run {gen.COMMAND}"


def test_every_mocked_tool_a_listing_carries_has_a_definition() -> None:
    """Fails on a mock added without its definition, and on a mock for a tool no
    toolset lists: no session can read such a tool."""
    saved = _saved()
    mocked = set(gen.mocked_tools())
    assert mocked - set(saved) == _ON_NO_LISTING, (
        f"mocked tools without a definition: run {gen.COMMAND}, or mock a listed tool"
    )
    assert set(saved) <= mocked, "a definition for a tool with no mock reply"
    for name, tool in saved.items():
        assert set(tool) == {"name", "description", "inputSchema"}, name
        assert tool["description"].strip(), f"{name}: no description"
        assert tool["inputSchema"].get("type") == "object", f"{name}: no input schema"


def test_a_tool_the_plugin_connection_lists_carries_that_definition() -> None:
    """Fails when a tool a plugin session reads is described as another toolset
    describes it: the skill under test is graded against that session's listing."""
    toolset, profile = gen.CONNECTIONS[0]
    plugin = {
        d["name"]: d
        for d in asyncio.run(_tools_descriptor(toolset=toolset, schema_profile=profile))
    }
    saved = _saved()
    shared = sorted(set(plugin) & set(saved))
    assert "loom_memory_set" in shared and "loom_search" in shared
    for name in shared:
        assert saved[name]["description"] == plugin[name]["description"], name
        assert saved[name]["inputSchema"] == plugin[name]["inputSchema"], name


def test_the_first_connection_is_the_plugins_default_endpoint() -> None:
    """Fails when the plugin's endpoint names another listing and the generator
    still reads the old one."""
    manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    endpoint = manifest["userConfig"]["server_url"]["default"]
    toolset, profile = gen.CONNECTIONS[0]
    assert endpoint.endswith(f"/mcp?toolset={toolset}&schema_profile={profile}")


def test_definitions_take_the_first_listing_and_skip_an_unlisted_tool() -> None:
    """Fails when a later listing overrides an earlier one, when a tool with no
    mock or a key other than the three gets in, or when the order is not by name."""
    schema = {"type": "object", "properties": {}}
    first = [{"name": "b", "description": "first", "inputSchema": schema, "annotations": {}}]
    second = [
        {"name": "b", "description": "second", "inputSchema": schema},
        {"name": "a", "description": "only second", "inputSchema": schema, "_meta": {}},
        {"name": "not_mocked", "description": "x", "inputSchema": schema},
    ]
    assert gen.definitions(["b", "on_no_listing", "a"], [first, second]) == [
        {"name": "a", "description": "only second", "inputSchema": schema},
        {"name": "b", "description": "first", "inputSchema": schema},
    ]

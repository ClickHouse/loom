"""`live.query` is reached from every surface an agent or a person calls it on: MCP's
`context` roster as `loom_query`, the Python SDK's `agent.live.query`, `loom live query`
and `loom call`, and it is kept off the dashboard as an agent read."""

from __future__ import annotations

import json

from server.operations.dashboard import AGENT_READ, NOT_IN_DASHBOARD
from server.operations.reach import op_reach
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import op_toolsets
from tests.read_parity import ROOT


def test_live_query_is_on_every_surface_and_off_the_dashboard_as_an_agent_read() -> None:
    assert NOT_IN_DASHBOARD["live.query"] == AGENT_READ
    assert "sdk_method" in op_reach("live.query")
    assert "context" in op_toolsets("live.query")
    assert OPERATIONS_BY_NAME["live.query"].mcp_tool_name == "loom_query"


def test_the_census_rows_name_the_command_the_roster_and_the_reason() -> None:
    commands = json.loads((ROOT / "tests/unit/dedicated_commands.json").read_text())
    assert any(r["words"] == ["live", "query"] and "live.query" in r["ops"] for r in commands)
    roles = {r["op"]: r for r in json.loads((ROOT / "tests/unit/new_op_roles.json").read_text())}
    assert roles["live.query"]["mcp"] == "roster"
    assert roles["live.query"]["dashboard"] == "AGENT_READ"


def test_the_python_sdk_posts_it_from_its_own_client() -> None:
    """Fails when `agent.live.query` stops posting the op itself, leaving the generated
    method its only Python reach."""
    from scripts.codegen.op_reach_census import _sdk_index

    classes, attrs = _sdk_index(ROOT)
    assert classes["LiveClient"]["query"] == {"live.query"}
    assert attrs["live"] == "LiveClient"

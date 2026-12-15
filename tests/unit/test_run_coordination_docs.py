"""The run coordination pages against the code: each page's table of every action on
every surface names operations, MCP tools, SDK methods, commands and dashboard controls
that exist; its "Before you start" table lists its capabilities; every run setting the
pages name exists."""

from __future__ import annotations

import importlib
import re
from pathlib import Path

import pytest

from server.operations.dashboard import NOT_IN_DASHBOARD
from server.operations.reach_manifest import STATIC_REACH
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS, CURATED_TOOLSETS, op_toolsets
from server.settings import Settings
from server.settings._env import NON_SETTINGS_ENV
from tests.unit._docs_tables import (
    cli_commands,
    cli_help,
    code_spans,
    ops_in,
    section,
    table,
    ts_methods,
)

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
PAGES = {"runs": DOCS / "features" / "runs.md"}
SURFACES = {"runs": "## Every action on every surface"}
COLUMNS = [
    "Action",
    "Op and fields",
    "MCP",
    "Python SDK",
    "TypeScript SDK",
    "CLI",
    "Dashboard",
    "Claude Code plugin",
    "Codex plugin",
]
# Each page's actions in order; a change that adds a way to act appends its row.
ACTIONS: dict[str, list[str]] = {
    "runs": [
        "Begin a run with repository, branch, head, task and presence",
        "Report live state, waits and checks",
        "Read one run",
        "Report checks from CI",
        "List active runs with their state",
        "Change the deployment's run settings",
    ],
}
BEFORE = {"runs": "## Before you start"}
BEFORE_COLUMNS = ["Capability", "Needs", "Without it"]
BEFORE_ROWS: dict[str, list[str]] = {"runs": ["Live state of a run"]}
# The hand-written Python SDK classes a cell may name, by module.
PY_CLASSES = {
    "RunClient": "loom.run",
    "RunScope": "loom.run",
}
_ARCHITECTURE = DOCS / "architecture" / "run-coordination.md"


def _rows(page: str) -> list[dict[str, str]]:
    return table(PAGES[page], SURFACES[page], COLUMNS)


def _op_rows() -> list[tuple[str, dict[str, str], str]]:
    """Every row that names an operation, with its page and that operation."""
    out = []
    for page in ACTIONS:
        for row in _rows(page):
            ops = ops_in(row["Op and fields"])
            if ops and not row["Op and fields"].startswith("None"):
                out.append((page, row, ops[0]))
    return out


def test_each_page_lists_its_actions_and_no_cell_is_empty() -> None:
    for page, actions in ACTIONS.items():
        rows = _rows(page)
        assert [row["Action"] for row in rows] == actions, page
        for row in rows:
            for column, cell in row.items():
                assert re.search(r"[A-Za-z]{3}", cell), f"{row['Action']}: nothing under {column}"


def test_op_cells_name_operations_that_exist() -> None:
    """A cell names operations, or the admin route a row's action takes first."""
    from scripts.codegen.sdk_py_admin_gen import admin_routes

    routes = {route.path for route in admin_routes()}
    for page in ACTIONS:
        for row in _rows(page):
            cell = row["Op and fields"]
            if cell.startswith("None"):
                continue
            first = next(iter(code_spans(cell)), "")
            if first.startswith("/v1/"):
                assert first in routes, f"{row['Action']}: {first} is not an admin route"
                continue
            ops = ops_in(cell)
            assert ops, f"{row['Action']}: the op cell names no operation"
            for op in ops:
                assert op in OPERATIONS_BY_NAME, f"{row['Action']}: {op} is not an operation"


def test_mcp_cells_match_the_rosters() -> None:
    """A cell names the op's tool on toolsets that list it, and on every curated toolset
    that does; `loom_op` for an op MCP serves; None for an op MCP hides."""
    for _, row, op in _op_rows():
        cell, action = row["MCP"], row["Action"]
        hidden = op in _MCP_HIDDEN_OPS
        assert cell.startswith("None") == hidden, f"{action}: MCP cell for {op}"
        if hidden:
            continue
        listed = set(op_toolsets(op))
        rostered = re.findall(r"`(loom_\w+)` on the `(\w+)` toolset", cell)
        for tool, toolset in rostered:
            assert tool == OPERATIONS_BY_NAME[op].mcp_tool_name, f"{action}: {tool}"
            assert toolset in listed, f"{action}: {op} is not on {toolset}"
        named = {toolset for _, toolset in rostered}
        assert (listed & CURATED_TOOLSETS) <= named, f"{action}: {sorted(listed)}"
        assert re.findall(r'`loom_op` with `op="([^"]+)"`', cell) == [op], action


def test_sdk_cells_name_methods_that_exist() -> None:
    for _, row, op in _op_rows():
        action, py, ts = row["Action"], row["Python SDK"], row["TypeScript SDK"]
        if not py.startswith("None"):
            calls = re.findall(r"`(\w+)\.(\w+)\(\.\.\.\)`", py)
            assert calls, f"{action}: the Python cell names no method"
            for owner, method in calls:
                assert owner in PY_CLASSES, f"{action}: {owner} is not a documented class"
                cls = getattr(importlib.import_module(PY_CLASSES[owner]), owner)
                assert callable(getattr(cls, method, None)), f"{action}: no {owner}.{method}"
        if not ts.startswith("None"):
            calls = re.findall(r"`client\.(\w+)\.(\w+)\(\.\.\.\)`", ts)
            assert calls, f"{action}: the TypeScript cell names no method"
            assert (op.split(".", 1)[0], ts_methods()[op]) in calls, f"{action}: {calls}"


def test_cli_cells_name_commands_and_flags_that_exist(capsys: pytest.CaptureFixture[str]) -> None:
    for _, row, op in _op_rows():
        action, cell = row["Action"], row["CLI"]
        if cell.startswith("None"):
            continue
        lines = [span for span in code_spans(cell) if span.startswith("loom ")]
        assert lines, f"{action}: the CLI cell names no command"
        for line in lines:
            for path, flags in cli_commands(line):
                if path[0] == "call":
                    assert path == ["call", op], f"{action}: `{line}` calls another operation"
                    path = ["call"]
                printed = cli_help(path, capsys)
                for flag in flags:
                    assert re.search(rf"(?<![\w-]){flag}(?![\w-])", printed), f"`{line}`: {flag}"


def test_dashboard_cells_match_the_reach_manifest() -> None:
    for _, row, op in _op_rows():
        none = row["Dashboard"].startswith("None")
        assert none == (op in NOT_IN_DASHBOARD), f"{row['Action']}: dashboard cell for {op}"
        if not none:
            assert "dashboard" in STATIC_REACH[op], f"{row['Action']}: {op} has no control"


def test_before_you_start_rows() -> None:
    for page, first_cells in BEFORE_ROWS.items():
        rows = table(PAGES[page], BEFORE[page], BEFORE_COLUMNS)
        assert [row["Capability"] for row in rows] == first_cells, page


def test_settings_the_pages_name_exist() -> None:
    # A client variable such as LOOM_RUN_ID is documented as a non-setting name.
    known = {f"LOOM_{name.upper()}" for name in Settings.model_fields} | NON_SETTINGS_ENV
    for page in [*PAGES.values(), _ARCHITECTURE]:
        named = set(re.findall(r"LOOM_RUN_[A-Z_]+", page.read_text()))
        assert named <= known, f"{page.name}: {sorted(named - known)}"


def test_the_sections_the_pages_link_to_exist() -> None:
    for heading in ("## Live state", "### States", "### Client coverage"):
        assert section(PAGES["runs"], heading).strip(), heading

"""Every MCP listing that carries an op with a contract lists its input fields minus the
hidden list `mcp_parity.hidden_fields` computes from declarations.

The hidden list reads the identity rule, field marks, the dashboard-only fields, the
assistant argument tables and the declared synthetic, tier and `context` lists; the
listing reads the built descriptors, the hand-written `loom_search` schema among them. A
field added to a pinned op that no listing shows and no list declares fails here, naming
the toolset and the field, and so does a listed property the op does not take.
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any

import pytest

from server.memory.api.models_loom_search import SearchInput
from server.operations.base import Operation
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import arg_check
from server.transport.mcp_parity import PARITY_TOOLSETS, hidden_fields, listed_tool
from tests.unit._docs_tables import ROOT, cells, code_spans, section
from tests.unit.mcp_listing import listed_tools

PINNED = sorted((op for op in ALL_OPERATIONS if op.contract), key=lambda op: op.name)
CASES = [(toolset, code) for toolset in PARITY_TOOLSETS for code in (False, True)]


def _fields(op: Operation) -> set[str]:
    return {info.alias or name for name, info in op.input_model.model_fields.items()}


def drift(op: Operation, toolset: str, listed: set[str]) -> str:
    """Why `listed`, a tool's properties on `toolset`, is not the op's fields minus its
    hidden list; empty when it is."""
    expected = _fields(op) - hidden_fields(op, toolset).keys()
    unplaced, extra = sorted(expected - listed), sorted(listed - expected)
    lines = []
    if unplaced:
        lines.append(
            f"{op.name} on {toolset}: not listed and on no hidden list: {unplaced}. List it in "
            "the schema, or declare it in server/transport/mcp_parity.py (or mark it "
            "MCP_HIDDEN)"
        )
    if extra:
        lines.append(f"{op.name} on {toolset}: listed but not expected: {extra}")
    return "\n".join(lines)


def _listing(
    monkeypatch: pytest.MonkeyPatch, toolset: str, code: bool, profile: str | None = None
) -> dict[str, dict[str, Any]]:
    monkeypatch.setattr(settings, "mcp_code_tools", code)
    return listed_tools(toolset, profile, code=code)


def test_pinned_ops_are_listed_somewhere() -> None:
    """An empty pinned set or a pinned op no listing carries would check nothing."""
    assert PINNED
    for op in PINNED:
        assert any(listed_tool(op, toolset) for toolset in PARITY_TOOLSETS), op.name


@pytest.mark.parametrize(("toolset", "code"), CASES)
def test_listing_equals_fields_minus_hidden(
    monkeypatch: pytest.MonkeyPatch, toolset: str, code: bool
) -> None:
    tools = _listing(monkeypatch, toolset, code)
    for op in PINNED:
        tool = listed_tool(op, toolset)
        assert (tool in tools) == (tool is not None), (op.name, toolset)
        if tool is not None:
            message = drift(op, toolset, set(tools[tool]["inputSchema"]["properties"]))
            assert not message, message


@pytest.mark.parametrize("toolset", PARITY_TOOLSETS)
def test_hidden_names_are_served(toolset: str) -> None:
    """Each hidden name is a field of the op, so a call that sends it is served and
    `ignored_args` does not name it."""
    for op in PINNED:
        hidden = hidden_fields(op, toolset)
        assert set(hidden) <= _fields(op), (op.name, toolset)
        assert arg_check.unknown_args(op.input_model, dict.fromkeys(hidden, 1)) == []


@pytest.mark.parametrize(("toolset", "code"), CASES)
def test_full_profile_lists_a_superset(
    monkeypatch: pytest.MonkeyPatch, toolset: str, code: bool
) -> None:
    standard = _listing(monkeypatch, toolset, code)
    full = _listing(monkeypatch, toolset, code, "full")
    for op in PINNED:
        tool = op.mcp_tool_name
        if tool in standard:
            listed = set(standard[tool]["inputSchema"]["properties"])
            assert listed <= set(full[tool]["inputSchema"]["properties"]), (op.name, toolset)


def _reference_rows(op: Operation) -> list[tuple[list[str], str, set[str]]]:
    """The rows of the op's listing table on its group page: the toolsets, the tool and
    the options not listed."""
    page = ROOT / "docs" / "reference" / "operations" / f"{op.name.split('.')[0]}.md"
    lines = section(page, f"## `{op.name}`").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("| MCP toolset |"))
    rows = []
    for line in lines[start + 2 :]:
        if not line.startswith("|"):
            break
        toolsets, tool, hidden = cells(line)
        rows.append((code_spans(toolsets), code_spans(tool)[0], set(code_spans(hidden))))
    return rows


@pytest.mark.parametrize("op", PINNED, ids=lambda op: op.name)
def test_reference_prints_each_toolset(op: Operation) -> None:
    """The group page holds one row per set of toolsets that list the op alike, with the
    names `hidden_fields` gives, and each toolset that lists the op once."""
    rows = _reference_rows(op)
    printed = [toolset for toolsets, _, _ in rows for toolset in toolsets]
    assert sorted(printed) == sorted(t for t in PARITY_TOOLSETS if listed_tool(op, t))
    for toolsets, tool, hidden in rows:
        for toolset in toolsets:
            assert (tool, hidden) == (listed_tool(op, toolset), set(hidden_fields(op, toolset)))


def test_a_seeded_drift_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A field added to `search.query`'s input that the hand-written schema does not list
    and no list declares is named, with the toolset."""

    class Drifted(SearchInput):
        seeded_option: int | None = None

    op = dataclasses.replace(OPERATIONS_BY_NAME["search.query"], input_model=Drifted)
    tools = _listing(monkeypatch, "core", False)
    message = drift(op, "core", set(tools["loom_search"]["inputSchema"]["properties"]))
    assert re.search(r"search\.query on core: not listed .*'seeded_option'", message), message

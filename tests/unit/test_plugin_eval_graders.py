"""Every `tool_used` grader of the plugin eval can pass.

A `tool_used` grader passes when the number of matching calls is between `min`
and `max`; `min` is 1 when the file gives none and `max` is unlimited
(https://code.claude.com/docs/en/plugin-evals#grader-types). A grader that
asserts a shape never reached a tool therefore states both bounds, `min: 0` and
`max: 0`: with `max: 0` alone it expects between 1 and 0 calls, and no run
passes it.

A grader also counts a tool the case's session has: a tool with no mock file is
not available to the model
(https://code.claude.com/docs/en/plugin-evals#mock-mcp-servers), and the mocks
are the tools the plugin's connection lists.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from scripts.codegen import plugin_eval_tools as gen

EVALS = Path(__file__).resolve().parents[2] / "integrations" / "claude-code-plugin" / "evals"
# How a session names a tool of the plugin's `loom` MCP server.
_MCP_PREFIX = "mcp__plugin_loom_loom__"
_FRONT_MATTER = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
_GRADERS = sorted(EVALS.rglob("graders/*.md"))


def _front_matter(path: Path) -> dict[str, Any]:
    found = _FRONT_MATTER.match(path.read_text(encoding="utf-8"))
    assert found, f"{path}: no front matter"
    return yaml.safe_load(found.group(1)) or {}


def _empty_range(grader: dict[str, Any]) -> str:
    """The range a `tool_used` grader expects when no count can satisfy it, else ''."""
    if grader.get("type") != "tool_used":
        return ""
    low, high = grader.get("min", 1), grader.get("max")
    return f"{low}..{high}" if high is not None and high < low else ""


def test_every_tool_used_grader_expects_a_count_a_run_can_reach() -> None:
    """Fails on `max: 0` with no `min`: the grader fails with no bad call made."""
    assert _GRADERS, f"no grader files under {EVALS}"
    unreachable = {
        path.relative_to(EVALS).as_posix(): expected
        for path in _GRADERS
        if (expected := _empty_range(_front_matter(path)))
    }
    assert not unreachable, "graders no run can pass (expected min..max): " + ", ".join(
        f"{name} ({expected})" for name, expected in unreachable.items()
    )


def test_the_range_check_applies_the_default_minimum_of_one() -> None:
    """Fails when the check reads a missing `min` as 0 and so lets `max: 0` alone pass."""
    assert _empty_range({"type": "tool_used", "max": 0}) == "1..0"
    assert _empty_range({"type": "tool_used", "min": 0, "max": 0}) == ""
    assert _empty_range({"type": "tool_used", "min": 5}) == ""
    assert _empty_range({"type": "tool_used"}) == ""
    assert _empty_range({"type": "tool_used", "min": 3, "max": 2}) == "3..2"
    assert _empty_range({"type": "regex", "max": 0}) == ""


def test_every_tool_used_grader_counts_a_tool_the_cases_session_has() -> None:
    """Fails on a grader that counts a loom tool with no mock file, or one the
    plugin's connection does not list: no session of a case can call it, so a
    `min` above 0 is never met and an absence grader checks nothing."""
    available = set(gen.mocked_tools()) & {tool["name"] for tool in gen.listing()}
    counted = {
        path.relative_to(EVALS).as_posix(): str(grader["tool"])
        for path in _GRADERS
        if (grader := _front_matter(path)).get("type") == "tool_used"
    }
    assert any(tool.startswith(_MCP_PREFIX) for tool in counted.values())
    unavailable = {
        name: tool
        for name, tool in counted.items()
        if tool.startswith("mcp__") and tool.removeprefix(_MCP_PREFIX) not in available
    }
    assert not unavailable, f"graders that count a tool no case's session has: {unavailable}"

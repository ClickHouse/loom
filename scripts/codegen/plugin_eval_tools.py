"""Generate the tool definitions of the plugin eval's mocked loom server.

`integrations/claude-code-plugin/evals/mocks/loom/_tools.json` is a saved `tools/list`
response (https://code.claude.com/docs/en/plugin-evals#mock-files): the eval serves a
mocked tool with the description and input schema its entry gives, and a tool with no
mock file is not available to the model.

Each tool with a mock reply takes the definition the MCP transport lists for it on the
plugin's own connection (`?toolset=coding&schema_profile=plugin`), which is what a
plugin session reads. A mock for a tool that connection does not list is refused: a
plugin session cannot call it.

    python scripts/codegen/plugin_eval_tools.py          # rewrite the file
    python scripts/codegen/plugin_eval_tools.py --check  # exit 1 when it is stale
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # run as a file
    sys.path.insert(0, str(ROOT))

from scripts.codegen.common import GeneratedFile, generator_main  # noqa: E402
from server.transport.mcp_tools import _tools_descriptor  # noqa: E402

COMMAND = "python scripts/codegen/plugin_eval_tools.py"
MOCKS = ROOT / "integrations" / "claude-code-plugin" / "evals" / "mocks" / "loom"
# (toolset, schema profile) of the plugin's connection.
CONNECTION = ("coding", "plugin")


def mocked_tools() -> list[str]:
    return sorted(path.stem for path in MOCKS.glob("*.md"))


def definitions(mocked: Iterable[str], listing: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The name, description and input schema `listing` gives each mocked tool, in
    name order. Exits on a mocked tool the listing leaves out."""
    listed = {tool["name"]: tool for tool in listing}
    names = sorted(mocked)
    unlisted = [name for name in names if name not in listed]
    if unlisted:
        raise SystemExit(
            f"mocks for tools the plugin's connection does not list: {unlisted}. "
            f"Answer the op through loom_op, with a section in {MOCKS.name}/loom_op.md."
        )
    return [
        {key: listed[name][key] for key in ("name", "description", "inputSchema")} for name in names
    ]


def listing() -> list[dict[str, Any]]:
    """What `tools/list` answers on the plugin's connection."""
    toolset, profile = CONNECTION
    return asyncio.run(_tools_descriptor(toolset=toolset, schema_profile=profile))


def render() -> str:
    tools = definitions(mocked_tools(), listing())
    return json.dumps({"tools": tools}, indent=2, ensure_ascii=False) + "\n"


TARGET = GeneratedFile(MOCKS / "_tools.json", COMMAND)


def main(argv: list[str] | None = None) -> int:
    return generator_main(__doc__, TARGET, render, argv)


if __name__ == "__main__":
    raise SystemExit(main())

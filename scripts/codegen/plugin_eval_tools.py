"""Generate the tool definitions of the plugin eval's mocked loom server.

`integrations/claude-code-plugin/evals/mocks/loom/_tools.json` is a saved `tools/list`
response (https://code.claude.com/docs/en/plugin-evals#mock-files): the eval serves a
mocked tool with the description and input schema its entry gives, and with no
description and a schema that accepts anything when it has no entry.

Each tool with a mock reply takes the definition the MCP transport lists for it, from
the first of two connections that lists it: the plugin's own endpoint
(`?toolset=coding&schema_profile=plugin`), whose definitions a plugin session reads,
then the `all` toolset. A mocked tool neither lists has no definition to save.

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
# (toolset, schema profile) of each connection read, in order of precedence.
CONNECTIONS = (("coding", "plugin"), ("all", "standard"))


def mocked_tools() -> list[str]:
    return sorted(path.stem for path in MOCKS.glob("*.md"))


def definitions(
    mocked: Iterable[str], listings: Sequence[Sequence[dict[str, Any]]]
) -> list[dict[str, Any]]:
    """The name, description and input schema of each mocked tool, in name order, from
    the first listing that carries it; nothing for a tool no listing carries."""
    out = []
    for name in sorted(mocked):
        listed = next((d for listing in listings for d in listing if d["name"] == name), None)
        if listed:
            out.append({key: listed[key] for key in ("name", "description", "inputSchema")})
    return out


def listings() -> list[list[dict[str, Any]]]:
    return [
        asyncio.run(_tools_descriptor(toolset=toolset, schema_profile=profile))
        for toolset, profile in CONNECTIONS
    ]


def render() -> str:
    tools = definitions(mocked_tools(), listings())
    return json.dumps({"tools": tools}, indent=2, ensure_ascii=False) + "\n"


TARGET = GeneratedFile(MOCKS / "_tools.json", COMMAND)


def main(argv: list[str] | None = None) -> int:
    return generator_main(__doc__, TARGET, render, argv)


if __name__ == "__main__":
    raise SystemExit(main())

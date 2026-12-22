"""The example calls the docs show for the `context` tools take only what the listing
offers.

Each example is a marker `<!-- example: tool=<tool> toolset=<toolset> [hidden=a,b] -->`
followed by a ```json block of the call's arguments. Every argument is an option the
tool lists on that toolset, or a hidden one the marker names, and every name in `hidden=`
is on the tool's hidden list. A page with no marker fails, so the check cannot pass on
nothing.
"""

from __future__ import annotations

import asyncio
import json
import re
from functools import cache
from typing import Any

import jsonschema
import pytest

from server.core.paths import REPO_ROOT
from server.settings import settings
from server.transport import mcp_tools as mt
from server.transport.mcp_context import CONTEXT_HIDDEN

PAGES = (
    "docs/reference/mcp.md",
    "docs/features/unified-search.md",
    "docs/reference/read-envelope.md",
)
_MARKER = re.compile(r"^<!-- example:", re.MULTILINE)
_EXAMPLE = re.compile(
    r"^<!-- example: tool=(?P<tool>\S+) toolset=(?P<toolset>\S+)(?: hidden=(?P<hidden>\S+))? -->"
    r"\s*```json\n(?P<body>.*?)\n```",
    re.DOTALL | re.MULTILINE,
)


def _examples(page: str) -> list[tuple[str, str, frozenset[str], dict[str, Any]]]:
    text = (REPO_ROOT / page).read_text(encoding="utf-8")
    found = [
        (
            m["tool"],
            m["toolset"],
            frozenset((m["hidden"] or "").split(",")) - {""},
            json.loads(m["body"]),
        )
        for m in _EXAMPLE.finditer(text)
    ]
    # A marker the pattern does not read is a typo that would leave its example unchecked.
    assert len(found) == len(_MARKER.findall(text)), page
    return found


@cache
def _schema(tool: str, toolset: str) -> dict[str, Any]:
    monkey = pytest.MonkeyPatch()
    monkey.setattr(settings, "mcp_toolset", "core")
    try:
        tools = asyncio.run(mt._tools_descriptor(toolset=toolset))
    finally:
        monkey.undo()
    return next(t["inputSchema"] for t in tools if t["name"] == tool)


@pytest.mark.parametrize("page", PAGES)
def test_each_documented_example_takes_listed_or_hidden_options(page: str) -> None:
    examples = _examples(page)
    assert examples, f"{page} documents no example call"
    for tool, toolset, hidden, arguments in examples:
        where = (page, tool, toolset)
        assert hidden <= CONTEXT_HIDDEN[tool], (*where, sorted(hidden - CONTEXT_HIDDEN[tool]))
        schema = _schema(tool, toolset)
        unlisted = set(arguments) - set(schema["properties"])
        assert unlisted <= hidden, (*where, sorted(unlisted - hidden))
        assert not hidden & set(schema["properties"]), (*where, "a listed option marked hidden")
        jsonschema.validate(arguments, schema)

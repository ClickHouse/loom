"""The example calls the docs show for the `context` tools take only what the listing
offers.

Each example is a marker `<!-- example: tool=<tool> toolset=<toolset> [hidden=a,b] -->`
followed by a ```json block of the call's arguments. Every argument is an option the
tool lists on that toolset, or a hidden one the marker names, and every name in `hidden=`
is on the tool's hidden list. The call validates against the listed schema and against
the op's own input model, which checks a hidden option's value too. A `loom_op` example
validates against the op it names, which the toolset routes. A page with no marker fails,
so the check cannot pass on nothing.
"""

from __future__ import annotations

import json
import re
from functools import cache
from typing import Any

import jsonschema
import pytest

from server.core.paths import REPO_ROOT
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport.mcp_context import CONTEXT_HIDDEN
from server.transport.mcp_op import LOOM_OP_TOOL_NAME, TOOLS_BY_NAME, routes_writes
from tests.unit.mcp_listing import listed_tools

PAGES = (
    "docs/reference/mcp.md",
    "docs/features/unified-search.md",
    "docs/reference/read-envelope.md",
    "docs/features/integrations/agent-instructions.md",
)
_MARKER = re.compile(r"^<!-- example:", re.MULTILINE)
_EXAMPLE = re.compile(
    r"^<!-- example: tool=(?P<tool>\S+) toolset=(?P<toolset>\S+)(?: hidden=(?P<hidden>\S+))? -->"
    r"\s*```json\n(?P<body>.*?)\n```",
    re.DOTALL | re.MULTILINE,
)


def documented_examples(page: str) -> list[tuple[str, str, frozenset[str], dict[str, Any]]]:
    """Each example call `page` marks: its tool, its toolset, the hidden options its marker
    names and its arguments."""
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
    return listed_tools(toolset)[tool]["inputSchema"]


@pytest.mark.parametrize("page", PAGES)
def test_each_documented_example_takes_listed_or_hidden_options(page: str) -> None:
    examples = documented_examples(page)
    assert examples, f"{page} documents no example call"
    for tool, toolset, hidden, arguments in examples:
        where = (page, tool, toolset)
        may_hide = CONTEXT_HIDDEN.get(tool, frozenset())  # `loom_op` hides nothing
        assert hidden <= may_hide, (*where, sorted(hidden - may_hide))
        schema = _schema(tool, toolset)
        unlisted = set(arguments) - set(schema["properties"])
        assert unlisted <= hidden, (*where, sorted(unlisted - hidden))
        assert not hidden & set(schema["properties"]), (*where, "a listed option marked hidden")
        jsonschema.validate(arguments, schema)
        if tool == LOOM_OP_TOOL_NAME:
            op, arguments = OPERATIONS_BY_NAME[arguments["op"]], arguments["arguments"]
            assert op.read_only or routes_writes(toolset), (*where, op.name)
            unknown = set(arguments) - set(op.input_model.model_fields)
            assert not unknown, (*where, op.name, sorted(unknown))
        else:
            op = TOOLS_BY_NAME[tool]
        # The listed schema has no property for a hidden option: the op's model types it.
        # The connection fills the identity.
        identity = {"org": "acme", "namespace": "team", "agent": "reviewer"}
        op.input_model.model_validate({**identity, **arguments})

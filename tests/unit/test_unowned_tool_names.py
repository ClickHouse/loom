"""The skill handler's two tool names are the transport's.

`skill.check` reports `loom_op` and `loom_activate` as known tools. Its module is an
`app` module and may not import `server.transport`, so it holds the two names as
literals; a rename in the transport that the handler missed would report a listed tool
as unknown.
"""

from __future__ import annotations

from server.identity.app.skills import UNOWNED_TOOLS
from server.transport import mcp_config, mcp_op


def test_the_handlers_literals_are_the_transports_tool_names() -> None:
    assert UNOWNED_TOOLS == (mcp_op.LOOM_OP_TOOL_NAME, mcp_config._LOOM_ACTIVATE_TOOL_NAME)

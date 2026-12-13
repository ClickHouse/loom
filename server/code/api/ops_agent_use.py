"""The agent-use operations: `code.hook_events`, the code hook's post of what it
checked."""

from __future__ import annotations

from server.code.api.models_hook_events import CodeHookEventsInput, CodeHookEventsOutput
from server.code.app.hook_events import handle_code_hook_events
from server.operations.base import Operation, Role

OPERATIONS: list[Operation] = [
    # The code hook's own post: a viewer of the repository records what its hook checked.
    Operation(
        name="code.hook_events",
        session_content=True,
        input_model=CodeHookEventsInput,
        output_model=CodeHookEventsOutput,
        handler=handle_code_hook_events,
        idempotent=True,
        required_role=Role.VIEWER,
        writes=True,
    ),
]

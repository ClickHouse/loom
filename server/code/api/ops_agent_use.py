"""The agent-use operations: `code.hook_events`, the code hook's post of what it
checked, and `code.agent_use`, the report of how coding agents used the code index.

The report is an org-level read: its handler resolves the caller's code reach and
scopes every statement to it, so the transport checks the role alone
(`skip_namespace_authz`) and gates a scoped token on its best namespace role
(`deployment_scoped`)."""

from __future__ import annotations

from server.code.api.models_agent_use import CodeAgentUseInput, CodeAgentUseOutput
from server.code.api.models_hook_events import CodeHookEventsInput, CodeHookEventsOutput
from server.code.app.agent_use import handle_code_agent_use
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
    Operation(
        name="code.agent_use",
        input_model=CodeAgentUseInput,
        output_model=CodeAgentUseOutput,
        handler=handle_code_agent_use,
        idempotent=True,
        required_role=Role.VIEWER,
        skip_namespace_authz=True,
        deployment_scoped=True,
    ),
]

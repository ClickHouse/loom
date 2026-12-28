"""Operations over the wire models in `server.memory.api.models_publish`."""

from __future__ import annotations

from server.memory.api.models_publish import (
    MemoryPublishDeclineInput,
    MemoryPublishDeclineOutput,
    MemoryPublishRequestInput,
    MemoryPublishRequestOutput,
)
from server.memory.app.publish_requests import handle_publish_decline, handle_publish_request
from server.operations.base import Operation, Role

# A person's request, made in the dashboard's memory drawer. Addressed by the row's id: the
# handler reads the row as the caller does and answers anyone but its person as for a
# missing row.
memory_publish_request = Operation(
    name="memory.publish_request",
    maturity="experimental",
    input_model=MemoryPublishRequestInput,
    output_model=MemoryPublishRequestOutput,
    handler=handle_publish_request,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    writes=True,
    row_scoped=True,  # The handler reads the row as the caller does
)

# A holder's decision, made in the dashboard's Labelled outputs. Addressed by the request's
# id: the handler answers anyone the open request does not name as for a missing one.
memory_publish_decline = Operation(
    name="memory.publish_decline",
    maturity="experimental",
    input_model=MemoryPublishDeclineInput,
    output_model=MemoryPublishDeclineOutput,
    handler=handle_publish_decline,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    writes=True,
    row_scoped=True,  # The handler checks the caller is named and still holds its place
)

OPERATIONS: list[Operation] = [memory_publish_request, memory_publish_decline]

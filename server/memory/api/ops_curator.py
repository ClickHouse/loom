"""The `curator.status` operation declaration; its wire models are in `models_curator`."""

from __future__ import annotations

from server.memory.api.models_curator import CuratorStatusInput, CuratorStatusOutput
from server.memory.app.curator_status import handle_curator_status
from server.operations.base import Operation, Role

# Admin: the report lists facts of every writer in the namespace and what its reviewers
# decided.
curator_status = Operation(
    name="curator.status",
    maturity="experimental",
    input_model=CuratorStatusInput,
    output_model=CuratorStatusOutput,
    handler=handle_curator_status,
    idempotent=True,
    required_role=Role.ADMIN,
)

OPERATIONS: list[Operation] = [curator_status]

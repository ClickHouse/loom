"""Operations over the wire models in `server.memory.api.models_user_corrections`."""

from __future__ import annotations

from server.memory.api.models_user_corrections import (
    UserCorrectionsListInput,
    UserCorrectionsListOutput,
)
from server.memory.app.user_corrections_ops import handle_user_corrections_list
from server.operations.base import Operation, Role

user_corrections_list = Operation(
    name="memory.user_corrections.list",
    maturity="experimental",
    input_model=UserCorrectionsListInput,
    output_model=UserCorrectionsListOutput,
    handler=handle_user_corrections_list,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)


OPERATIONS: list[Operation] = [user_corrections_list]

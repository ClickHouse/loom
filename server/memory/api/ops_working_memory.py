"""Operations over the wire models in `server.memory.api.models_working_memory`."""

from __future__ import annotations

from server.memory.api.models_working_memory import (
    WorkingMemoryAppendInput,
    WorkingMemoryAppendOutput,
    WorkingMemoryCompactInput,
    WorkingMemoryCompactOutput,
    WorkingMemoryDeleteInput,
    WorkingMemoryDeleteOutput,
    WorkingMemoryGetInput,
    WorkingMemoryGetOutput,
    WorkingMemoryMutationOutput,
    WorkingMemoryRenderInput,
    WorkingMemoryRenderOutput,
    WorkingMemoryReplaceInput,
    WorkingMemorySetInput,
)
from server.memory.app.working_memory import (
    handle_working_memory_append_op,
    handle_working_memory_compact_op,
    handle_working_memory_delete,
    handle_working_memory_get,
    handle_working_memory_render_op,
    handle_working_memory_replace_op,
    handle_working_memory_set_op,
)
from server.operations.base import Operation, Role

working_memory_get = Operation(
    name="working_memory.get",
    maturity="experimental",
    input_model=WorkingMemoryGetInput,
    output_model=WorkingMemoryGetOutput,
    handler=handle_working_memory_get,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

working_memory_set = Operation(
    name="working_memory.set",
    session_content=True,
    stores_content=True,
    contract=2,
    input_model=WorkingMemorySetInput,
    output_model=WorkingMemoryMutationOutput,
    handler=handle_working_memory_set_op,
    idempotent=True,
    required_role=Role.WRITER,
    audit=False,
)

working_memory_append = Operation(
    name="working_memory.append",
    session_content=True,
    stores_content=True,
    maturity="experimental",
    input_model=WorkingMemoryAppendInput,
    output_model=WorkingMemoryAppendOutput,
    handler=handle_working_memory_append_op,
    idempotent=False,
    required_role=Role.WRITER,
    audit=False,
)

working_memory_replace = Operation(
    name="working_memory.replace",
    stores_content=True,
    maturity="experimental",
    input_model=WorkingMemoryReplaceInput,
    output_model=WorkingMemoryMutationOutput,
    handler=handle_working_memory_replace_op,
    idempotent=True,
    required_role=Role.WRITER,
    audit=False,
)

working_memory_compact = Operation(
    name="working_memory.compact",
    maturity="experimental",
    input_model=WorkingMemoryCompactInput,
    output_model=WorkingMemoryCompactOutput,
    handler=handle_working_memory_compact_op,
    idempotent=False,
    required_role=Role.WRITER,
    audit=False,
)

working_memory_delete = Operation(
    name="working_memory.delete",
    maturity="experimental",
    input_model=WorkingMemoryDeleteInput,
    output_model=WorkingMemoryDeleteOutput,
    handler=handle_working_memory_delete,
    idempotent=True,
    required_role=Role.WRITER,
    audit=False,
)

working_memory_render = Operation(
    name="working_memory.render",
    input_model=WorkingMemoryRenderInput,
    output_model=WorkingMemoryRenderOutput,
    handler=handle_working_memory_render_op,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)


OPERATIONS: list[Operation] = [
    working_memory_get,
    working_memory_set,
    working_memory_append,
    working_memory_replace,
    working_memory_compact,
    working_memory_delete,
    working_memory_render,
]

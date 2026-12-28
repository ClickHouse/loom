"""Operations over the wire models in `server.memory.api.models_unreadable`."""

from __future__ import annotations

from server.memory.api.models_unreadable import (
    MemoryDeleteUnreadableInput,
    MemoryDeleteUnreadableOutput,
)
from server.memory.app.items_gone import handle_delete_unreadable
from server.operations.base import Operation, Role

# A person's delete of a memory the worklist lists to them as reading for nobody, from the
# command its entry names. Gated as a viewer of the namespace: the handler admits the
# memory's person, or an admin of the namespace, and answers anyone else as for a missing
# memory. Its audit row names the memory's id and takes the deleted row's label
# (`audit_label`), so it is served only to the readers that row is.
memory_delete_unreadable = Operation(
    name="memory.delete_unreadable",
    maturity="experimental",
    input_model=MemoryDeleteUnreadableInput,
    output_model=MemoryDeleteUnreadableOutput,
    handler=handle_delete_unreadable,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=True,
)

OPERATIONS: list[Operation] = [memory_delete_unreadable]

"""Operations over the wire models in `server.memory.api.models_demonstrate`."""

from __future__ import annotations

from server.memory.api.models_demonstrate import MemoryDemonstrateInput, MemoryDemonstrateOutput
from server.memory.app.demonstrate import handle_memory_demonstrate
from server.operations.base import Operation, Role
from server.operations.reply_shape import STORED, ReplyShape

memory_demonstrate = Operation(
    name="memory.demonstrate",
    maturity="experimental",
    input_model=MemoryDemonstrateInput,
    output_model=MemoryDemonstrateOutput,
    handler=handle_memory_demonstrate,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    # Cut where the reply is largest and continued from the stored answer: a call ranks
    # its examples through a memory search, which may ask a model, as a replay would again.
    reply_shape=ReplyShape(kind="items", narrow=("k", "max_block_chars"), resume=STORED),
)

OPERATIONS: list[Operation] = [memory_demonstrate]

"""Operations over the wire models in `server.memory.api.models_demonstrate`."""

from __future__ import annotations

from server.memory.api.models_demonstrate import MemoryDemonstrateInput, MemoryDemonstrateOutput
from server.memory.app.demonstrate import handle_memory_demonstrate
from server.operations.base import Operation, Role
from server.operations.reply_shape import ReplyShape

memory_demonstrate = Operation(
    name="memory.demonstrate",
    maturity="experimental",
    input_model=MemoryDemonstrateInput,
    output_model=MemoryDemonstrateOutput,
    handler=handle_memory_demonstrate,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    # A call ranks its examples through a memory search, which may ask a model, so a cut
    # never replays it: the transport parks the hits of the examples it leaves out as a
    # page its `page` reads by key (`search_pages.hit_list_parker`). The few-shot block
    # prints every example's text: a cut that leaves one out leaves the block out.
    reply_shape=ReplyShape(
        kind="items",
        paths=("demonstrations",),
        narrow=("k", "max_block_chars"),
        derived=(("demonstrations", ("few_shot_block",)),),
    ),
)

OPERATIONS: list[Operation] = [memory_demonstrate]

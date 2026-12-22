"""Operations over the wire models in `server.memory.api.models_brief`."""

from __future__ import annotations

from server.memory.api.models_brief import MemoryBriefInput, MemoryBriefOutput
from server.memory.app.brief import (
    handle_memory_brief,
)
from server.memory.app.read_receipts import brief_items, records_receipts
from server.operations.base import Operation, Role
from server.operations.reply_shape import STORED, ReplyShape

memory_brief = Operation(
    name="memory.brief",
    input_model=MemoryBriefInput,
    output_model=MemoryBriefOutput,
    handler=records_receipts(brief_items)(handle_memory_brief),
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    # Cut where the reply is largest and continued from the stored answer: it answers
    # through `memory.ask`, which a replay would run again.
    reply_shape=ReplyShape(kind="items", narrow=("top_k",), resume=STORED),
)


OPERATIONS = [memory_brief]

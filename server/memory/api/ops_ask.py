"""Operations over the wire models in `server.memory.api.models_ask`."""

from __future__ import annotations

from server.memory.api.models_ask import MemoryAskInput, MemoryAskOutput
from server.memory.app.ask.handler import handle_memory_ask
from server.memory.app.read_receipts import ask_items, records_receipts
from server.memory.app.served_reads import ask_keys, records_served
from server.operations.base import Operation, Role
from server.operations.reply_shape import STORED, ReplyShape

memory_ask = Operation(
    name="memory.ask",
    input_model=MemoryAskInput,
    output_model=MemoryAskOutput,
    handler=records_served(ask_keys)(records_receipts(ask_items)(handle_memory_ask)),
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    # Cut where the reply is largest and continued from the stored answer: each call
    # synthesizes its answer with a model and credits the memories it cites, so a replay
    # would pay, credit and answer again.
    reply_shape=ReplyShape(
        kind="items", narrow=("top_k", "bodies", "max_answer_chars"), resume=STORED
    ),
)

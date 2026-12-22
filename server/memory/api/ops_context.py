"""Operations over the wire models in `server.memory.api.models_context`."""

from __future__ import annotations

from server.memory.api.models_context import ContextPackInput, ContextPackOutput
from server.memory.app.context_pack import handle_context_pack
from server.memory.app.read_receipts import pack_items, records_receipts
from server.memory.app.served_reads import records_served, rendered_rows
from server.operations.base import Operation, Role
from server.operations.reply_shape import STORED, ReplyShape

context_pack = Operation(
    name="context.pack",
    session_content=True,
    input_model=ContextPackInput,
    output_model=ContextPackOutput,
    handler=records_served(rendered_rows)(records_receipts(pack_items)(handle_context_pack)),
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    # Cut where the reply is largest and continued from the stored answer: a pack's
    # document section may rerank with a model, which a replay would pay for and rank again.
    reply_shape=ReplyShape(kind="items", narrow=("token_budget", "top_k"), resume=STORED),
)


OPERATIONS = [context_pack]

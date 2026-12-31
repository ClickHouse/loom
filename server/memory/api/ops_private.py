"""Operations over the wire models in `server.memory.api.models_private`."""

from __future__ import annotations

from server.memory.api.models_private import MemoryMoveToTeamInput, MemoryMoveToTeamOutput
from server.memory.app.move_to_team import handle_move_to_team
from server.operations.base import Operation, Role

memory_move_to_team = Operation(
    name="memory.move_to_team",
    maturity="experimental",
    input_model=MemoryMoveToTeamInput,
    output_model=MemoryMoveToTeamOutput,
    handler=handle_move_to_team,
    # Sent again, the move finds the note retired behind the team's memory and says so.
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
)

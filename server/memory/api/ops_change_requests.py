"""Operations over the wire models in `server.memory.api.models_change_requests`."""

from __future__ import annotations

from server.memory.api.models_change_requests import (
    ChangeRequestDecideInput,
    ChangeRequestDecideOutput,
    ChangeRequestsInput,
    ChangeRequestsOutput,
    SuggestChangeInput,
    SuggestChangeOutput,
)
from server.memory.app import change_requests
from server.operations.base import Operation, Role

# Any writer of the namespace asks: whoever a write to the memory was refused to.
memory_suggest_change = Operation(
    name="memory.suggest_change",
    maturity="experimental",
    input_model=SuggestChangeInput,
    output_model=SuggestChangeOutput,
    handler=change_requests.suggest,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
)

memory_change_requests = Operation(
    name="memory.change_requests",
    maturity="experimental",
    input_model=ChangeRequestsInput,
    output_model=ChangeRequestsOutput,
    handler=change_requests.list_cards,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

# A writer of the namespace, on a person's own call: an agent's call answers 403.
# `replays=False`: only a person's own call decides, which the handler alone checks, so a
# keyed call sent again is decided again: it changes nothing and answers `decided: false`
# with the state the first call left the change in.
memory_change_request_decide = Operation(
    name="memory.change_request_decide",
    maturity="experimental",
    input_model=ChangeRequestDecideInput,
    output_model=ChangeRequestDecideOutput,
    handler=change_requests.decide,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
    replays=False,
)

OPERATIONS: list[Operation] = [
    memory_suggest_change,
    memory_change_requests,
    memory_change_request_decide,
]

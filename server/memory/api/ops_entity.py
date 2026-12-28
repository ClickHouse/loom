"""Operations over the wire models in `server.memory.api.models_entity`."""

from __future__ import annotations

from server.memory.api.models_entity import (
    EntityDecideInput,
    EntityDecideOutput,
    EntityHistoryInput,
    EntityHistoryOutput,
    EntitySuggestionsInput,
    EntitySuggestionsOutput,
)
from server.memory.app.entity_decide import handle_entity_decide
from server.memory.app.entity_history import handle_entity_history
from server.memory.app.entity_suggestions import handle_entity_suggestions
from server.operations.base import Operation, Role

entity_decide = Operation(
    name="entity.decide",
    maturity="experimental",
    input_model=EntityDecideInput,
    output_model=EntityDecideOutput,
    handler=handle_entity_decide,
    # A decision's id is deterministic: a repeat of one in force, and a revoke of a
    # revoked one, write nothing.
    idempotent=True,
    required_role=Role.ADMIN,
    # The handler writes the op's one audit row, strictly and before the decision. The
    # transport's row is written after the handler and is fail-open.
    audit=False,
    # No replay: the mentions an answer lists depend on what the caller may read now. A
    # resend runs again, and a repeat of the decision answers `applied: false`.
    replays=False,
    refused_instead=(
        "A namespace admin decides identity in the dashboard (Review queue → Entity "
        "suggestions; Graph view, select the name, then Identity; or Settings → Structure → "
        "Entity identity)."
    ),
)

entity_history = Operation(
    name="entity.history",
    maturity="experimental",
    input_model=EntityHistoryInput,
    output_model=EntityHistoryOutput,
    handler=handle_entity_history,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

entity_suggestions = Operation(
    name="entity.suggestions",
    maturity="experimental",
    input_model=EntitySuggestionsInput,
    output_model=EntitySuggestionsOutput,
    handler=handle_entity_suggestions,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=False,
    # No replay: the example items depend on what the caller may read now.
    replays=False,
    refused_instead=(
        "A namespace admin reviews entity suggestions in the dashboard (Review queue, then "
        "Entity suggestions)."
    ),
)

OPERATIONS: list[Operation] = [entity_decide, entity_history, entity_suggestions]

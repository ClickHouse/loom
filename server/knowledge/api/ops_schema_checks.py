"""Operations over the wire models in `server.knowledge.api.models_schema_checks`."""

from __future__ import annotations

from server.knowledge.api.models_schema_checks import SchemaCheckSetInput, SchemaCheckSetOutput
from server.knowledge.app.schema_checks import handle_schema_checks_set
from server.operations.base import Operation, Role

schema_checks_set = Operation(
    name="knowledge.schema_checks.set",
    maturity="experimental",
    input_model=SchemaCheckSetInput,
    output_model=SchemaCheckSetOutput,
    handler=handle_schema_checks_set,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
)

OPERATIONS: list[Operation] = [schema_checks_set]

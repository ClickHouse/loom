"""Operations over the wire models in `server.knowledge.api.models_schema_checks`."""

from __future__ import annotations

from server.knowledge.api.models_schema_checks import (
    SchemaCheckGetInput,
    SchemaCheckGetOutput,
    SchemaCheckListInput,
    SchemaCheckListOutput,
    SchemaCheckSetInput,
    SchemaCheckSetOutput,
)
from server.knowledge.app.schema_checks import (
    handle_schema_checks_get,
    handle_schema_checks_list,
    handle_schema_checks_set,
)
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

schema_checks_get = Operation(
    name="knowledge.schema_checks.get",
    maturity="experimental",
    input_model=SchemaCheckGetInput,
    output_model=SchemaCheckGetOutput,
    handler=handle_schema_checks_get,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

schema_checks_list = Operation(
    name="knowledge.schema_checks.list",
    maturity="experimental",
    input_model=SchemaCheckListInput,
    output_model=SchemaCheckListOutput,
    handler=handle_schema_checks_list,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

OPERATIONS: list[Operation] = [schema_checks_set, schema_checks_get, schema_checks_list]

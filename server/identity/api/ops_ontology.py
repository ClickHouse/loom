"""Team vocabulary operations beside the registry's register and list
(`ops_namespace.py`): the confirmation of a possibly stale entry."""

from __future__ import annotations

from server.identity.api.models_ontology_confirm import (
    NamespaceConfirmOntologyInput,
    NamespaceConfirmOntologyOutput,
)
from server.identity.app.namespace_ontology_confirm import (
    confirm_audit_subject,
    handle_namespace_confirm_ontology,
)
from server.operations.base import Operation, Role

namespace_confirm_ontology = Operation(
    name="namespace.confirm_ontology",
    maturity="experimental",
    input_model=NamespaceConfirmOntologyInput,
    output_model=NamespaceConfirmOntologyOutput,
    handler=handle_namespace_confirm_ontology,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=confirm_audit_subject,
)

OPERATIONS: list[Operation] = [namespace_confirm_ontology]

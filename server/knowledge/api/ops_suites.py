"""The `knowledge.suites.*` operation declarations; their wire models are in
`models_suites`."""

from __future__ import annotations

from server.knowledge.api.models_suites import (
    KnowledgeSuitesGetInput,
    KnowledgeSuitesGetOutput,
    KnowledgeSuitesListInput,
    KnowledgeSuitesListOutput,
    KnowledgeSuitesPublishInput,
    KnowledgeSuitesPublishOutput,
)
from server.knowledge.app.suites import (
    handle_knowledge_suites_get,
    handle_knowledge_suites_list,
    handle_knowledge_suites_publish,
    publish_audit_subject,
)
from server.operations.base import Operation, Role

# Admin on all three: a suite holds the answers an agent under test is graded against,
# and a writer or a viewer of the namespace is such an agent.
knowledge_suites_publish = Operation(
    name="knowledge.suites.publish",
    maturity="experimental",
    input_model=KnowledgeSuitesPublishInput,
    output_model=KnowledgeSuitesPublishOutput,
    handler=handle_knowledge_suites_publish,
    # A retry of a publish that landed finds its own document current and writes nothing.
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=publish_audit_subject,
)

knowledge_suites_get = Operation(
    name="knowledge.suites.get",
    maturity="experimental",
    input_model=KnowledgeSuitesGetInput,
    output_model=KnowledgeSuitesGetOutput,
    handler=handle_knowledge_suites_get,
    idempotent=True,
    required_role=Role.ADMIN,
)

knowledge_suites_list = Operation(
    name="knowledge.suites.list",
    maturity="experimental",
    input_model=KnowledgeSuitesListInput,
    output_model=KnowledgeSuitesListOutput,
    handler=handle_knowledge_suites_list,
    idempotent=True,
    required_role=Role.ADMIN,
)

OPERATIONS = [knowledge_suites_publish, knowledge_suites_get, knowledge_suites_list]

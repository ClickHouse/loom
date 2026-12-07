"""The `knowledge.reports.*` operation declarations; their wire models are in
`models_reports`."""

from __future__ import annotations

from server.knowledge.api.models_reports import (
    KnowledgeReportsEvidenceInput,
    KnowledgeReportsEvidenceOutput,
    KnowledgeReportsGetInput,
    KnowledgeReportsGetOutput,
    KnowledgeReportsListInput,
    KnowledgeReportsListOutput,
    KnowledgeReportsSubmitInput,
    KnowledgeReportsSubmitOutput,
    KnowledgeReportsUpdateInput,
    KnowledgeReportsUpdateOutput,
)
from server.knowledge.app.reports import (
    handle_knowledge_reports_evidence,
    handle_knowledge_reports_get,
    handle_knowledge_reports_list,
    handle_knowledge_reports_submit,
    handle_knowledge_reports_update,
)
from server.operations.base import Operation, Role

# A keyed retry replays its answer; without a key the report id finds the filed report, within
# the bounds docs/architecture/knowledge-reports.md names.
knowledge_reports_submit = Operation(
    name="knowledge.reports.submit",
    maturity="experimental",
    input_model=KnowledgeReportsSubmitInput,
    output_model=KnowledgeReportsSubmitOutput,
    handler=handle_knowledge_reports_submit,
    idempotent=True,
    required_role=Role.WRITER,
)

# A reporter reads their own report; a maintainer reads any.
knowledge_reports_get = Operation(
    name="knowledge.reports.get",
    maturity="experimental",
    input_model=KnowledgeReportsGetInput,
    output_model=KnowledgeReportsGetOutput,
    handler=handle_knowledge_reports_get,
    idempotent=True,
    required_role=Role.VIEWER,
)

# Viewer: the handler serves every report to an admin and a caller's own to anyone else,
# each of which knowledge.reports.get already serves them. Not idempotent, so its answer
# never enters the replay cache, which would serve mirrored addresses without their proofs.
knowledge_reports_list = Operation(
    name="knowledge.reports.list",
    maturity="experimental",
    input_model=KnowledgeReportsListInput,
    output_model=KnowledgeReportsListOutput,
    handler=handle_knowledge_reports_list,
    idempotent=False,
    required_role=Role.VIEWER,
)

knowledge_reports_update = Operation(
    name="knowledge.reports.update",
    maturity="experimental",
    input_model=KnowledgeReportsUpdateInput,
    output_model=KnowledgeReportsUpdateOutput,
    handler=handle_knowledge_reports_update,
    idempotent=False,
    required_role=Role.ADMIN,
    audit=True,
)

knowledge_reports_evidence = Operation(
    name="knowledge.reports.evidence",
    maturity="experimental",
    input_model=KnowledgeReportsEvidenceInput,
    output_model=KnowledgeReportsEvidenceOutput,
    handler=handle_knowledge_reports_evidence,
    idempotent=False,
    required_role=Role.WRITER,
)

OPERATIONS = [
    knowledge_reports_submit,
    knowledge_reports_get,
    knowledge_reports_list,
    knowledge_reports_update,
    knowledge_reports_evidence,
]

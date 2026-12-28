"""The `knowledge.links.audit` operation declaration; its wire models are in
`models_link_audits`."""

from __future__ import annotations

from server.knowledge.api.models_link_audits import (
    KnowledgeLinksAuditInput,
    KnowledgeLinksAuditOutput,
)
from server.knowledge.app.read_receipts import receipted_links_audit
from server.operations.base import Operation, Role

# A person draws and labels the samples of the links an agent reads: sample and label
# refuse anyone but a person over HTTP, before any read, and the op stays off MCP. status
# answers counts, the interval and the serving state, no item text, to any namespace admin
# over HTTP. The samples carry spans of item text, so each answer is receipted.
knowledge_links_audit = Operation(
    name="knowledge.links.audit",
    maturity="experimental",
    input_model=KnowledgeLinksAuditInput,
    output_model=KnowledgeLinksAuditOutput,
    handler=receipted_links_audit,
    idempotent=False,
    required_role=Role.ADMIN,
    audit=True,
    refused_instead=(
        "Namespace admins audit extractor links on Review queue → Link audits in the dashboard."
    ),
)

OPERATIONS = [knowledge_links_audit]

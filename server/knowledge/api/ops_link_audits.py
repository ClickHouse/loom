"""The `knowledge.links.audit` operation declaration; its wire models are in
`models_link_audits`."""

from __future__ import annotations

from server.knowledge.api.models_link_audits import (
    KnowledgeLinksAuditInput,
    KnowledgeLinksAuditOutput,
)
from server.knowledge.app.read_receipts import receipted_links_audit
from server.operations.base import Operation, Role

# A person labels the links an agent reads, so the op stays off MCP. Its samples carry
# spans of item text, so each answer is receipted.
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

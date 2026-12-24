"""The `knowledge.links.confirm` operation declaration; its wire models are in
`models_findings`. A namespace admin's: the transport checks admin on `namespace` (an org
admin passes)."""

from __future__ import annotations

from server.knowledge.api.models_findings import (
    KnowledgeLinksConfirmInput,
    KnowledgeLinksConfirmOutput,
)
from server.knowledge.app.findings import handle_knowledge_links_confirm
from server.operations.base import Operation, Role

# A namespace admin who is a person, over HTTP; hidden from MCP. Idempotent: a second call
# writes nothing and answers `written: false`.
knowledge_links_confirm = Operation(
    name="knowledge.links.confirm",
    maturity="experimental",
    input_model=KnowledgeLinksConfirmInput,
    output_model=KnowledgeLinksConfirmOutput,
    handler=handle_knowledge_links_confirm,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
)

OPERATIONS: list[Operation] = [knowledge_links_confirm]

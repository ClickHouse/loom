"""The `knowledge.citations.*` operation declarations; their wire models are in
`models_citations`."""

from __future__ import annotations

from server.knowledge.api.models_citations import (
    KnowledgeCitationsCheckInput,
    KnowledgeCitationsCheckOutput,
)
from server.knowledge.app.citations import handle_knowledge_citations_check
from server.operations.base import Operation, Role

# A read: the op stores no state of its own, so clients may approve it as read-only. A
# found citation writes a citation credit (identifiers, no content) through the read
# batch, as a read writes its receipts. A draft's memory citations leave the rows a
# memory.get read leaves: the receipt, the exposure row and, for a high-sensitivity row,
# its audit row.
knowledge_citations_check = Operation(
    name="knowledge.citations.check",
    maturity="experimental",
    input_model=KnowledgeCitationsCheckInput,
    output_model=KnowledgeCitationsCheckOutput,
    handler=handle_knowledge_citations_check,
    idempotent=True,
    required_role=Role.VIEWER,
)

OPERATIONS = [knowledge_citations_check]

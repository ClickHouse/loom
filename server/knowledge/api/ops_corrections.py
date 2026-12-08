"""The `knowledge.corrections.*` operation declarations; their wire models are in
`models_corrections`."""

from __future__ import annotations

from server.knowledge.api.models_corrections import (
    KnowledgeCorrectionsCancelInput,
    KnowledgeCorrectionsCancelOutput,
    KnowledgeCorrectionsGetInput,
    KnowledgeCorrectionsGetOutput,
    KnowledgeCorrectionsListInput,
    KnowledgeCorrectionsListOutput,
    KnowledgeCorrectionsOpenInput,
    KnowledgeCorrectionsOpenOutput,
)
from server.knowledge.app.corrections import (
    handle_knowledge_corrections_cancel,
    handle_knowledge_corrections_get,
    handle_knowledge_corrections_list,
    handle_knowledge_corrections_open,
)
from server.operations.base import Operation, Role

# A repeat finds the stored correction by its id base and answers it with `resumed`, so a
# retry with or without an Idempotency-Key opens one correction.
knowledge_corrections_open = Operation(
    name="knowledge.corrections.open",
    maturity="experimental",
    input_model=KnowledgeCorrectionsOpenInput,
    output_model=KnowledgeCorrectionsOpenOutput,
    handler=handle_knowledge_corrections_open,
    idempotent=True,
    required_role=Role.WRITER,
)

# Writer: the handler serves a correction to its opener and to the namespace's admins,
# and answers anyone else as for a missing id.
knowledge_corrections_get = Operation(
    name="knowledge.corrections.get",
    maturity="experimental",
    input_model=KnowledgeCorrectionsGetInput,
    output_model=KnowledgeCorrectionsGetOutput,
    handler=handle_knowledge_corrections_get,
    idempotent=True,
    required_role=Role.WRITER,
)

# Writer: the handler lists every correction of the namespace for its admins and a
# caller's own for anyone else.
knowledge_corrections_list = Operation(
    name="knowledge.corrections.list",
    maturity="experimental",
    input_model=KnowledgeCorrectionsListInput,
    output_model=KnowledgeCorrectionsListOutput,
    handler=handle_knowledge_corrections_list,
    idempotent=True,
    required_role=Role.WRITER,
)

# Writer: the handler lets the opener and the namespace's admins cancel, and answers
# anyone else as for a missing id. A repeat answers the cancelled correction as stored.
knowledge_corrections_cancel = Operation(
    name="knowledge.corrections.cancel",
    maturity="experimental",
    input_model=KnowledgeCorrectionsCancelInput,
    output_model=KnowledgeCorrectionsCancelOutput,
    handler=handle_knowledge_corrections_cancel,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
)

OPERATIONS = [
    knowledge_corrections_open,
    knowledge_corrections_get,
    knowledge_corrections_list,
    knowledge_corrections_cancel,
]

"""The `knowledge.source.worker.*` operation declarations: the two ops a worker subject
opens and closes a turn of an assigned document source with. Their wire models are in
`models_source_worker`.

A claim is answered by assignment alone: it names no namespace, so the gate admits a
scoped token on its best role in the org (`row_scoped`), and the handler reads only the
caller's home namespace and keeps the rows whose `worker_subject` is the caller. A
commit names its namespace, so the gate requires the writer role there first, and the
handler then requires the assignment. Anyone else is answered as for a source that does
not exist. Neither is idempotent: a cached answer would keep a claim."""

from __future__ import annotations

from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerClaimInput,
    KnowledgeSourceWorkerClaimOutput,
    KnowledgeSourceWorkerCommitInput,
    KnowledgeSourceWorkerCommitOutput,
)
from server.knowledge.app.source_worker_turns import (
    handle_knowledge_source_worker_claim,
    handle_knowledge_source_worker_commit,
    worker_commit_audit_subject,
)
from server.operations.base import Operation, Role

# The answer carries the turn's claim: no diagnostic keeps the arguments or the answer.
knowledge_source_worker_claim = Operation(
    name="knowledge.source.worker.claim",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerClaimInput,
    output_model=KnowledgeSourceWorkerClaimOutput,
    handler=handle_knowledge_source_worker_claim,
    idempotent=False,
    required_role=Role.WRITER,
    row_scoped=True,
    retains_no_payload=True,
)
# The audit row names the source, the caller and the outcome, never the claim or the
# checkpoint.
knowledge_source_worker_commit = Operation(
    name="knowledge.source.worker.commit",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerCommitInput,
    output_model=KnowledgeSourceWorkerCommitOutput,
    handler=handle_knowledge_source_worker_commit,
    idempotent=False,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=worker_commit_audit_subject,
)

OPERATIONS: list[Operation] = [knowledge_source_worker_claim, knowledge_source_worker_commit]

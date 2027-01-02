"""The `knowledge.source.worker.*` operation declarations: the ops a worker subject
opens and closes a turn of an assigned document source with, reads and uploads the
source's copies inside it, and renews the turn's upstream share with. Their wire models
are in `models_source_worker`.

The gate checks no namespace for a claim, whose `namespace` only narrows the offers
beside a source's `name`, so it admits a scoped token on its best role in the org
(`row_scoped`), and the handler keeps only the rows whose `worker_subject` is the
caller. An agent's claim reads the agent's own namespace; any other service account's
reads the org's rows that name it and starts a turn only in a namespace where the caller
holds the writer role, the role the turn's commit needs. A commit names its namespace,
so the gate requires the writer role there first, and the handler then requires the
assignment; `stored`, `put`, `put_batch`, `put_identities` and `renew` are gated as a
commit is. Anyone else is answered as for a source that does not exist. `stored` and
`put_batch` are idempotent: a read answers again, and put_batch's key names one batch of one
turn. `claim`, `put`, `put_identities` and `renew` keep no replay (`replays=False`), so their
answers stay out of every store and a resend runs again; a resend of `commit` or `put_batch`
under the same idempotency key is answered with the first call's answer."""

from __future__ import annotations

from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerClaimInput,
    KnowledgeSourceWorkerClaimOutput,
    KnowledgeSourceWorkerCommitInput,
    KnowledgeSourceWorkerCommitOutput,
    KnowledgeSourceWorkerPutBatchInput,
    KnowledgeSourceWorkerPutBatchOutput,
    KnowledgeSourceWorkerPutIdentitiesInput,
    KnowledgeSourceWorkerPutIdentitiesOutput,
    KnowledgeSourceWorkerPutInput,
    KnowledgeSourceWorkerPutOutput,
    KnowledgeSourceWorkerRenewInput,
    KnowledgeSourceWorkerRenewOutput,
    KnowledgeSourceWorkerStoredInput,
    KnowledgeSourceWorkerStoredOutput,
)
from server.knowledge.app.ingest_lane import handle_knowledge_source_worker_put_batch
from server.knowledge.app.source_worker_identities import (
    handle_knowledge_source_worker_put_identities,
)
from server.knowledge.app.source_worker_turns import (
    handle_knowledge_source_worker_claim,
    handle_knowledge_source_worker_commit,
    handle_knowledge_source_worker_put,
    handle_knowledge_source_worker_renew,
    handle_knowledge_source_worker_stored,
    worker_commit_audit_subject,
)
from server.operations.base import Operation, Role

# The answer carries the turn's claim: no diagnostic keeps the arguments or the answer.
# The `namespace` beside a source's `name` only narrows the offers, and a transport may
# fill it from the caller's session: the handler offers a turn only in a namespace the
# caller writes, so the gate checks none.
knowledge_source_worker_claim = Operation(
    name="knowledge.source.worker.claim",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerClaimInput,
    output_model=KnowledgeSourceWorkerClaimOutput,
    handler=handle_knowledge_source_worker_claim,
    idempotent=False,
    required_role=Role.WRITER,
    row_scoped=True,
    skip_namespace_authz=True,
    retains_no_payload=True,
    # The answer stays out of every store, the idempotency cache's included.
    replays=False,
    criticality="background",
)
# The audit row names the source, the caller, the outcome and how many copies were
# retired, never the claim, the checkpoint or a document.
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
    # A commit of a per-item source's turn is marked once the turn is proven, after which
    # it writes the turn's state: never run in an MCP batch, where a marked result is
    # withheld and a resend would commit again.
    sent_alone=True,
    criticality="background",
)

# A read of ids, revisions and hashes of the caller's own source: no text. Not
# audited: the turn's commit carries the counts.
knowledge_source_worker_stored = Operation(
    name="knowledge.source.worker.stored",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerStoredInput,
    output_model=KnowledgeSourceWorkerStoredOutput,
    handler=handle_knowledge_source_worker_stored,
    idempotent=True,
    required_role=Role.WRITER,
    # Marked for a per-item source's turn, whose result an MCP batch withholds: refused
    # there before it reads, as the turn's other calls are.
    sent_alone=True,
    criticality="background",
)
# The body is a document's text: no diagnostic keeps the arguments. Not audited by the
# transport: the turn's commit carries the counts, and a copy stored under a label it
# declared or carries leaves one row with the label's fields and the address's hash.
knowledge_source_worker_put = Operation(
    name="knowledge.source.worker.put",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerPutInput,
    output_model=KnowledgeSourceWorkerPutOutput,
    handler=handle_knowledge_source_worker_put,
    idempotent=False,
    required_role=Role.WRITER,
    ingest=True,
    retains_no_payload=True,
    # The answer stays out of every store, the idempotency cache's included.
    replays=False,
    criticality="background",
)
# The body holds people's names and addresses: no diagnostic keeps the arguments. Not
# audited: the turn's state carries the counts.
knowledge_source_worker_put_identities = Operation(
    name="knowledge.source.worker.put_identities",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerPutIdentitiesInput,
    output_model=KnowledgeSourceWorkerPutIdentitiesOutput,
    handler=handle_knowledge_source_worker_put_identities,
    idempotent=False,
    required_role=Role.WRITER,
    retains_no_payload=True,
    # The answer stays out of every store, the idempotency cache's included.
    replays=False,
    criticality="background",
)

# The body is up to 500 documents' text: no diagnostic keeps the arguments. Idempotent:
# the replay cache keeps the answer, statuses and addresses, under the worker's key for
# the batch, so a call sent again answers as the first did and writes nothing. Not
# audited by the transport: the turn's commit carries the counts, and a call that stored
# a copy leaves one row with the labels' fields and the addresses' hashes. A bulk write,
# shed with the others.
knowledge_source_worker_put_batch = Operation(
    name="knowledge.source.worker.put_batch",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerPutBatchInput,
    output_model=KnowledgeSourceWorkerPutBatchOutput,
    handler=handle_knowledge_source_worker_put_batch,
    idempotent=True,
    required_role=Role.WRITER,
    ingest=True,
    retains_no_payload=True,
    criticality="batch",
    # Up to four extractions, one embedding call for 500 documents' windows and up to 20
    # issue threads, each written alone.
    client_timeout_s=180,
)

# Writes no turn state, but teaches the budget the rate-limit answers it carries: a resend
# would teach them twice, so it is not idempotent. Not audited: the turn's commit
# carries the counts.
knowledge_source_worker_renew = Operation(
    name="knowledge.source.worker.renew",
    maturity="experimental",
    input_model=KnowledgeSourceWorkerRenewInput,
    output_model=KnowledgeSourceWorkerRenewOutput,
    handler=handle_knowledge_source_worker_renew,
    idempotent=False,
    required_role=Role.WRITER,
    # The answer is a live share of the upstream budget: no store keeps it.
    replays=False,
    # Marked for a per-item source's turn once it is proven, before the budget learns the
    # answers it carries: never run in an MCP batch, where a marked result is withheld and
    # a resend would teach them twice.
    sent_alone=True,
    criticality="background",
)

OPERATIONS: list[Operation] = [
    knowledge_source_worker_claim,
    knowledge_source_worker_commit,
    knowledge_source_worker_stored,
    knowledge_source_worker_put,
    knowledge_source_worker_put_batch,
    knowledge_source_worker_put_identities,
    knowledge_source_worker_renew,
]

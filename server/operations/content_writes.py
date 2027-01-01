"""The content ops whose calls write.

A content op (`Operation.returns_content`) answers only once the namespaces its reply
serves from are recorded as its run's reads (`server.memory.app.run_reads`). When that
record cannot be stored after the handler answered, the reply of a call that writes
(`writes`) is served with its run marked incomplete: the call has written by then, and a
refusal would have the client send the write again. Any other content call is a read, a
new op and a dry run of an op listed here included: its reply is refused then, an audited
read (`knowledge.synthesize`) and one at a higher role (`erasure.export`) too, since its
resend makes none of a write's changes, though it may repeat model calls, upstream probes
and its audit row.
`tests/unit/test_run_reads_census.py` asks each content op that is not `read_only` to be
listed here or named a read in `tests/unit/run_reads_census.json`.
"""

from __future__ import annotations

from typing import Final

WRITES: Final = frozenset({
    "code.coverage.watch", "code.draft_doc", "code.repo.set_documents", "code.repo_group.set",
    "context.offload", "decision.outcome", "decision.record", "decision.review", "entity.decide",
    "experiment.record", "governance.declassify", "hypothesis.record", "inbox.register",
    "knowledge.add", "knowledge.bulk_add", "knowledge.corrections.apply",
    "knowledge.corrections.cancel", "knowledge.corrections.checkpoint",
    "knowledge.corrections.close", "knowledge.corrections.open", "knowledge.dataset_approve",
    "knowledge.delete", "knowledge.draft_decide", "knowledge.legal_hold.place",
    "knowledge.legal_hold.release", "knowledge.legal_hold.update", "knowledge.links.audit",
    "knowledge.source.add", "knowledge.source.held", "knowledge.source.rotate",
    "knowledge.source.set_rules", "knowledge.source.update", "knowledge.source.worker_assign",
    "knowledge.update_metadata", "knowledge.upsert", "live.source.add", "live.source.approve",
    "live.source.check", "live.source.rotate", "memory.append_batch", "memory.bulk_set",
    "memory.consolidate", "memory.import_curated", "memory.move", "memory.pin",
    "memory.record.write", "memory.set", "memory.set_aside", "memory.set_from_messages",
    "namespace.apply_ontology", "namespace.confirm_ontology", "namespace.guide_set",
    "namespace.register_ontology", "namespace.set_inherited_ontology", "observe.record",
    "org.apply_ontology", "org.register_ontology", "org.set_inherited_ontology",
    "org.set_embedding_endpoint", "org.set_model_calls", "org.set_public_grants", "policy.set",
    "procedure.evolve", "procedure.fork", "procedure.revise", "question.answer", "question.ask",
    "requirement.record", "run.intent", "session.brief_save", "skill.decide", "skill.fork",
    "skill.save", "stewardship.assign",
    "stewardship.review", "task.accept", "task.block", "task.cancel", "task.claim", "task.complete",
    "task.create", "task.defer", "task.fail", "task.heartbeat", "task.progress", "task.pull",
    "task.reassign", "task.reopen", "task.resume", "task.unblock", "task.update", "task.wont_do",
})  # fmt: skip


def writes(op_name: str, input_obj: object) -> bool:
    """Whether a call of `op_name` sent with `input_obj` writes: an op of `WRITES` sent
    without `dry_run` true. A dry run makes none of the write's changes and answers what
    the write would do, so it is a read: its resend makes none either, though it may call
    a model or probe an upstream again."""
    return op_name in WRITES and getattr(input_obj, "dry_run", False) is not True

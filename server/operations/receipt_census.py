"""Which ops answer content and write no read receipt, and why.

An op whose answer carries content (`Operation.returns_content`) writes a read receipt
for each item it serves through `records_receipts` (`server/memory/app/read_receipts.py`,
applied where the op is declared), or is named in `NO_RECEIPT` with the reason it writes
none. `tests/unit/test_read_receipts.py` fails on a content op with neither, on an entry
for an op that writes receipts, answers no content or no longer exists, and on a reason
that is not one of those below.
"""

from __future__ import annotations

from typing import Final

ASSISTANT = (
    "an assistant answer: each tool call it makes writes the receipts of what it read, "
    "filed under the answer"
)
WRITE = "a write or state change: the answer is the record the call wrote or changed"
WRITE_CHECK = (
    "a write: the excerpts it answers are the close rows its conflict check compared the "
    "caller's own write with"
)
CONFIG = (
    "configuration a namespace's or org's writers and administrators set (a source and its "
    "card, a rule, policy, schema, vocabulary, guide, hold, group, assignment or "
    "registration), not a recalled item"
)
DIRECTORY = (
    "a directory listing: the names, descriptions and summaries of namespaces, skills, "
    "collections or inboxes"
)
OTHER_RECORD = (
    "a record of a kind the receipt store does not model (a task, run, question, "
    "conversation, structured record, tracker item, report, correction, dataset, "
    "working-memory block or session brief)"
)
CODE_HISTORY = (
    "the repository's history (commits, pull requests, branches, builds and issues), which "
    "the receipt store does not model"
)
DERIVED = (
    "text or figures Loom computes for the call (an analysis, plan, diagram, check, lint, "
    "digest or verdict), naming no stored item at a revision"
)
GRAPH = (
    "an aggregate of the entity graph (entity names, relations and co-occurrence counts), "
    "naming no stored memory row at a revision"
)
INSPECT = (
    "an inspection of memory or knowledge state (lineage, provenance, an audit of what a run "
    "was served, curation queues, traces, previews), not a recall of the items it names"
)
EVIDENCE = "source turns and spans of `loom.memory_evidence`, whose rows hold no revision"
STATUS = (
    "a status or health report: error lines, paths and labels of the index or the ingest, "
    "no recalled item"
)
EXPORT = (
    "a bulk export or transfer of a scope's rows (a snapshot, an evidence pack, an erasure "
    "export, an instance bundle), not a recall"
)
WORKER = "an upstream resource read through the caller's own source worker; nothing is stored"
OWN = "content the caller offloaded in its own session, served back to it"
DATASET_QUERY = (
    "a query over structured datasets: its answer's `receipt` names the snapshots it read"
)
# Interim only: an op that serves stored items the receipt store models and does not
# receipt them yet. The change that gives it receipts deletes its entry.
LATER = "not receipted yet: a later change receipts the stored items it serves"

REASONS = frozenset({
    ASSISTANT, WRITE, WRITE_CHECK, CONFIG, DIRECTORY, OTHER_RECORD, CODE_HISTORY, DERIVED,
    GRAPH, INSPECT, EVIDENCE, STATUS, EXPORT, WORKER, OWN, DATASET_QUERY, LATER,
})  # fmt: skip


def _named_once(*groups: tuple[str, tuple[str, ...]]) -> dict[str, str]:
    """Each group's ops under its reason, as one table; an op named twice is refused."""
    table: dict[str, str] = {}
    for reason, names in groups:
        for name in names:
            if name in table:
                raise ValueError(f"{name} is named twice in NO_RECEIPT")
            table[name] = reason
    return table


_ASSISTANT_OPS: Final = ("assistant.ask",)

_WRITE_OPS: Final = (
    "context.offload", "decision.outcome", "decision.record", "entity.decide",
    "experiment.record", "hypothesis.record", "knowledge.add", "knowledge.bulk_add",
    "knowledge.dataset_approve", "knowledge.delete", "knowledge.draft_decide",
    "knowledge.update_metadata", "knowledge.upsert", "memory.consolidate",
    "memory.import_curated", "memory.move", "memory.record.write", "memory.set_aside",
    "namespace.guide_set", "observe.record", "procedure.evolve", "procedure.fork",
    "procedure.revise", "question.answer", "question.ask", "requirement.record", "run.intent",
    "session.brief_save", "skill.decide", "skill.fork", "skill.save", "stewardship.review",
)  # fmt: skip

_WRITE_CHECK_OPS: Final = (
    "memory.append_batch", "memory.bulk_set", "memory.pin", "memory.set",
    "memory.set_from_messages",
)  # fmt: skip

_CONFIG_OPS: Final = (
    "blacklist.list", "code.repo.set_documents", "code.repo_group.list", "code.repo_group.set",
    "conflicts.allowlist_list", "inbox.register", "knowledge.catalog",
    "knowledge.legal_hold.get", "knowledge.legal_hold.list", "knowledge.legal_hold.place",
    "knowledge.legal_hold.release", "knowledge.legal_hold.update", "knowledge.source.add",
    "knowledge.source.check", "knowledge.source.inspect", "knowledge.source.list",
    "knowledge.source.rotate", "knowledge.source.set_rules", "knowledge.source.update",
    "knowledge.source.worker_assign", "knowledge.suites.get", "live.source.add",
    "live.source.approve", "live.source.check", "live.source.list", "live.source.rotate",
    "memory.definitions.list", "memory_schema.list", "namespace.confirm_ontology",
    "namespace.guide_get", "namespace.guide_history", "namespace.list_ontology",
    "namespace.register_ontology", "org.model_calls", "org.set_model_calls", "policy.list",
    "policy.set", "stewardship.assign", "stewardship.get", "stewardship.list",
)  # fmt: skip

_DIRECTORY_OPS: Final = (
    "collection.list", "inbox.list", "namespace.browse", "namespace.get", "namespace.list",
    "namespace.list_categories", "namespace.list_mine", "namespace.search_categories",
    "namespace.summary", "namespace.taxonomy", "skill.list",
)  # fmt: skip

_OTHER_RECORD_OPS: Final = (
    "conversation.get", "conversation.list", "conversation.list_saved_messages",
    "conversation.search", "conversation.search_saved_messages", "conversation.threads",
    "knowledge.corrections.apply", "knowledge.corrections.cancel",
    "knowledge.corrections.checkpoint", "knowledge.corrections.close",
    "knowledge.corrections.get", "knowledge.corrections.list", "knowledge.corrections.open",
    "knowledge.dataset_get", "knowledge.reports.get", "knowledge.reports.list", "memory.recall",
    "memory.record.conflicts", "memory.record.history", "memory.record.query", "run.active",
    "run.get", "run.list", "session.brief_get", "session.brief_list", "task.accept",
    "task.block", "task.cancel", "task.claim", "task.complete", "task.create", "task.defer",
    "task.fail", "task.get", "task.heartbeat", "task.history", "task.list", "task.progress",
    "task.pull", "task.reassign", "task.reopen", "task.resume", "task.unblock", "task.update",
    "task.updates", "task.wont_do", "tracker.answer", "tracker.component", "tracker.contract",
    "tracker.duplicate_check", "tracker.flaky", "tracker.item", "tracker.links",
    "tracker.release", "tracker.similar", "tracker.test_signal", "working_memory.get",
    "working_memory.render",
)  # fmt: skip

_CODE_HISTORY_OPS: Final = (
    "code.backport_gap", "code.backport_gaps", "code.bisect_candidates", "code.blame_range",
    "code.branch.diff", "code.catch_up", "code.changed_paths", "code.context_packs",
    "code.first_build", "code.history", "code.recent_commits", "code.symbol_history",
    "code.why",
)  # fmt: skip

_DERIVED_OPS: Final = (
    "code.agent_use", "code.conventions", "code.coverage_claim", "code.diagram",
    "code.draft_doc", "code.draft_targets", "code.map", "code.path_guards", "code.pr_check",
    "code.rename_plan", "code.review_brief", "code.setting_facts", "code.test_gate",
    "code.test_home", "code.tests_for", "code.verify", "code.verify_citations",
    "decision.pr_block", "insights.query", "knowledge.citations.check", "memory.aggregate",
    "memory.digests", "memory.instructions_plan", "memory.outline", "namespace.try_ontology",
    "namespace.tune", "namespace.validate", "skill.check",
)  # fmt: skip

_GRAPH_OPS: Final = (
    "facts.list",
    "facts.path",
    "facts.related",
    "facts.traverse",
)

_INSPECT_OPS: Final = (
    "code.session_timeline", "conflicts.list", "conflicts.propose_revision", "curator.status",
    "decision.review_queue", "entity.history", "erasure.speaker_preview",
    "knowledge.dedup_list", "knowledge.gaps.list", "knowledge.inspect", "knowledge.source.held",
    "learnings.list", "memory.auto_retirements", "memory.backlinks", "memory.chain",
    "memory.definitions.disputes", "memory.inspect", "memory.lineage", "memory.proposals",
    "memory.provenance", "memory.related", "memory.search_trace", "memory.search_trace_log",
    "memory.suggestions", "memory.timeline", "memory.user_corrections.list",
    "namespace.worklist", "procedure.list", "run.reliance",
)  # fmt: skip

_EVIDENCE_OPS: Final = ("memory.evidence",)

_STATUS_OPS: Final = (
    "code.coverage.watch", "code.index_errors", "code.index_status", "code.repos",
    "knowledge.ingest_status", "memory.health", "ops.projection_failures.list",
)  # fmt: skip

_EXPORT_OPS: Final = (
    "compliance.export", "erasure.export", "instance.bundle.get_part", "memory.export_evidence",
    "namespace.snapshot",
)  # fmt: skip

_WORKER_OPS: Final = (
    "knowledge.source.live",
    "knowledge.source.worker_resources",
)

_OWN_OPS: Final = ("context.fetch",)

_DATASET_QUERY_OPS: Final = ("knowledge.query",)

_LATER_OPS: Final = (
    "code.callees", "code.callers", "code.context_pack", "code.enclosing", "code.examples",
    "code.files", "code.grep", "code.impact", "code.outline", "code.read",
    "decision.precedents", "knowledge.covering", "knowledge.outline", "knowledge.synthesize",
    "memory.demonstrate", "procedure.locate", "profile.render", "profile.structured",
)  # fmt: skip

NO_RECEIPT: Final[dict[str, str]] = _named_once(
    (ASSISTANT, _ASSISTANT_OPS),
    (WRITE, _WRITE_OPS),
    (WRITE_CHECK, _WRITE_CHECK_OPS),
    (CONFIG, _CONFIG_OPS),
    (DIRECTORY, _DIRECTORY_OPS),
    (OTHER_RECORD, _OTHER_RECORD_OPS),
    (CODE_HISTORY, _CODE_HISTORY_OPS),
    (DERIVED, _DERIVED_OPS),
    (GRAPH, _GRAPH_OPS),
    (INSPECT, _INSPECT_OPS),
    (EVIDENCE, _EVIDENCE_OPS),
    (STATUS, _STATUS_OPS),
    (EXPORT, _EXPORT_OPS),
    (WORKER, _WORKER_OPS),
    (OWN, _OWN_OPS),
    (DATASET_QUERY, _DATASET_QUERY_OPS),
    (LATER, _LATER_OPS),
)

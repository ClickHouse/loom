"""Every delete path on a content table is classified in `REMOVAL_PATHS`.

Static: the path literals `server/` passes to the journal, the rules' reasons and tables,
and each function that deletes from a content table (`delete_sites`: its own statements,
the constants it names, or a delete helper it calls with the table), which `DELETE_SITES`
maps to its path, whose tables hold every table the function deletes from. A new delete
function fails here until it is classified: a removal, which records before it writes,
or a replace or housekeeping delete with its reason."""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Collection, Iterable, Iterator, Mapping
from pathlib import Path
from typing import NamedTuple

from server.core import governance_journal
from server.core.governance_journal import ALL, PathRule
from server.erasure.store import census
from tests.unit._table_mentions import is_postgres_module

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server"

# The calls whose first argument names a path: the journal's, and the plane helpers that
# hand their literal over to `governance_journal.removal`.
PATH_CALLS = frozenset({"removal", "removal_change", "not_journalled", "journalled_by", "_removal"})
DELETE = re.compile(
    r"\bDELETE\s+FROM\b|\bDELETE\s+WHERE\b|\bDROP\s+PARTITION\b|\bTRUNCATE\b", re.IGNORECASE
)
# A statement's words can sit in separate string literals of one call.
MAY_DELETE = re.compile(r"\bDELETE\b|\bPARTITION\b|\bTRUNCATE\b", re.IGNORECASE)
# A module constant's name, which the scan follows into the module it is imported from.
CONSTANT = re.compile(r"_?[A-Z][A-Z0-9_]*")
# An f-string's `{name}` part, as `_text` writes it.
REF = re.compile(r"\{([\w.]+)\}")
# A Postgres statement's parameter, and a ClickHouse one's.
PG_PARAM = re.compile(r"\$\d")
CH_PARAM = re.compile(r"\{\w+:\w")
# The table a delete statement takes rows from: a name, or an f-string's `{name}`.
TARGET = re.compile(
    r"\b(?:DELETE\s+FROM|TRUNCATE(?:\s+TABLE)?(?:\s+IF\s+EXISTS)?)\s+([\w.]*\{[\w.?]+\}|[\w.]+)"
    r"|\bALTER\s+TABLE\s+([\w.]*\{[\w.?]+\}|[\w.]+)(?:\s+ON\s+CLUSTER\s+\S+)?"
    r"\s+(?:DELETE|DROP\s+PARTITION)\b",
    re.IGNORECASE,
)
# Every step of an erasure saga runs under `journalled_by("erasure.request")`.
ERASURE_STEPS = re.compile(r"^server\.erasure\.store\.steps_\w+:")

# "<module>:<function>" -> the path its deletes belong to.
DELETE_SITES: dict[str, str] = {
    "server.cli.authority_mover:abort": "authority.abort",
    "server.code.store.coverage_watches:clear_watches": "store.settled",
    "server.code.store.index.answers:delete_answer_entry": "code.answer_cache",
    "server.code.store.index.base:delete_state_keys": "store.settled",
    "server.code.store.index.paths_staging:delete_paths_parts": "store.settled",
    "server.code.store.index.pg_paths_jobs:drop_unrecorded": "store.settled",
    "server.core.idempotency:_pg_release": "store.settled",
    "server.core.idempotency:check_owned": "store.settled",
    "server.core.idempotency:sweep_expired": "pg.retention_sweep",
    "server.core.jobs:delete_ids": "erasure.request",
    "server.core.jobs:delete_quiet": "pg.retention_sweep",
    "server.core.jobs:erase_fenced": "erasure.request",
    "server.core.jobs:erase_finished": "erasure.request",
    "server.core.jobs:finish_held": "store.settled",
    "server.core.jobs:sweep": "pg.retention_sweep",
    "server.core.jobs:sweep_enqueued": "pg.retention_sweep",
    "server.core.jobs:sweep_expired": "pg.retention_sweep",
    "server.core.jobs:withdraw": "store.settled",
    "server.erasure.store.content_passes:delete_heads": "content.compaction",
    "server.erasure.store.content_passes:forget_cell_rows": "content.namespace_drop",
    "server.erasure.store.content_passes:forget_org_lists": "content.namespace_drop",
    "server.erasure.store.content_passes:rewrite_patched": "content.compaction",
    "server.erasure.store.hold_waits:delete_done": "store.settled",
    "server.erasure.app.org_delete:_delete_tables": "org.delete",
    "server.erasure.store.org_scope:_batch_sql": "org.delete",
    "server.erasure.store.org_scope:_drop_partitions": "org.delete",
    "server.erasure.store.org_scope:delete_batch_logs": "org.delete",
    "server.erasure.store.outside_rows:delete_namespace": "erasure.request",
    "server.erasure.store.outside_rows:delete_user": "erasure.request",
    "server.erasure.store.speaker_code_rows:strip_text_rows": "erasure.request",
    "server.erasure.store.speaker_suppressions:delete_entries_by_namespace": "erasure.request",
    "server.erasure.store.stamped:_delete_user_stamped": "erasure.fence",
    "server.erasure.store.stamped:delete_stamped": "erasure.fence",
    "server.identity.store.instance_transfers:drop_older_versions": "store.superseded",
    "server.identity.store.instance_transfers:drop_parts": "store.settled",
    "server.identity.store.instance_transfers:drop_transfers": "store.settled",
    "server.identity.store.ontology_refs:delete_code_namespace": "code.repo.remove",
    "server.identity.store.skills:remove_below": "skill.delete",
    "server.insights.store.provider_index:reset_derived_index": "provider.index_reset",
    "server.knowledge.app.conversations:_unsave_message": "conversation.unsave",
    "server.knowledge.app.state_restore:_remove_released": "conversation.state_reconcile",
    "server.knowledge.app.state_restore:_undo_lost_compactions": "conversation.state_reconcile",
    "server.knowledge.app.state_retention:_finish": "conversation.state_retention",
    "server.knowledge.store.blobs:_delete_in_postgres": "knowledge.document_purge",
    "server.knowledge.store.blobs:delete": "knowledge.document_purge",
    "server.knowledge.store.blobs:forget_uploads": "knowledge.blob_gc",
    "server.knowledge.store.blobs:free_bytes": "knowledge.blob_gc",
    "server.knowledge.store.blobs:unwrite": "knowledge.reingest",
    "server.knowledge.store.catalog:delete_namespaces": "erasure.request",
    "server.knowledge.store.catalog:purge_index_tombstones": "knowledge.catalog_index_purge",
    "server.knowledge.store.chunk_terms:delete_version_ids": "knowledge.chunk_terms",
    "server.knowledge.store.chunks:delete_versions": "erasure.fence",
    "server.knowledge.store.connected_accounts:erase": "connected_account.remove",
    "server.knowledge.store.content_moves:drop_blobs_sql": "content.move",
    "server.knowledge.store.content_term_stats:drop_hour": "store.settled",
    "server.knowledge.store.content_term_stats:take_back": "knowledge.content_term_stats",
    "server.knowledge.store.content_vectors:delete_space": "knowledge.model_switch",
    "server.knowledge.store.conversations:unsave_message": "conversation.unsave",
    "server.knowledge.store.datasets:forget": "knowledge.reingest",
    "server.knowledge.store.datasets:forget_published": "knowledge.delete",
    "server.knowledge.store.datasets:forget_snapshot": "knowledge.reingest",
    "server.knowledge.store.discussion_turns:delete_revisions": "knowledge.reingest",
    "server.knowledge.store.decision_mining:forget": "knowledge.decision_mining",
    "server.knowledge.store.document_drafts:delete": "knowledge.retired_purge",
    "server.knowledge.store.document_purge:_purge_retracted": "knowledge.source.held",
    "server.knowledge.store.document_purge:_purge_slice": "knowledge.document_purge",
    "server.knowledge.store.document_purge:_retire_item_sets": "knowledge.document_purge",
    "server.knowledge.store.document_purge:purge_revisions": "knowledge.document_purge",
    "server.knowledge.store.gaps:delete_build": "erasure.fence",
    "server.knowledge.store.gaps:delete_builds": "knowledge.gaps_off",
    "server.knowledge.store.gaps:delete_miss": "erasure.fence",
    "server.knowledge.store.gaps:delete_misses": "knowledge.gaps_off",
    "server.knowledge.store.document_label_heads:clear": "knowledge.label_heads",
    "server.knowledge.store.held_items:drop_superseded": "knowledge.source.held",
    "server.knowledge.store.held_items:restore": "knowledge.reingest",
    "server.knowledge.store.held_items:retire_absent": "knowledge.reingest",
    "server.knowledge.store.ingestions:clear_uploads": "store.settled",
    "server.knowledge.store.item_links:delete_owned_keys": "store.derived",
    "server.knowledge.store.legal_holds:delete_older_versions": "store.superseded",
    "server.knowledge.store.link_checks:delete_keys": "erasure.fence",
    "server.knowledge.store.pg_blobs:delete": "knowledge.document_purge",
    "server.knowledge.store.pg_blobs:delete_uploads": "knowledge.document_purge",
    "server.knowledge.store.pg_blobs:forget_uploads": "knowledge.blob_gc",
    "server.knowledge.store.pg_blobs:unwrite": "knowledge.reingest",
    "server.knowledge.store.pg_conversation_states:delete_keys": "conversation.state_reconcile",
    "server.knowledge.store.pg_conversation_states:delete_landed": "store.settled",
    "server.knowledge.store.pg_conversation_states:delete_older": "conversation.state_retention",
    "server.knowledge.store.pg_conversation_states:undo_compaction": "conversation.state_reconcile",
    "server.knowledge.store.pg_datasets:forget": "knowledge.reingest",
    "server.knowledge.store.pg_datasets:forget_published": "knowledge.delete",
    "server.knowledge.store.pg_documents:_purge_by_uris": "knowledge.document_purge",
    "server.knowledge.store.pg_documents:complete_own": "store.settled",
    "server.knowledge.store.pg_documents:delete_revisions": "knowledge.document_purge",
    "server.knowledge.store.pg_documents:drop_purged": "knowledge.document_purge",
    "server.knowledge.store.pg_documents:drop_unbacked": "knowledge.reconcile",
    "server.knowledge.store.pg_documents:drop_version": "knowledge.reingest",
    "server.knowledge.store.pg_documents:sweep_settled": "pg.retention_sweep",
    "server.knowledge.store.pg_jobs:expire": "pg.retention_sweep",
    "server.knowledge.store.pg_mcp_worker_enrollment:_delete_subject": "source_worker.owner_delete",
    "server.knowledge.store.pg_mcp_worker_enrollment:delete_accounts": "erasure.request",
    "server.knowledge.store.pg_mcp_worker_enrollment:drop_link": "store.settled",
    "server.knowledge.store.pg_mcp_worker_enrollment:issue_challenge": "store.settled",
    "server.knowledge.store.pg_schema_checks:copy": "pg.boot_copy",
    "server.knowledge.store.pg_schema_checks:drop": "schema_check.detach",
    "server.knowledge.store.pg_threads:expire": "pg.retention_sweep",
    "server.knowledge.store.pg_uploads:expire": "pg.retention_sweep",
    "server.knowledge.store.presenters:delete_of_source": "knowledge.source.remove",
    "server.knowledge.store.presenters:delete_superseded": "knowledge.observed_listing",
    "server.knowledge.store.restore:delete_row": "knowledge.restore_undo",
    "server.knowledge.store.retired_purge:delete_chunks": "knowledge.retired_purge",
    "server.knowledge.store.retired_purge:delete_copies": "knowledge.retired_purge",
    "server.knowledge.store.source_controls:delete_namespaces": "erasure.request",
    "server.knowledge.store.source_rules:delete_namespaces": "erasure.request",
    "server.knowledge.store.source_unread:delete_namespaces": "erasure.request",
    "server.knowledge.store.sources:erase_connected_owner": "connected_account.remove",
    "server.knowledge.store.sources:erase_worker_accounts": "connected_account.remove",
    "server.knowledge.store.sources:erase_worker_owner": "source_worker.owner_delete",
    "server.core.vectors.index.vector_centroids:delete_generation": "knowledge.vector_upkeep",
    "server.core.vectors.index.vector_centroids:delete_generations_below": "vector_index.ivf_build",
    "server.core.vectors.index.vector_centroids:delete_other_generations": "knowledge.vector_upkeep",
    "server.knowledge.store.access_groups:delete": "knowledge.group_deletion",
    "server.knowledge.store.access_sets:_delete_orphans": "knowledge.mirror_access_sets",
    "server.knowledge.store.access_sets:restamp": "knowledge.mirror_access_sets",
    "server.knowledge.store.org_lists:drop_every": "knowledge.org_lists",
    "server.knowledge.store.org_lists:drop_generation": "knowledge.org_lists",
    "server.knowledge.store.org_lists:drop_levels": "knowledge.org_lists",
    "server.knowledge.store.org_lists:drop_moved": "knowledge.org_lists",
    "server.knowledge.store.org_lists:drop_namespace_model": "knowledge.org_lists",
    "server.knowledge.store.org_lists:drop_orgs": "knowledge.org_lists",
    "server.knowledge.store.org_lists:drop_other": "knowledge.org_lists",
    "server.knowledge.store.org_lists:drop_relisted": "knowledge.org_lists",
    "server.knowledge.store.org_lists:drop_restored": "knowledge.org_lists",
    "server.knowledge.store.org_lists:drop_restored_namespaces": "knowledge.org_lists",
    "server.knowledge.store.org_lists:drop_versions": "knowledge.org_lists",
    "server.knowledge.store.org_lists:forget_namespaces": "knowledge.org_lists",
    "server.knowledge.store.vector_codes:delete_centres_but": "knowledge.vector_training",
    "server.knowledge.store.vector_codes:delete_codes_but": "knowledge.vector_training",
    "server.knowledge.store.vector_codes:rebuild_bitmaps": "knowledge.bitmap_rebuild",
    "server.knowledge.store.vector_codes:replace_centres": "knowledge.centre_recompute",
    "server.knowledge.store.vector_copy:_delete_gone": "knowledge.shadow_copy",
    "server.knowledge.store.vector_copy:delete_copies": "knowledge.vector_upkeep",
    "server.knowledge.store.vector_copy:delete_moved": "knowledge.vector_upkeep",
    "server.knowledge.store.vector_copy:delete_rewritten": "vector_index.ivf_build",
    "server.knowledge.store.vector_copy:restamp_shadow": "knowledge.shadow_copy",
    "server.memory.app.code_links:sweep_unlinkable": "store.derived",
    "server.memory.app.entity_communities:retire_passes": "store.derived",
    "server.memory.app.extraction_queue:clear_queue": "store.settled",
    "server.memory.app.facts:handle_facts_expire_by_adapter": "facts.expire_by_adapter",
    "server.memory.app.projection_failures:clear_failures": "store.settled",
    "server.memory.app.reembed:reembed_all": "reembed.delete_old",
    "server.memory.domain.pg_followers:delete_deliveries_sql": "decision.purge",
    "server.memory.domain.pg_followers:delete_followers_sql": "decision.purge",
    "server.memory.store.capture_inbox:delete": "store.settled",
    "server.memory.store.change_requests:purge_below": "memory.expiry_sweep",
    "server.memory.store.change_requests:purge_keys": "memory.redact",
    "server.memory.store.code_links:_drop_unlinkable": "store.derived",
    "server.memory.store.code_links:insert": "erasure.fence",
    "server.memory.store.code_links:sweep_page": "store.derived",
    "server.memory.store.decision_purge:delete_after_graph": "decision.purge",
    "server.memory.store.decision_purge:delete_derived": "decision.purge",
    "server.memory.store.decision_purge:delete_embeddings": "decision.purge",
    "server.memory.store.decision_purge:delete_heads": "decision.purge",
    "server.memory.store.decision_purge:delete_key_derived": "decision.purge",
    "server.memory.store.decision_purge:delete_links": "decision.purge",
    # A person erasure's kept decision: its pending proposals that quote or link them.
    "server.memory.store.decision_purge:delete_proposals": "erasure.request",
    "server.memory.store.decision_purge:delete_rows": "decision.purge",
    "server.memory.store.decision_purge:send_mutations": "decision.purge",
    "server.memory.store.decision_reviews:delete_by_memory_ids": "decision.purge",
    "server.memory.store.decision_reviews:delete_by_review_ids": "erasure.fence",
    "server.memory.store.decision_sources:_delete_keys": "store.derived",
    "server.memory.store.decision_sources:delete_at_read": "store.derived",
    "server.memory.store.decision_sources:drop_edges": "store.derived",
    "server.memory.store.decision_sources:set_edge_state": "store.derived",
    "server.memory.store.edge_row_links:delete_links": "store.derived",
    "server.memory.store.edge_row_links:delete_links_outside": "store.derived",
    "server.memory.store.entity_pairs:delete_suggestions": "entity.suggestion_expiry",
    "server.memory.store.entity_records:delete_up_to": "entity.record_expiry",
    "server.memory.store.entity_repair:delete_ends": "store.derived",
    "server.memory.store.event_refs:insert": "erasure.fence",
    "server.memory.store.instructions:_drop_refs_of_erased": "erasure.fence",
    "server.memory.store.learnings:delete_candidate_through": "store.settled",
    "server.memory.store.lifecycle:delete_procedure_runs_by_key": "memory.delete",
    "server.memory.store.link_suggestions:purge_redacted_text": "memory.redact",
    "server.memory.store.pg_conflict_allowlist:remove": "conflict.unallow",
    "server.memory.store.pg_context_offloads:delete_heads": "context_offload.reconcile",
    "server.memory.store.pg_context_offloads:sweep_expired": "pg.retention_sweep",
    "server.memory.store.pg_delete_checks:close": "store.settled",
    "server.memory.store.pg_journal:trim_redactions": "pg.retention_sweep",
    "server.memory.store.pg_learnings:delete_candidate_through": "store.settled",
    "server.memory.store.pg_memory:_complete_in": "store.settled",
    "server.memory.store.pg_memory:delete_markers": "store.settled",
    "server.memory.store.pg_memory:delete_pg_memory_keys": "decision.purge",
    "server.memory.store.pg_memory:redact": "memory.redact",
    "server.memory.store.pg_memory:sweep_staged": "pg.retention_sweep",
    "server.memory.store.pg_records:_delete_orphan_heads_sql": "record.retire",
    "server.memory.store.pg_records:copy_heads": "record.write",
    "server.memory.store.pg_records:purge_writer_heads": "decision.purge",
    "server.memory.store.pg_records:purge_records": "memory.redact",
    "server.memory.store.pg_records:restamp_heads": "store.superseded",
    "server.memory.store.pg_records:write": "record.write",
    "server.memory.store.read_receipts:delete_for_addresses": "knowledge.revocation_receipts",
    "server.memory.store.read_receipts:delete_for_source": "knowledge.revocation_receipts",
    "server.memory.store.record_rewrites:delete_below": "store.superseded",
    "server.memory.store.pg_shared:commit": "memory.promote",
    "server.memory.store.pg_shared:delete_below": "pg.delivery",
    "server.memory.store.pg_shared:delete_off_heads": "shared.reconcile",
    "server.memory.store.pg_working_memory:_drop_other": "working_memory.write",
    "server.memory.store.pg_working_memory:write": "working_memory.delete",
    "server.memory.store.apart_turns:scrubs": "erasure.request",
    "server.memory.store.redaction:code_answer_scrubs": "memory.expiry_sweep",
    "server.memory.store.redaction:delete_ask_precedents_by_key": "memory.redact",
    "server.memory.store.redaction:delete_code_answers_by_key": "memory.redact",
    "server.memory.store.redaction:delete_code_answers_quoting": "code.answer_cache",
    "server.memory.store.redaction:delete_llm_response_cache_by_key": "memory.redact",
    "server.memory.store.redaction:derived_fact_scrub": "memory.redact",
    "server.memory.store.redaction:key_derivative_scrubs": "memory.redact",
    "server.memory.store.redaction:kind_record_scrubs": "memory.redact",
    "server.memory.store.redaction:operand_page_scrubs": "memory.redact",
    "server.memory.store.redaction:run_scrubs": "memory.redact",
    "server.memory.store.redaction:scrub_shared_copies": "memory.redact",
    "server.memory.store.redaction:set_chunk_scrub": "memory.expiry_sweep",
    "server.memory.store.refusals:_delete_old_shared": "memory.demote",
    "server.memory.store.refusals:_delete_old_vector": "erasure.fence",
    "server.memory.store.run_reads_pg:record": "pg.retention_sweep",
    "server.memory.store.run_reads_pg:sweep_expired": "pg.retention_sweep",
    "server.memory.store.run_reads_pg:sweep_expired_items": "pg.retention_sweep",
    "server.memory.store.term_freq:_rebuild_spellings": "store.derived",
    "server.memory.store.term_freq:rebuild": "store.derived",
    "server.memory.store.webhooks:clear_outbox": "store.settled",
    "server.tasks.domain.outbox:delete_unsent": "tasks.reminder_posted",
    "server.tasks.store.inbox_notices:remove_event": "erasure.fence",
    "server.tasks.store.pg_task_outbox:delete_sent": "store.settled",
    "server.tasks.store.pg_tasks:delete_ended": "pg.retention_sweep",
    "server.tasks.store.reminders:_remove_pg": "tasks.reminder_posted",
    "server.tasks.store.reminders:remove_posted": "tasks.reminder_posted",
    "server.tasks.store.runs:delete_claim": "store.settled",
    "server.tasks.store.runs:truncate_keeper_claims": "store.settled",
}


def _module(path: Path) -> str:
    return ".".join(path.relative_to(ROOT).with_suffix("").parts)


@functools.cache
def _sources() -> tuple[tuple[str, Path, str], ...]:
    return tuple((_module(p), p, p.read_text()) for p in sorted(SERVER.rglob("*.py")))


def path_literals(source: str) -> set[str]:
    """The literal path ids a module passes to the journal's calls."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        owner = func.value if isinstance(func, ast.Attribute) else None
        journal_call = isinstance(owner, ast.Name) and owner.id == "governance_journal"
        if name not in PATH_CALLS or not (journal_call or name == "_removal"):
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            found.add(first.value)
    return found


class Code(NamedTuple):
    """A function's own code, nested functions and classes left to themselves: its string
    literals (the docstring left out, an f-string as one text, `_text`), the names it reads
    (`alias.NAME` for an attribute of a name) and its calls."""

    strings: list[str]
    names: set[str]
    calls: list[ast.Call]


def _own_code(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> Code:
    first = fn.body[0]
    docstring = (
        id(first.value)
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
        else None
    )
    code = Code([], set(), [])
    stack = list(ast.iter_child_nodes(fn))
    while stack:
        node = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        if isinstance(node, ast.JoinedStr):
            code.strings.append(_text(node))
            stack.extend(v.value for v in node.values if isinstance(v, ast.FormattedValue))
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) != docstring:
            code.strings.append(node.value)
        elif ref := _ref(node):
            code.names.add(ref)
        elif isinstance(node, ast.Call):
            code.calls.append(node)
        stack.extend(ast.iter_child_nodes(node))
    return code


def _ref(node: ast.AST) -> str:
    """A name as written, `alias.NAME` for an attribute of one; '' for anything else."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return f"{node.value.id}.{node.attr}"
    return ""


def _text(node: ast.AST, strings: Mapping[str, str] | None = None) -> str:
    """A string expression's text: an f-string's parts as written (`{name}`, `{alias.NAME}`,
    `{?}` for any other value), a sum's parts joined, and with `strings`, a name of one of
    them, alone or in an f-string, as its string; '' for anything else."""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else ""
    if isinstance(node, ast.JoinedStr):
        return "".join(_text(v, strings) for v in node.values)
    if isinstance(node, ast.FormattedValue):
        ref = _ref(node.value)
        return strings[ref] if strings and ref in strings else "{" + (ref or "?") + "}"
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _text(node.left, strings) + _text(node.right, strings)
    if strings is not None and isinstance(node, ast.Name):
        return strings.get(node.id, "")
    return ""


def _called(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


class Function(NamedTuple):
    """A function, its lines, and whether they may delete: a delete word, or the name of a
    module constant that holds a delete statement."""

    node: ast.FunctionDef | ast.AsyncFunctionDef
    text: str
    may_delete: bool


class Module(NamedTuple):
    """A parsed module. `strings`: each module-level name bound to a string (`_text`);
    `listed`: each bound to a tuple, list, set or dict, or a call on one (`frozenset({...})`),
    with the strings it holds; `deleting`: the names of either whose strings hold a delete
    statement; `imports`: each imported name and what it names, dotted; `shard`: whether it
    names a content shard's client, whose statements' bare tables are the shard's."""

    name: str
    functions: list[Function]
    strings: Mapping[str, str]
    listed: Mapping[str, list[str]]
    deleting: frozenset[str]
    imports: Mapping[str, str]
    postgres: bool
    shard: bool


def _parse(name: str, path: Path, source: str) -> Module:
    tree = ast.parse(source)
    strings: dict[str, str] = {}
    listed: dict[str, list[str]] = {}
    imports: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module:
            imports.update({a.asname or a.name: f"{node.module}.{a.name}" for a in node.names})
            continue
        if isinstance(node, ast.Import):
            imports.update({a.asname: a.name for a in node.names if a.asname})
            continue
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        names = [t.id for t in targets if isinstance(t, ast.Name)]
        if text := _text(value, strings):
            strings.update(dict.fromkeys(names, text))
            continue
        if isinstance(value, ast.Call) and value.args:
            value = value.args[0]
        if isinstance(value, ast.Tuple | ast.List | ast.Set | ast.Dict):
            held = [t for n in ast.walk(value) if (t := _text(n, strings))]
            listed.update(dict.fromkeys(names, held))
    deleting = frozenset(
        n
        for n, held in [*((n, [s]) for n, s in strings.items()), *listed.items()]
        if DELETE.search(" ".join(held))
    )
    lines = source.splitlines()
    functions = []
    for fn in _function_nodes(tree):
        text = "\n".join(lines[fn.lineno - 1 : fn.end_lineno])
        may_delete = MAY_DELETE.search(text) or any(n in text for n in deleting)
        functions.append(Function(fn, text, bool(may_delete)))
    return Module(
        name,
        functions,
        strings,
        listed,
        deleting,
        imports,
        is_postgres_module(path),
        "ContentShardClient" in source,
    )


def _function_nodes(node: ast.AST) -> Iterator[ast.FunctionDef | ast.AsyncFunctionDef]:
    """The functions under `node`, through statements only: expressions hold none."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.stmt | ast.excepthandler | ast.match_case):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                yield child
            yield from _function_nodes(child)


def _calls(text: str, names: Collection[str]) -> bool:
    """Whether `text` may call one of `names`."""
    return any(f"{name}(" in text for name in names)


class Helper(NamedTuple):
    """One table parameter of a function that deletes from the table it names (`position`
    among the positional ones, None for a keyword-only one): each call deletes from the
    table its argument there names, after the `prefix` the statement writes before it
    (`loom.{table}`), on a content shard when `shard` (`Module.shard`)."""

    position: int | None
    keyword: str
    store: bool | None
    prefix: str
    shard: bool


class Site(NamedTuple):
    """A delete function: the content tables it names, and those its delete statements
    take rows from, each by its census name."""

    tables: list[str]
    targets: frozenset[str]


def _store(statement: str) -> bool | None:
    """Whether a statement is Postgres's, by its parameters: True for `$n`, False for
    ClickHouse's `{name:Type}`, None with neither."""
    if PG_PARAM.search(statement):
        return True
    return False if CH_PARAM.search(statement) else None


def _params(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[list[str], set[str]]:
    """A function's positional parameters, in order, and its keyword-only ones."""
    args = fn.args
    return [a.arg for a in (*args.posonlyargs, *args.args)], {a.arg for a in args.kwonlyargs}


def _helper(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    param: str,
    store: bool | None,
    prefix: str,
    shard: bool,
) -> Helper | None:
    """`fn` as a helper on `param`, when `param` is one of its parameters."""
    positional, keyword_only = _params(fn)
    if param in positional:
        return Helper(positional.index(param), param, store, prefix, shard)
    return Helper(None, param, store, prefix, shard) if param in keyword_only else None


def _defaults(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, ast.expr]:
    """Each parameter with a default, and the default."""
    args = fn.args
    positional = [*args.posonlyargs, *args.args]
    given = zip(positional[len(positional) - len(args.defaults) :], args.defaults, strict=True)
    keyword = zip(args.kwonlyargs, args.kw_defaults, strict=True)
    return {a.arg: d for a, d in (*given, *keyword) if d is not None}


def _argument(call: ast.Call, helper: Helper) -> ast.expr | None:
    """The argument a call passes for a helper's table parameter."""
    if helper.position is not None and len(call.args) > helper.position:
        return call.args[helper.position]
    return next((k.value for k in call.keywords if k.arg == helper.keyword), None)


class _Scan:
    """The delete sites of `sources` (`delete_sites`)."""

    def __init__(self, sources: Iterable[tuple[str, Path, str]], tables: frozenset[str]):
        self.sources = {name: (name, path, source) for name, path, source in sources}
        self.by_store = {
            False: {t for t in tables if not t.startswith("pg:")},
            True: {t.removeprefix("pg:") for t in tables if t.startswith("pg:")},
        }
        self.mentions = {
            store: re.compile(
                "|".join(re.escape(t) + r"(?!\w)" for t in sorted(names, key=len, reverse=True))
            )
            for store, names in self.by_store.items()
        }
        self.parsed: dict[str, Module] = {}
        self.codes: dict[int, Code] = {}

    def parse(self, name: str) -> Module:
        if name not in self.parsed:
            self.parsed[name] = _parse(*self.sources[name])
        return self.parsed[name]

    def constant(self, module: Module, ref: str) -> str:
        """The string a name or `alias.NAME` holds, in `module` or the module it is
        imported from; '' for none."""
        if ref in module.strings:
            return module.strings[ref]
        if not CONSTANT.fullmatch(ref.rpartition(".")[2]):
            return ""
        alias, _, attr = ref.partition(".")
        origin = module.imports.get(alias, "")
        owner, name = (origin, attr) if attr else origin.rpartition(".")[::2]
        if owner not in self.sources:
            return ""
        return self.parse(owner).strings.get(name, "")

    def expanded(self, module: Module, statement: str) -> str:
        """A statement with each `{name}` part a constant holds written out."""
        return REF.sub(lambda m: self.constant(module, m[1]) or m[0], statement)

    def stores(self, store: bool | None, module: Module) -> tuple[bool, ...]:
        """The stores a statement may run on, the likelier first: the one its parameters
        name, else its module's (`is_postgres_module`) and then the other."""
        if store is not None:
            return (store,)
        return (module.postgres, not module.postgres)

    def census_name(self, table: str, stores: tuple[bool, ...], shard: bool) -> str:
        """`table` by its census name in the first of `stores` that holds it as a content
        table; '' for none. A bare table on ClickHouse in a statement on a content shard is
        the shard's, `content.<table>`, as the guard names it."""
        for store in stores:
            name = f"content.{table}" if shard and not store and "." not in table else table
            if name in self.by_store[store]:
                return f"pg:{name}" if store else name
        return ""

    def functions(
        self, modules: Iterable[Module], helpers: Collection[str] = ()
    ) -> Iterator[tuple[Module, ast.FunctionDef | ast.AsyncFunctionDef]]:
        """Each function whose lines may delete or call one of `helpers`: walking every
        function is the slow part."""
        for module in modules:
            for fn in module.functions:
                if fn.may_delete or _calls(fn.text, helpers):
                    yield module, fn.node

    def code(self, fn: ast.FunctionDef | ast.AsyncFunctionDef) -> Code:
        if id(fn) not in self.codes:
            self.codes[id(fn)] = _own_code(fn)
        return self.codes[id(fn)]

    def helpers(self, modules: Iterable[Module]) -> dict[str, set[Helper]]:
        """name -> each `Helper` of the functions of that name. A call is resolved by name
        alone, so two functions of one name, and one with two table parameters, each add
        one."""
        found: dict[str, set[Helper]] = {}
        for module, fn in self.functions(modules):
            for statement in self.code(fn).strings:
                for prefix, ref in _statement_tables(statement):
                    if helper := _helper(fn, ref, _store(statement), prefix, module.shard):
                        found.setdefault(fn.name, set()).add(helper)
        return found

    def forwarders(
        self, modules: Iterable[Module], helpers: Mapping[str, Collection[Helper]]
    ) -> dict[str, set[Helper]]:
        """Each function that passes one of its parameters to a helper as its table."""
        found: dict[str, set[Helper]] = {}
        for _module, fn in self.functions(modules, helpers):
            for call in self.code(fn).calls:
                for called in helpers.get(_called(call), ()):
                    arg = _argument(call, called)
                    if isinstance(arg, ast.Name):
                        forwarder = _helper(fn, arg.id, called.store, called.prefix, called.shard)
                        if forwarder:
                            found.setdefault(fn.name, set()).add(forwarder)
        return found

    def sites(self) -> dict[str, Site]:
        modules = {
            name: self.parse(name)
            for name, _, source in self.sources.values()
            if MAY_DELETE.search(source)
        }
        helpers = self.helpers(modules.values())
        while True:  # a helper's forwarders are helpers too
            for name, _, source in self.sources.values():
                if name not in modules and _calls(source, helpers):
                    modules[name] = self.parse(name)
            more = self.forwarders(modules.values(), helpers)
            if all(ways <= helpers.get(name, set()) for name, ways in more.items()):
                break
            for name, ways in more.items():
                helpers.setdefault(name, set()).update(ways)
        found = {}
        for module, fn in self.functions(modules.values(), helpers):
            if site := self.site(module, fn, helpers):
                found[f"{module.name}:{fn.name}"] = site
        return found

    def site(
        self,
        module: Module,
        fn: ast.FunctionDef | ast.AsyncFunctionDef,
        helpers: Mapping[str, Collection[Helper]],
    ) -> Site | None:
        code = self.code(fn)
        named = [v for n in code.names if (v := self.constant(module, n))]
        listed = [s for n in code.names for s in module.listed.get(n, ())]
        pool = [*code.strings, *named, *listed]
        bare = {s.strip() for s in pool}  # the table names a local can hold
        params = set().union(*_params(fn))
        defaults = _defaults(fn)
        statements = [(s, _statement_tables(s)) for s in pool]
        # A delete whose table the scan cannot name (its words split over literals, or a
        # local that holds no bare table name) makes a site of a function naming a content
        # table anywhere.
        unresolved = not any(r for _, r in statements) and bool(DELETE.search(" ".join(pool)))
        targets: set[str] = set()
        for statement, refs in statements:
            stores = self.stores(_store(self.expanded(module, statement)), module)
            for prefix, ref in refs:
                value = self.constant(module, ref) if ref else ""
                if ref and not value and ref in params:  # a helper: its callers name it
                    continue
                names = {prefix + value} if value or not ref else {prefix + t for t in bare}
                held = {self.census_name(t, stores, module.shard) for t in names} - {""}
                unresolved = unresolved or bool(ref and not value and not held)
                targets |= held
        for call in code.calls:
            for helper in helpers.get(_called(call), ()):
                arg = _argument(call, helper)
                if arg is None:
                    continue
                arg = defaults.get(_ref(arg), arg)  # a forwarded parameter: its default table
                if _ref(arg) in params:  # a forwarder: its callers name the table
                    continue
                value = _text(arg) or self.constant(module, _ref(arg))
                names = {value} if value else bare if _ref(arg) else set()
                stores = self.stores(helper.store, module)
                names = {helper.prefix + t for t in names}
                targets |= {self.census_name(t, stores, helper.shard) for t in names} - {""}
        tables = set(targets)
        if unresolved:
            for statement in pool:
                for store in self.stores(_store(self.expanded(module, statement)), module):
                    tables |= {
                        self.census_name(t, (store,), module.shard)
                        for t in self.mentions[store].findall(statement)
                    }
        tables.discard("")
        return Site(sorted(tables), frozenset(targets)) if tables else None


def _statement_tables(text: str) -> list[tuple[str, str]]:
    """The table each delete statement in `text` takes rows from, as (prefix, ref): a name
    is ("loom.memory", ""), an f-string's `{name}` ("", "name"), `loom.{name}` ("loom.",
    "name")."""
    found = []
    for m in TARGET.finditer(text):
        prefix, _, ref = (m.group(1) or m.group(2)).partition("{")
        found.append((prefix, ref.removesuffix("}")))
    return found


def delete_sites(
    sources: Iterable[tuple[str, Path, str]], tables: frozenset[str]
) -> dict[str, Site]:
    """ "<module>:<function>" -> each function that deletes (`DELETE FROM`,
    `ALTER TABLE … DELETE`, `DROP PARTITION`, `TRUNCATE`) and names a content table: in its
    own statements or the constants it names (its module's, or one it imports), or by
    calling a delete helper with the table (`_Scan.helpers`). A `{name}` table resolves
    through those constants; one a local holds, as in a loop over tables, to every bare
    table name among the function's strings, the constants it names and the tuples, lists,
    sets and dicts of its module it reads. A statement runs on Postgres or ClickHouse as
    its parameters say, and with none, as its module's name says (`is_postgres_module`),
    else on the other store."""
    return _Scan(sources, tables).sites()


def unclassified(found: Mapping[str, Site], classified: Mapping[str, str]) -> list[str]:
    return sorted(s for s in found if s not in classified and not ERASURE_STEPS.match(s))


def unused_paths(paths: Mapping[str, PathRule], literals: Iterable[str]) -> list[str]:
    """Paths no code enters: a delete site mapped to a path runs in no scope unless some
    `removal`, `not_journalled` or `journalled_by` call names that path."""
    return sorted(set(paths) - set(literals))


@functools.cache
def _sites() -> dict[str, Site]:
    return delete_sites(_sources(), census.content_tables())


@functools.cache
def _literals() -> frozenset[str]:
    found: set[str] = set()
    for _module_name, _path, source in _sources():
        if "governance_journal" in source:
            found |= path_literals(source)
    return frozenset(found)


def test_every_path_literal_is_a_rule():
    assert sorted(_literals() - set(governance_journal.REMOVAL_PATHS)) == []


def test_every_rule_is_used():
    assert unused_paths(governance_journal.REMOVAL_PATHS, _literals()) == []


def test_rules_are_complete():
    for path, rule in governance_journal.REMOVAL_PATHS.items():
        if rule.cls == "removal" and not rule.through:
            assert rule.kind == path, path
            assert not rule.reason, f"{path}: a recording removal needs no reason"
        else:
            assert rule.reason, f"{path} says why it records nothing"
            assert not rule.kind, path
        if rule.through:
            target = governance_journal.REMOVAL_PATHS[rule.through]
            assert target.cls == "removal" and target.kind, path


def test_rule_tables_are_content_tables():
    tables = census.content_tables()
    for path, rule in governance_journal.REMOVAL_PATHS.items():
        assert rule.tables, path
        assert sorted(rule.tables - tables - {ALL}) == [], path


def outside_rule(found: Site, rule: PathRule) -> list[str]:
    """The tables a site's delete statements take rows from that `rule`'s tables do not
    hold ({ALL}: every content table). A module with no `pg` part in its name may hold
    Postgres statements too, so its table counts under either store's name."""
    if ALL in rule.tables:
        return []
    return sorted(t for t in found.targets if not {t, f"pg:{t}"} & rule.tables)


def test_each_delete_site_deletes_only_from_its_paths_tables():
    outside = {}
    for site, found in _sites().items():
        path = "erasure.request" if ERASURE_STEPS.match(site) else DELETE_SITES[site]
        if tables := outside_rule(found, governance_journal.REMOVAL_PATHS[path]):
            outside[site] = (path, tables)
    assert outside == {}, "add each table to the tables of the site's path"


def test_every_delete_site_is_classified():
    found = _sites()
    assert unclassified(found, DELETE_SITES) == [], (
        "a function deletes from a content table: map it in DELETE_SITES to its path in "
        "governance_journal.REMOVAL_PATHS (a removal that records, or a replace or "
        "housekeeping delete with its reason)"
    )
    assert sorted(set(DELETE_SITES) - set(found)) == [], "a DELETE_SITES entry deletes nothing"
    assert sorted(set(DELETE_SITES.values()) - set(governance_journal.REMOVAL_PATHS)) == []


def test_the_checks_catch_a_seeded_miss():
    module = (
        "async def drop_rows(ch):\n"
        "    await ch.execute('DELETE FROM loom.memory WHERE org = {org:String}')\n"
        "\n"
        "async def kept(ch):\n"
        "    '''DELETE FROM loom.memory in a docstring is not a statement.'''\n"
    )
    found = delete_sites(
        [("server.memory.store.seeded", Path("seeded.py"), module)], census.content_tables()
    )
    site = "server.memory.store.seeded:drop_rows"
    assert found == {site: Site(["loom.memory"], frozenset({"loom.memory"}))}
    assert unclassified(found, DELETE_SITES) == [site]
    # A path whose tables leave out the table it deletes from names that table.
    narrow = PathRule("replace", frozenset({"loom.chunks"}), "op", reason="x")
    assert outside_rule(found[site], narrow) == ["loom.memory"]
    assert outside_rule(found[site], PathRule("replace", frozenset({ALL}), "op", reason="x")) == []

    seeded = {
        **governance_journal.REMOVAL_PATHS,
        "seeded.unused": PathRule("housekeeping", frozenset({"loom.memory"}), "worker", reason="x"),
    }
    assert unused_paths(seeded, _literals()) == ["seeded.unused"]
    assert path_literals("governance_journal.not_journalled('seeded.path')") == {"seeded.path"}


def test_a_content_shards_bare_table_is_the_shards():
    """A module that names a content shard's client sends its bare tables to the shard, so the
    scan names them `content.<table>`, as the guard does, through a helper too; a bare table
    elsewhere names no shard's."""
    shard = (
        "async def drop(c: ch.ContentShardClient):\n"
        "    await c.execute('DELETE FROM vectors WHERE ns_id = {ns_id:UInt64}')\n"
        "\n"
        "async def by_table(c: ch.ContentShardClient, table):\n"
        "    await c.execute(f'DELETE FROM {table} WHERE ns_id = {{ns_id:UInt64}}')\n"
        "\n"
        "async def segments(c):\n"
        "    await by_table(c, 'segments')\n"
    )
    cell = (
        "async def drop(ch):\n"
        "    await ch.execute('DELETE FROM vectors WHERE org = {org:String}')\n"
    )
    found = delete_sites(
        [
            ("server.core.seeded_shard", Path("seeded_shard.py"), shard),
            ("server.core.seeded_cell", Path("seeded_cell.py"), cell),
        ],
        census.content_tables(),
    )
    assert found == {
        f"server.core.seeded_shard:{fn}": Site([table], frozenset({table}))
        for fn, table in (("drop", "content.vectors"), ("segments", "content.segments"))
    }


def test_the_scan_follows_constants_loops_and_helpers():
    """A delete through a module constant, an imported one, a loop over a module tuple, or
    a delete helper given the table is a site of the function that names it; the helper is
    not, nor is a function that passes its own parameter on to one, and a helper's
    statement may write `loom.` before the table. A Postgres statement in a module with no
    `pg` part counts on Postgres."""
    helpers = (
        "_PURGE = 'DELETE FROM loom.memory_chunks'\n"
        "TABLE = 'loom.memory_records'\n"
        "_KEY = 'org = $1'\n"
        "_HEADS = f'DELETE FROM loom.memory_current WHERE {_KEY}'\n"
        "_RECORDS = ('loom.memory_record_fields', 'loom.memory_record_versions')\n"
        "\n"
        "async def by_key(table, where, ch):\n"
        "    await ch.execute(f'ALTER TABLE {table} DELETE WHERE {where}')\n"
        "\n"
        "async def off_model(table, ch):\n"
        "    await ch.execute(f'DELETE FROM loom.{table} WHERE org = 1')\n"
        "\n"
        "async def each_off_model(table, ch):\n"
        "    await off_model(table, ch)\n"
        "\n"
        "async def purge(ch):\n"
        "    await ch.execute(_PURGE)\n"
        "\n"
        "async def heads(conn):\n"
        "    await conn.execute(_HEADS, 'acme')\n"
        "\n"
        "async def records(ch):\n"
        "    for table in _RECORDS:\n"
        "        await ch.execute(f'DELETE FROM {table} WHERE org = {{org:String}}')\n"
    )
    callers = (
        "from server.memory.store import seeded\n"
        "from server.memory.store.seeded import TABLE\n"
        "\n"
        "async def cache(ch):\n"
        "    return await seeded.by_key('loom.llm_response_cache', 'org = 1', ch)\n"
        "\n"
        "async def kinds(ch):\n"
        "    return await seeded.by_key(TABLE, 'org = 1', ch)\n"
        "\n"
        "async def vectors(ch):\n"
        "    return await seeded.each_off_model('memory_embeddings', ch)\n"
    )
    found = delete_sites(
        [
            ("server.memory.store.seeded", Path("seeded.py"), helpers),
            ("server.memory.app.seeded", Path("seeded.py"), callers),
        ],
        census.content_tables(),
    )
    assert {site: sorted(s.targets) for site, s in found.items()} == {
        "server.memory.store.seeded:purge": ["loom.memory_chunks"],
        "server.memory.store.seeded:heads": ["pg:loom.memory_current"],
        "server.memory.store.seeded:records": [
            "loom.memory_record_fields",
            "loom.memory_record_versions",
        ],
        "server.memory.app.seeded:cache": ["loom.llm_response_cache"],
        "server.memory.app.seeded:kinds": ["loom.memory_records"],
        "server.memory.app.seeded:vectors": ["loom.memory_embeddings"],
    }


def test_the_scan_follows_each_helper_of_one_name_and_each_table_parameter():
    """A call is resolved by the name it calls, so two helpers of one name in two modules,
    whose table sits at another position and after another prefix, and a helper with two
    table parameters, called itself or through one of two functions of one name that pass
    both on, are each followed: none hides a table the other deletes from."""
    first = (
        "from server.memory.store import seeded_second\n"
        "\n"
        "async def drop(table, ch):\n"
        "    await ch.execute(f'DELETE FROM {table} WHERE org = 1')\n"
        "\n"
        "async def both_of(ch, old, new):\n"
        "    await seeded_second.both(old, new, ch)\n"
    )
    second = (
        "async def drop(ch, table):\n"
        "    await ch.execute(f'DELETE FROM loom.{table} WHERE org = 1')\n"
        "\n"
        "async def both(old, new, ch):\n"
        "    await ch.execute(f'DELETE FROM {old} WHERE org = 1')\n"
        "    await ch.execute(f'DELETE FROM {new} WHERE org = 1')\n"
        "\n"
        "async def both_of(old, new, ch):\n"
        "    await both(old, new, ch)\n"
    )
    callers = (
        "from server.memory.store import seeded_first, seeded_second\n"
        "\n"
        "async def chunks(ch):\n"
        "    await seeded_first.drop('loom.memory_chunks', ch)\n"
        "\n"
        "async def vectors(ch):\n"
        "    await seeded_second.drop(ch, 'memory_embeddings')\n"
        "\n"
        "async def pair(ch):\n"
        "    await seeded_second.both('loom.memory_records', 'loom.llm_response_cache', ch)\n"
        "\n"
        "async def pair_of(ch):\n"
        "    await seeded_second.both_of('loom.memory_chunks', 'loom.memory_embeddings', ch)\n"
        "\n"
        "async def pair_first(ch):\n"
        "    await seeded_first.both_of(ch, 'loom.memory_records', 'loom.llm_response_cache')\n"
    )
    found = delete_sites(
        [
            ("server.memory.store.seeded_first", Path("seeded_first.py"), first),
            ("server.memory.store.seeded_second", Path("seeded_second.py"), second),
            ("server.memory.app.seeded", Path("seeded.py"), callers),
        ],
        census.content_tables(),
    )
    assert {site: sorted(s.targets) for site, s in found.items()} == {
        "server.memory.app.seeded:chunks": ["loom.memory_chunks"],
        "server.memory.app.seeded:vectors": ["loom.memory_embeddings"],
        "server.memory.app.seeded:pair": ["loom.llm_response_cache", "loom.memory_records"],
        "server.memory.app.seeded:pair_of": ["loom.memory_chunks", "loom.memory_embeddings"],
        "server.memory.app.seeded:pair_first": ["loom.llm_response_cache", "loom.memory_records"],
    }


def test_the_scan_follows_a_forwarder_named_as_the_helper_it_calls():
    """A function that passes its table on to a helper of its own name is a helper of that
    name too, with its own position for the table: its caller is a site."""
    helper = (
        "async def drop(table, ch):\n    await ch.execute(f'DELETE FROM {table} WHERE org = 1')\n"
    )
    forwarder = (
        "from server.memory.store import seeded_first\n"
        "\n"
        "async def drop(ch, table):\n"
        "    await seeded_first.drop(table, ch)\n"
    )
    # The caller passes no parameter of its own: as a forwarder under a new name it would
    # keep a loop that stops on names running, and this case would pass.
    callers = (
        "from server.memory.store import seeded_second\n"
        "\n"
        "async def chunks():\n"
        "    await seeded_second.drop(client(), 'loom.memory_chunks')\n"
    )
    found = delete_sites(
        [
            ("server.memory.store.seeded_first", Path("seeded_first.py"), helper),
            ("server.memory.store.seeded_second", Path("seeded_second.py"), forwarder),
            ("server.memory.app.seeded", Path("seeded.py"), callers),
        ],
        census.content_tables(),
    )
    assert {site: sorted(s.targets) for site, s in found.items()} == {
        "server.memory.app.seeded:chunks": ["loom.memory_chunks"]
    }


def test_the_outbox_reasons_bound_how_long_ids_stay_plain():
    from server.erasure.store.steps_pg import PG_NO_MEMORY_CONTENT

    for reason in (
        census.NO_MEMORY_CONTENT["loom.governance_outbox"],
        PG_NO_MEMORY_CONTENT["loom.governance_outbox"],
    ):
        assert "ended 8 days ago and the journal holds each of its rows" in reason


# The tables a redaction deletes from that the scrub below an anonymized version
# (`memory.expiry_sweep`) does not, each with why.
_SCRUB_LEAVES = {
    "loom.memory_embeddings": "the expiry retires the key's vectors with tombstone rows",
    "loom.memory_suggestions": "the scrub reads no link suggestion",
    "loom.llm_response_cache": "the scrub reads no cached model response",
    "loom.memory_ask_precedents": "the scrub reads no ask precedent",
    "pg:loom.memory_redactions": "the scrub runs under the ClickHouse authority alone",
    "pg:loom.memory_vector_stage": "the scrub runs under the ClickHouse authority alone",
    "pg:loom.records": "the scrub runs under the ClickHouse authority alone",
}


def test_the_expiry_path_deletes_from_no_table_a_redaction_does_not():
    redact = governance_journal.REMOVAL_PATHS["memory.redact"].tables
    expiry = governance_journal.REMOVAL_PATHS["memory.expiry_sweep"].tables
    # The expired rows themselves are the path's own two tables.
    assert sorted(expiry - redact - {"loom.memory", "pg:loom.memory_current"}) == []
    assert sorted(redact - expiry) == sorted(_SCRUB_LEAVES), (
        "a table a redaction deletes from and the scrub does not is named in "
        "_SCRUB_LEAVES with its reason, and one the scrub deletes from is removed from it"
    )

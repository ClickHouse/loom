"""Every read of a labelled table takes its namespace condition from `label_scope`.

A function of `server/` whose statement reads a table of `LABELLED_TABLES`,
`DEPENDENT_TABLES` or `LABELLED_HISTORY` (or `loom.memory_current`, the Postgres heads of
`loom.memory`) calls a `label_scope` condition (or a labelled org scope, or a condition
builder that does), or is listed in `LABEL_SCOPE_EXEMPT` with its reason. A function that
calls a statement builder (listed under `_BUILDER`) reads the builder's tables, so it takes
the condition or is listed too. A converted function keeps no namespace term of its own
beside the condition: AND-ing the two would leave out the rows the condition admits under
another name. An exempt entry that no longer names an unguarded read fails, so the list
only shrinks.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit import label_reads
from tests.unit.label_reads import Module

ROOT = Path(__file__).resolve().parents[2]

# Modules exempt as a category, each with its reason.
CATEGORY_EXEMPT: dict[str, str] = {
    "server/*/workers/": "a worker serves no caller: the loader gives it the plain filter",
    "server/workers/": "a worker serves no caller: the loader gives it the plain filter",
    "server/erasure/": "an erasure deletes every row in its scope",
    "server/cli/": "the CLI is an operator's tool",
}

_WRITE = (
    "a write path's read of the rows it replaces, copies, counts or retires: it reads every "
    "row, so each write carries the row's label columns"
)
_KEYED = (
    "a keyed head read: it reads every row, as the writes, removals, syncs and erasures "
    "that share it need, and the function that serves a row applies the label test "
    "(`admits`, `documents.label_hidden`) to the rows it returns"
)
_LOCATED = (
    "reads by (memory_id, version), or by identity and key, the rows another statement "
    "located under the whole condition, so it needs the namespace names alone"
)
_BUILDER = (
    "builds or runs a statement, or a term of one, under the namespace condition its caller "
    "took from label_scope, handed to it directly or in the reads object that holds it"
)
_STATISTICS = "a corpus statistic or a namespace-wide fact a reply reports: no row is served"
_SHARED_COUNT = (
    "a count, or a source's fields, kept once per namespace and served to each of its "
    "readers: it reads only rows that carry no removal entry, which every reader of the "
    "namespace reads"
)
_SHARED_REPORT = (
    "the clean-up report's groups, kept once per namespace and served to each of its "
    "readers: each statement lists only the heads `_heads` keeps, which carry no removal "
    "entry, and reads other rows only to date those heads or to leave keys out"
)
_UPKEEP = (
    "upkeep that serves no caller: index fills, reconciles, purges, garbage collection and "
    "the decision cascade read every row"
)
_SOURCE = (
    "a source's sync, retirement, governance or status: it reads the copies the source "
    "wrote, which it keeps or deletes whatever a reader may see"
)
_MIRROR = "a read of a source copy at an identity the source's own permission check admitted"
_HOLD = (
    "a legal hold covers every row of its scope, whatever a reader may see: a count over "
    "every row goes only to a caller whose labels hide none (`label_scope.keeps_every_row`), "
    "and a listed document or a per-source count takes the caller's removal condition"
)
_SCHEMA = "a schema check, a view definition or a census count"
_WITHHOLD = (
    "a withhold's decision of the addresses a read leaves out: a row it reads past the "
    "reader's condition only leaves more out"
)
_KEPT_KEYS = (
    "the keys a list picks one version of where a person reads their kept version and the "
    "shared one: it serves no row, and a row it reads past the reader's condition only "
    "leaves out a second version that condition admits"
)
_OPERATOR = "called only by the CLI, an operator's tool"
_POSTINGS_GATE = (
    "the postings' counts of every chunk of a namespace's own name: the operator's status "
    "command reads them, and `knowledge.inspect` serves its postings block only to a "
    "caller whose label scope keeps every row of the namespace and of its derived shadow "
    "(`label_scope.keeps_every_row`), deciding before the read"
)
_PERSON_ERASURE = (
    "a person erasure's or an attribution opt-out's read of the documents it previews, "
    "rewrites or deletes, of the turns it deletes beside an erased fact, or of the decisions "
    "it judges: it covers every row of its scope, whatever a reader may see"
)
_REDACTION = (
    "a redaction's read of the version it scrubs and of the key's copies and derived rows: "
    "it must reach every copy of the key whatever a reader may see; nothing is scrubbed "
    "before the caller is authorized on the key's namespace"
)
_RESOLVER = (
    "the conflict resolver's reads of the pairs it judges and settles, the assertion order "
    "a reviewed accept checks with it, and the settled comparisons that keep a "
    "consolidation's candidates out of its merge: each decides an action and serves no "
    "row, and each settle it writes carries the row's label columns"
)
_GUARD = (
    "a guard that withholds, such as a 'high' version that keeps an item back or audits a "
    "read: it reads every version of the rows a read names, one its caller may not see "
    "too, and serves none of them"
)
_BACKGROUND = (
    "called only by a background job, which serves no caller: the loader gives it the plain filter"
)
_USAGE_LEDGER = (
    "picks the row a usage ledger write credits for keys already served. A request with no "
    "caller (auth off) has no reader to hide a row from. The usage fold's acted credit, a "
    "worker's write, holds no caller to load the condition of the run it credits: that "
    "run's keys are in the namespace its read addressed, a target, since no token names a "
    "shadow, so the credit never lands on a shadow copy. It can land on a target's own row "
    "that a removal hides from some reader; no total counts the acted kind "
    "(`memory_usage_totals_mv` maps evidence, recall, used and harm alone), and only "
    "memory.search's `acted_count` reads it (`payload._fill_hit_usage`). A request with a caller "
    "picks under its own condition (`usage._newest_admitted_ids`, "
    "`pg_memory._newest_admitted_heads`). It returns ids, never row content"
)
_PARKED_HEADS = (
    "reads every head of a parked search page's rows, whatever the reader may read, for the "
    "page's label test, which judges each head under the reading caller's condition "
    "(`label_scope.admits`, `guidance._label_denied`) and serves no row whose head it leaves "
    "out; a read that adds a served row's trust, review or date fields from its head reads "
    "under the condition (`reads.guidance_heads`, `reads.row_dates`)"
)
_PG_REPORT = (
    "a Postgres report head holds no label column, so there is nothing to test; the "
    "ClickHouse read of the same report takes the condition"
)
_ADMITTED = (
    "reads what belongs to rows a read under the condition admitted or names: a served key's "
    "vector models or a served record's field rows, or the keys and sessions a later read "
    "fetches again under the condition; it brings in no row that read left out"
)
_JUDGED_HEADS = (
    "reads the heads beside the upstream ladder by the names alone, with their label fields, "
    "and `upstream_reads.pg_head_versions` judges each, so the list a hidden head is under "
    "answers as missing"
)
_WRITER_TESTED = (
    "keeps to the heads `_served` admits, which tests each writer's memory head under the "
    "condition; its own read of the writer's live row only sets `proposed`"
)
_PAIR = (
    "pair read for supersession: a row outside the request's scope is never served, "
    "compared or counted"
)
_TRACE_NAMES = (
    "every chunk or entity summary a search trace's key names, under the namespace and its "
    "shadow, each flagged by the label condition and none served: a key judged by its name "
    "is served only while the request reads every one of them"
)
_LABEL_HEADS = (
    "the label columns of a key's heads under the target and its shadow, each judged with "
    "`admits` and none served: a write's pair read for supersession, stewardship's test of "
    "a target `live_revisions` served no row for (`stewardship._unserved`), the note of "
    "an assign's or a review's target (`stewardship._label_rows`), and an instructions "
    "plan's test of the keys it located and a sync's of the memories its stored refs name "
    "(`instructions.label_heads`)"
)
_ORPHANED = (
    "the decisions of a collection's mirror whose governing item resolves to none, so no "
    "list admits anyone to them: counted, read to the first, their ids hashed for the purge "
    "and its keys read again before the mark, for an admin of the collection, never a value"
)
_MOVE = (
    "a decision's move between the stores of its collection, which copies a version, "
    "record, search document or chunk of its key with its labels, whoever may read them, "
    "and serves none"
)
_CUTOVER = (
    "the content tier's cutover copy, which serves no caller: it reads the chunk rows main "
    "keeps of a page of documents under the served model, by the namespace's own name and "
    "whatever label they carry, to copy them onto a content shard, each version under its "
    "head's label columns, and to count what its verify expects of them"
)
_PER_ITEM_KEYS = (
    "the keys of the rules an instructions plan, which reads under a `none` per-item "
    "ceiling, leaves out, under the shadows' label sets that carry items "
    "(`namespace_labels.sets_with_items`), with their label set and removals, judged after "
    "the read by the sets whose every list admits the caller "
    "(`namespace_labels.scope_with_items`) and by the caller's removal entries "
    "(`label_scope.removals_admit`): the plan names them for that caller alone, keys, ids "
    "and label columns only, never a value"
)
_FACET_TERM = (
    "a term that keeps the items holding a facet value, AND-ed into a statement that takes "
    "the reader's condition on the items' own rows: each facet row copies its owner head's "
    "label columns, so the term keeps no item the statement leaves out"
)
_OWNER_HEAD = (
    "an item's links, served only once the links read's visibility check admits the owner's "
    "document head under the reader's condition (`item_links_read.visible`): each link "
    "copies its owner head's label columns"
)
_DETAIL = "serves the detail sentence a check keeps beside its statement: it runs no statement"
_JUDGED_VERSIONS = (
    "reads versions or keys by the names alone, and serves only what the statement or the "
    "rule after it judges by each version's or head's label columns: a past change read's "
    "heads, the upstream ladder (`upstream_reads.ladder_versions`)"
)
_OWN_ROWS_REMOVALS = (
    "reads a namespace's own rows by its name alone, never its shadow's, for a pass an "
    "admin asks of that namespace (`memory.sweep_expired`, `memory.reindex`): under the "
    "caller's scope it takes the removal term (`removals_and`), which leaves out of those "
    "rows what `namespaces_sql` leaves out; the expiry worker passes no scope and reads "
    "every row"
)

LABEL_SCOPE_EXEMPT: dict[str, str] = {
    "server.knowledge.store.chunk_terms:_counts_sql": _POSTINGS_GATE,
    **dict.fromkeys(
        (
            "server.memory.store.sweeps:_escaped_documents",
            "server.memory.store.sweeps:_memories_to_reindex",
            "server.memory.store.sweeps:find_expired_candidates",
        ),
        _OWN_ROWS_REMOVALS,
    ),
    **dict.fromkeys(
        (
            "server.identity.store.skills:held_namespace_acts",
            "server.identity.store.skills:held_skill_acts",
            "server.knowledge.domain.vector_copy:keyed_copy_sql",
            "server.knowledge.store.archive_imports:import_copies",
            "server.knowledge.store.archive_imports:removed_since",
            "server.knowledge.store.archive_imports:undo_figures",
            "server.knowledge.store.chunks:_of_live_chunks",
            "server.knowledge.store.chunks:_record_supersessions",
            "server.knowledge.store.chunks:copy_revision",
            "server.knowledge.store.chunks:copy_revisions",
            "server.knowledge.store.chunks:count_active_by_uri",
            "server.knowledge.store.chunks:count_active_for_doc",
            "server.knowledge.store.chunks:count_revision",
            "server.knowledge.store.chunks:count_version",
            "server.knowledge.store.chunks:delete_versions",
            "server.knowledge.store.chunks:embedding_models",
            "server.knowledge.store.chunks:first_written_s",
            "server.knowledge.store.chunks:live_inputs",
            "server.knowledge.store.chunks:revision_chunks",
            "server.knowledge.store.conversation_batches:_batch_where",
            "server.knowledge.store.conversation_batches:_left_titled_or_pending_sql",
            "server.knowledge.store.conversation_batches:_live",
            "server.knowledge.store.conversation_batches:_page_sql",
            "server.knowledge.store.conversation_batches:_shared_heads",
            "server.knowledge.store.conversation_batches:_size_sql",
            "server.knowledge.store.conversation_batches:left_titled_threads",
            "server.knowledge.store.conversations:_embedding_versions",
            "server.knowledge.store.conversations:_peer_turns",
            "server.knowledge.store.conversations:_reconcile_sql",
            "server.knowledge.store.conversations:_unheld_embeddings",
            "server.knowledge.store.conversations:embedding_state",
            "server.knowledge.store.conversations:message_exists",
            "server.knowledge.store.conversations:message_state",
            "server.knowledge.store.conversations:removed_msg_ids",
            "server.knowledge.store.conversations:saved_message_owner",
            "server.knowledge.store.conversations:tombstone_embedding_if_message_gone",
            "server.knowledge.store.conversations:unsave_message",
            "server.knowledge.store.conversations:untitle_emptied_threads",
            "server.knowledge.store.conversations:vector_held",
            "server.knowledge.store.document_marks:closed_by_delete",
            "server.knowledge.store.document_marks:decision_episodes",
            "server.knowledge.store.document_marks:episode_labels",
            "server.knowledge.store.document_purge:_closing_records",
            "server.knowledge.store.document_purge:_plan",
            "server.knowledge.store.document_purge:_purge_slice",
            "server.knowledge.store.document_purge:_written_since",
            "server.knowledge.store.documents:copies_under",
            "server.knowledge.store.documents:fields_under",
            "server.knowledge.store.documents:holds_protected",
            "server.knowledge.store.documents:labels_of_versions",
            "server.knowledge.store.documents:protected_in",
            "server.knowledge.store.documents:revision_by_ingestion",
            "server.knowledge.store.documents:written_outside",
            "server.knowledge.store.pg_conversation_states:tombstoned",
            "server.knowledge.store.reports:completed_taking",
            "server.knowledge.store.reports:latest_in",
            "server.knowledge.store.reports:taken_by_document",
            "server.knowledge.store.reports:taken_by_erasure",
            "server.knowledge.store.restore:delete_row",
            "server.knowledge.store.restore:erased_chunks",
            "server.knowledge.store.restore:live_versions",
            "server.knowledge.store.restore:retired_by_delete",
            "server.knowledge.store.thread_turns:live_threads",
            "server.knowledge.store.vector_copy:_chunk_vectors_sql",
            "server.knowledge.store.vector_copy:_copy_vectors_sql",
            "server.knowledge.store.vector_copy:_revision_pick",
            "server.knowledge.store.vector_index:_copy_revision",
            "server.knowledge.store.vector_index:_copy_revisions",
            "server.memory.app.edge_links:_restore_kept_links",
            "server.memory.app.edge_links:_rows_still_high",
            "server.memory.app.extract.evidence:_written_links",
            "server.memory.app.graph_holders:_unlinked_holders",
            "server.memory.app.graph_holders:carried_by",
            "server.memory.app.graph_holders:edge_holders",
            "server.memory.app.graph_holders:live_holders",
            "server.memory.app.observe:_mark_session_ready",
            "server.memory.app.period_digest:_skipped_period_keys",
            "server.memory.app.period_digest:_source_memories",
            "server.memory.app.profile_search:reembed_after_write",
            "server.memory.app.records:_carry_folded_fields",
            "server.memory.app.restore:_restore_embedding_mirror",
            "server.memory.app.restore:_undelete_left_unmirrored",
            "server.memory.app.run_retention:load_run_rows",
            "server.memory.app.set_chunks:_key_chunks",
            "server.memory.app.triple_follow:_rows_along_chains",
            "server.memory.store.conflicts:pair_still_held",
            "server.memory.store.decision_purge:delete_embeddings",
            "server.memory.store.decision_purge:delete_heads",
            "server.memory.store.decision_purge:identities_at",
            "server.memory.store.decision_purge:incarnations",
            "server.memory.store.decision_purge:links_without_rows",
            "server.memory.store.decision_purge:mutations_due",
            "server.memory.store.decision_purge:names_held",
            "server.memory.store.decision_purge:record_ids",
            "server.memory.store.decision_purge:shared_keys",
            "server.memory.store.decision_sources:content_authors",
            "server.memory.store.decision_sources:last_versions",
            "server.memory.store.decision_sources:unbacked_keys",
            "server.memory.store.dedup:find_orphan_duplicates",
            "server.memory.store.embeddings:_head_columns",
            "server.memory.store.embeddings:_live_rows_for_keys",
            "server.memory.store.embeddings:_live_vector_rows",
            "server.memory.store.embeddings:embedding_mirror_for_keys",
            "server.memory.store.embeddings:live_embedding_rows_for_key",
            "server.memory.store.embeddings:live_shared_embedding_rows_for_key",
            "server.memory.store.entity_identity:pair_residue_heads",
            "server.memory.store.history:_status_before",
            "server.memory.store.history:fetch_version_rows",
            "server.memory.store.history:revision_by_client_op",
            "server.memory.store.learnings:rule_promoted",
            "server.memory.store.lifecycle:_clear_clickhouse_scope",
            "server.memory.store.lifecycle:_head_versions",
            "server.memory.store.lifecycle:_tombstone_ch_heads",
            "server.memory.store.lifecycle:_unlocked_parts",
            "server.memory.store.lifecycle:consolidated_dependents_of",
            "server.memory.store.lifecycle:live_source_keys",
            "server.memory.store.lifecycle:reject_by_identity",
            "server.memory.store.pg_delete_checks:carry",
            "server.memory.store.pg_memory:_judge",
            "server.memory.store.pg_memory:_refuse_moved_sources",
            "server.memory.store.pg_memory:consolidated_heads",
            "server.memory.store.pg_memory:delete_pg_memory_keys",
            "server.memory.store.pg_memory:head_sensitivities",
            "server.memory.store.pg_memory:head_versions",
            "server.memory.store.pg_memory:heads_at_values",
            "server.memory.store.pg_memory:heads_on_connection",
            "server.memory.store.pg_memory:high_entities_by_ids",
            "server.memory.store.pg_memory:identities_at_keys",
            "server.memory.store.pg_memory:key_heads_across_sessions",
            "server.memory.store.pg_memory:live_heads_in",
            "server.memory.store.pg_memory:live_heads_of",
            "server.memory.store.pg_memory:live_sibling_heads",
            "server.memory.store.pg_memory:pair_still_held",
            "server.memory.store.pg_memory:redact",
            "server.memory.store.pg_memory:settled_head_versions",
            "server.memory.store.pg_memory:swept_heads",
            "server.memory.store.pg_records:_delete_orphan_heads_sql",
            "server.memory.store.pg_records:live_writer_head",
            "server.memory.store.pg_shared:copy",
            "server.memory.store.pg_shared:live_vectors",
            "server.memory.store.pg_shared:newest_vectors",
            "server.memory.store.pg_shared:summary_entries",
            "server.memory.store.pg_working_memory:_drop_other",
            "server.memory.store.pg_working_memory:write",
            "server.memory.store.proposals:capture_queue",
            "server.memory.store.proposals:rejected_by",
            "server.memory.store.reads:_session_writers",
            "server.memory.store.reads:clickhouse_head_versions",
            "server.memory.store.reads:copy_hashes",
            "server.memory.store.reads:derived_sources",
            "server.memory.store.reads:experiment_keys_of_user",
            "server.memory.store.reads:fact_ids_by_keys",
            "server.memory.store.reads:key_heads_across_sessions",
            "server.memory.store.reads:served_key_rows",
            "server.memory.store.reads:versions_above",
            "server.memory.store.record_rewrites:delete_below",
            "server.memory.store.record_rewrites:restamp",
            "server.memory.store.record_rewrites:stored",
            "server.memory.store.records:_active_record_row",
            "server.memory.store.records:_close_kind_records",
            "server.memory.store.records:_live_writer_record",
            "server.memory.store.records:live_writer_record",
            "server.memory.store.records:supersede_active_record",
            "server.memory.store.records:tombstone_kind_records",
            "server.memory.store.records_copy:heads_of_keys",
            "server.memory.store.redaction:_key_history",
            "server.memory.store.redaction:profile_keys_built_from",
            "server.memory.store.refusals:_delete_old_vector",
            "server.memory.store.session_briefs:held_current",
            "server.memory.store.shared:newest_shared_vector_version",
            "server.memory.store.shared:reindex_copies",
            "server.memory.store.sweeps:_with_versions",
        ),
        _WRITE,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.conversations:_turn_copies",
            "server.knowledge.store.documents:_head_rows",
            "server.knowledge.store.documents:_read",
            "server.knowledge.store.documents:_revision_rows",
            "server.knowledge.store.documents:live_versions",
            "server.knowledge.store.reports:latest",
            "server.memory.app.working_memory:_block_rows",
            "server.memory.store.pg_memory:heads_by_ids",
            "server.memory.store.pg_memory:heads_by_keys",
            "server.memory.store.pg_memory:heads_of_ids",
            "server.memory.store.pg_memory:live_key_heads",
            "server.memory.store.pg_working_memory:heads",
            "server.memory.store.reads:_clickhouse_rows_by_ids",
            "server.memory.store.reads:memory_rows_by_identity_keys",
        ),
        _KEYED,
    ),
    **dict.fromkeys(
        (
            "server.identity.app.namespace_audit:coordination_as_memory",
            "server.identity.app.namespace_audit:version_churn",
            "server.knowledge.app.lexical_leg:_held_ranked",
            "server.knowledge.app.lexical_leg:_held_rows",
            "server.knowledge.app.lexical_leg:_holding_copies",
            "server.knowledge.app.lexical_leg:_page",
            "server.knowledge.app.lexical_leg:_prune",
            "server.knowledge.app.lexical_leg:_ranked_postings",
            "server.knowledge.app.lexical_leg:_read_rows",
            "server.knowledge.app.lexical_leg:_rows",
            "server.knowledge.app.lexical_leg:group",
            "server.knowledge.app.lexical_leg:next",
            "server.knowledge.app.lexical_leg:ranked_in",
            "server.knowledge.app.lexical_leg:read",
            "server.knowledge.app.lexical_leg:read_both",
            "server.knowledge.app.lexical_leg:tie_group",
            "server.knowledge.app.search:_broad",
            "server.knowledge.app.search:_held",
            "server.knowledge.app.search:_nearest_in_copy",
            "server.knowledge.app.search:_nearest_keys",
            "server.knowledge.app.search:_nearest_ranked",
            "server.knowledge.app.search:_recent_ranked",
            "server.knowledge.app.vector_index_read:_hit_rows",
            "server.knowledge.app.vector_index_read:_kept_share",
            "server.knowledge.domain.live_chunks:has_live_chunks_sql",
            "server.knowledge.domain.live_chunks:live_chunk_keys_sql",
            "server.knowledge.store.chunk_terms:_candidates",
            "server.knowledge.store.chunk_terms:group_nearest",
            "server.knowledge.store.chunk_terms:ranked",
            "server.knowledge.store.chunk_terms:seed_scores",
            "server.knowledge.store.conversations:_recent_live_threads",
            "server.knowledge.store.conversations:_recent_unstamped_threads",
            "server.knowledge.store.document_drafts:_effective_open",
            "server.knowledge.store.document_facets:admission_sql",
            "server.knowledge.store.document_facets:counts",
            "server.knowledge.store.document_facets:mirror_groups",
            "server.knowledge.store.document_facets:presence",
            "server.knowledge.store.document_parses:_links_of_live",
            "server.knowledge.store.document_parses:current_of_live",
            "server.knowledge.store.facet_query:compile_facet_plan",
            "server.knowledge.store.facet_query:document_count",
            "server.knowledge.store.lexical:copy_sql",
            "server.knowledge.store.lexical:keys_ranked",
            "server.knowledge.store.lexical:keys_tie_group",
            "server.knowledge.store.lexical:nearest",
            "server.knowledge.store.lexical:nearest_sql",
            "server.knowledge.store.lexical:ranked_sql",
            "server.knowledge.store.lexical:ranked",
            "server.knowledge.store.lexical:tie_group",
            "server.knowledge.store.link_checks:_report",
            "server.knowledge.store.near_duplicates:_checked_out",
            "server.knowledge.store.near_duplicates:_page_chunks",
            "server.knowledge.store.near_duplicates:_page_keys",
            "server.knowledge.store.near_duplicates:_section_chunks",
            "server.knowledge.store.near_duplicates:_section_keys",
            "server.knowledge.store.past_time:other_model_ingestions",
            "server.knowledge.store.session_lexical:_conversation_turns",
            "server.knowledge.store.source_candidates:answered_statement",
            "server.knowledge.store.source_candidates:chunks_at",
            "server.knowledge.store.source_candidates:recent_statement",
            "server.knowledge.store.source_candidates:rows_at",
            "server.knowledge.store.source_candidates:statement",
            "server.knowledge.store.vector_copy:_run_end_sql",
            "server.knowledge.store.vector_copy:candidates_sql",
            "server.knowledge.store.vector_copy:ranked",
            "server.knowledge.store.vector_copy:ranked_in_runs",
            "server.knowledge.store.vector_copy:ranked_within",
            "server.knowledge.store.vector_copy:set_candidates",
            "server.knowledge.store.vector_index:filter_matches",
            "server.memory.app.deep_evidence:_links_sql",
            "server.memory.app.evidence_reads:_links_sql",
            "server.memory.app.for_file:_namespace_sql",
            "server.memory.app.for_file:_naming_file",
            "server.memory.app.for_file:_own_sql",
            "server.memory.app.for_file:_select",
            "server.memory.app.for_file:_taken_up_sql",
            "server.memory.app.owner_report:_reads_sql",
            "server.memory.app.owner_report:_rows_sql",
            "server.memory.app.owner_report:_usage_sql",
            "server.memory.app.owner_report:build_queries",
            "server.memory.app.owner_report:owner_report",
            "server.memory.app.profile_search:profile_fetch_sql",
            "server.memory.app.profile_search:profile_locate_sql",
            "server.memory.app.profile_search:profile_vectors_sql",
            "server.memory.app.retrieval.chunks:_chunk_candidates_sql",
            "server.memory.app.retrieval.chunks:_chunk_graph_sql",
            "server.memory.app.retrieval.chunks:_graph_stage_one",
            "server.memory.app.retrieval.chunks:_chunk_stage2_one_trip_sql",
            "server.memory.app.retrieval.chunks:_named_chunks",
            "server.memory.app.retrieval.chunks:_neighbour_parent_keys",
            "server.memory.app.retrieval.chunks:_stage_one",
            "server.memory.app.retrieval.chunks:_unserved_parent_pred",
            "server.memory.app.retrieval.fact_sql:_fact_leg_sql",
            "server.memory.app.retrieval.fact_sql:_nearest_within_sql",
            "server.memory.app.retrieval.fact_sql:head_test_sql",
            "server.memory.app.retrieval.side_legs:_pool_page",
            "server.memory.app.retrieval.side_legs:at_cut",
            "server.memory.app.retrieval.side_legs:at_keys",
            "server.memory.app.search.evidence_support:_key_support_sql",
            "server.memory.app.search.evidence_support:_links_first_sql",
            "server.memory.app.search.evidence_support:_served_sql",
            "server.memory.app.search.evidence_support:_support_sql",
            "server.memory.app.search.named_memories:memories_sql",
            "server.memory.app.search.payload:_source_links_sql",
            "server.memory.app.search.payload:_usage_rows_sql",
            "server.memory.app.search.sql:anchor_pool_sql",
            "server.memory.app.search.sql:digest_descent_sql",
            "server.memory.app.search.sql:key_match_component_sql",
            "server.memory.app.search.sql:key_match_precheck_sql",
            "server.memory.app.search.sql:key_match_sql",
            "server.memory.app.search.sql:replaced_facts_sql",
            "server.memory.app.search.sql:superseded_naming_sql",
            "server.memory.store.conflict_candidates:_peer_candidates_sql",
            "server.memory.store.conflict_candidates:pinned_peers_sql",
            "server.memory.store.history:_change_statement",
            "server.memory.store.history:rollback_change_rows",
            "server.memory.store.history:rollback_incoming_labels",
            "server.memory.store.lexical_pool:level_nearest",
            "server.memory.store.lexical_pool:ranked",
            "server.memory.store.lexical_pool:rows_at",
            "server.memory.store.lookups:_fact_identifier_one_trip_sql",
            "server.memory.store.past_time:_authority_heads_taken",
            "server.memory.store.past_time:_heads_taken",
            "server.memory.store.past_time:_newest_per_asked",
            "server.memory.store.past_time:_readable_per_key",
            "server.memory.store.past_time:_with_hidden_keys",
            "server.memory.store.past_time:fenced_and",
            "server.memory.store.past_time_search:_heads_today",
            "server.memory.store.reads:_content_where",
            "server.memory.store.reads:_head_columns",
            "server.memory.store.reads:_live_heads_sql",
            "server.memory.store.reads:_locate_then_preview",
            "server.memory.store.reads:_rows_sql",
            "server.memory.store.record_query:_matching_records",
            "server.memory.store.record_query:_read_records",
            "server.memory.store.review_queue:_counted",
            "server.memory.store.review_queue:_other_ctes",
            "server.memory.store.review_queue:_recorded",
            "server.memory.store.review_queue:_unconfirmed_ctes",
            "server.memory.store.review_queue:marked_keys_sql",
            "server.memory.store.review_queue:queue_keys_sql",
            "server.memory.store.session_briefs:_branch_join",
            "server.memory.store.session_briefs:_listing_sql",
            "server.memory.store.sql:final_sql",
            "server.memory.store.sql:heads_sql",
            "server.tracker.domain.store_loom:_derived_projection",
            "server.tracker.domain.store_loom:_documents",
            "server.tracker.domain.store_loom:_edges_projection",
            "server.tracker.domain.store_loom:_family_documents",
            "server.tracker.domain.store_loom:_item_projection",
            "server.tracker.domain.store_loom:_linked_items",
            "server.tracker.domain.store_loom:_projection",
            "server.tracker.domain.store_loom:_strong_links",
            "server.tracker.domain.store_loom:_table_links",
            "server.tracker.domain.store_loom:edge_counts_sql",
            "server.tracker.domain.store_loom:facet_counts_sql",
            "server.tracker.domain.store_loom:items_sql",
            "server.tracker.domain.store_loom:located_sql",
            "server.tracker.domain.store_loom:projections",
            "server.tracker.domain.store_loom:rewrite",
            "server.tracker.store.source.base:_statement",
        ),
        _BUILDER,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.app.bm25:_corpus",
            "server.knowledge.store.documents:highest_number",
            "server.knowledge.store.vector_index:live_chunks",
            "server.knowledge.store.vector_index:written_7d",
            "server.memory.app.retrieval.key_axis:_probe_key_reuse",
            "server.memory.app.search.sql:_key_stats",
            "server.memory.app.search_bm25:_read",
            "server.memory.store.capacity:_pg_live_heads",
            "server.memory.store.capacity:live_heads",
            "server.memory.store.capacity:vector_rows",
            "server.memory.store.embeddings:namespace_vector_rows",
            "server.memory.store.entity_identity:taxonomy_versions",
            "server.memory.store.history:earliest_version_in_namespace",
            "server.memory.store.pg_memory:kept_head_count",
            "server.memory.store.reads:kept_row_count",
            "server.memory.store.record_query:shared_record_count",
            "server.memory.store.vector_index:kept_count",
        ),
        _STATISTICS,
    ),
    "server.knowledge.store.chunk_terms:postings": (
        f"{_STATISTICS}. The postings report's two counts (`knowledge.inspect`, `loom "
        "lexical-postings-status`) are of the namespace's chunk rows by its name alone, so "
        "they can differ from the chunk counts beside them in the same reply, which take the "
        "caller's label condition: it leaves out rows the labels hide and reads the "
        "namespace's readable shadow too"
    ),
    **dict.fromkeys(
        (
            "server.core.usage_counts:recount",
            "server.insights.store.provider_staging:session_chunks",
            "server.knowledge.app.restore_reconcile:_newest_versions",
            "server.knowledge.app.restore_reconcile:documents_ahead",
            "server.knowledge.app.state_retention:_visit",
            "server.knowledge.store.access_sets:refresh",
            "server.knowledge.store.access_sets:restamp",
            "server.knowledge.store.access_sets:stamp_drift",
            "server.knowledge.store.blobs:_held_by_clickhouse",
            "server.knowledge.store.blobs:unreferenced",
            "server.knowledge.store.chunk_terms:batch_end",
            "server.knowledge.store.chunk_terms:fill",
            "server.knowledge.store.chunk_terms:missing",
            "server.knowledge.store.chunk_terms:orphans",
            "server.knowledge.store.chunk_terms:state",
            "server.knowledge.store.chunk_terms:states",
            "server.knowledge.store.chunk_vector_clear:pending_partitions",
            "server.knowledge.store.conversations:saved_page",
            "server.knowledge.store.conversations:saved_row_count",
            "server.knowledge.store.document_drafts:expired",
            "server.knowledge.store.documents:document_orgs",
            "server.knowledge.store.documents:reconcile_page",
            "server.knowledge.store.documents:reconcile_rows",
            "server.knowledge.store.documents:written_since",
            "server.knowledge.store.item_derive:next_namespace",
            "server.knowledge.store.item_derive:page_all_keys",
            "server.knowledge.store.mirrors:any_live",
            "server.knowledge.store.retired_purge:delete_chunks",
            "server.knowledge.store.retired_purge:delete_copies",
            "server.knowledge.store.retired_purge:purgeable_documents",
            "server.knowledge.store.vector_copy:_delete_gone",
            "server.knowledge.store.vector_copy:_means",
            "server.knowledge.store.vector_copy:chunk_rows",
            "server.knowledge.store.vector_copy:cluster_sizes",
            "server.knowledge.store.vector_copy:clustered_models",
            "server.knowledge.store.vector_copy:copy_namespaces",
            "server.knowledge.store.vector_copy:copy_side_b",
            "server.knowledge.store.vector_copy:delete_copies",
            "server.knowledge.store.vector_copy:delete_moved",
            "server.knowledge.store.vector_copy:delete_rewritten",
            "server.knowledge.store.vector_copy:erased_namespaces",
            "server.knowledge.store.vector_copy:exact_copy_neighbours",
            "server.knowledge.store.vector_copy:fill_shadow",
            "server.knowledge.store.vector_copy:held_keys",
            "server.knowledge.store.vector_copy:moved_keys",
            "server.knowledge.store.vector_copy:recall_sample",
            "server.knowledge.store.vector_copy:recall_vectors",
            "server.knowledge.store.vector_copy:restamp_shadow",
            "server.knowledge.store.vector_copy:rewrite_rows",
            "server.knowledge.store.vector_copy:rewritten_keys",
            "server.knowledge.store.vector_copy:sample_clusters",
            "server.knowledge.store.vector_copy:sample_set",
            "server.knowledge.store.vector_copy:sample_vectors",
            "server.knowledge.store.vector_copy:set_recall_sample",
            "server.knowledge.store.vector_copy:set_recall_vectors",
            "server.knowledge.store.vector_copy:set_sizes",
            "server.knowledge.store.vector_copy:shadow_nearest",
            "server.knowledge.store.vector_copy:split_sample",
            "server.knowledge.store.vector_copy:touched_clusters",
            "server.knowledge.store.vector_copy:unheld_copies",
            "server.knowledge.store.vector_index:_counts",
            "server.knowledge.store.vector_index:_fill",
            "server.knowledge.store.vector_index:_fill_versions",
            "server.knowledge.store.vector_index:_missing_rows",
            "server.knowledge.store.vector_index:batch_end",
            "server.knowledge.store.vector_index:count_past",
            "server.knowledge.store.vector_index:namespace_sizes",
            "server.knowledge.store.vector_index:namespaces_before",
            "server.knowledge.store.vector_index:namespaces_past",
            "server.knowledge.store.vector_index:staging_exact_neighbours",
            "server.knowledge.store.vector_index:unlisted_orgs",
            "server.knowledge.store.vector_recentre:_held",
            "server.memory.app.edge_repair:close_overtaken_values",
            "server.memory.app.edge_repair:value_ended_at",
            "server.memory.app.graph_holders:versions_held",
            "server.memory.app.projection_failures:_retry_belief_sources",
            "server.memory.app.projection_failures:_retry_memory_chunk_sources",
            "server.memory.app.projections:_retire_memories_behind_repairs",
            "server.memory.app.projections:held_pairs_ctes",
            "server.memory.app.reembed:_database_memory_page_sql",
            "server.memory.domain.spelling_rollup_sql:fold_sql",
            "server.memory.store.bm25_stats:index_late_rows",
            "server.memory.store.chunk_vector_index:batch_end",
            "server.memory.store.code_links:_drop_unlinkable",
            "server.memory.store.code_links:_heads",
            "server.memory.store.code_links:backfill_page",
            "server.memory.store.code_links:memory_heads",
            "server.memory.store.code_links:rescan_page",
            "server.memory.store.decision_reviews:attested_without_records",
            "server.memory.store.decision_reviews:namespaces_with_attested_decisions",
            "server.memory.store.decision_sources:candidates",
            "server.memory.store.decision_sources:document_fingerprints",
            "server.memory.store.decision_sources:orphans",
            "server.memory.store.embeddings:status_divergence_sql",
            "server.memory.store.entities:_mirror_rows_for_keys",
            "server.memory.store.entities:heal_divergent_entities",
            "server.memory.store.entity_repair:read",
            "server.memory.store.entity_repair:residue_heads",
            "server.memory.store.entity_repair:residue_keys",
            "server.memory.store.graph_relink:_key_links_sql",
            "server.memory.store.graph_relink:_linking_another_value",
            "server.memory.store.graph_relink:_unlinked_sql",
            "server.memory.store.graph_relink:retired_page",
            "server.memory.store.graph_relink:unlinked_of_rows",
            "server.memory.store.graph_relink:values_of",
            "server.memory.store.graph_relink:written_keys",
            "server.memory.store.graph_support:_backed_sql",
            "server.memory.store.instructions:_drop_refs_of_erased",
            "server.memory.store.label_removals:count_carriers",
            "server.memory.store.label_removals:distinct_carried",
            "server.memory.store.pg_memory:_dropped_through",
            "server.memory.store.pg_memory:_gap_journal",
            "server.memory.store.pg_memory:_parked_kind",
            "server.memory.store.pg_memory:fold_usage",
            "server.memory.store.pg_memory:head_seqs",
            "server.memory.store.pg_memory:heads_holding_ids",
            "server.memory.store.pg_memory:heads_holding_ids_in",
            "server.memory.store.pg_memory:heads_owing",
            "server.memory.store.pg_memory:key_rows_left",
            "server.memory.store.pg_memory:keys_owed_document",
            "server.memory.store.pg_memory:link_page",
            "server.memory.store.pg_memory:linkable_ids",
            "server.memory.store.pg_memory:sweep_erasure_evidence",
            "server.memory.store.pg_publish:held_document_keys",
            "server.memory.store.records_copy:active_of_keys",
            "server.memory.store.records_copy:copy_fields_page",
            "server.memory.store.records_copy:copy_heads_page",
            "server.memory.store.records_copy:projection_keys_since",
            "server.memory.store.records_copy:projection_of_keys",
            "server.memory.store.redaction:redacted_operand_keys",
            "server.memory.store.redaction:redacted_since",
            "server.memory.store.restore_backlog:_documents",
            "server.memory.store.restore_backlog:_retire",
            "server.memory.store.restore_backlog:_slot_documents",
            "server.memory.store.restore_backlog:republish",
            "server.memory.store.sensitivity_sweep_sql:keys_sql",
            "server.memory.store.sensitivity_sweep_sql:scan_sql",
            "server.memory.store.sensitivity_sweep_sql:under_high_keys_sql",
            "server.memory.store.sweeps:_orphan_heads",
            "server.memory.store.sweeps:_stub_rows",
            "server.memory.store.sweeps:find_embedding_stubs",
            "server.memory.store.sweeps:find_memories_without_embedding_rows",
            "server.memory.store.sweeps:find_orphans_in_slice",
            "server.memory.store.sweeps:memory_mirror_rows_for_keys",
            "server.memory.store.term_freq:rebuild",
            "server.memory.store.vector_copy:counts",
            "server.memory.store.vector_copy:dead_keys",
            "server.memory.store.vector_copy:fill",
            "server.memory.store.vector_copy:missing",
            "server.memory.store.vector_copy:recall_sample",
            "server.memory.store.vector_copy:set_recall_sample",
            "server.memory.store.vector_copy:set_recall_vectors",
            "server.memory.store.vector_copy:set_source_rows",
            "server.memory.store.vector_index:_missing_rows",
            "server.memory.store.vector_index:batch_end",
            "server.memory.store.webhooks:keys_with_history",
        ),
        _UPKEEP,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.catalog:copies_marks",
            "server.knowledge.store.catalog:copy_page",
            "server.knowledge.store.catalog:count_rows",
            "server.knowledge.store.catalog:source_link_hosts",
            "server.knowledge.store.discussion_turns:_precision_join",
            "server.knowledge.store.discussion_turns:linked_keys",
            "server.knowledge.store.discussion_turns:pending_count",
            "server.knowledge.store.discussion_turns:pending_documents",
            "server.knowledge.store.discussion_turns:source_document_count",
            "server.knowledge.store.discussion_turns:source_max_version",
            "server.knowledge.store.discussion_turns:unlinked_keys",
            "server.knowledge.store.item_derive:behind_uris",
            "server.knowledge.store.item_derive:keys_at",
            "server.knowledge.store.item_derive:live_count",
            "server.knowledge.store.item_derive:page_keys",
            "server.knowledge.store.org_identity:evidence_matches",
            "server.knowledge.store.rolling:stale_addresses",
            "server.knowledge.store.source_governance:counts",
            "server.knowledge.store.source_governance:plan_items",
            "server.knowledge.store.source_governance:plan_threads",
            "server.knowledge.store.source_governance:retention_page",
            "server.knowledge.store.source_governance:stored_addresses",
            "server.knowledge.store.source_governance:stored_copies",
            "server.knowledge.store.source_governance:stored_items",
            "server.knowledge.store.source_governance:thread_page",
            "server.knowledge.store.sources:_copy_rows",
            "server.knowledge.store.sources:_count_by_source",
            "server.knowledge.store.sources:_live_chunk_keys",
            "server.knowledge.store.sources:addresses_in",
            "server.knowledge.store.sources:assigned_copies",
            "server.knowledge.store.sources:assigned_held",
            "server.knowledge.store.sources:assigned_partitions",
            "server.knowledge.store.sources:assigned_stored",
            "server.knowledge.store.sources:assigned_stored_at",
            "server.knowledge.store.sources:container_counts",
            "server.knowledge.store.sources:copies_at",
            "server.knowledge.store.sources:count_assigned_copies",
            "server.knowledge.store.sources:count_assigned_documents_by_partition",
            "server.knowledge.store.sources:count_documents",
            "server.knowledge.store.sources:count_items",
            "server.knowledge.store.sources:count_mailbox_threads",
            "server.knowledge.store.sources:document_at",
            "server.knowledge.store.sources:documents_at",
            "server.knowledge.store.sources:mailbox_access",
            "server.knowledge.store.sources:page_addresses",
            "server.knowledge.store.sources:revalidation_page",
            "server.knowledge.store.sources:summaries_moved",
            "server.knowledge.store.sources:summaries_unlinked",
            "server.knowledge.store.sources:summary_orphans",
            "server.knowledge.store.sources:sync_copies",
            "server.knowledge.store.sources:uploaded_threads",
            "server.knowledge.store.sources:written_by_others",
            "server.knowledge.store.store_check:stored_transcripts",
            "server.knowledge.store.store_check:transcripts_at",
        ),
        _SOURCE,
    ),
    "server.knowledge.store.documents:shared_items": (
        "a sync turn's count of the items two registrations of one upstream both hold: it "
        "serves no row, `knowledge.source.inspect` names the other registration only where "
        "the caller reads its namespace, and a count against copies read per item goes only "
        "to a caller shown mirror figures; a consolidation answers it to an org admin who "
        "administers each collection named"
    ),
    "server.knowledge.store.documents:held_items": (
        "a consolidation's count of the items a registration holds, or of another source "
        "every reader of its namespace reads that an offered grant opens, in a collection "
        "at or under the survivor's that the caller reads (`authz.readable_among`): it "
        "serves no row, and it answers an org admin who administers each collection named"
    ),
    "server.knowledge.store.documents:_judged_sql": (
        "the term of the deleted list, of the lists that keep deleted documents "
        "(`include_superseded`) and the stale list's page, and of the reads that answer "
        "from a deleted document (`moved_and`, `deleted_heads_and`), that judges an address "
        "across its target and shadow whatever label each row carries, as `label_split` "
        "does, less another person's kept version the request does not read "
        "(`unkept_and`); the second flags the shadow's rows the request's label condition "
        "admits, to judge by, and filters by none: it serves no row, and each read applies "
        "the request's label condition to the rows it answers"
    ),
    "server.knowledge.store.documents:_in_shadow_sql": (
        "the addresses `_judged_sql` and `outranked_and` judge, those a derived shadow holds "
        "a row at whatever its label: it bounds the judgement's read and serves no row"
    ),
    "server.knowledge.store.documents:deleted_heads_and": (
        "the term of a legal hold's page of documents and its counts per source "
        "(`legal_holds._served_heads_and`) that judges a deleted document of the namespace "
        "by the derived shadow's newest row at its address whatever label that row carries, "
        "as `label_hidden` with `deleted_heads` does, less another person's kept version "
        "the request does not read (`_unkept_sql`): it reads both names' rows only at the "
        "namespace's deleted addresses, and takes the request's label condition only to pick "
        "out the shadow's rows it leaves out, to judge by, never to serve one: it serves no "
        "row, and the read applies the request's removal condition to the rows it answers"
    ),
    "server.knowledge.store.documents:outranked_and": (
        "the stale list's page under the plain filter, which admits marks without reading "
        "their documents: it leaves out an address whose target holds a tombstone a "
        "shadow's row outranks whatever label that row carries, as `_judged_sql` judges it, "
        "so the address pages as one that never held a document, and takes the request's "
        "label scope only to judge the addresses whose moved row waits on its publication "
        "by the committed heads (`_moved_in`), to leave their tombstones out; it serves no "
        "row"
    ),
    "server.knowledge.store.documents:item_addresses": (
        "a consolidation's map of one registration's copies to another's, for an org admin "
        "who administers both collections: it names an address of a copy read per item only "
        "where the item check admits the caller, and of one read collection-wide only where "
        "the label condition keeps its row (`label_hidden`)"
    ),
    "server.knowledge.store.sources:_named_copy_rows": (
        "a source's live copies at named addresses: `copies_named` applies the request's label "
        "test (`label_scope.admits`) to its rows for a namespace source's exclusion, and keeps "
        "every copy for a retention plan, which acts on each whatever a reader may see, and "
        "for a mirrored source's exclusion, whose mirror copies carry no label column"
    ),
    "server.knowledge.store.sources:source_documents": (
        "a source's sync and retirement read every copy the source wrote, which they keep or "
        "delete whatever a reader may see; inspect, which names them to every reader of the "
        "namespace, applies the label test (`documents.label_hidden`) to the rows it returns"
    ),
    "server.knowledge.store.source_access:distinct_lists": (
        "the distinct access lists of a source's copies read per item and how many copies "
        "hold each, for an audience binding's dry run by an administrator of the source's "
        "collection: only counts leave the dry run, never a list, an address or a row"
    ),
    "server.knowledge.store.source_access:conversation_lists": (
        "the member list of the conversation an audience binding names, which decides whether "
        "the read is admitted: its addresses are kept in the process while the members read is "
        "current, and neither they nor a row is served"
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.source_access:count_named",
            "server.knowledge.store.source_access:metadata",
            "server.knowledge.store.source_documents:chunk_candidates",
            "server.knowledge.store.source_documents:contents",
            "server.knowledge.store.source_documents:link_copies",
            "server.knowledge.store.source_documents:list_candidates",
            "server.knowledge.store.source_documents:list_chunk_count",
            "server.knowledge.store.source_documents:list_projection",
            "server.knowledge.store.source_documents:ordinary_families",
            "server.knowledge.store.source_documents:title_projection",
        ),
        _MIRROR,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.domain.legal_holds:held_documents_sql",
            "server.knowledge.domain.legal_holds:originals_sql",
            "server.knowledge.store.legal_holds:addresses_naming",
            "server.knowledge.store.legal_holds:document_rows",
            "server.knowledge.store.legal_holds:documents_page",
            "server.knowledge.store.legal_holds:held_count_of_source",
            "server.knowledge.store.legal_holds:let_go",
            "server.knowledge.store.legal_holds:on_hold_by_source",
            "server.knowledge.store.legal_holds:page_document_presence",
            "server.knowledge.store.legal_holds:page_repository_counts",
            "server.knowledge.store.legal_holds:page_source_combos",
            "server.knowledge.store.legal_holds:repository_counts",
            "server.knowledge.store.legal_holds:source_combos",
            "server.knowledge.store.legal_holds:source_tags_of",
        ),
        _HOLD,
    ),
    **dict.fromkeys(
        (
            "server.core.ch:probe_reader_user",
            "server.core.pg_profile:_ch_holds_memory",
            "server.core.pg_profile:_require_authority",
            "server.core.schema.mode_views:statement",
            "server.core.schema.prechecks:_say_other_widths",
            "server.core.schema.prechecks:copy_backfill_complete",
            "server.core.schema.prechecks:no_ordinary_access_lists",
            "server.knowledge.domain.chunk_terms:view_select_sql",
            "server.memory.store.integrity:high_with_chunk_sql",
            "server.memory.store.integrity:integrity_counts_sql",
            "server.memory.store.key_slices:agent_key_at",
            "server.memory.store.key_slices:agent_keys_through_sql",
            "server.memory.store.key_slices:next_memory_org",
            "server.memory.store.key_slices:slice_end_sql",
            "server.observability.integrity_census:_next_org",
            "server.observability.integrity_census:graph_sql",
            "server.observability.integrity_census:slice_sql",
        ),
        _SCHEMA,
    ),
    **dict.fromkeys(
        (
            "server.core.schema.mode_views:_state",
            "server.core.schema.mode_views:defined_by",
            "server.core.schema.mode_views:stale",
        ),
        f"{_SCHEMA}: credited with `loom.conversations` through `MODE_VIEWS`, whose view "
        "text reads it, and running no statement on it: `defined_by` matches a migration "
        "statement's text, `_state` compares the stored view's text in `system.tables`, "
        "and `stale` lists the views by that comparison",
    ),
    **dict.fromkeys(
        (
            "server.identity.store.namespace_census:unregistered_live",
            "server.insights.store.analytics_export:_hashed",
            "server.knowledge.store.pg_threads:removal_heads",
            "server.knowledge.app.state_restore:_remove_released",
            "server.knowledge.app.state_restore:_tombstone_namespace",
            "server.knowledge.app.state_restore:_tombstone_turns",
            "server.knowledge.app.state_restore:_undo_lost_compactions",
            "server.knowledge.store.documents:live_addresses",
            "server.memory.app.activity_trivia_cleanup:find",
            "server.memory.app.activity_trivia_cleanup:find_junk",
            "server.memory.app.reextract:_fact_classes",
            "server.memory.app.sensitivity_sweep:high_with_embedding_count",
            "server.memory.store.embeddings:divergent_namespaces",
            "server.memory.store.integrity:dangling_links",
            "server.memory.store.integrity:dim0_with_vector_rows",
            "server.memory.store.integrity:drift_sample",
            "server.memory.store.pg_memory:held_in",
        ),
        _OPERATOR,
    ),
    **dict.fromkeys(
        (
            "server.memory.store.conflict_resolver:_in_turns",
            "server.memory.store.conflict_resolver:_nearest_sql",
            "server.memory.store.conflict_resolver:_queued_pairs",
            "server.memory.store.conflict_resolver:asserted_versions",
            "server.memory.store.conflict_resolver:cluster_peers",
            "server.memory.store.conflict_resolver:dead_flags",
            "server.memory.store.conflict_resolver:event_flags",
            "server.memory.store.conflict_resolver:kept_session_ids",
            "server.memory.store.conflict_resolver:protected_ids",
        ),
        _RESOLVER,
    ),
    **dict.fromkeys(
        (
            "server.identity.store.namespace_census:bench_gc_candidates",
            "server.knowledge.store.conversations:opening_turns",
            "server.knowledge.store.conversations:titler_candidates",
            "server.knowledge.store.conversations:turns_to_embed",
            # the decision mining pass's heads of the documents it pends and mines
            "server.knowledge.store.documents:mining_heads",
            # the decision mining backfill's page of a namespace's live upload addresses
            "server.knowledge.store.sources:upload_addresses",
            "server.knowledge.store.thread_turns:has_live_turn",
            "server.knowledge.store.thread_turns:opening_turns",
            # the promotion pass's count of a live source's statement shapes
            "server.live.store.proven:shapes_past",
            "server.memory.store.decision_sources:extractor_namespaces",
            "server.memory.store.entities:find_unentitied_keys",
            "server.memory.store.entities:read_unentitied_rows",
            "server.memory.store.event_refs:first_written",
            "server.memory.store.event_refs:first_written_in",
            "server.memory.store.names_replaced:replaced_rows",
            "server.memory.store.pg_memory:live_ids_by_keys",
            "server.memory.store.profile_sources:profile_head_hold",
            "server.memory.store.profile_sources:user_facts",
            "server.memory.store.profile_sources:users_behind",
            "server.memory.store.reads:live_ids_by_identity_keys",
            "server.memory.store.records:key_records",
            "server.memory.store.records:next_maker_org",
            "server.memory.store.records:records_with_maker",
        ),
        _BACKGROUND,
    ),
    "server.memory.app.session_outcomes:distil_contrasts": (
        "reflection_distill's pick of the failed sessions to contrast, a background job that "
        "serves no caller: a row at a session's key in the namespace itself leaves it out "
        "only when it is its own reflection (the row the write rewrites), a reflection of "
        "its agent and user with no removals, or an accepted fact with none, which every "
        "reader reads (`_NEGATIVE_SQL`); the reads of the write's fact and pin guards, judged "
        "as no principal, decide any other fact before the model call (`_key_holds_fact`)"
    ),
    "server.memory.store.usage:_newest_ids": _USAGE_LEDGER,
    "server.memory.store.pg_memory:_newest_heads": _USAGE_LEDGER,
    "server.core.label_scope:_own_sql": (
        "the label condition's own-row term of a table of search documents: it names the "
        "memory rows the reader wrote under the term's own sets, by key, and serves no row"
    ),
    "server.auth.namespace_labels:_read_own_sets": (
        "the label scope's loader asks which of a shadow's sets hold a row the reader wrote, "
        "to check the items of those alone and to note no other on the run's read record; "
        "the scope it builds decides what is served, and it serves no row"
    ),
    "server.identity.app.namespace_validate:meaning": _DETAIL,
    "server.identity.app.namespace_validate:_severity": (
        "reads the severity kept beside each check's statement without running the statement"
    ),
    "server.memory.store.pg_memory:scoped_heads_by_ids": (
        "reads the heads of ids by the names alone (`label_scope.pg_key`), with their label "
        "fields, and `reads.heads_by_ids` judges each with `admits`, so a hidden head reads "
        "as absent; `reads.settling_heads_by_ids` passes the plain filter, with its reason in "
        "PLAIN_SCOPE"
    ),
    **dict.fromkeys(
        (
            "server.memory.store.past_time:_change_range",
            "server.memory.store.upstream_reads:decision_changes_since",
            "server.memory.store.upstream_reads:decision_lapses_since",
        ),
        _JUDGED_VERSIONS,
    ),
    "server.core.schema.prechecks:_fill_copy": _WRITE,
    # The label heads' copies of `loom.documents`: a refresh's of each address's newest row
    # and the fill's of the rows the view never saw, each with its label columns.
    **dict.fromkeys(
        (
            "server.knowledge.store.document_label_heads:_fill_copy",
            "server.knowledge.store.document_label_heads:fill",
            "server.knowledge.store.document_label_heads:rewrite",
        ),
        _WRITE,
    ),
    **dict.fromkeys(
        ("server.memory.store.declassify:heads", "server.memory.store.declassify:sql"), _BUILDER
    ),
    "server.memory.store.declassify:page": (
        "a labelled list's page of the rows a declassify role answers for: it reads every "
        "row of the target and its shadow, and the caller gives a title only for a row its "
        "own scope admits"
    ),
    **dict.fromkeys(
        ("server.memory.store.declassify:select", "server.memory.store.declassify:_select_pg"),
        (
            "a declassification's selection of the rows it rewrites: it reads every row of "
            "the target and its shadow that carries a dropped entry, and the caller gives a "
            "title only for a row its own scope admits"
        ),
    ),
    # The rows that read for nobody, as an item of their label left Loom or as they are
    # kept for a person who left: their listers name them only to who may delete them.
    **dict.fromkeys(
        (
            "server.memory.store.label_item_upkeep:rows_carrying",
            "server.memory.store.label_item_upkeep_pg:rows_carrying",
        ),
        (
            "the ids, writer agents and times of a shadow's live rows that carry the given "
            "label sets, no content: the worklist names them only to the people who may "
            "delete them, as nobody reads them"
        ),
    ),
    "server.memory.store.declassify:write_heads": (
        "the rows a declared list's writes stored, read by the ids their audit rows name: "
        "the caller gives a title only for a row its own scope admits"
    ),
    "server.memory.store.history:_target_sql": (
        "the read of a version by (memory_id, version): a redaction's of the version it "
        "scrubs, and a restore's match of a payload row, whose stored label the restore "
        "takes only where its caller administers the version's namespace; neither serves "
        "the row"
    ),
    "server.memory.store.declassify:target_counts": _STATISTICS,
    "server.memory.store.declassify:waiting_runs": _STATISTICS,
    # A thread's metadata row and head, which writes rewrite and the titler re-checks:
    # every row is read, each write carries its title's removals, and the request path
    # (`thread_heads`) applies `admits` to what it serves.
    **dict.fromkeys(
        (
            "server.knowledge.store.conversations:fetch_thread",
            "server.knowledge.store.pg_threads:fetch_head",
        ),
        _KEYED,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.conversations:thread_rows",
            "server.knowledge.store.pg_threads:fetch_heads",
            "server.knowledge.store.pg_threads:untitle",
        ),
        _WRITE,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.document_purge:_retracted_residue",
            "server.knowledge.store.pg_threads:aged",
            "server.knowledge.store.pg_threads:expire",
            "server.knowledge.store.pg_threads:next_namespace",
            "server.knowledge.store.pg_threads:projected_page",
            "server.knowledge.store.thread_turns:copy_page",
            "server.knowledge.store.thread_turns:thread_row_count",
            "server.memory.app.entity_communities:has_pass",
            "server.memory.app.entity_communities:retire_passes",
        ),
        _UPKEEP,
    ),
    "server.memory.store.reads:judged_heads": _PARKED_HEADS,
    "server.memory.store.reads:procedure_fields": (
        "reads the procedure fields of rows its caller already read, each only at the version "
        "that read found: a row `memory.for_file` serves, a head `guidance_heads` read under "
        "the request's condition, or on a parked search page a head `judged_heads` read "
        "whatever the request may read, whose row, with its fields, the page's label test "
        "withholds when the reading caller's condition leaves that head out "
        "(`guidance._label_denied`); a head that moved on since, to a version the request may "
        "not read too, gives none"
    ),
    "server.memory.app.profile:_section_sets": (
        "the label set ids the profile rows of a render's shadow carry, which limit the item "
        "check its label scope loads under (`per_item_scope.checking_rows`) to those sets: it "
        "returns no row, and a set it reads past the reader's condition is still checked "
        "against the caller's items, so it lets in no set that check refuses"
    ),
    "server.memory.store.reads:namespace_version": (
        "the newest version among a namespace's rows inside the request's read scope, less "
        "those its removal entries leave out (`removals_and`) under the label scope its "
        "caller must name, as the change watermark a list serves does; with `label=None` "
        "and the whole namespace, of every row, for the private notes' cache key, which no "
        "reply serves"
    ),
    "server.memory.store.reads:whole_rows": (
        "reads whole, by (memory_id, version) and the names alone, the heads "
        "`pending_heads_by_keys` located under the same request's label scope (every row "
        "for server passes and the team publication); the Postgres authority's heads are "
        "whole already and are returned as located"
    ),
    "server.memory.store.reads:shadow_set_rows": (
        "counts a shadow's rows per label set, less those the request's removal entries "
        "leave out (`removals_and`), which its caller sums over the sets its request's "
        "label scope admits"
    ),
    **dict.fromkeys(
        (
            "server.memory.store.pg_memory:set_head_counts",
            "server.memory.store.reads:set_row_counts",
        ),
        (
            "counts some shadows' rows under some of their label sets, less those the "
            "request's removal entries leave out (`shadow_removals_and`): its caller passes "
            "only the sets its request's label scope admits"
        ),
    ),
    # An item's links, facets and derivation record, which copy the owner head's label
    # columns: the reads that serve them go through the owner's head, and the rest belong
    # to the writes, the sources and the workers that keep them.
    **dict.fromkeys(
        (
            "server.knowledge.store.item_links:_arm",
            "server.knowledge.store.link_audits:_arm",
            "server.knowledge.store.link_audits:live_samples",
        ),
        _OWNER_HEAD,
    ),
    "server.knowledge.domain.docset:facet_sql": _FACET_TERM,
    "server.memory.app.evidence_transfer:read_chunks": _BUILDER,
    "server.memory.store.curator:_read_rows": _BUILDER,
    "server.memory.app.evidence_transfer:read_admitted": (
        "reads the hashes of the chunks at a page's positions under the label condition "
        "the export took from label_scope for its page (`where`); it serves no row, the "
        "hashes only choose the links that name a served chunk and hold it back "
        "(`_links_of`)"
    ),
    "server.tracker.domain.store_loom:_render_bound": _BUILDER,
    "server.tracker.store.source.items:located": (
        "runs `store_loom.located_sql` under the label condition of the request's read scope "
        "(`SourceBase.read_scope`), which the gate takes from `label_scope.namespaces_sql` "
        "(`loom_gate.read_scope`)"
    ),
    "server.knowledge.store.document_facets:facets_record": _ADMITTED,
    **dict.fromkeys(
        (
            "server.knowledge.store.item_links:delete_owned_keys",
            "server.knowledge.store.item_links:derivation_records",
            # the lineage writer's read of the decisions whose lineage links a purge rewrites
            # (`item_links_read.lineage_holders`)
            "server.knowledge.store.item_links:holders_at",
            "server.knowledge.store.item_links:live_owned",
            "server.knowledge.store.item_links:relabel_record",
        ),
        _WRITE,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.item_links:holds_items",
            "server.knowledge.store.item_links:mark_source_pending",
            "server.knowledge.store.item_links:pending_items",
            "server.knowledge.store.item_links:retract_source_rows",
            "server.knowledge.store.item_links:unstamped_since",
        ),
        _SOURCE,
    ),
    "server.knowledge.store.item_links:owned_end_rows": (
        "one writer class's live links at an end (`item_links_read.owned_ends`): a github "
        "source's board step rewrites or retracts its rows, which carry their owner head's "
        "label columns, and serves none of them; the code plane's closure readers serve "
        "rows owned under `code:closing/`, which carry no label columns and where a "
        "caller's write stores no document (`document_review.refuse_reserved_address`)"
    ),
    **dict.fromkeys(
        (
            # the code plane's closing catch-up (`closing.catch_up`, in the PR history
            # worker), over records under `code:closing/` that carry no label columns
            "server.knowledge.store.item_links:derivation_totals",
            "server.knowledge.store.item_links:derivations_by_prefix",
        ),
        _BACKGROUND,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.item_links:_co_mentions",
            "server.knowledge.store.item_links:_mention_forms",
        ),
        "build the entity suggestion pass's reads, whose one row per pair every admin of the "
        "namespace is served: each reads only the namespace's own links that carry no label "
        "set and no removal entry (`item_links._EVERY_READER`), which every reader of it "
        "reads whatever grants or settings change later, less the copies a read of the "
        "namespace withholds now",
    ),
    "server.knowledge.store.item_derive:pending_unsourced": _UPKEEP,
    "server.memory.store.pg_memory:guidance_heads": _PARKED_HEADS,
    "server.memory.store.pg_memory:_unpublished_sql": (
        "builds the statement of `unpublished`, which binds the caller's condition as "
        "`admitted` and keeps a parked head only where it holds, and of `own_unpublished`, "
        "which reads the calling writer's own deliveries and markers alone (`actor`) for a "
        "read that waits for its caller's own writes; either answers revision numbers and a "
        "parked flag, never row content"
    ),
    "server.memory.store.pg_memory:head_versions_at_keys": _JUDGED_HEADS,
    "server.memory.store.pg_memory:heads_with_undelivered": (
        "the label set of a past-time read's shadow heads under the Postgres authority, with "
        "the label columns of the revisions their history lacks, which tell another person's "
        "kept head from any other (`past_time._authority_kept`): none is served, the history's "
        "head taken in its place is judged under the label condition, and a revision the "
        "history lacks is judged by `label_scope.admits` before it stands as the head"
    ),
    "server.memory.store.pg_memory:kept_heads_at_keys": (
        "the ladder's shadow heads at the asked keys under the kept sets a request does not "
        "read, under the Postgres authority, with the label columns of the revisions their "
        "history lacks (`upstream_reads.pg_kept_heads`): no head is served or counted, each "
        "only tells another person's kept head from any other, and a revision stands in its "
        "place only once `label_scope.admits` judged it"
    ),
    "server.memory.store.pg_records:kind_heads": (
        f"{_WRITER_TESTED}, and its read of the writer's memory row at the key "
        "(`_WRITER_LABEL`) gives the run's record the label each head is judged by"
    ),
    "server.memory.store.pg_records:writer_heads": (
        "a redaction's and the decision purge's read of the heads one writer (agent, user, "
        "session) wrote at named keys, with the removal entries of that writer's memory row "
        "at the key (`_WRITER_LABEL`): it serves no row, and the redaction judges each head "
        "by those entries before it changes it (`redaction._postgres_records`)"
    ),
    "server.memory.store.pg_records:_write_under_lock": (
        "a Postgres record write's reads, under the key's record lock, of the head it replaces "
        "with its writer's label fields and whether that writer's memory head is `high` "
        "(`_WRITER_HIGH`), and of its own writer's row at the key: it folds onto the head only "
        "when `admits` passes (`records._served_head`), reads another writer's head whose "
        "writer's row is `high` as no head (`records._survivor`), restates over another "
        "writer's labelled head (`records._foreign_label`), quotes it in no conflict row when "
        "either row carries a label or the head's writer's row is `high`, and publishes the "
        "head's closed version with the head's label and the record with its own writer's"
    ),
    "server.memory.store.pg_records:heads_by_ids": (
        "keeps to the heads `_served` admits, which tests each writer's memory head under the "
        "condition; its own read of the writer's memory head (`_WRITER_HIGH`) leaves out the "
        "record of a `high` row, whatever the request's scope reads, and serves no memory row"
    ),
    **dict.fromkeys(
        (
            "server.memory.store.record_query:_high_records",
            "server.memory.store.record_query:not_high_versions",
        ),
        (
            "the writer and key of the records a statement names, read under the namespace's "
            "name and its derived shadow's whatever the request's scope reads, to ask which "
            "of those writers' rows hold a `high` version (`record_writers.writer_high`): a "
            "guard's own read, which serves no row and leaves records out"
        ),
    ),
    "server.memory.store.record_query:quoting_served": (
        "the writer and key of the records a page of conflict rows quotes, read under the "
        "namespace's name and its derived shadow's whatever the request's scope reads, to "
        "ask the Postgres authority which of those writers' memory heads are `high` "
        "(`pg_records.high_writers`): a guard's own read, which serves no row and leaves "
        "conflict rows out"
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.document_drafts:_served",
            "server.memory.domain.record_writers:high_writers_sql",
            "server.memory.store.graph_support:_marked_sql",
            "server.memory.store.graph_support:_redacted_sql",
            "server.memory.store.lookups:_high_writers",
            "server.memory.store.pg_memory:high_writers",
            "server.memory.store.pg_memory:newest_version",
            "server.memory.store.pg_memory:tagged_revisions",
            "server.memory.store.pg_records:high_writers",
            "server.memory.store.reads:evidence_marks",
            "server.memory.store.reads:high_memory_ids",
            "server.memory.store.redaction:keys_redacted",
        ),
        _GUARD,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.pg_reports:_taken_batch",
            "server.knowledge.store.pg_reports:copies_at",
            "server.knowledge.store.pg_reports:item_report_refs",
            "server.knowledge.store.pg_reports:latest_in",
            "server.knowledge.store.pg_reports:latest_many",
            "server.knowledge.store.pg_reports:open_counts",
            "server.knowledge.store.pg_reports:open_missing",
            "server.knowledge.store.pg_reports:open_on_memory_claims",
            "server.knowledge.store.pg_reports:open_on_targets",
            "server.knowledge.store.pg_reports:reads",
            "server.knowledge.store.pg_reports:reporters",
        ),
        _PG_REPORT,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.document_text:_published",
            "server.memory.store.curator:cited_evidence",
            "server.memory.store.curator:opinion_texts",
            "server.memory.store.curator:shown_chars",
            "server.memory.store.inspect:view_newest",
            "server.memory.store.proposals:fetch_previews",
            "server.memory.store.proposals:text_floors",
            "server.memory.store.reads:fetch_holds",
            "server.memory.store.reads:get_many_by_keys",
        ),
        _LOCATED,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.near_duplicates:_copied",
            "server.knowledge.store.vector_copy:distances",
            "server.memory.store.decision_reviews:corrected_in_review",
            "server.memory.store.embeddings:vector_models",
            "server.memory.store.past_time:key_of_id",
            "server.memory.store.past_time:namespaces_of_id",
            "server.memory.store.record_query:record_field_states",
        ),
        _ADMITTED,
    ),
    "server.memory.store.profile_sources:sources_digest": (
        "the digest a user's profile is compared with, over the namespace's facts that carry "
        "no label set and no removal entry (`CURRENT_FACTS`), which every reader of the "
        "namespace reads: no row is served"
    ),
    "server.knowledge.store.documents:uris_at_address_sha256": (
        "locates the addresses at the hashes its caller names and serves none of them: "
        "`document_state.stored_at` reads each one's head again under the condition "
        "(`documents.admitted_heads`), so a hidden document answers as one not stored"
    ),
    "server.knowledge.store.documents:live_versions_on_replicas": (
        "a failed store's settle (`writes.RowSent.unlanded`: a text write's, an edit's, a "
        "retag's or a move's copy), under the write's source claim: it reads each replica's "
        "live version at the write's own addresses and serves none of them; the settle "
        "compares each with the version the write itself sent, so it learns only whether that "
        "row landed, which decides whether the write takes back what it wrote (its own chunks "
        "and held rows, an edit's carried tables, a move's copy), and whether it gives back "
        "the derived_from edges it ended (`_hidden_lineage_ended`), and the write answers its "
        "own error whatever the read finds"
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.catalog:copy_fields",
            "server.knowledge.store.catalog:pushed_sets",
            "server.knowledge.store.catalog:repo_sets",
            "server.memory.store.names_replaced:_live_rows_sql",
            "server.memory.store.protected_reads:counts",
        ),
        _SHARED_COUNT,
    ),
    **dict.fromkeys(
        ("server.memory.store.clean_up:_heads", "server.memory.store.clean_up:group_rows"),
        _SHARED_REPORT,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.documents:held_addresses_sql",
            "server.knowledge.store.documents:tags_of",
        ),
        _WITHHOLD,
    ),
    "server.memory.store.reads:_kept_keys": _KEPT_KEYS,
    **dict.fromkeys(
        (
            "server.knowledge.store.document_purge:purge_revisions",
            "server.knowledge.store.document_purge:revision_plan",
            "server.knowledge.store.speaker_matches:candidate_count",
            "server.knowledge.store.speaker_matches:candidate_uris",
            "server.knowledge.store.speaker_matches:deleted_candidate_uris",
            "server.knowledge.store.speaker_matches:discussion_namespaces_sql",
            "server.knowledge.store.speaker_matches:label_counts",
            "server.knowledge.store.speaker_matches:matching_by_hash",
            "server.knowledge.store.speaker_matches:pending_uris",
            "server.knowledge.store.speaker_matches:retained_text",
            "server.knowledge.store.speaker_matches:titles_naming",
            "server.knowledge.store.speaker_matches:titles_naming_org",
            "server.knowledge.store.speaker_matches:top_labels",
            "server.knowledge.store.speaker_matches:unchecked_counts",
            "server.knowledge.store.speaker_matches:versions_naming",
            "server.memory.store.apart_turns:linked",
            "server.memory.store.apart_turns:scrubs",
            "server.memory.store.decision_purge:holding_of",
            "server.memory.store.decision_purge:keys_holding",
            "server.memory.store.decision_purge:people_left",
            "server.memory.store.decision_purge:records_holding",
            "server.memory.store.decision_purge:scrub_left",
            "server.memory.store.decision_purge:tagged_heads",
            "server.memory.store.decision_purge:version_ids",
            "server.memory.store.pg_memory:tagged_left",
            "server.memory.store.records:decision_namespaces",
        ),
        _PERSON_ERASURE,
    ),
    **dict.fromkeys(
        (
            "server.memory.store.history:_delivered_traces",
            "server.memory.store.pg_memory:text_left",
            "server.memory.store.redaction:_live_texts",
            "server.memory.store.redaction:key_derivative_scrubs",
            "server.memory.store.redaction:key_versions",
            "server.memory.store.redaction:kind_record_scrubs",
            "server.memory.store.redaction:kind_records",
            "server.memory.store.redaction:scrub_shared_copies",
            "server.memory.store.redaction:set_chunk_count",
        ),
        _REDACTION,
    ),
    "server.memory.store.decision_moves:key_history": (
        "a narrowing's read of every memory version of an extractor's decision key, whatever "
        "its labels, which tells a writer's own edit from the extractor's text: it serves no row"
    ),
    "server.memory.store.decision_moves:key_citations": (
        "a narrowing's read of what every memory version of an extractor's decision key at "
        "the mirror cites, whatever its labels, which tells a mining's review records from a "
        "copy's: it serves no row"
    ),
    "server.memory.store.decision_moves:redacted_keys": (
        "a move's removal's read of which extractor's decision keys at its source hold a "
        "redacted version, under either name and whatever their labels: a read with no "
        "caller's scope, which returns keys and serves no row, and a key a label condition "
        "left out would have a change request a redaction deleted there carried back"
    ),
    "server.memory.store.decision_sources:shadow_keys": (
        "the lineage worker's read of the extractor's keys under a namespace's derived shadow "
        "with their edges under the namespace, whatever their labels: a worker's read with no "
        "caller, which finds the rows a purge of the namespace's name alone left there; it "
        "returns keys, memory ids, versions and edge causes, never text, and a key it left "
        "out would keep a purged decision's text in the shadow"
    ),
    "server.memory.store.decision_sources:written_by_people": (
        "the lineage worker's read of which extractor keys under a namespace's derived shadow "
        "hold a version a person wrote, whatever their labels: a worker's read with no "
        "caller, which keeps the row of such a key a purge under the erasure cause left "
        "there; it returns keys, never text, and a key it left out would lose a row a person "
        "restored"
    ),
    "server.memory.store.decision_sources:histories_here": (
        "the lineage worker's read of the history under a namespace's own name of the "
        "extractor keys whose row lives on there, whatever their labels: a worker's read "
        "with no caller, which keeps a row a person brought back after an erasure's purge; "
        "it returns keys, versions and whether a person wrote one, never text, and a key it "
        "left out waits"
    ),
    "server.memory.store.decision_purge:versions_stating": (
        "the decision cascade's read of the memory versions of an extractor's decision key "
        "under the namespace's derived shadow that state a text a privacy removal takes, "
        "whatever their labels: a worker's read with no caller, whose versions the cascade "
        "redacts and whose content hashes it compares with the row there; it returns version "
        "numbers and hashes, never text, and a version it left out would keep a removed text "
        "in that history"
    ),
    **dict.fromkeys(
        (
            "server.memory.store.decision_moves:keys_of_ids",
            "server.memory.store.decision_purge:ids_at_other_keys",
            "server.memory.store.pg_memory:head_keys_by_ids",
        ),
        (
            "the keys that hold a decision's memory or record ids, whatever their labels: a "
            "narrowing removes every key a move of the decision whole wrote at "
            "(`decision_narrowing._keys_moved_to`), and a purge by id leaves out an id a row "
            "at another key holds (`decision_purge._own_ids`), so a row this read left out "
            "would leave a copy of the decision behind or take what another decision holds; "
            "it serves no row"
        ),
    ),
    **dict.fromkeys(
        (
            "server.memory.store.pg_memory:label_heads_by_identity_keys",
            "server.memory.store.reads:label_heads_by_identity_keys",
        ),
        _LABEL_HEADS,
    ),
    "server.memory.store.record_query:_hidden_by_writer": (
        "the writers' rows in `loom.memory` that carry a removal the request's scope leaves "
        "out, read to leave out the records they wrote (`record_history_start`, "
        "`record_conflicts`): a decision statement that serves no memory row, and a row it "
        "left out would serve a record its writer's removal hides"
    ),
    **dict.fromkeys(
        (
            "server.memory.store.pg_memory:cited_label_rows",
            "server.memory.store.reads:label_rows_by_keys",
        ),
        (
            "the label columns of a write's cited keys' heads in a derived shadow, as private "
            "work, which pick the sets whose items the write's label scope checks and the "
            "heads it judges (`namespace_labels.citing`): the heads are then read under that "
            "scope, and none is served"
        ),
    ),
    **dict.fromkeys(
        (
            "server.memory.store.reads:live_heads_of_key",
            "server.memory.store.records:active_records_of_key",
        ),
        _PAIR,
    ),
    **dict.fromkeys(
        (
            "server.memory.store.reads:read_chunks",
            "server.memory.store.reads:read_entity_summaries",
        ),
        _TRACE_NAMES,
    ),
    "server.memory.store.reads:shadow_holds_other_sets": (
        "whether a derived shadow holds a row of a label set outside the live sets given, "
        "past the label condition: it reads label set ids alone and serves no row, and its "
        "answer only leaves more of a trace's hits that name no row out "
        "(`key_holders.trace_hits_read`)"
    ),
    "server.memory.store.reads:memory_shadows_holding_other_sets": (
        "which derived shadows hold a memory row of a label set outside each one's live sets, "
        "past the label condition: it reads label set ids alone and serves no row, and its "
        "answer only makes a coding session's receipts in more namespaces judged "
        "(`key_holders.reads_every_memory_set_in`)"
    ),
    "server.memory.store.receipt_reads:_every_row_served": (
        "the memory keys a coding session's receipts name that the caller is served every row "
        "of: it reads the rows of both names of each namespace where the caller's label "
        "condition may hide one, at the keys the receipts name, those the condition leaves out "
        "too, and tests the condition on each, since a receipt names a key and not the row that "
        "served it; a key with a row the condition leaves out, or with none, keeps its receipts "
        "out of the count and the list, and no row is served"
    ),
    **dict.fromkeys(
        (
            "server.memory.store.decision_moves:chunk_rows",
            "server.memory.store.decision_moves:embedding_rows",
            "server.memory.store.decision_moves:memory_versions",
            "server.memory.store.record_rewrites:record_states",
            "server.memory.store.record_rewrites:versions",
            "server.memory.store.records:writer_record_ids",
        ),
        _MOVE,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.content_cutover:chunks",
            "server.knowledge.store.content_cutover:tally_embedded",
            "server.knowledge.store.content_cutover:tally_versions",
            "server.knowledge.store.content_cutover:vectors",
        ),
        _CUTOVER,
    ),
    "server.knowledge.store.content_cutover:headless_page": (
        "the content tier's cutover copy, which serves no caller: it reads the addresses of "
        "the live documents main keeps of a namespace in ClickHouse, whatever label they "
        "carry, to find those with no Postgres head"
    ),
    "server.knowledge.store.content_cutover:headless_rows": (
        "the content tier's cutover copy, which serves no caller: it reads the rows of the "
        "live documents with no Postgres head, whatever label they carry, to give each a head "
        "before the copy takes them"
    ),
    "server.knowledge.store.content_cutover:named_originals": (
        "the content tier's cutover copy, which serves no caller: it reads the originals "
        "main's versions of a namespace name, whatever label they carry, to copy each onto "
        "the namespace's content shard once"
    ),
    "server.memory.store.instructions:locate_per_item_keys": _PER_ITEM_KEYS,
    "server.memory.store.instructions:_moved_sql": (
        "the versions a move left at the identities of the instruction-file refs a read "
        "names (`labels.SUPERSEDED_TRACE`), their name and memory id alone: it tells which "
        "row under the other name a ref belongs to, a row the read that serves it judges "
        "under the condition, and serves no row"
    ),
    "server.memory.store.decision_orphans:_orphaned": _ORPHANED,
    **dict.fromkeys(
        (
            "server.memory.store.pg_records:head_labels",
            "server.memory.store.records:judged_record_labels",
        ),
        (
            "the id of the active decision record each key is judged by and whether it "
            "carries a label, its id and label columns alone and no content: a decision "
            "report's stored figures leave out each mined decision whose record carries one, "
            "judged by one record whoever reports, and keep a decision for the caller only "
            "while the caller's own read returns that record "
            "(`decision_sample.mined_on_items`); it serves no row"
        ),
    ),
    "server.memory.store.records:any_decision_record": (
        "whether a mirror holds a decision record, which only says whether its decisions are "
        "ranked: `decision_mirror.Admission.admit` judges each one against its item's list; it returns "
        "no row"
    ),
    "server.memory.store.proposals:promotion_groups": (
        "the groups of identical shared proposals the team publication rule judges, at "
        "selection and again under the rule claim: the owner's rule decides for the namespace "
        "whichever grade or curator pass runs it, so a fact, a rejected copy or a copy the "
        "grader is not served still holds or joins its group; the write accepts only each "
        "group's first key, carrying that row's label columns, and checks the others "
        "unchanged, and `run.grade` answers that key alone, one its graded runs used"
    ),
    "server.memory.store.decision_sources:_stored_rows": (
        "the key and id of each extractor decision with a row under either name of the "
        "namespace, read as a key pair is: the cascade counts of a caller whose scope leaves "
        "no row out tell a decision whose rows it is not served from one with no row left, "
        "and leave the first one's edges out, the same statement for every such caller with "
        "its store figures held; it serves no row"
    ),
}

# The exempt functions that call the label condition only to order or flag the rows they
# read, never to filter them: the census counts them as guarded, and they keep their
# exemption.
LABEL_ORDERED: frozenset[str] = frozenset(
    {
        "server.knowledge.store.documents:_judged_sql",
        "server.knowledge.store.documents:deleted_heads_and",
        "server.knowledge.store.documents:outranked_and",
        "server.memory.store.reads:live_heads_of_key",
        "server.memory.store.reads:read_chunks",
        "server.memory.store.reads:read_entity_summaries",
        "server.memory.store.receipt_reads:_every_row_served",
    }
)

# A keyed head read with `for_write`, which only a write passes.
_FOR_WRITE = (
    "with `for_write` alone: a write's read of the head it replaces, so the new version "
    "carries the head's label columns; a read that serves the head takes the request's scope"
)
# The functions that read under the plain filter of a namespace (`label_scope.every_row`),
# which leaves out no row of it, each with its reason.
PLAIN_SCOPE: dict[str, str] = {
    "server.memory.store.reads:_get_by_key": _FOR_WRITE,
    "server.memory.store.pg_memory:head_by_key": _FOR_WRITE,
    "server.memory.store.lookups:holds_high_head": (
        "a chunk writer's check, after its insert, that its writer holds no live 'high' head "
        "of the key under any session: the write may have gone above a head its caller cannot "
        "read, and a chunk kept beside a 'high' head holds its key's text; it answers yes or "
        "no and serves no row"
    ),
    "server.memory.store.reads:settling_heads_by_ids": (
        "a change request is settled by its memory's one shared head under the names of the "
        "namespace's key, whoever may read it, so a change is closed for every caller at "
        "once, and stays open while both names hold one; the list, the filing and the "
        "decision each take the newest shared head their caller reads (`readable`) and note "
        "it, and no kept version is returned"
    ),
    "server.memory.store.reads:pending_heads_by_keys": (
        "with `every_row` alone: server passes (an internal `Decider`: the owner's proposal "
        "rules, the team maintenance rule and the expiry of captures) and the team "
        "publication decide for the namespace whatever the request's caller reads, and "
        "`run.grade` names only the decisions whose row its grader reads; a person's "
        "decision reads the pending rows its label scope admits"
    ),
    "server.memory.store.reads:kind_heads_for_write": (
        "a hypothesis's status is the namespace's: its recompute reads every row it sets and "
        "every experiment that may assess it, whoever asked"
    ),
    "server.memory.store.conflict_candidates:pinned_key_holders": (
        "a write's guard of a pinned key: every row of the target and of the write's own "
        "label set in the shadow (`beside_write`), since the pin of a row the caller's label "
        "scope leaves out still guards its key, and the holder is returned marked `hidden`"
    ),
    "server.memory.store.reads:_judged": (
        "which keys, or writers' keys, the typed links and chunks a read serves name that the "
        "caller does not read: it reads every row of them, a deleted one included, tests the "
        "rows each key is judged by with the request's scope, and returns the keys alone, so "
        "those links and chunks are left out"
    ),
    "server.memory.store.private_notes:heads": (
        "a private save and a move decide on the row that holds the key, whatever its labels, "
        "and a get of a note reads the row it names under the request's scope; it returns no "
        "value"
    ),
    "server.memory.store.private_notes:keys_held": (
        "whose each memory key of a run's report is, whatever the labels of the row: a key of "
        "the team left out here would be taken for the caller's own; it returns the keys asked"
    ),
    "server.memory.store.private_notes:tagged": (
        "whether a person holds a note about a team, which only says whether the reads of "
        "their notes are sent; it returns no row"
    ),
    "server.memory.store.private_notes:texts": (
        "what a session sends to a team is compared with every note of its person and the "
        "matching sentences are cut, so a row it left out would reach the team; it serves none"
    ),
    "server.memory.app.copy_rules:_evaluate": (
        "a copy rule reads every row at each candidate's key, under the destination and its "
        "derived shadow, so a run never writes over a copy blind; each row says whether the "
        "request's scope admits it, a person's call judges the key less the copies the "
        "caller is not served, and the answer tells the caller nothing of a row it does not "
        "read"
    ),
    "server.memory.store.copy_rules:copies": (
        "the bound of a rule's undecided proposals counts every one of them, under the "
        "destination and its derived shadow, so a run never holds more than the bound: no "
        "count of an answer serves it, though the outcomes show it when the bound is full, "
        "as a write's draft limits do; the run record's count takes the destination's own "
        "rows that carry no label set or removal entry, which every reader reads; the "
        "counts and rows served take the request's scope"
    ),
    "server.memory.app.user_corrections_ops:_write_team": _WRITE,
    "server.memory.app.move:_keeps_chain": _WRITE,
    "server.memory.app.move:_old_key_held": (
        "a move removes the old key's edges only when no other live row rests on them, a row "
        "its caller cannot read included; read as private work, it returns no row and the "
        "answer counts the rows the caller reads alone"
    ),
    "server.memory.app.ops:handle_memory_resolve_orphan_duplicates": _WRITE,
    "server.memory.store.records:scoped_record_rows": (
        "with `for_write` alone: a finding's record write decides on the namespace's own "
        "record whatever its writer may read, so a hidden one still moves the link and "
        "retracts the stale confirmations, the link carrying its removals, and the decision "
        "extractor finds the key a decision of its scope stands at as the record write that "
        "revises it does, so a hidden one is never met by a second decision; the links read "
        "and the confirmation take the request's scope"
    ),
    "server.memory.store.records:held_decision_record_history": (
        "the decision extraction reads every record of a key it may write over, so a hidden "
        "record never reopens a decision a person deleted"
    ),
    "server.memory.store.records:writer_versions": (
        "with `every_name` alone: a person erasure judges and scrubs every version of a "
        "decision it reaches under both names of the namespace, since a labelled write "
        "stores versions in the derived shadow and one left unread keeps the person's text; "
        "it returns each version's writer, key, number, content hash and actor, never its "
        "text, to the erasure alone"
    ),
    "server.memory.domain.search_sql:label_of": (
        "only with no loader installed or bound (unit tests, the CLI), where "
        "`label_scope.scope` gives the same; a search query whose scope was never loaded is "
        "refused otherwise"
    ),
    "server.knowledge.app.link_audits:_draw_starts": (
        "the addresses a source's audit draws start from, the same for every caller so the "
        "draws of one extractor version walk one ring; it serves no row, and a draw checks "
        "each owner it reads as a links read does (`item_links_read.visible`)"
    ),
    "server.knowledge.store.session_lexical:_label": (
        "only with no loader installed or bound (unit tests, the CLI), where "
        "`label_scope.scope` gives the same; a read whose scope was never loaded is refused "
        "otherwise"
    ),
    "server.knowledge.store.document_marks:_admitted_documents": (
        "the names of the targets whose own rows the request's scope leaves none of out "
        "(`LabelScope.leaves_out`): a mark row or event under such a name passes by it, as "
        "the scope admits every document there, and the rest pass only where the scope's "
        "condition admits their document, read under the other names alone"
    ),
}
# The modules that build a `LabelScope`: the helper and the request's loader.
_SCOPE_BUILDERS = frozenset({"server.core.label_scope", "server.auth.namespace_labels"})


def _in_category(path: str) -> bool:
    parts = path.split("/")
    return path.startswith(("server/workers/", "server/erasure/", "server/cli/")) or (
        len(parts) > 2 and parts[0] == "server" and parts[2] == "workers"
    )


@pytest.fixture(scope="module")
def server() -> dict[str, Module]:
    builders = {key for key, reason in LABEL_SCOPE_EXEMPT.items() if reason == _BUILDER}
    return label_reads.analyse(label_reads.server_modules(ROOT), builders)


def _reads(index: dict[str, Module]) -> list[tuple[Module, label_reads.Function]]:
    return [
        (m, fn)
        for m in index.values()
        if not _in_category(m.path)
        for fn in m.functions
        if fn.tables
    ]


def _unguarded(index: dict[str, Module]) -> list[str]:
    return sorted(
        {
            f"{m.path}:{fn.node.lineno} {fn.name} reads {', '.join(sorted(fn.tables))}"
            for m, fn in _reads(index)
            if not fn.guarded and fn.key not in LABEL_SCOPE_EXEMPT
        }
    )


def _own_terms(index: dict[str, Module]) -> list[str]:
    return sorted(
        {
            f"{m.path}:{fn.node.lineno} {fn.name}"
            for m, fn in _reads(index)
            if fn.guarded and fn.key not in LABEL_ORDERED and label_reads.own_term(fn, m)
        }
    )


def test_every_read_of_a_labelled_table_takes_the_label_condition(
    server: dict[str, Module],
) -> None:
    """Fails when a function reads a labelled or dependent table without the label
    condition and is not listed in LABEL_SCOPE_EXEMPT: its read would serve a row whose
    removal lapsed for a reader who does not hold it."""
    assert _unguarded(server) == [], (
        "take the namespace condition from label_scope.where (or admits after a keyed "
        "read), or list the function in LABEL_SCOPE_EXEMPT with its reason"
    )


def test_a_converted_read_keeps_no_namespace_term_of_its_own(server: dict[str, Module]) -> None:
    """Fails when a function that takes the label condition still holds a namespace term
    (`namespace = {`, `namespace IN {`, `not_reserved_sql(`): AND-ed with the condition it
    leaves out the rows the condition admits under another name."""
    assert _own_terms(server) == []


def test_a_search_s_copy_read_takes_the_label_condition(server: dict[str, Module]) -> None:
    """Fails when the documents copy read every search sends (`vector_copy.candidates`)
    no longer counts as a read of the copy through its statement builder, or reads it
    without the label condition: the census would pass over the hottest read of a
    dependent table in silence."""
    (fn,) = (
        fn
        for fn in server["server.knowledge.store.vector_copy"].functions
        if fn.name == "candidates"
    )
    assert "chunk_ivf" in fn.tables and fn.guarded


def test_every_exempt_entry_names_an_unguarded_read(server: dict[str, Module]) -> None:
    """Fails on an entry of LABEL_SCOPE_EXEMPT that names no function reading a labelled
    table without the condition: a converted, renamed or deleted function leaves the
    list."""
    unguarded = {fn.key for _, fn in _reads(server) if not fn.guarded}
    ordered = {fn.key for _, fn in _reads(server) if fn.guarded and fn.key in LABEL_ORDERED}
    assert sorted(set(LABEL_SCOPE_EXEMPT) - unguarded - ordered) == []
    # An ordering entry names an exempt read that still takes the condition to order by.
    assert sorted(LABEL_ORDERED - ordered) == []
    assert LABEL_ORDERED <= set(LABEL_SCOPE_EXEMPT)


def test_a_count_kept_for_every_reader_counts_no_row_that_carries_a_removal(
    server: dict[str, Module],
) -> None:
    """Fails when a read exempt as a count kept for every reader of its namespace counts a
    row that carries a removal entry: the count would tell one reader of rows hidden from
    them."""
    shared = {key for key, reason in LABEL_SCOPE_EXEMPT.items() if reason == _SHARED_COUNT}
    counting = {
        fn.key for _, fn in _reads(server) if any("empty(reach_removed)" in t for t in fn.texts)
    }
    assert sorted(shared - counting) == []


def test_every_plain_filter_names_its_reason(server: dict[str, Module]) -> None:
    """Fails when a function takes the plain filter (`label_scope.every_row`) and is not listed
    in PLAIN_SCOPE, when an entry names a function that no longer takes it, or when a
    function outside the helper and its loader builds a `LabelScope` by hand: either reads
    every row of a namespace, one a reader may not see too, without its reason."""
    plain = {fn.key for m in server.values() for fn in m.functions if fn.plain}
    assert sorted(plain ^ set(PLAIN_SCOPE)) == []
    assert all(PLAIN_SCOPE.values())
    built = sorted(
        fn.key
        for m in server.values()
        if m.name not in _SCOPE_BUILDERS
        for fn in m.functions
        if fn.builds_scope
    )
    assert built == [], "take label_scope.every_row and list the function in PLAIN_SCOPE"


def test_every_category_names_its_reason() -> None:
    """Fails when a category exemption holds no reason, or the test's category check
    leaves one out."""
    assert all(CATEGORY_EXEMPT.values())
    for prefix in CATEGORY_EXEMPT:
        assert _in_category(prefix.replace("*", "knowledge") + "x.py"), prefix


_FIXTURE = """
from server.core import label_scope
from server.auth.context import resolve_org_scope

TABLE = "loom.documents"


async def unguarded(ch, org, ns):
    return await ch.query_all(
        "SELECT 1 FROM loom.documents FINAL WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": org, "ns": ns},
    )


async def through_constant(ch, org):
    return await ch.query_all(f"SELECT 1 FROM {TABLE} FINAL WHERE org = {{org:String}}", {})


DESCRIBED = {"document": Described(table="loom.documents", live="superseded_at IS NULL")}


async def through_described(ch, org):
    t = DESCRIBED["document"]
    return await ch.query_all(f"SELECT 1 FROM {t.table} FINAL WHERE {t.live}", {})


async def converted(ch, org, ns):
    params = {"org": org}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(
        f"SELECT 1 FROM loom.chunks WHERE org = {{org:String}} AND {names}", params
    )


async def names_alone(ch, org, ns):
    params = {"org": org}
    names = label_scope.key_sql(await label_scope.scope(org, [ns]), params)
    return await ch.query_all(
        f"SELECT 1 FROM loom.documents FINAL WHERE org = {{org:String}} AND {names}", params
    )


_KEYED = "SELECT 1 FROM loom.documents WHERE org = {org:String} AND /*key*/"


async def filled_names_alone(ch, org, ns):
    params = {"org": org}
    sql = await label_scope.filled(_KEYED, params, org=org, targets=[ns])
    return await ch.query_all(sql, params)


async def filled(ch, org, ns):
    params = {"org": org}
    sql = await label_scope.filled(
        "SELECT 1 FROM loom.documents FINAL WHERE org = {org:String} AND /*label*/",
        params,
        org=org,
        targets=[ns],
    )
    return await ch.query_all(sql, params)


async def converted_keeping_its_term(ch, org, ns):
    params = {"org": org, "ns": ns}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(
        "SELECT 1 FROM loom.documents FINAL WHERE org = {org:String} "
        f"AND namespace = {{ns:String}} AND {names}",
        params,
    )


async def converted_beside_a_directory_read(ch, org, ns):
    params = {"org": org, "ns": ns}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(
        f"SELECT 1 FROM loom.memory FINAL WHERE {names} UNION ALL "
        "SELECT 2 FROM loom.namespaces FINAL WHERE namespace = {ns:String}",
        params,
    )


async def converted_joining_a_directory_read(ch, org, ns):
    params = {"org": org, "ns": ns}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(
        "SELECT 1 FROM loom.memory FINAL JOIN loom.namespaces USING (org, namespace) "
        f"WHERE {names} AND namespace = {{ns:String}}",
        params,
    )


async def converted_bounded_by_a_directory_read(ch, org, ns, key="org"):
    params = {"org": org, "ns": ns}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(
        f"SELECT 1 FROM loom.memory FINAL WHERE {names} AND org IN (SELECT org FROM "
        f"loom.namespaces FINAL WHERE org = {{{key}:String}} AND namespace = {{ns:String}})",
        params,
    )


async def converted_after_a_directory_subquery(ch, org, ns, key="org"):
    params = {"org": org, "ns": ns}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(
        f"SELECT 1 FROM loom.memory FINAL WHERE {names} AND id IN (SELECT id FROM "
        f"loom.namespaces FINAL WHERE org = {{{key}:String}}) AND namespace = {{ns:String}}",
        params,
    )


async def converted_bounded_by_unrolled_runs(ch, org, ns):
    params = {"org": org, "ns": ns}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(
        f"SELECT 1 FROM loom.memory FINAL WHERE {names} AND memory_key IN (SELECT key FROM "
        "loom.agent_runs ARRAY JOIN memories_used AS key WHERE namespace = {ns:String})",
        params,
    )


async def converted_unrolling_its_own_rows(ch, org, ns):
    params = {"org": org, "ns": ns}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(
        "SELECT tag FROM loom.memory FINAL ARRAY JOIN tags AS tag "
        f"WHERE {names} AND namespace = {{ns:String}}",
        params,
    )


DIRECTORY = "loom.namespaces"


async def converted_bounded_by_a_named_directory_read(ch, org, ns):
    params = {"org": org, "ns": ns}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(
        f"SELECT 1 FROM loom.memory FINAL WHERE {names} AND org IN (SELECT org FROM "
        f"{DIRECTORY} FINAL WHERE namespace = {{ns:String}})",
        params,
    )


async def _condition(params, org, ns):
    return await label_scope.where(params, org=org, targets=[ns])


async def through_builder(ch, org, ns):
    params = {"org": org}
    return await ch.query_all(
        f"SELECT 1 FROM loom.documents FINAL WHERE {await _condition(params, org, ns)}", params
    )


async def org_wide(ch, org):
    scope = await resolve_org_scope(org, column="namespace", labelled=True)
    return await ch.query_all(f"SELECT 1 FROM loom.memory FINAL WHERE {scope.where}", {})


async def org_wide_unlabelled(ch, org):
    scope = await resolve_org_scope(org, column="namespace")
    return await ch.query_all(f"SELECT 1 FROM loom.memory FINAL WHERE {scope.where}", {})


def not_a_read():
    return "SELECT 1 FROM loom.chunk_supersessions"


def _statement(names):
    return f"SELECT 1 FROM loom.chunks WHERE {names}"


async def through_statement_builder(ch, org, ns):
    params = {"org": org}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(_statement(names), params)


async def plain_into_statement_builder(ch, ns):
    return await ch.query_all(_statement("namespace = {ns:String}"), {"ns": ns})


async def with_nested_condition(ch, org, ns):
    params = {"org": org}

    async def narrowing():
        return await label_scope.where(params, org=org, targets=[ns])

    return await ch.query_all(f"SELECT 1 FROM loom.documents WHERE {await narrowing()}", params)


class Reads:
    async def narrowing(self, params, org, ns):
        return await label_scope.where(params, org=org, targets=[ns])


async def calls_its_parameter(ch, narrowing):
    return await ch.query_all(f"SELECT 1 FROM loom.documents WHERE {await narrowing()}", {})


def plain_filter(ns):
    return label_scope.every_row(ns)


def hand_built(ns):
    return label_scope.LabelScope(targets=(ns,))
"""


def test_the_check_finds_a_plain_filter_and_a_hand_built_scope() -> None:
    """Fails when the check misses a function that takes the plain filter or builds a
    `LabelScope` by hand, or flags one that does neither."""
    module = label_reads.parse("server.fixture", "server/fixture.py", _FIXTURE)
    functions = {fn.name: fn for fn in module.functions}
    assert {name for name, fn in functions.items() if fn.plain} == {"plain_filter"}
    assert {name for name, fn in functions.items() if fn.builds_scope} == {"hand_built"}


def test_the_check_tells_an_unguarded_read_from_a_converted_one() -> None:
    """Fails when the check passes a read of a labelled table that takes no condition
    (named directly, through a constant, through a constant built of calls that each name a
    table, or through a statement builder it hands the plain namespace term), filters by
    the names alone (`key_sql` over a computed `scope`, or a `filled` statement whose only
    place is `/*key*/`), or calls a parameter named as a guarded nested function or method;
    or a converted read that keeps its own namespace term; or fails one that takes the
    condition itself, through a condition builder, a labelled org scope or a nested
    function, or hands it to a statement builder, or keeps a namespace term on a table
    without labels read beside it or in a subquery that bounds it, its rows unrolled by an
    `ARRAY JOIN` or not, a value formatted between that table and the term, or a table
    named through a constant; or passes a term left in a statement that joins a labelled
    table to one without labels, one after a subquery of a table without labels, which
    bounds the labelled table's read, or one on a labelled table whose rows an `ARRAY JOIN`
    unrolls."""
    module = label_reads.parse("server.fixture", "server/fixture.py", _FIXTURE)
    index = label_reads.analyse([module], {"server.fixture:_statement"})
    reads = {fn.name: fn for fn in index["server.fixture"].functions if fn.tables}
    assert set(reads) == {
        "unguarded",
        "through_constant",
        "through_described",
        "converted",
        "names_alone",
        "filled_names_alone",
        "filled",
        "converted_keeping_its_term",
        "converted_beside_a_directory_read",
        "converted_joining_a_directory_read",
        "converted_bounded_by_a_directory_read",
        "converted_after_a_directory_subquery",
        "converted_bounded_by_unrolled_runs",
        "converted_unrolling_its_own_rows",
        "converted_bounded_by_a_named_directory_read",
        "through_builder",
        "org_wide",
        "org_wide_unlabelled",
        "_statement",
        "through_statement_builder",
        "plain_into_statement_builder",
        "with_nested_condition",
        "calls_its_parameter",
    }
    assert {name for name, fn in reads.items() if not fn.guarded} == {
        "unguarded",
        "through_constant",
        "through_described",
        "names_alone",
        "filled_names_alone",
        "org_wide_unlabelled",
        "_statement",
        "plain_into_statement_builder",
        "calls_its_parameter",
    }
    kept = {name for name, fn in reads.items() if fn.guarded and label_reads.own_term(fn, module)}
    assert kept == {
        "converted_keeping_its_term",
        "converted_joining_a_directory_read",
        "converted_after_a_directory_subquery",
        "converted_unrolling_its_own_rows",
    }


_LISTED_FIXTURE = """
_DOCUMENTS = "SELECT 1 FROM loom.documents FINAL WHERE org = {org:String}"
_CHUNKS = "SELECT 1 FROM loom.chunks WHERE org = {org:String}"
_STATEMENTS = (_DOCUMENTS, _CHUNKS)
_LISTED = [_CHUNKS]
_BY_KIND: dict[str, str] = {"documents": _DOCUMENTS, "chunks": _CHUNKS}


async def through_a_tuple(ch, org):
    for sql in _STATEMENTS:
        await ch.query_all(sql, {"org": org})


async def through_a_list(ch, org):
    return [await ch.query_all(sql, {"org": org}) for sql in _LISTED]


async def through_a_dict(ch, org, kind):
    return await ch.query_all(_BY_KIND[kind], {"org": org})
"""


def test_the_check_reads_through_a_tuple_or_dict_of_statement_names() -> None:
    """Fails when a read through a module-level tuple, list or dict of statement names is
    not seen as a read of each statement's table, so a read with no condition would
    pass."""
    module = label_reads.parse("server.fixture", "server/fixture.py", _LISTED_FIXTURE)
    index = label_reads.analyse([module])
    reads = {fn.name: fn for fn in index["server.fixture"].functions if fn.tables}
    assert {name: fn.tables for name, fn in reads.items()} == {
        "through_a_tuple": {"documents", "chunks"},
        "through_a_list": {"chunks"},
        "through_a_dict": {"documents", "chunks"},
    }
    assert not any(fn.guarded for fn in reads.values())


_BUILT_FIXTURE = """
import textwrap
from typing import NamedTuple

from server.core import label_scope


def _counted(sql):
    return f"SELECT count() FROM ({sql})"


def _qualified(table):
    return table


class Copy(NamedTuple):
    count: str


_CHUNKS = "SELECT 1 FROM loom.chunks WHERE org = {org:String}<of>"
ALL_CHUNKS = _CHUNKS.replace("<of>", "")
LITERAL = "SELECT 1 FROM <t> WHERE org = {org:String}".replace("<t>", "loom.skills")
_WHERE = "WHERE org = {org:String}"
FSTRING = f"SELECT 1 FROM <t> {_WHERE}".replace("<t>", "loom.session_briefs")
_TAIL = "<t> WHERE org = {org:String}"
JOINED = "SELECT 1 FROM " + _TAIL.replace("<t>", "loom.item_derivations")
_FACETS = "SELECT 1 FROM loom.document_facets WHERE org = {org:String}<of>"
STRIPPED = _FACETS.replace("<of>", "").strip()
_MARKS = "SELECT 1 FROM loom.document_marks WHERE org = {org:String}<of>"
IN_A_FIELD = f"SELECT count() FROM ({_MARKS.replace('<of>', '')})"
_LINKS = "SELECT 1 FROM loom.item_links WHERE org = {org:String}<of>"
HANDED = _counted(_LINKS.replace("<of>", ""))
_ENDS = "SELECT 1 FROM loom.item_link_ends WHERE org = {org:String}<of>"
LISTED = (_ENDS.replace("<of>", ""),)
_INNER = "SELECT 1 <from> WHERE org = {org:String}"
_OUTER = f"SELECT count() FROM ({_INNER})"
IN_ITS_PARTS = _OUTER.replace("<from>", "FROM loom.link_target_checks")
_DOCUMENTS = "SELECT 1 FROM loom.documents FINAL WHERE org = {org:String} AND {term}"
FORMATTED = _DOCUMENTS.format(term="1")
COUNTED = _counted(_DOCUMENTS)
KINDS = {_DOCUMENTS: "documents"}
_REVISIONS = "SELECT 1 FROM loom.session_brief_revisions WHERE org = {org:String}"
STATEMENTS = {"revisions": _REVISIONS, "counted": _counted("SELECT 1")}
WORKING = _qualified("loom.working_memory")
SUMMARIES = "loom.entity_summaries"
SUMMARIES = _qualified(SUMMARIES)
_THREADS = "SELECT 1 FROM loom.conversation_threads WHERE org = {org:String}"
_THREADS = textwrap.dedent(_THREADS)
_THREADS = _THREADS + " LIMIT 1"
_RECORDS = "SELECT count() FROM loom.memory_records WHERE org = {org:String}<of>"
RECORDS = Copy(count=_RECORDS.replace("<of>", ""))
_IN_DIRECTORY = (
    "SELECT 1 FROM loom.memory FINAL WHERE {names} AND namespace IN "
    "(SELECT namespace FROM loom.namespaces FINAL WHERE org = {org:String}<of>)"
)
IN_NAMED = _IN_DIRECTORY.replace("<of>", " AND namespace = {ns:String}")
_TERMED = "SELECT 1 FROM loom.skills FINAL WHERE {names} AND namespace = {ns:String}"
UNTERMED = _TERMED.replace(" AND namespace = {ns:String}", "")
_COMMUNITIES = (
    "SELECT 1 FROM loom.entity_communities FINAL WHERE {names} AND namespace = {ns:String}"
)
UNTERMED_LISTED = [_COMMUNITIES.replace(" AND namespace = {ns:String}", "")]
_EMBEDDINGS = "SELECT 1 FROM loom.conversation_embeddings WHERE org = {org:String}<of>"
PAIRED = (_EMBEDDINGS.replace("<of>", ""), _counted("SELECT 1"))
_REPORTS = "SELECT 1 FROM loom.knowledge_reports WHERE org = {org:String}<of>"
KEYED = {"reports": _REPORTS.replace("<of>", ""), "counted": _counted("SELECT 1")}
_FIELDS = "SELECT 1 FROM loom.memory_record_fields WHERE org = {org:String}<of>"
ADDED = _FIELDS.replace("<of>", "") + _counted("SELECT 1")
_TERM = " AND namespace = {ns:String}"
UNTERMED_FIELD = f"SELECT 1 FROM loom.memory_chunks FINAL WHERE {{names}}{_TERM}".replace(
    " AND namespace = {ns:String}", ""
)
_IN_DIRECTORY_OF = (
    "SELECT 1 FROM loom.memory_versions FINAL WHERE {names} AND namespace IN "
    "(SELECT namespace FROM loom.namespaces FINAL WHERE org = {org:String}<of>)"
)
_NAMESPACE = "namespace = {ns:String}"
IN_NAMED_GIVEN = _IN_DIRECTORY_OF.replace("<of>", f" AND {_NAMESPACE}")
_HEAD = "SELECT 1 FROM loom.memory_embeddings FINAL WHERE {names}"
UNTERMED_JOINED = (_HEAD + _TERM).replace(" AND namespace = {ns:String}", "")
_CHAINED = "SELECT 1 FROM <t> FINAL WHERE {names} AND namespace = {ns:String}"
UNTERMED_CHAINED = _CHAINED.replace("<t>", "loom.memory_record_versions").replace(
    " AND namespace = {ns:String}", ""
)
_SOURCE = "loom.namespaces"
_FROM_SOURCE = "SELECT 1 FROM {_SOURCE} WHERE org = {org:String}"
PLACED = _FROM_SOURCE.replace("{_SOURCE}", "loom.chunk_ivf")


async def replaced(ch, org):
    return await ch.query_all(ALL_CHUNKS, {"org": org})


async def replaced_literal(ch, org):
    return await ch.query_all(LITERAL, {"org": org})


async def replaced_f_string(ch, org):
    return await ch.query_all(FSTRING, {"org": org})


async def joined(ch, org):
    return await ch.query_all(JOINED, {"org": org})


async def replaced_then_stripped(ch, org):
    return await ch.query_all(STRIPPED, {"org": org})


async def replaced_in_a_field(ch, org):
    return await ch.query_all(IN_A_FIELD, {"org": org})


async def replaced_and_handed(ch, org):
    return await ch.query_all(HANDED, {"org": org})


async def replaced_in_a_tuple(ch, org):
    return [await ch.query_all(sql, {"org": org}) for sql in LISTED]


async def replaced_in_its_parts(ch, org):
    return await ch.query_all(IN_ITS_PARTS, {"org": org})


async def formatted(ch, org):
    return await ch.query_all(FORMATTED, {"org": org})


async def counted(ch, org):
    return await ch.query_all(COUNTED, {"org": org})


def kind_of(sql):
    return KINDS.get(sql)


async def through_a_dict_holding_a_call(ch, org):
    return [await ch.query_all(sql, {"org": org}) for sql in STATEMENTS.values()]


async def through_a_table_named_by_a_call(ch, org):
    return await ch.query_all(f"SELECT 1 FROM {WORKING} WHERE org = {{org:String}}", {})


async def through_a_table_renamed_by_a_call(ch, org):
    return await ch.query_all(f"SELECT 1 FROM {SUMMARIES} WHERE org = {{org:String}}", {})


async def reassigned(ch, org):
    return await ch.query_all(_THREADS, {"org": org})


async def through_a_replaced_field(ch, copy: Copy, org):
    return await ch.query_all(copy.count, {"org": org})


async def converted_bounded_by_a_replaced_directory_read(ch, org, ns):
    params = {"org": org, "ns": ns}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(IN_NAMED.format(names=names), params)


async def converted_with_its_term_replaced_away(ch, org, ns):
    params = {"org": org}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(UNTERMED.format(names=names), params)


async def converted_through_a_list_with_its_term_replaced_away(ch, org, ns):
    params = {"org": org}
    names = await label_scope.where(params, org=org, targets=[ns])
    return [await ch.query_all(sql.format(names=names), params) for sql in UNTERMED_LISTED]


async def replaced_in_a_tuple_beside_a_call(ch, org):
    return [await ch.query_all(sql, {"org": org}) for sql in PAIRED]


async def replaced_in_a_dict_beside_a_call(ch, org):
    return [await ch.query_all(sql, {"org": org}) for sql in KEYED.values()]


async def replaced_and_added_to_a_call(ch, org):
    return await ch.query_all(ADDED, {"org": org})


async def converted_with_the_term_of_its_field_replaced_away(ch, org, ns):
    params = {"org": org}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(UNTERMED_FIELD.format(names=names), params)


async def converted_bounded_by_a_directory_read_its_replacement_names(ch, org, ns):
    params = {"org": org, "ns": ns}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(IN_NAMED_GIVEN.format(names=names), params)


async def converted_with_the_term_of_a_concatenation_replaced_away(ch, org, ns):
    params = {"org": org}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(UNTERMED_JOINED.format(names=names), params)


async def converted_through_a_chain_of_replaces(ch, org, ns):
    params = {"org": org}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(UNTERMED_CHAINED.format(names=names), params)


async def replaced_in_a_placeholder_named_as_a_constant(ch, org):
    return await ch.query_all(PLACED, {"org": org})
"""


def test_the_check_reads_a_statement_built_by_replace_or_another_call() -> None:
    """Fails when a module string built by `replace` or another call is not seen as a read
    of its tables, so a read with no condition would pass, or when a namespace term a
    `replace` takes out or puts in is judged apart from the statement it makes, so a
    converted read would fail."""
    module = label_reads.parse("server.fixture", "server/fixture.py", _BUILT_FIXTURE)
    index = label_reads.analyse([module])
    reads = {fn.name: fn for fn in index["server.fixture"].functions if fn.tables}
    assert {name: fn.tables for name, fn in reads.items()} == {
        "replaced": {"chunks"},
        "replaced_literal": {"skills"},
        "replaced_f_string": {"session_briefs"},
        "joined": {"item_derivations"},
        "replaced_then_stripped": {"document_facets"},
        "replaced_in_a_field": {"document_marks"},
        "replaced_and_handed": {"item_links"},
        "replaced_in_a_tuple": {"item_link_ends"},
        "replaced_in_its_parts": {"link_target_checks"},
        "formatted": {"documents"},
        "counted": {"documents"},
        "through_a_dict_holding_a_call": {"session_brief_revisions"},
        "through_a_table_named_by_a_call": {"working_memory"},
        "through_a_table_renamed_by_a_call": {"entity_summaries"},
        "reassigned": {"conversation_threads"},
        "through_a_replaced_field": {"memory_records"},
        "converted_bounded_by_a_replaced_directory_read": {"memory"},
        "converted_with_its_term_replaced_away": {"skills"},
        "converted_through_a_list_with_its_term_replaced_away": {"entity_communities"},
        "replaced_in_a_tuple_beside_a_call": {"conversation_embeddings"},
        "replaced_in_a_dict_beside_a_call": {"knowledge_reports"},
        "replaced_and_added_to_a_call": {"memory_record_fields"},
        "converted_with_the_term_of_its_field_replaced_away": {"memory_chunks"},
        "converted_bounded_by_a_directory_read_its_replacement_names": {"memory_versions"},
        "converted_with_the_term_of_a_concatenation_replaced_away": {"memory_embeddings"},
        "converted_through_a_chain_of_replaces": {"memory_record_versions"},
        "replaced_in_a_placeholder_named_as_a_constant": {"chunk_ivf"},
    }
    converted = {name: fn for name, fn in reads.items() if name.startswith("converted")}
    termed = [
        n for n, fn in converted.items() if not fn.guarded or label_reads.own_term(fn, module)
    ]
    assert termed == []
    assert not any(fn.guarded for name, fn in reads.items() if name not in converted)


_FIELD_FIXTURE = """
from typing import NamedTuple


class Copy(NamedTuple):
    count: str
    sample: str


_LIVE = "SELECT key FROM loom.memory_embeddings FINAL WHERE org = {org:String}"
FACTS = Copy(
    count=f"SELECT count() FROM loom.memory_ivf WHERE key NOT IN ({_LIVE})",
    sample="SELECT v FROM loom.memory_ivf WHERE org = {org:String}",
)
CHUNKS = Copy(
    count="SELECT count() FROM loom.memory_ivf WHERE org = {org:String}",
    sample="SELECT v FROM loom.memory_chunks WHERE org = {org:String}",
)


async def counted(ch, copy: Copy, org):
    return await ch.query_all(copy.count, {"org": org})


async def sampled(ch, copy: Copy, org):
    return await ch.query_all(f"{copy.sample} LIMIT 10", {"org": org})


async def untyped(ch, copy, org):
    return await ch.query_all(copy.count, {"org": org})


async def nested(ch, copy: Copy, org):
    async def nested_read():
        return await ch.query_all(copy.count, {"org": org})

    return await nested_read()
"""


def test_the_check_reads_a_field_of_a_typed_parameter_as_every_instance_gives_it() -> None:
    """Fails when a read of a statement held in a field of a module-level instance, through
    a parameter annotated with its class, is not seen as a read of what each instance's
    field reads, so a read with no condition would pass. A closure reads the field of its
    enclosing function's parameter as that function would."""
    module = label_reads.parse("server.fixture", "server/fixture.py", _FIELD_FIXTURE)
    index = label_reads.analyse([module])
    reads = {fn.name: fn for fn in index["server.fixture"].functions if fn.tables}
    assert {name: fn.tables for name, fn in reads.items()} == {
        "counted": {"memory_embeddings"},
        "sampled": {"memory_chunks"},
        "nested_read": {"memory_embeddings"},
    }
    assert not any(fn.guarded for fn in reads.values())

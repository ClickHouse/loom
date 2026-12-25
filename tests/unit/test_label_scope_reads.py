"""Every read of a labelled table takes its namespace condition from `label_scope`.

A function of `server/` whose statement reads a table of `LABELLED_TABLES` or
`DEPENDENT_TABLES` calls a `label_scope` condition (or a labelled org scope, or a
condition builder that does), or is listed in `LABEL_SCOPE_EXEMPT` with its reason. A
converted function keeps no namespace term of its own beside the condition: AND-ing the
two would leave out the rows the condition admits under another name. An exempt entry
that no longer names an unguarded read fails, so the list only shrinks.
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
    "the keyed head read writes share: it reads every row, and a serving caller applies "
    "`admits` to the rows it returns"
)
_BUILDER = "builds its statement around the namespace condition its caller took from label_scope"
_STATISTICS = "a corpus statistic or a namespace-wide fact a reply reports: no row is served"
_UPKEEP = (
    "upkeep that serves no caller: index fills, reconciles, purges and garbage collection "
    "read every row"
)
_SOURCE = (
    "a source's sync, retirement, governance or status: it reads the copies the source "
    "wrote, which it keeps or deletes whatever a reader may see"
)
_MIRROR = "a read of a source copy at an identity the source's own permission check admitted"
_HOLD = "a legal hold covers every row of its scope, whatever a reader may see"
_SCHEMA = "a schema check, a view definition or a census count"
_OPERATOR = "called only by the CLI, an operator's tool"
_RESOLVER = (
    "the conflict resolver's reads of the pairs it judges and settles: a background judge "
    "serves no caller, and each settle it writes carries the row's label columns"
)
_BACKGROUND = (
    "called only by a background job, which serves no caller: the loader gives it the plain filter"
)
_USAGE_LEDGER = (
    "picks the row a usage ledger write credits for keys already served: it returns ids, "
    "never row content"
)
_GUARD = (
    "a guard that withholds: it reads every version of the rows a read already names, one "
    "a reader may not see too, and serves none of them"
)
_ERASURE_PLAN = (
    "a speaker erasure's preview and plan, or the attribution opt-out's rewrite of stored "
    "meeting maps: each covers every row of its scope, whatever a reader may see"
)
_SERVED_HEADS = (
    "reads the heads of rows a serving read already admitted, to check the revision that "
    "read served, add its trust and review fields, or date it for a search window: it "
    "brings in no row the read left out"
)
_PG_REPORT = (
    "a Postgres report head holds no label column, so there is nothing to test; the "
    "ClickHouse read of the same report takes the condition"
)
_PAIR = (
    "pair read for supersession: a row outside the request's scope is never served, "
    "compared or counted"
)

LABEL_SCOPE_EXEMPT: dict[str, str] = {
    **dict.fromkeys(
        (
            "server.identity.store.skills:held_namespace_acts",
            "server.identity.store.skills:held_skill_acts",
            "server.knowledge.store.archive_imports:import_copies",
            "server.knowledge.store.chunks:_record_supersessions",
            "server.knowledge.store.chunks:_vectors_sql",
            "server.knowledge.store.chunks:copy_revision",
            "server.knowledge.store.chunks:copy_revisions",
            "server.knowledge.store.chunks:count_active_by_uri",
            "server.knowledge.store.chunks:count_active_for_doc",
            "server.knowledge.store.chunks:count_matching_chunk_hashes",
            "server.knowledge.store.chunks:count_revision",
            "server.knowledge.store.chunks:count_version",
            "server.knowledge.store.chunks:delete_versions",
            "server.knowledge.store.chunks:embedding_models",
            "server.knowledge.store.chunks:first_written_s",
            "server.knowledge.store.chunks:live_inputs",
            "server.knowledge.store.chunks:live_versions_by_uri",
            "server.knowledge.store.chunks:revision_chunks",
            "server.knowledge.store.conversation_batches:_batch_where",
            "server.knowledge.store.conversation_batches:_left_titled_or_pending_sql",
            "server.knowledge.store.conversation_batches:_live",
            "server.knowledge.store.conversation_batches:_page_sql",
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
            "server.knowledge.store.conversations:tombstone_embedding_if_message_gone",
            "server.knowledge.store.conversations:unsave_message",
            "server.knowledge.store.conversations:untitle_emptied_threads",
            "server.knowledge.store.document_purge:_plan",
            "server.knowledge.store.document_purge:_purge_slice",
            "server.knowledge.store.document_purge:_written_since",
            "server.knowledge.store.documents:copies_under",
            "server.knowledge.store.documents:holds_protected",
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
            "server.knowledge.store.session_lexical:session_writers",
            "server.knowledge.store.thread_turns:live_threads",
            "server.knowledge.store.vector_index:_copy_revision",
            "server.knowledge.store.vector_index:copy_revisions_rows",
            "server.memory.app.bulk_set:_bulk_identity_dupes",
            "server.memory.app.edge_links:_restore_kept_links",
            "server.memory.app.edge_links:_rows_still_high",
            "server.memory.app.extract.evidence:_written_links",
            "server.memory.app.graph_holders:_unlinked_holders",
            "server.memory.app.graph_holders:carried_by",
            "server.memory.app.graph_holders:edge_holders",
            "server.memory.app.key_supersession:keys_held_elsewhere",
            "server.memory.app.key_supersession:live_rows",
            "server.memory.app.observe:handle_observe_crystallize",
            "server.memory.app.ops:handle_memory_outcome_run",
            "server.memory.app.period_digest:_skipped_period_keys",
            "server.memory.app.period_digest:_source_memories",
            "server.memory.app.pipeline:_existing_keys_named",
            "server.memory.app.profile_search:reembed_after_write",
            "server.memory.app.records:_carry_folded_fields",
            "server.memory.app.restore:_key_head",
            "server.memory.app.restore:_restore_embedding_mirror",
            "server.memory.app.restore:_undelete_left_unmirrored",
            "server.memory.app.run_retention:load_run_rows",
            "server.memory.app.set_chunks:_key_chunks",
            "server.memory.app.update:live_rows_for_key",
            "server.memory.store.conflicts:pair_still_held",
            "server.memory.store.copy_rules:candidates",
            "server.memory.store.copy_rules:copies",
            "server.memory.store.decision_purge:delete_embeddings",
            "server.memory.store.decision_purge:delete_heads",
            "server.memory.store.decision_purge:shared_keys",
            "server.memory.store.decision_sources:candidates",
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
            "server.memory.store.history:_delivered_target",
            "server.memory.store.history:_status_before",
            "server.memory.store.history:fetch_version_rows",
            "server.memory.store.history:revision_by_client_op",
            "server.memory.store.history:rollback_change_rows",
            "server.memory.store.learnings:rule_promoted",
            "server.memory.store.lifecycle:_clear_clickhouse_scope",
            "server.memory.store.lifecycle:_head_versions",
            "server.memory.store.lifecycle:_tombstone_ch_heads",
            "server.memory.store.lifecycle:_unlocked_parts",
            "server.memory.store.lifecycle:consolidated_dependents_of",
            "server.memory.store.lifecycle:live_source_keys",
            "server.memory.store.lifecycle:reject_by_identity",
            "server.memory.store.pg_shared:live_vectors",
            "server.memory.store.pg_shared:newest_vectors",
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
            "server.memory.store.reads:pending_heads_by_keys",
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
            "server.memory.store.redaction:_key_history",
            "server.memory.store.redaction:_live_texts",
            "server.memory.store.redaction:key_derivative_scrubs",
            "server.memory.store.redaction:key_versions",
            "server.memory.store.redaction:kind_record_scrubs",
            "server.memory.store.redaction:kind_records",
            "server.memory.store.redaction:profile_keys_built_from",
            "server.memory.store.redaction:run_scrubs",
            "server.memory.store.redaction:scrub_shared_copies",
            "server.memory.store.redaction:set_chunk_count",
            "server.memory.store.refusals:_delete_old_vector",
            "server.memory.store.session_briefs:held_current",
            "server.memory.store.shared:newest_shared_vector_version",
        ),
        _WRITE,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.documents:_head_rows",
            "server.knowledge.store.documents:_read",
            "server.knowledge.store.documents:_revision_rows",
            "server.knowledge.store.documents:live_versions",
            "server.knowledge.store.reports:latest",
            "server.memory.app.working_memory:_block_rows",
            "server.memory.store.pg_working_memory:heads",
            "server.memory.store.reads:_clickhouse_heads_by_ids",
            "server.memory.store.reads:memory_rows_by_identity_keys",
        ),
        _KEYED,
    ),
    **dict.fromkeys(
        (
            "server.identity.app.namespace_audit:version_churn",
            "server.knowledge.domain.live_chunks:live_chunk_keys_sql",
            "server.knowledge.store.chunk_terms:_candidates",
            "server.knowledge.store.chunk_terms:group_nearest",
            "server.knowledge.store.conversations:_recent_live_threads",
            "server.knowledge.store.conversations:_recent_unstamped_threads",
            "server.knowledge.store.document_drafts:_effective_open",
            "server.knowledge.store.document_parses:_current_of_live",
            "server.knowledge.store.lexical:keys_ranked",
            "server.knowledge.store.lexical:keys_tie_group",
            "server.knowledge.store.lexical:ranked",
            "server.knowledge.store.lexical:tie_group",
            "server.knowledge.store.near_duplicates:_checked_out",
            "server.knowledge.store.past_time:other_model_ingestions",
            "server.knowledge.store.session_lexical:_conversation_turns",
            "server.knowledge.store.source_candidates:answered_statement",
            "server.knowledge.store.source_candidates:chunks_at",
            "server.knowledge.store.source_candidates:recent_statement",
            "server.knowledge.store.source_candidates:statement",
            "server.memory.app.deep_evidence:_links_sql",
            "server.memory.app.for_file:_select",
            "server.memory.app.owner_report:build_queries",
            "server.memory.app.retrieval.chunks:_chunk_candidates_sql",
            "server.memory.app.retrieval.chunks:_chunk_stage2_one_trip_sql",
            "server.memory.app.retrieval.chunks:_unserved_parent_pred",
            "server.memory.app.retrieval.fact_sql:_nearest_within_sql",
            "server.memory.app.search.payload:_usage_rows_sql",
            "server.memory.app.search.sql:_key_stats",
            "server.memory.app.search.sql:anchor_pool_sql",
            "server.memory.app.search.sql:digest_descent_sql",
            "server.memory.app.search.sql:key_match_component_sql",
            "server.memory.app.search.sql:key_match_precheck_sql",
            "server.memory.app.search.sql:key_match_sql",
            "server.memory.store.conflict_candidates:_peer_candidates_sql",
            "server.memory.store.conflict_candidates:pinned_peers_sql",
            "server.memory.store.lexical_pool:level_nearest",
            "server.memory.store.lexical_pool:ranked",
            "server.memory.store.lexical_pool:rows_at",
            "server.memory.store.lookups:_fact_identifier_one_trip_sql",
            "server.memory.store.past_time:fenced_and",
            "server.memory.store.session_briefs:_listing_sql",
            "server.memory.store.sql:final_sql",
            "server.memory.store.sql:heads_sql",
            "server.memory.store.worklist:_statement",
        ),
        _BUILDER,
    ),
    **dict.fromkeys(
        (
            "server.insights.store.ops:embedding_stub_count",
            "server.knowledge.app.bm25:_corpus",
            "server.knowledge.store.chunk_terms:_counts_sql",
            "server.knowledge.store.past_time:holds_imported",
            "server.knowledge.store.past_time:retained_from",
            "server.knowledge.store.vector_index:live_chunks",
            "server.memory.app.procedure_plane_health:procedure_plane",
            "server.memory.app.retrieval.key_axis:_probe_key_reuse",
            "server.memory.app.search_bm25:_read",
            "server.memory.store.capacity:live_heads",
            "server.memory.store.capacity:vector_rows",
            "server.memory.store.code_plane_reads:undecided_pr_decisions",
            "server.memory.store.decision_sources:document_fingerprints",
            "server.memory.store.embeddings:namespace_vector_rows",
            "server.memory.store.entity_identity:taxonomy_versions",
            "server.memory.store.reads:namespace_version",
            "server.memory.store.record_query:active_record_tally",
            "server.memory.store.record_query:record_history_start",
        ),
        _STATISTICS,
    ),
    **dict.fromkeys(
        (
            "server.insights.store.provider_staging:session_chunks",
            "server.knowledge.app.restore_reconcile:hold_documents_behind",
            "server.knowledge.app.state_retention:_visit",
            "server.knowledge.store.blobs:_held_by_clickhouse",
            "server.knowledge.store.blobs:unreferenced",
            "server.knowledge.store.chunk_terms:batch_end",
            "server.knowledge.store.chunk_terms:fill",
            "server.knowledge.store.chunk_terms:missing",
            "server.knowledge.store.conversations:saved_page",
            "server.knowledge.store.conversations:saved_row_count",
            "server.knowledge.store.document_drafts:expired",
            "server.knowledge.store.documents:document_orgs",
            "server.knowledge.store.documents:reconcile_page",
            "server.knowledge.store.documents:reconcile_rows",
            "server.knowledge.store.documents:written_since",
            "server.knowledge.store.mirrors:any_live",
            "server.knowledge.store.retired_purge:delete_chunks",
            "server.knowledge.store.retired_purge:purgeable_documents",
            "server.knowledge.store.vector_index:_counts",
            "server.knowledge.store.vector_index:batch_end",
            "server.knowledge.store.vector_index:exact_neighbours",
            "server.knowledge.store.vector_index:fill",
            "server.knowledge.store.vector_index:fill_versions",
            "server.knowledge.store.vector_index:missing",
            "server.memory.app.edge_repair:close_overtaken_values",
            "server.memory.app.edge_repair:value_ended_at",
            "server.memory.app.graph_holders:versions_held",
            "server.memory.app.projection_failures:_retry_belief_sources",
            "server.memory.app.projection_failures:_retry_memory_chunk_sources",
            "server.memory.app.projections:_retire_memories_behind_repairs",
            "server.memory.app.projections:held_pairs_ctes",
            "server.memory.app.reembed:_database_memory_page_sql",
            "server.memory.domain.spelling_rollup_sql:fold_sql",
            "server.memory.store.code_links:_drop_unlinkable",
            "server.memory.store.code_links:_heads",
            "server.memory.store.code_links:backfill_page",
            "server.memory.store.code_links:memory_heads",
            "server.memory.store.code_links:rescan_page",
            "server.memory.store.decision_purge:holds_rows",
            "server.memory.store.decision_purge:incarnations",
            "server.memory.store.decision_purge:record_ids",
            "server.memory.store.decision_reviews:attested_without_records",
            "server.memory.store.decision_reviews:namespaces_with_attested_decisions",
            "server.memory.store.embeddings:status_divergence_sql",
            "server.memory.store.entities:_mirror_rows_for_keys",
            "server.memory.store.entities:heal_divergent_entities",
            "server.memory.store.entity_repair:read",
            "server.memory.store.entity_repair:residue_heads",
            "server.memory.store.entity_repair:residue_keys",
            "server.memory.store.graph_relink:retired_page",
            "server.memory.store.graph_support:_backed_sql",
            "server.memory.store.instructions:_drop_refs_of_erased",
            "server.memory.store.label_removals:count_carriers",
            "server.memory.store.label_removals:distinct_carried",
            "server.memory.store.pg_publish:held_document_keys",
            "server.memory.store.records_copy:copy_fields_page",
            "server.memory.store.records_copy:copy_heads_page",
            "server.memory.store.records_copy:projection_keys_since",
            "server.memory.store.records_copy:projection_of_keys",
            "server.memory.store.redaction:redacted_since",
            "server.memory.store.restore_backlog:_documents",
            "server.memory.store.restore_backlog:_retire",
            "server.memory.store.restore_backlog:_slot_documents",
            "server.memory.store.sensitivity_sweep_sql:keys_sql",
            "server.memory.store.sensitivity_sweep_sql:scan_sql",
            "server.memory.store.sweeps:_confirmed_stubs",
            "server.memory.store.sweeps:_orphan_heads",
            "server.memory.store.sweeps:_stub_rows",
            "server.memory.store.sweeps:find_embedding_stubs",
            "server.memory.store.sweeps:find_expired_candidates",
            "server.memory.store.sweeps:find_memories_to_reindex",
            "server.memory.store.sweeps:find_memories_without_embedding_rows",
            "server.memory.store.sweeps:find_orphans_in_slice",
            "server.memory.store.sweeps:memory_mirror_rows_for_keys",
            "server.memory.store.term_freq:rebuild",
            "server.memory.store.vector_index:batch_end",
        ),
        _UPKEEP,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.catalog:copies_marks",
            "server.knowledge.store.catalog:copy_fields",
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
            "server.knowledge.store.sources:assigned_copies",
            "server.knowledge.store.sources:assigned_held",
            "server.knowledge.store.sources:assigned_stored",
            "server.knowledge.store.sources:assigned_stored_at",
            "server.knowledge.store.sources:copies_at",
            "server.knowledge.store.sources:copies_named",
            "server.knowledge.store.sources:count_assigned_copies",
            "server.knowledge.store.sources:count_documents",
            "server.knowledge.store.sources:deleted_copies",
            "server.knowledge.store.sources:document_at",
            "server.knowledge.store.sources:page_addresses",
            "server.knowledge.store.sources:revalidation_page",
            "server.knowledge.store.sources:source_documents",
            "server.knowledge.store.store_check:stored_transcripts",
            "server.knowledge.store.store_check:transcripts_at",
        ),
        _SOURCE,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.source_access:metadata",
            "server.knowledge.store.source_documents:chunk_candidates",
            "server.knowledge.store.source_documents:contents",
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
            "server.core.schema.prechecks:no_ordinary_access_lists",
            "server.knowledge.domain.chunk_terms:view_select_sql",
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
            "server.identity.store.namespace_census:unregistered_live",
            "server.knowledge.app.state_restore:_remove_released",
            "server.knowledge.app.state_restore:_tombstone_namespace",
            "server.knowledge.app.state_restore:_tombstone_turns",
            "server.knowledge.app.state_restore:_undo_lost_compactions",
            "server.knowledge.store.documents:live_addresses",
            "server.memory.app.activity_trivia_cleanup:find",
            "server.memory.app.activity_trivia_cleanup:find_junk",
            "server.memory.app.sensitivity_sweep:high_with_embedding_count",
            "server.memory.store.decision_sources:orphans",
            "server.memory.store.embeddings:divergent_namespaces",
            "server.memory.store.integrity:dim0_with_vector_rows",
            "server.memory.store.integrity:drift_sample",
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
            "server.memory.store.conflict_resolver:protected_ids",
        ),
        _RESOLVER,
    ),
    **dict.fromkeys(
        (
            "server.identity.store.namespace_census:bench_gc_candidates",
            "server.knowledge.store.conversations:opening_turns",
            "server.knowledge.store.conversations:titler_candidates",
            "server.knowledge.store.thread_turns:has_live_turn",
            "server.knowledge.store.thread_turns:opening_turns",
            "server.memory.store.decision_sources:extractor_namespaces",
            "server.memory.store.entities:find_unentitied_keys",
            "server.memory.store.entities:read_unentitied_rows",
            "server.memory.store.event_refs:first_written",
            "server.memory.store.event_refs:first_written_in",
            "server.memory.store.profile_sources:profile_head_hold",
            "server.memory.store.profile_sources:user_facts",
            "server.memory.store.profile_sources:users_behind",
            "server.memory.store.webhooks:keys_with_history",
        ),
        _BACKGROUND,
    ),
    "server.memory.store.usage:newest_key_ids": _USAGE_LEDGER,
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
    "server.memory.store.declassify:write_heads": (
        "the rows a declared list's writes stored, read by the ids their audit rows name: "
        "the caller gives a title only for a row its own scope admits"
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
    "server.memory.store.reads:_head_columns": _SERVED_HEADS,
    "server.memory.store.graph_support:support_sql": _GUARD,
    **dict.fromkeys(
        (
            "server.knowledge.store.document_purge:revision_plan",
            "server.knowledge.store.document_purge:purge_revisions",
            "server.knowledge.store.speaker_matches:discussion_namespaces_sql",
            "server.knowledge.store.speaker_matches:label_counts",
            "server.knowledge.store.speaker_matches:matching_by_hash",
            "server.knowledge.store.speaker_matches:pending_uris",
            "server.knowledge.store.speaker_matches:titles_naming",
            "server.knowledge.store.speaker_matches:titles_naming_org",
            "server.knowledge.store.speaker_matches:top_labels",
            "server.knowledge.store.speaker_matches:unchecked_counts",
            "server.knowledge.store.speaker_matches:versions_naming",
        ),
        _ERASURE_PLAN,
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
            "server.memory.store.reads:label_heads_by_identity_keys",
            "server.memory.store.reads:live_heads_of_key",
            "server.memory.store.records:active_records_of_key",
        ),
        _PAIR,
    ),
}

# The functions that read under the plain filter of a namespace (`label_scope.plain`), which
# leaves out no row of it, each with its reason.
PLAIN_SCOPE: dict[str, str] = {
    "server.memory.app.copy_rules:_evaluate": _WRITE,
    "server.memory.app.user_corrections_ops:_write_team": _WRITE,
    "server.memory.app.move:_keeps_chain": _WRITE,
    "server.memory.store.records:held_decision_record_history": (
        "the decision extraction reads every record of a key it may write over, so a hidden "
        "record never reopens a decision a person deleted"
    ),
    "server.memory.domain.search_sql:label_of": (
        "only with no loader installed (unit tests, the CLI), where `label_scope.scope` gives "
        "the same; a search query whose scope was never loaded is refused otherwise"
    ),
    "server.knowledge.store.session_lexical:_label": (
        "only with no loader installed (unit tests, the CLI), where `label_scope.scope` gives "
        "the same; a read whose scope was never loaded is refused otherwise"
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
    return label_reads.analyse(label_reads.server_modules(ROOT))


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
            if fn.guarded and label_reads.own_term(fn, m)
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


def test_every_exempt_entry_names_an_unguarded_read(server: dict[str, Module]) -> None:
    """Fails on an entry of LABEL_SCOPE_EXEMPT that names no function reading a labelled
    table without the condition: a converted, renamed or deleted function leaves the
    list."""
    unguarded = {fn.key for _, fn in _reads(server) if not fn.guarded}
    assert sorted(set(LABEL_SCOPE_EXEMPT) - unguarded) == []


def test_every_plain_filter_names_its_reason(server: dict[str, Module]) -> None:
    """Fails when a function takes the plain filter (`label_scope.plain`) and is not listed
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
    assert built == [], "take label_scope.plain and list the function in PLAIN_SCOPE"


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


def plain_filter(ns):
    return label_scope.plain([ns])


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
    (named directly, through a constant, or through a constant built of calls that each
    name a table), or a converted read that keeps its own
    namespace term; or fails one that takes the condition itself, through a condition
    builder or through a labelled org scope, or keeps a namespace term on a table without
    labels read beside it; or passes a term left in a statement that joins a labelled table
    to one without labels."""
    module = label_reads.parse("server.fixture", "server/fixture.py", _FIXTURE)
    index = label_reads.analyse([module])
    reads = {fn.name: fn for fn in index["server.fixture"].functions if fn.tables}
    assert set(reads) == {
        "unguarded",
        "through_constant",
        "through_described",
        "converted",
        "converted_keeping_its_term",
        "converted_beside_a_directory_read",
        "converted_joining_a_directory_read",
        "through_builder",
        "org_wide",
        "org_wide_unlabelled",
    }
    assert {name for name, fn in reads.items() if not fn.guarded} == {
        "unguarded",
        "through_constant",
        "through_described",
        "org_wide_unlabelled",
    }
    kept = {name for name, fn in reads.items() if fn.guarded and label_reads.own_term(fn, module)}
    assert kept == {"converted_keeping_its_term", "converted_joining_a_directory_read"}

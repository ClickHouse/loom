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
    "a count kept once per namespace and served to each of its readers: it counts only "
    "rows that carry no removal entry, which every reader of the namespace reads"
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
_HOLD = "a legal hold covers every row of its scope, whatever a reader may see"
_SCHEMA = "a schema check, a view definition or a census count"
_WITHHOLD = (
    "a withhold's decision of the addresses a read leaves out: a row it reads past the "
    "reader's condition only leaves more out"
)
_OPERATOR = "called only by the CLI, an operator's tool"
_PERSON_ERASURE = (
    "a person erasure's or an attribution opt-out's read of the documents it previews, "
    "rewrites or deletes: it covers every row of its scope, whatever a reader may see"
)
# Apart from _PLAIN: when the memory tables join CONVERTED_TABLES these reads stay exempt.
_REDACTION = (
    "a redaction's read of the version it scrubs and of the key's copies and derived rows: "
    "it must reach every copy of the key whatever a reader may see; nothing is scrubbed "
    "before the caller is authorized on the key's namespace"
)
_RESOLVER = (
    "the conflict resolver's reads of the pairs it judges and settles, and the assertion "
    "order a reviewed accept checks with it: each decides an action and serves no row, and "
    "each settle it writes carries the row's label columns"
)
_GUARD = (
    "a sensitivity guard: a 'high' version keeps an item back or audits a read whatever its "
    "caller may read, so it reads every version"
)
_PLAIN = (
    "a read of memory, records, conversations, briefs, skills, reports or working memory: it "
    "keeps the plain namespace filter until every read of its table takes the condition"
)

LABEL_SCOPE_EXEMPT: dict[str, str] = {
    **dict.fromkeys(
        (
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
            "server.knowledge.store.document_purge:_plan",
            "server.knowledge.store.document_purge:_purge_slice",
            "server.knowledge.store.document_purge:_written_since",
            "server.knowledge.store.documents:copies_under",
            "server.knowledge.store.documents:fields_under",
            "server.knowledge.store.documents:holds_protected",
            "server.knowledge.store.documents:protected_in",
            "server.knowledge.store.documents:revision_by_ingestion",
            "server.knowledge.store.documents:written_outside",
            "server.knowledge.store.restore:delete_row",
            "server.knowledge.store.restore:erased_chunks",
            "server.knowledge.store.restore:live_versions",
            "server.knowledge.store.restore:retired_by_delete",
            "server.knowledge.store.vector_copy:_from_chunks",
            "server.knowledge.store.vector_index:_copy_revision",
            "server.knowledge.store.vector_index:copy_revisions_rows",
            "server.memory.app.graph_holders:carried_by",
            "server.memory.app.restore:_key_head",
            "server.memory.app.set_chunks:_key_chunks",
            "server.memory.store.conflicts:pair_still_held",
            "server.memory.store.decision_purge:incarnations",
            "server.memory.store.decision_purge:mutations_due",
            "server.memory.store.decision_purge:record_ids",
            "server.memory.store.dedup:find_orphan_duplicates",
            "server.memory.store.history:_status_before",
            "server.memory.store.history:fetch_version_rows",
            "server.memory.store.history:revision_by_client_op",
            "server.memory.store.history:rollback_change_rows",
            "server.memory.store.learnings:rule_promoted",
            "server.memory.store.lifecycle:retire_tombstoned_dependents",
            "server.memory.store.pg_delete_checks:carry",
            "server.memory.store.pg_memory:_judge",
            "server.memory.store.pg_memory:_refuse_moved_sources",
            "server.memory.store.pg_memory:delete_pg_memory_keys",
            "server.memory.store.pg_memory:head_versions",
            "server.memory.store.pg_memory:heads_on_connection",
            "server.memory.store.pg_memory:identities_at_keys",
            "server.memory.store.pg_memory:key_heads_across_sessions",
            "server.memory.store.pg_memory:live_heads_of",
            "server.memory.store.pg_memory:live_sibling_heads",
            "server.memory.store.pg_memory:pair_still_held",
            "server.memory.store.pg_memory:redact",
            "server.memory.store.pg_memory:settled_head_versions",
            "server.memory.store.pg_records:_delete_orphan_heads_sql",
            "server.memory.store.pg_shared:copy",
            "server.memory.store.pg_shared:summary_entries",
            "server.memory.store.reads:clickhouse_head_versions",
            "server.memory.store.reads:copy_hashes",
            "server.memory.store.reads:derived_sources",
            "server.memory.store.reads:experiment_keys_of_user",
            "server.memory.store.reads:fact_ids_by_keys",
            "server.memory.store.reads:key_heads_across_sessions",
            "server.memory.store.reads:live_key_rows",
            "server.memory.store.reads:pending_heads_by_keys",
            "server.memory.store.reads:served_key_rows",
            "server.memory.store.reads:versions_above",
            "server.memory.store.records:close_writer_records",
            "server.memory.store.redaction:_key_history",
            "server.memory.store.redaction:keys_redacted",
            "server.memory.store.redaction:profile_keys_built_from",
        ),
        _WRITE,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.documents:_head_rows",
            "server.knowledge.store.documents:_read",
            "server.knowledge.store.documents:_revision_rows",
            "server.knowledge.store.documents:live_versions",
            "server.memory.store.pg_memory:heads_by_ids",
            "server.memory.store.pg_memory:live_key_heads",
            "server.memory.store.reads:_clickhouse_heads_by_ids",
        ),
        _KEYED,
    ),
    **dict.fromkeys(
        (
            "server.memory.store.inspect:view_newest",
            "server.memory.store.proposals:fetch_previews",
            "server.memory.store.reads:fetch_holds",
            "server.memory.store.reads:get_many_by_keys",
        ),
        _LOCATED,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.app.lexical_leg:_held_ranked",
            "server.knowledge.app.lexical_leg:_held_rows",
            "server.knowledge.app.lexical_leg:_holding_copies",
            "server.knowledge.app.lexical_leg:_page",
            "server.knowledge.app.lexical_leg:_prune",
            "server.knowledge.app.lexical_leg:_ranked_postings",
            "server.knowledge.app.lexical_leg:_rows",
            "server.knowledge.app.lexical_leg:group",
            "server.knowledge.app.lexical_leg:next",
            "server.knowledge.app.lexical_leg:read",
            "server.knowledge.app.lexical_leg:tie_group",
            "server.knowledge.domain.live_chunks:has_live_chunks_sql",
            "server.knowledge.domain.live_chunks:live_chunk_keys_sql",
            "server.knowledge.store.chunk_terms:_candidates",
            "server.knowledge.store.chunk_terms:group_nearest",
            "server.knowledge.store.chunk_terms:ranked",
            "server.knowledge.store.chunk_terms:seed_scores",
            "server.knowledge.store.document_drafts:_effective_open",
            "server.knowledge.store.document_drafts:open_keys_term",
            "server.knowledge.store.document_parses:_current_of_live",
            "server.knowledge.store.document_parses:_links_of_live",
            "server.knowledge.store.lexical:keys_ranked",
            "server.knowledge.store.lexical:keys_tie_group",
            "server.knowledge.store.lexical:ranked",
            "server.knowledge.store.lexical:tie_group",
            "server.knowledge.store.near_duplicates:_checked_out",
            "server.knowledge.store.past_time:other_model_ingestions",
            "server.knowledge.store.source_candidates:answered_statement",
            "server.knowledge.store.source_candidates:chunks_at",
            "server.knowledge.store.source_candidates:recent_statement",
            "server.knowledge.store.source_candidates:statement",
            "server.memory.app.for_file:_namespace_sql",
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
            "server.memory.app.retrieval.chunks:_chunk_date_sql",
            "server.memory.app.retrieval.chunks:_chunk_stage2_one_trip_sql",
            "server.memory.app.retrieval.chunks:_neighbour_parent_keys",
            "server.memory.app.retrieval.chunks:_stage_one",
            "server.memory.app.retrieval.chunks:_unserved_parent_pred",
            "server.memory.app.retrieval.fact_sql:_fact_leg_sql",
            "server.memory.app.retrieval.fact_sql:_nearest_within_sql",
            "server.memory.app.retrieval.side_legs:_pool_page",
            "server.memory.app.retrieval.side_legs:at_cut",
            "server.memory.app.retrieval.side_legs:at_keys",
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
            "server.memory.store.reads:_content_where",
            "server.memory.store.reads:_live_heads_sql",
            "server.memory.store.reads:_locate_then_preview",
            "server.memory.store.review_queue:queue_keys_sql",
        ),
        _BUILDER,
    ),
    **dict.fromkeys(
        (
            "server.identity.app.namespace_audit:version_churn",
            "server.insights.store.mentor:live_documents",
            "server.knowledge.app.bm25:_corpus",
            "server.knowledge.store.chunk_terms:_counts_sql",
            "server.knowledge.store.past_time:holds_imported",
            "server.knowledge.store.past_time:retained_from",
            "server.knowledge.store.vector_index:live_chunks",
            "server.memory.app.retrieval.key_axis:_probe_key_reuse",
            "server.memory.app.search_bm25:_read",
            "server.memory.store.curator:proposals_filed",
            "server.memory.store.embeddings:namespace_vector_rows",
            "server.memory.store.history:earliest_version_in_namespace",
            "server.memory.store.inspect:version_counts",
            "server.memory.store.reads:namespace_version",
        ),
        _STATISTICS,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.catalog:pushed_sets",
            "server.knowledge.store.catalog:repo_sets",
        ),
        _SHARED_COUNT,
    ),
    **dict.fromkeys(
        (
            "server.core.usage_counts:recount",
            "server.knowledge.app.restore_reconcile:hold_documents_behind",
            "server.knowledge.store.blobs:_held_by_clickhouse",
            "server.knowledge.store.blobs:unreferenced",
            "server.knowledge.store.chunk_terms:batch_end",
            "server.knowledge.store.chunk_terms:fill",
            "server.knowledge.store.chunk_terms:missing",
            "server.knowledge.store.document_drafts:expired",
            "server.knowledge.store.documents:document_orgs",
            "server.knowledge.store.documents:reconcile_page",
            "server.knowledge.store.documents:reconcile_rows",
            "server.knowledge.store.documents:written_since",
            "server.knowledge.store.mirrors:any_live",
            "server.knowledge.store.retired_purge:delete_chunks",
            "server.knowledge.store.retired_purge:delete_copies",
            "server.knowledge.store.retired_purge:purgeable_documents",
            "server.knowledge.store.vector_index:_counts",
            "server.knowledge.store.vector_index:batch_end",
            "server.knowledge.store.vector_index:exact_neighbours",
            "server.knowledge.store.vector_index:fill",
            "server.knowledge.store.vector_index:fill_versions",
            "server.knowledge.store.vector_index:missing",
            "server.memory.app.edge_repair:value_ended_at",
            "server.memory.domain.spelling_rollup_sql:fold_sql",
            "server.memory.store.decision_reviews:attested_without_records",
            "server.memory.store.decision_reviews:namespaces_with_attested_decisions",
            "server.memory.store.decision_sources:candidates",
            "server.memory.store.decision_sources:document_fingerprints",
            "server.memory.store.decision_sources:orphans",
            "server.memory.store.entity_repair:read",
            "server.memory.store.pg_memory:_dropped_through",
            "server.memory.store.pg_memory:_gap_journal",
            "server.memory.store.pg_memory:_parked_exists",
            "server.memory.store.pg_memory:fold_usage",
            "server.memory.store.pg_memory:head_seqs",
            "server.memory.store.pg_memory:heads_owing",
            "server.memory.store.pg_memory:key_rows_left",
            "server.memory.store.pg_memory:keys_owed_document",
            "server.memory.store.pg_memory:sweep_erasure_evidence",
            "server.memory.store.redaction:redacted_since",
            "server.memory.store.restore_backlog:republish",
            "server.memory.store.term_freq:rebuild",
            "server.memory.store.webhooks:keys_with_history",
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
            "server.knowledge.store.sources:assigned_stored",
            "server.knowledge.store.sources:assigned_stored_at",
            "server.knowledge.store.sources:container_counts",
            "server.knowledge.store.sources:copies_at",
            "server.knowledge.store.sources:copies_named",
            "server.knowledge.store.sources:count_assigned_copies",
            "server.knowledge.store.sources:count_documents",
            "server.knowledge.store.sources:document_at",
            "server.knowledge.store.sources:page_addresses",
            "server.knowledge.store.sources:revalidation_page",
            "server.knowledge.store.sources:source_documents",
            "server.knowledge.store.sources:sync_copies",
            "server.knowledge.store.sources:written_by_others",
            "server.knowledge.store.store_check:stored_transcripts",
            "server.knowledge.store.store_check:transcripts_at",
        ),
        _SOURCE,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.source_access:count_named",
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
            "server.knowledge.domain.legal_holds:originals_sql",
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
            "server.knowledge.store.documents:held_addresses_sql",
            "server.knowledge.store.documents:tags_of",
        ),
        _WITHHOLD,
    ),
    **dict.fromkeys(
        (
            "server.core.pg_profile:_require_authority",
            "server.core.schema.prechecks:no_ordinary_access_lists",
            "server.knowledge.domain.chunk_terms:view_select_sql",
            "server.observability.integrity_census:graph_sql",
        ),
        _SCHEMA,
    ),
    **dict.fromkeys(
        (
            "server.knowledge.store.documents:live_addresses",
            "server.memory.store.pg_memory:held_in",
            "server.memory.store.redaction:_kept_key_history",
            "server.memory.store.redaction:keep_history_redaction",
            "server.memory.store.redaction:keep_history_row",
            "server.memory.store.redaction:profile_versions_built_from",
        ),
        _OPERATOR,
    ),
    **dict.fromkeys(
        (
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
        ),
        _PERSON_ERASURE,
    ),
    **dict.fromkeys(
        (
            "server.memory.store.history:_delivered_target",
            "server.memory.store.history:_delivered_traces",
            "server.memory.store.redaction:_live_texts",
            "server.memory.store.redaction:key_derivative_scrubs",
            "server.memory.store.redaction:kind_record_scrubs",
            "server.memory.store.redaction:kind_records",
            "server.memory.store.redaction:run_scrubs",
            "server.memory.store.redaction:scrub_shared_copies",
            "server.memory.store.redaction:set_chunk_count",
        ),
        _REDACTION,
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
            "server.memory.store.reads:high_keys",
            "server.memory.store.reads:high_memory_ids",
        ),
        _GUARD,
    ),
    **dict.fromkeys(
        (
            "server.core.ch:probe_reader_user",
            "server.core.pg_profile:_ch_holds_memory",
            "server.identity.app.namespace_audit:_value_check",
            "server.identity.app.namespace_audit:coordination_as_memory",
            "server.identity.app.namespace_audit:exact_key_store",
            "server.identity.app.namespace_audit:hand_rolled_index_rows",
            "server.identity.app.namespace_audit:index_backlog",
            "server.identity.app.namespace_audit:summary_embeddings",
            "server.identity.app.namespace_audit:summary_ledger",
            "server.identity.app.namespace_audit:summary_live",
            "server.identity.app.namespace_audit:unembedded_rows",
            "server.identity.app.namespace_catalog:_scans",
            "server.identity.app.namespace_summary:_types",
            "server.identity.app.namespace_validate:_validate",
            "server.identity.app.namespace_validate:meaning",
            "server.identity.store.namespace_census:bench_gc_candidates",
            "server.identity.store.namespace_census:unregistered_live",
            "server.identity.store.namespace_tune:_held_value",
            "server.identity.store.namespace_tune:extraction_writers",
            "server.identity.store.namespace_tune:key_prefixes",
            "server.identity.store.namespace_tune:plain_tags",
            "server.identity.store.namespace_tune:row_identities",
            "server.identity.store.namespace_tune:tag_spellings",
            "server.identity.store.namespace_tune:tagged_in_other_categories",
            "server.identity.store.namespace_tune:tagged_rows",
            "server.identity.store.namespace_tune:writing_agents",
            "server.identity.store.namespace_tune:written_by_extraction",
            "server.identity.store.skills:acts_of",
            "server.identity.store.skills:body",
            "server.identity.store.skills:contents",
            "server.identity.store.skills:first_acts",
            "server.identity.store.skills:last_acts_but",
            "server.identity.store.skills:namespace_acts",
            "server.identity.store.skills:origins",
            "server.identity.store.skills:skill_acts",
            "server.identity.store.skills:usage_acts",
            "server.insights.store.mentor:active_records",
            "server.insights.store.mentor:credited_keys",
            "server.insights.store.mentor:indexed_writes",
            "server.insights.store.mentor:live_value_chars",
            "server.insights.store.mentor:namespace_rows",
            "server.insights.store.mentor:prefix_is_live",
            "server.insights.store.mentor:reported_keys",
            "server.insights.store.mentor:row_shapes",
            "server.insights.store.ops:embedding_stub_count",
            "server.insights.store.provider_staging:session_chunks",
            "server.knowledge.app.conversation_search:vector_search",
            "server.knowledge.app.state_restore:_remove_released",
            "server.knowledge.app.state_restore:_tombstone_namespace",
            "server.knowledge.app.state_restore:_tombstone_turns",
            "server.knowledge.app.state_restore:_undo_lost_compactions",
            "server.knowledge.app.state_retention:_visit",
            "server.knowledge.store.conversation_batches:_batch_where",
            "server.knowledge.store.conversation_batches:_left_titled_or_pending_sql",
            "server.knowledge.store.conversation_batches:_live",
            "server.knowledge.store.conversation_batches:_page_sql",
            "server.knowledge.store.conversation_batches:_size_sql",
            "server.knowledge.store.conversation_batches:left_titled_threads",
            "server.knowledge.store.conversations:_embedding_versions",
            "server.knowledge.store.conversations:_peer_turns",
            "server.knowledge.store.conversations:_recent_live_threads",
            "server.knowledge.store.conversations:_recent_unstamped_threads",
            "server.knowledge.store.conversations:_reconcile_sql",
            "server.knowledge.store.conversations:_unheld_embeddings",
            "server.knowledge.store.conversations:count_thread_msgs",
            "server.knowledge.store.conversations:embedding_state",
            "server.knowledge.store.conversations:list_saved_messages",
            "server.knowledge.store.conversations:live_messages",
            "server.knowledge.store.conversations:live_threads",
            "server.knowledge.store.conversations:live_turns",
            "server.knowledge.store.conversations:message_exists",
            "server.knowledge.store.conversations:message_state",
            "server.knowledge.store.conversations:opening_turns",
            "server.knowledge.store.conversations:recent_threads",
            "server.knowledge.store.conversations:removed_msg_ids",
            "server.knowledge.store.conversations:saved_message_ids",
            "server.knowledge.store.conversations:saved_page",
            "server.knowledge.store.conversations:saved_row_count",
            "server.knowledge.store.conversations:titler_candidates",
            "server.knowledge.store.conversations:tombstone_embedding_if_message_gone",
            "server.knowledge.store.conversations:unsave_message",
            "server.knowledge.store.conversations:untitle_emptied_threads",
            "server.knowledge.store.pg_conversation_states:tombstoned",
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
            "server.knowledge.store.reports:completed_taking",
            "server.knowledge.store.reports:copies_at",
            "server.knowledge.store.reports:fold_by_target",
            "server.knowledge.store.reports:item_report_refs",
            "server.knowledge.store.reports:latest",
            "server.knowledge.store.reports:latest_in",
            "server.knowledge.store.reports:latest_many",
            "server.knowledge.store.reports:list_reports",
            "server.knowledge.store.reports:open_counts",
            "server.knowledge.store.reports:open_missing",
            "server.knowledge.store.reports:open_on_memory_claims",
            "server.knowledge.store.reports:open_on_targets",
            "server.knowledge.store.reports:reporters",
            "server.knowledge.store.reports:taken_by_document",
            "server.knowledge.store.reports:taken_by_erasure",
            "server.knowledge.store.session_lexical:_conversation_turns",
            "server.knowledge.store.session_lexical:_rank",
            "server.knowledge.store.session_lexical:session_source",
            "server.knowledge.store.session_lexical:session_writers",
            "server.knowledge.store.session_lexical:sessions_with_conversations",
            "server.knowledge.store.thread_turns:has_live_turn",
            "server.knowledge.store.thread_turns:live_threads",
            "server.knowledge.store.thread_turns:opening_turns",
            "server.memory.app.activity_trivia_cleanup:find",
            "server.memory.app.activity_trivia_cleanup:find_junk",
            "server.memory.app.blacklist_sweep:sweep_pattern",
            "server.memory.app.conflicts_ops:handle_conflicts_propose_revision",
            "server.memory.app.consolidate:candidates",
            "server.memory.app.deep_evidence:_links_sql",
            "server.memory.app.edge_links:_restore_kept_links",
            "server.memory.app.edge_links:_rows_still_high",
            "server.memory.app.edge_repair:close_overtaken_values",
            "server.memory.app.evidence_transfer:handle_memory_export_evidence",
            "server.memory.app.extract.evidence:_written_links",
            "server.memory.app.graph_holders:_unlinked_holders",
            "server.memory.app.graph_holders:edge_holders",
            "server.memory.app.graph_holders:versions_held",
            "server.memory.app.key_supersession:keys_held_elsewhere",
            "server.memory.app.key_supersession:live_rows",
            "server.memory.app.observe:handle_observe_crystallize",
            "server.memory.app.ops:handle_memory_outcome_run",
            "server.memory.app.period_digest:_skipped_period_keys",
            "server.memory.app.period_digest:_source_memories",
            "server.memory.app.pipeline:_existing_keys_named",
            "server.memory.app.procedure:_load_key_embeddings",
            "server.memory.app.procedure_plane_health:procedure_plane",
            "server.memory.app.profile_search:reembed_after_write",
            "server.memory.app.projection_failures:_retry_belief_sources",
            "server.memory.app.projection_failures:_retry_memory_chunk_sources",
            "server.memory.app.projections:_retire_memories_behind_repairs",
            "server.memory.app.projections:held_pairs_ctes",
            "server.memory.app.records:_carry_folded_fields",
            "server.memory.app.records:_heads_by_ids",
            "server.memory.app.records:_records_by_ids",
            "server.memory.app.reembed:_database_memory_page_sql",
            "server.memory.app.restore:_restore_embedding_mirror",
            "server.memory.app.restore:_undelete_left_unmirrored",
            "server.memory.app.retrieval.side_legs:_search_memory_records",
            "server.memory.app.run_retention:load_run_rows",
            "server.memory.app.runs_manifest:fetch_manifest_rows",
            "server.memory.app.scratchpad:_select",
            "server.memory.app.sensitivity_sweep:high_with_embedding_count",
            "server.memory.app.session_outcomes:distil_contrasts",
            "server.memory.app.snapshot_rows:read_namespace",
            "server.memory.app.trajectory_notes:supersede_session_procedures",
            "server.memory.app.working_memory:_render_rows",
            "server.memory.app.working_memory:_top_row",
            "server.memory.store.capacity:_pg_live_heads",
            "server.memory.store.capacity:live_heads",
            "server.memory.store.capacity:vector_rows",
            "server.memory.store.code_links:_drop_unlinkable",
            "server.memory.store.code_links:_heads",
            "server.memory.store.code_links:backfill_page",
            "server.memory.store.code_links:heads_by_identity",
            "server.memory.store.code_links:linkable_of_namespace",
            "server.memory.store.code_links:memory_heads",
            "server.memory.store.code_links:path_hint_heads",
            "server.memory.store.code_links:rescan_page",
            "server.memory.store.code_links:served_heads",
            "server.memory.store.code_links:stale_of_served",
            "server.memory.store.copy_rules:candidates",
            "server.memory.store.copy_rules:copies",
            "server.memory.store.curator:chosen_rows",
            "server.memory.store.curator:cited_evidence",
            "server.memory.store.curator:citing_rows",
            "server.memory.store.curator:opinion_texts",
            "server.memory.store.curator:pinned_rows",
            "server.memory.store.curator:proposal_queue",
            "server.memory.store.curator:rows_by_identity",
            "server.memory.store.curator:rows_by_key",
            "server.memory.store.curator:rows_tagged",
            "server.memory.store.curator:shown_chars",
            "server.memory.store.curator:unpinned_ids",
            "server.memory.store.decision_people:tagged",
            "server.memory.store.decision_purge:delete_embeddings",
            "server.memory.store.decision_purge:delete_heads",
            "server.memory.store.decision_purge:identities_at",
            "server.memory.store.decision_purge:links_without_rows",
            "server.memory.store.decision_purge:names_held",
            "server.memory.store.decision_purge:shared_keys",
            "server.memory.store.decision_reviews:corrected_in_review",
            "server.memory.store.decision_sources:content_authors",
            "server.memory.store.decision_sources:extractor_namespaces",
            "server.memory.store.decision_sources:kept_edges",
            "server.memory.store.decision_sources:last_versions",
            "server.memory.store.decision_sources:source_decisions",
            "server.memory.store.decision_sources:unbacked_keys",
            "server.memory.store.definition_claims:definition_claims",
            "server.memory.store.definition_claims:definition_heads",
            "server.memory.store.embeddings:_head_columns",
            "server.memory.store.embeddings:_live_rows_for_keys",
            "server.memory.store.embeddings:_live_vector_rows",
            "server.memory.store.embeddings:divergent_namespaces",
            "server.memory.store.embeddings:embedding_mirror_for_keys",
            "server.memory.store.embeddings:holds_user_rows",
            "server.memory.store.embeddings:live_embedding_rows_for_key",
            "server.memory.store.embeddings:live_shared_embedding_rows_for_key",
            "server.memory.store.embeddings:status_divergence_sql",
            "server.memory.store.embeddings:vector_models",
            "server.memory.store.entities:_mirror_rows_for_keys",
            "server.memory.store.entities:find_unentitied_keys",
            "server.memory.store.entities:heal_divergent_entities",
            "server.memory.store.entities:held_entity_spellings",
            "server.memory.store.entities:read_unentitied_rows",
            "server.memory.store.entities:row_entities",
            "server.memory.store.entity_identity:pair_residue_heads",
            "server.memory.store.entity_identity:taxonomy_versions",
            "server.memory.store.entity_repair:residue_heads",
            "server.memory.store.entity_repair:residue_keys",
            "server.memory.store.entity_type_rows:entity_types",
            "server.memory.store.event_refs:first_written",
            "server.memory.store.event_refs:first_written_in",
            "server.memory.store.graph_relink:retired_page",
            "server.memory.store.graph_support:_backed_sql",
            "server.memory.store.graph_support:support_sql",
            "server.memory.store.instructions:_drop_refs_of_erased",
            "server.memory.store.instructions:locate_repo_keys",
            "server.memory.store.integrity:dim0_with_vector_rows",
            "server.memory.store.integrity:drift_sample",
            "server.memory.store.integrity:integrity_counts_sql",
            "server.memory.store.key_slices:agent_key_at",
            "server.memory.store.key_slices:agent_keys_through_sql",
            "server.memory.store.key_slices:next_memory_org",
            "server.memory.store.key_slices:slice_end_sql",
            "server.memory.store.lifecycle:_clear_clickhouse_scope",
            "server.memory.store.lifecycle:_head_versions",
            "server.memory.store.lifecycle:_tombstone_ch_heads",
            "server.memory.store.lifecycle:_unlocked_parts",
            "server.memory.store.lifecycle:consolidated_dependents_of",
            "server.memory.store.lifecycle:live_source_keys",
            "server.memory.store.lifecycle:reject_by_identity",
            "server.memory.store.past_time:_bounds",
            "server.memory.store.past_time:_change_details",
            "server.memory.store.past_time:_changes",
            "server.memory.store.past_time:_span_end",
            "server.memory.store.past_time:before_retained_history",
            "server.memory.store.past_time:bounds_and_heads",
            "server.memory.store.past_time:fenced_and",
            "server.memory.store.past_time:heads_behind",
            "server.memory.store.past_time:holders_at",
            "server.memory.store.past_time:key_of_id",
            "server.memory.store.past_time:ladder",
            "server.memory.store.past_time:namespaces_of_id",
            "server.memory.store.past_time:scope_reduction",
            "server.memory.store.past_time_search:as_of_set",
            "server.memory.store.past_time_search:words_leg",
            "server.memory.store.pg_memory:consolidated_heads",
            "server.memory.store.pg_memory:guidance_heads",
            "server.memory.store.pg_memory:head_sensitivities",
            "server.memory.store.pg_memory:head_versions_at_keys",
            "server.memory.store.pg_memory:heads_at_values",
            "server.memory.store.pg_memory:heads_by_keys",
            "server.memory.store.pg_memory:heads_holding_ids",
            "server.memory.store.pg_memory:heads_holding_ids_in",
            "server.memory.store.pg_memory:high_entities_by_ids",
            "server.memory.store.pg_memory:link_page",
            "server.memory.store.pg_memory:linkable_ids",
            "server.memory.store.pg_memory:live_heads_in",
            "server.memory.store.pg_memory:live_keys",
            "server.memory.store.pg_memory:newest_live_ids",
            "server.memory.store.pg_memory:parked_heads",
            "server.memory.store.pg_publish:held_document_keys",
            "server.memory.store.pg_records:kind_heads",
            "server.memory.store.pg_records:live_writer_head",
            "server.memory.store.pg_shared:live_vectors",
            "server.memory.store.pg_shared:newest_vectors",
            "server.memory.store.pg_working_memory:_newest",
            "server.memory.store.pg_working_memory:blocks",
            "server.memory.store.pg_working_memory:get",
            "server.memory.store.pg_working_memory:write",
            "server.memory.store.profile_sources:profile_head_hold",
            "server.memory.store.profile_sources:profile_row",
            "server.memory.store.profile_sources:sources_digest",
            "server.memory.store.profile_sources:user_facts",
            "server.memory.store.profile_sources:users_behind",
            "server.memory.store.proposals:capture_queue",
            "server.memory.store.proposals:rejected_by",
            "server.memory.store.proposals:text_floors",
            "server.memory.store.reads:_head_columns",
            "server.memory.store.reads:_session_writers",
            "server.memory.store.reads:memory_rows_by_identity_keys",
            "server.memory.store.reads:rows_at_keys",
            "server.memory.store.record_query:_build_record_query",
            "server.memory.store.record_query:_build_record_query_at",
            "server.memory.store.record_query:active_record_tally",
            "server.memory.store.record_query:record_field_states",
            "server.memory.store.record_query:record_heads",
            "server.memory.store.record_query:record_history_start",
            "server.memory.store.record_query:shared_record_count",
            "server.memory.store.record_rewrites:delete_below",
            "server.memory.store.record_rewrites:restamp",
            "server.memory.store.record_rewrites:stored",
            "server.memory.store.records:_active_record_row",
            "server.memory.store.records:_close_kind_records",
            "server.memory.store.records:_live_writer_record",
            "server.memory.store.records:_run_records",
            "server.memory.store.records:active_decision_records",
            "server.memory.store.records:active_kind_records",
            "server.memory.store.records:assessed_fields",
            "server.memory.store.records:decision_record_history",
            "server.memory.store.records:decision_record_versions",
            "server.memory.store.records:decision_rows_in_scope",
            "server.memory.store.records:first_versions",
            "server.memory.store.records:key_row_facts",
            "server.memory.store.records:kind_record_history",
            "server.memory.store.records:live_writer_record",
            "server.memory.store.records:namespaces_holding",
            "server.memory.store.records:supersede_active_record",
            "server.memory.store.records:tombstone_kind_records",
            "server.memory.store.records:writer_versions",
            "server.memory.store.records_copy:copy_fields_page",
            "server.memory.store.records_copy:copy_heads_page",
            "server.memory.store.records_copy:projection_keys_since",
            "server.memory.store.records_copy:projection_of_keys",
            "server.memory.store.redaction:key_versions",
            "server.memory.store.refusals:_delete_old_vector",
            "server.memory.store.restore_backlog:_documents",
            "server.memory.store.restore_backlog:_retire",
            "server.memory.store.restore_backlog:_slot_documents",
            "server.memory.store.scope_ended:own_scoped_rows",
            "server.memory.store.scope_ended:scoped_lines",
            "server.memory.store.sensitivity_sweep_sql:keys_sql",
            "server.memory.store.sensitivity_sweep_sql:scan_sql",
            "server.memory.store.served:served_by_agent",
            "server.memory.store.session_briefs:_branch_join",
            "server.memory.store.session_briefs:_listing_sql",
            "server.memory.store.session_briefs:branch_rows",
            "server.memory.store.session_briefs:by_revision",
            "server.memory.store.session_briefs:current",
            "server.memory.store.session_briefs:revision_count",
            "server.memory.store.session_briefs:sections_for",
            "server.memory.store.shared:newest_shared_vector_version",
            "server.memory.store.sql:final_sql",
            "server.memory.store.sql:heads_sql",
            "server.memory.store.sweeps:_confirmed_stubs",
            "server.memory.store.sweeps:_orphan_heads",
            "server.memory.store.sweeps:_stub_rows",
            "server.memory.store.sweeps:find_embedding_stubs",
            "server.memory.store.sweeps:find_expired_candidates",
            "server.memory.store.sweeps:find_memories_to_reindex",
            "server.memory.store.sweeps:find_memories_without_embedding_rows",
            "server.memory.store.sweeps:find_orphans_in_slice",
            "server.memory.store.sweeps:memory_mirror_rows_for_keys",
            "server.memory.store.upstream_reads:_changed_sql",
            "server.memory.store.upstream_reads:decision_changes_since",
            "server.memory.store.upstream_reads:decision_lapses_since",
            "server.memory.store.upstream_reads:holds_state_rows",
            "server.memory.store.upstream_reads:keys_of_ids",
            "server.memory.store.upstream_reads:ladder_versions",
            "server.memory.store.upstream_reads:version_states",
            "server.memory.store.usage:newest_key_ids",
            "server.memory.store.vector_index:batch_end",
            "server.observability.integrity_census:_next_org",
            "server.observability.integrity_census:slice_sql",
            "server.tasks.store.runs:live_memories_by_key",
            "server.tasks.store.runs:observation_count",
            "server.tasks.store.runs:written_keys",
        ),
        _PLAIN,
    ),
    # The copy fill and the `ivf` build: they copy, move, count and sample a namespace's
    # rows whatever a reader may see, and the recall check scores the build, serving no
    # caller.
    **dict.fromkeys(
        (
            "server.knowledge.store.vector_copy:chunk_rows",
            "server.knowledge.store.vector_copy:cluster_sizes",
            "server.knowledge.store.vector_copy:delete_rewritten",
            "server.knowledge.store.vector_copy:exact_copy_neighbours",
            "server.knowledge.store.vector_copy:fill_copy",
            "server.knowledge.store.vector_copy:fill_rows",
            "server.knowledge.store.vector_copy:fill_uris",
            "server.knowledge.store.vector_copy:missing_copy",
            "server.knowledge.store.vector_copy:recall_sample",
            "server.knowledge.store.vector_copy:recall_vectors",
            "server.knowledge.store.vector_copy:rewrite_rows",
            "server.knowledge.store.vector_copy:rewritten_keys",
            "server.knowledge.store.vector_copy:sample_clusters",
            "server.knowledge.store.vector_copy:sample_vectors",
        ),
        _UPKEEP,
    ),
}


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


# The tables every read of which takes the condition: no read of them alone keeps the plain
# filter.
CONVERTED_TABLES = frozenset({"documents", "chunks"})


def test_a_plain_filter_is_kept_only_for_a_table_not_yet_converted(
    server: dict[str, Module],
) -> None:
    """Fails when a read listed as keeping the plain filter reads documents or chunks
    alone: such a read takes the condition, or names the reason it reads every row."""
    plain = {key for key, reason in LABEL_SCOPE_EXEMPT.items() if reason == _PLAIN}
    converted = sorted(
        fn.key for _, fn in _reads(server) if fn.key in plain and fn.tables <= CONVERTED_TABLES
    )
    assert converted == []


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


async def converted_keeping_its_term(ch, org, ns):
    params = {"org": org, "ns": ns}
    names = await label_scope.where(params, org=org, targets=[ns])
    return await ch.query_all(
        "SELECT 1 FROM loom.documents FINAL WHERE org = {org:String} "
        f"AND namespace = {{ns:String}} AND {names}",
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
"""


def test_the_check_tells_an_unguarded_read_from_a_converted_one() -> None:
    """Fails when the check passes a read of a labelled table that takes no condition
    (named directly, through a constant, or through a statement builder it hands the
    plain namespace term), filters by the names alone (`key_sql` over a computed
    `scope`), or calls a parameter named as a guarded nested function or method; or a
    converted read that keeps its own namespace term; or fails one that takes the
    condition itself, through a condition builder, a labelled org scope or a nested
    function, or hands it to a statement builder."""
    module = label_reads.parse("server.fixture", "server/fixture.py", _FIXTURE)
    index = label_reads.analyse([module], {"server.fixture:_statement"})
    reads = {fn.name: fn for fn in index["server.fixture"].functions if fn.tables}
    assert set(reads) == {
        "unguarded",
        "through_constant",
        "converted",
        "names_alone",
        "converted_keeping_its_term",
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
        "names_alone",
        "org_wide_unlabelled",
        "_statement",
        "plain_into_statement_builder",
        "calls_its_parameter",
    }
    kept = {name for name, fn in reads.items() if fn.guarded and label_reads.own_term(fn, module)}
    assert kept == {"converted_keeping_its_term"}

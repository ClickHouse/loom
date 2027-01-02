"""Every table of a cell's two stores, classed for `loom cell move`: how the move treats
an org X's rows there and how it finds them. docs/architecture/cells.md, "Precopy", says
what a move does in each class and why. `tests/unit/test_cell_move_inventory.py` holds the
lists to the Postgres migrations and to `schemas/schema.sql`, so a new table fails until
it is classed here.

A table's `rule` names how its copy differs from a plain one: `staged`, a view's source or
target, moves into place by partition so the target's views do not fire again. The other
rules are not carried by this build, so `plan` and `precopy` refuse an org with rows
there, naming the table.

Removal (`loom cell move remove`) empties the source of X's rows in every table of a
copied class, refresh targets included, whose appending refreshes fold only newer source
rows and so never remove X's, in the `drained`, `coord` and `cache` tables, which no
reader of X there is served, and in a graph build's staging tables (`REMOVED_STAGING`),
which no build of X clears there again, and deletes X's decision move stamps from the
control state of both stores (`STAMPS`); the source keeps `kept`, `cell`, `scim` and
`registry` tables and ClickHouse's erasure ledgers (`KEPT_AT_SOURCE`) to their own expiry.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

# Copied at some pass of a move.
COPIED = frozenset({"fenced", "revocation", "window", "predicate", "unfenced", "mv", "refresh"})
# Copied by a precopy pass.
PRECOPIED = frozenset({"fenced", "revocation", "unfenced", "mv", "refresh"})
NEVER = frozenset(
    {
        "drained",
        "kept",
        "scim",
        "coord",
        "cache",
        "cell",
        "move",
        "rebuilt",
        "registry",
        "derived",
        "empty",
        "refused",
        "attached",
    }
)
CLASSES = COPIED | NEVER
# The rules a table's copy follows (`Table.rule`).
STAGED = "staged"
MIRROR = "mirror"
RULES = ("reseal", "objects", "journal", "refresh", MIRROR, STAGED)
# The rules this build copies by.
BUILT = frozenset({"", STAGED})
# How a table with an `org` column finds X's rows.
BY_ORG = "org"


@dataclass(frozen=True)
class Table:
    """How a move treats one table: its class, how X's rows are found (`BY_ORG`, else
    a sentence naming the finder), a rule this build does not carry yet, and for a
    Postgres table that a foreign key cascades from, its parent, whose unit carries it."""

    klass: str
    finder: str = BY_ORG
    rule: str = ""
    parent: str = ""


def _all(klass: str, names: str, **kw: str) -> dict[str, Table]:
    return {n: Table(klass, **kw) for n in names.split()}


_CELL = "the cell's own state: no org's rows"
_GLOBAL = "a key the whole cell shares: no org's rows"
# The control state's keys that name an org, its decision moves' stamps
# (`decision_moves._keep_stamps`), which removal deletes at the source
# (`cell_move_remove.delete_stamps`); no other feature's key names one.
STAMPS = "the keys of X's decision move stamps, under `decision_move_stamp:<X>/`"

# ---- Postgres ----------------------------------------------------------------------------

_PG_FENCED = (
    "chunk_vector_state",
    "code_coverage_watches",
    "collections",
    "conflict_allowlist",
    "conversation_marks",
    "conversation_states",
    "conversation_threads",
    "corrections",
    "cursor_entries",
    "cursors",
    "document_uploaders",
    "erased_documents",
    "erased_memories",
    "graph_writes",
    "jobs",
    "knowledge_datasets",
    "knowledge_heads",
    "knowledge_jobs",
    "knowledge_mirrors",
    "knowledge_published",
    "knowledge_reports",
    "knowledge_schema_checks",
    "knowledge_source_exclusions",
    "knowledge_source_retirements",
    "label_item_sets",
    "label_removals",
    "label_sets",
    "learning_candidates",
    "learning_supporters",
    "legal_holds",
    "memory_current",
    "memory_journal_floor",
    "memory_redactions",
    "memory_refusals",
    "memory_usage_counters",
    "namespace_calibration",
    "namespace_invites",
    "namespace_types",
    "namespaces",
    "org_admins",
    "org_model_calls",
    "org_retention",
    "org_scim_tokens",
    "org_usage_counts",
    "person_aliases",
    "publication_requests",
    "record_schemas",
    "records",
    "run_read_items",
    "run_reads",
    "scim_users",
    "shared_current",
    "sql_access",
    "sso_links",
    "suite_drafts",
    "suite_result_sets",
    "suite_revisions",
    "suite_sends",
    "tasks",
    "working_memory",
)

POSTGRES: Mapping[str, Table] = {
    **{n: Table("fenced") for n in _PG_FENCED},
    # Each child travels in its parent's unit: a delete of the parent at the target takes it
    # with it.
    **{
        n: Table("fenced", parent="jobs")
        for n in ("job_headers", "job_memories", "job_part_hashes", "job_users")
    },
    "record_fields": Table("fenced", parent="records"),
    "shared_sources": Table("fenced", parent="shared_current"),
    # Values sealed under the cell's root, which the target opens only once re-sealed.
    **_all(
        "fenced",
        "code_repos knowledge_sources knowledge_source_push org_embedding_endpoints",
        rule="reseal",
    ),
    **_all("fenced", "content_keys content_key_retirements", rule="reseal"),
    "content_key_wraps": Table("fenced", rule="reseal", parent="content_key_retirements"),
    # Rows naming objects in the cell's bucket, whose locations the copy rewrites. An
    # expired context offload head may name an object already deleted, so the copy takes
    # only the objects of unexpired heads.
    **_all("fenced", "document_catalog context_offloads knowledge_uploads", rule="objects"),
    # Partitioned by hour: the target must hold each hour's partition first.
    "memory_journal": Table("fenced", rule="journal"),
    **_all("revocation", "service_accounts machine_identities namespace_grants"),
    "principal_groups": Table("revocation"),
    "principal_group_members": Table("revocation", parent="principal_groups"),
    **_all("window", "idempotency idempotency_fences answer_keys erasure_ledger"),
    **{
        n: Table("window", parent="erasure_ledger")
        for n in ("speaker_erasure_items", "erased_messages")
    },
    "revoked_tokens": Table("predicate", finder="the keys of X's subjects and X's own keys"),
    **_all("drained", "memory_deliveries knowledge_deliveries audit_outbox memory_vector_stage"),
    **_all("drained", "summary_deliveries content_deliveries task_outbox"),
    **_all("kept", "governance_outbox cache_generations"),
    **_all("coord", "budget_warning_claims graph_inflight memory_unconfirmed org_scan_slots"),
    **_all("coord", "run_claims upstream_budgets"),
    "leases": Table("coord", finder=_GLOBAL),
    "scope_generations": Table("cache"),
    **_all("cell", "tenancy oauth_state org_deletions code_repos_changes"),
    **_all(
        "cell",
        "absorb_copies audit_keys auth_attempt_slots auth_attempts authority cell_first "
        "cell_heartbeats cell_probe cell_readers cell_self content_key_rewrites content_seal "
        "embedder_calibration governance_journal governance_journal_head "
        "governance_journal_keys instances knowledge_mirror_latch mode_step_passes "
        "oauth_signin_state offloads_backfill org_registry_state org_sync_state "
        "provider_configuration revocation_seq runtime_overrides saved_states_backfill "
        "signing_keys suites_backfill tenancy_mode threads_backfill",
        finder=_CELL,
    ),
    "control_state": Table("coord", finder=STAMPS),
    "cell_move_units": Table("move"),
    **_all("move", "cell_move_dirty cell_move_claimed cell_move_objects", finder="the move's id"),
    "orgs": Table("registry"),
    "task_counts": Table("derived"),
    "mirror_deliveries": Table("empty"),
    "authority_mover_scopes": Table("empty"),
    "authority_mover_copy": Table("empty", finder="the authority copy's id: no org's rows"),
    **_all(
        "refused",
        "mcp_worker_accounts mcp_worker_approvals mcp_worker_enrollment_challenges "
        "mcp_worker_source_readers org_oidc_connections org_token_issuers",
    ),
    # The org's content directory rows, its namespace moves between shards, which a restore
    # of a shard reads, its shard and hold keys, its shards' restores and its mirrored
    # sources' permission feeds. The directory, the moves and the restores name shards by
    # id, which C2 holds under the same ids (`cell_move_content.blockers`).
    **_all(
        "fenced",
        "content_hold_keys content_hold_source_keys content_moves content_namespaces "
        "content_orgs content_restores content_source_keys content_speaker_keys "
        "permission_feeds",
    ),
    # The org's dedicated shards and their warehouses, which the operator registers at C2
    # before `plan` and removal takes from C1 (`cell_move_content`).
    "content_shards": Table("attached"),
    "content_warehouses": Table(
        "attached", finder="the warehouses X's dedicated content_shards rows name"
    ),
}

# ---- ClickHouse --------------------------------------------------------------------------

_CH_FENCED = (
    "agent_runs",
    "analysis_canary",
    "answer_feedback",
    "blacklist",
    "categories",
    "chunk_ivf",
    "chunk_supersessions",
    "chunk_vector_state",
    "chunk_vectors",
    "chunk_vectors_2",
    "chunk_vectors_3",
    "chunk_vectors_4",
    "citation_credits",
    "code_answers",
    "code_backport_gaps",
    "code_call_sites_unresolved",
    "code_caller_guards",
    "code_chunks_prefix",
    "code_context_packs",
    "code_contract_facets",
    "code_coverage_files",
    "code_coverage_watches",
    "code_edges",
    "code_files",
    "code_gh_items",
    "code_hnsw",
    "code_hook_events",
    "code_index_state",
    "code_ingest_refusals",
    "code_paths_batches",
    "code_paths_parts",
    "code_pr_decision_reads",
    "code_pr_history",
    "code_pr_reviews",
    "code_registrations",
    "code_repair_done",
    "code_repo_audience",
    "code_repo_groups",
    "code_review_briefs",
    "code_run_links",
    "code_scip_batches",
    "code_scip_parts",
    "code_summaries",
    "code_symbol_stats",
    "code_test_facets",
    "code_test_map",
    "code_unit_risk",
    "code_unit_signal",
    "code_vector_state",
    "collections",
    "compliance_exports",
    "conflict_allowlist",
    "content_screen_terms",
    "conversation_embeddings",
    "conversation_states",
    "conversation_threads",
    "conversations_hnsw",
    "conversations_vector_state",
    "corrections",
    "dataset_rows",
    "datasets",
    "decision_mining",
    "decision_mining_spend",
    "decision_proposals",
    "decision_rederivations",
    "decision_reviews",
    "decision_sources",
    "decision_strata",
    "delegation_consents",
    "delete_version_checks",
    "discussion_turns",
    "document_anchors",
    "document_drafts",
    "document_mark_events",
    "document_marks",
    "document_open_marks",
    "document_parses",
    "document_removals",
    "document_rules",
    "entities_hnsw",
    "entities_vector_state",
    "entity_canonical_map",
    "entity_communities",
    "entity_decisions",
    "entity_edge_rows",
    "entity_name_keys",
    "entity_pairs",
    "entity_records",
    "entity_summaries",
    "entity_triple_memories",
    "entity_triple_rows",
    "entity_triples",
    "entity_type_rows",
    "entity_vectors",
    "erasure_hold_waits",
    "events",
    "extraction_policies",
    "item_derivations",
    "knowledge_catalog_index",
    "knowledge_composites",
    "knowledge_gaps",
    "knowledge_group_members",
    "knowledge_held_items",
    "knowledge_ingest_cancels",
    "knowledge_ingestions",
    "knowledge_mirrors",
    "knowledge_presenter_listing",
    "knowledge_presenter_sets",
    "knowledge_reports",
    "knowledge_schema_checks",
    "knowledge_source_archive_imports",
    "knowledge_source_cards",
    "knowledge_source_changes",
    "knowledge_source_controls",
    "knowledge_source_kept_items",
    "knowledge_source_listings",
    "knowledge_source_passes",
    "knowledge_source_presenters",
    "knowledge_source_push",
    "knowledge_source_rules",
    "knowledge_source_stats",
    "knowledge_source_unread",
    "knowledge_sources",
    "knowledge_suite_drafts",
    "knowledge_suite_results",
    "knowledge_suites",
    "label_item_sets",
    "label_items_gone",
    "label_removals",
    "label_sets",
    "learnings_queue",
    "learnings_supporters",
    "legal_holds",
    "link_audit_labels",
    "link_target_checks",
    "live_handles",
    "live_sources",
    "live_specs",
    "machine_identities",
    "memory_ask_precedents",
    "memory_belief_sources",
    "memory_categories",
    "memory_change_requests",
    "memory_chunk_ivf",
    "memory_chunk_vectors",
    "memory_chunks",
    "memory_code_links",
    "memory_copy_rule_runs",
    "memory_copy_rules",
    "memory_embeddings",
    "memory_event_refs",
    "memory_extraction_queue",
    "memory_folds",
    "memory_instruction_refs",
    "memory_ivf",
    "memory_projection_failures",
    "memory_record_conflicts",
    "memory_record_fields",
    "memory_refusals",
    "memory_reinforcement",
    "memory_schema_fields",
    "memory_schemas",
    "memory_served_daily",
    "memory_suggestion_jobs",
    "memory_suggestion_rejections",
    "memory_suggestions",
    "memory_user_corrections",
    "memory_vector_state",
    "memory_vectors",
    "memory_webhooks",
    "namespace_calibration_result",
    "namespace_finding_counts",
    "namespace_grants",
    "namespace_guides",
    "namespace_incarnations",
    "namespace_invites",
    "namespace_label_settings",
    "namespace_ontology",
    "namespace_policies",
    "namespace_snapshots",
    "namespace_types",
    "namespace_visits",
    "namespace_write_marks",
    "ontology_code_refs",
    "ontology_files",
    "operator_edges",
    "org_admins",
    "org_deletions",
    "org_identity_groups",
    "org_identity_people",
    "org_model_calls",
    "org_public_grants",
    "org_retention",
    "other_hnsw",
    "other_vector_state",
    "person_address_history",
    "person_aliases",
    "policy_decisions",
    "principal_groups",
    "procedure_runs",
    "profile_schemas",
    "publication_requests",
    "qa_fail_hours",
    "qa_item_embeddings",
    "qa_link_candidates",
    "qa_rollup_days",
    "qa_test_daily",
    "read_receipts",
    "read_receipts_private",
    "retention_restamps",
    "run_checks",
    "run_intents",
    "run_reads",
    "run_state",
    "search_misses",
    "security_canaries",
    "service_accounts",
    "session_brief_marks",
    "session_outcomes_by_user",
    "session_summaries",
    "skill_reviews",
    "skills",
    "speaker_outside_rows",
    "speaker_suppressions",
    "sql_access",
    "sso_links",
    "stewardship_events",
    "task_inboxes",
    "task_poster_policies",
    "task_webhook_cursor",
    "tasks",
    "tracker_hnsw",
    "tracker_vector_state",
    "user_state",
    "vector_access_sets",
    "vector_centroids",
    "working_memory",
)

CLICKHOUSE: Mapping[str, Table] = {
    **{f"loom.{n}": Table("fenced") for n in _CH_FENCED},
    # The security mirrors under the Postgres authority (`server.core.pg_mirrors`).
    **{f"loom.{n}": Table("fenced", rule=MIRROR) for n in ("code_repos", "namespaces")},
    **{f"loom.{n}": Table("kept") for n in ("audit_log", "governance_outbox", "usage_meter")},
    # Written without waiting for the insert (`wait_for_async_insert = 0`), or a log whose
    # writer puts a failed batch of many orgs back whole.
    **{
        f"loom.{n}": Table("unfenced")
        for n in (
            "agent_events agent_events_private search_trace_log memory_exposures derived_facts "
            "memory_chunk_sources consolidation_runs code_search_outcome code_search_memo "
            "code_search_trace memory_drops code_commit_cache context_blobs "
            "entity_edge_memories task_events write_trace agent_turn_usage query_nodes"
        ).split()
    },
    # Sources of insert-triggered views: an insert at the target would fold them into the
    # views' targets again, so they are copied through a staging table.
    **{
        f"loom.{n}": Table("fenced", rule="staged")
        for n in (
            "address_aliases chunks code_chunks code_symbols conversations document_facets "
            "document_links documents memory_evidence item_links memory memory_records "
            "session_briefs shared"
        ).split()
    },
    **{
        f"loom.{n}": Table("unfenced", rule="staged")
        for n in ("entity_edges", "memory_usage_events")
    },
    **{
        f"loom.{n}": Table("mv", rule="staged")
        for n in (
            "address_alias_owners chunk_term_freq chunk_terms code_doc_stats code_symbol_ids "
            "code_symbol_names code_term_freq session_term_freq document_facet_items "
            "document_label_heads document_link_targets entity_degree item_link_ends "
            "memory_code_link_queue "
            "memory_record_versions memory_usage_totals memory_versions "
            "session_brief_revisions shared_versions"
        ).split()
    },
    **{
        f"loom.{n}": Table("refresh", rule="refresh")
        for n in (
            "agent_cost_rollup_daily agent_spend_hourly memory_doc_stats "
            "memory_exposure_breadth_hourly memory_spelling_freq memory_term_freq "
            "subject_last_seen"
        ).split()
    },
    "loom_telemetry.sli_minute": Table("refresh", rule="refresh"),
    "loom.code_term_df": Table("rebuilt"),
    # A graph index build's staging tables, which C2's own builds fill from its copied rows.
    **{
        f"loom.{n}": Table("rebuilt")
        for n in (
            "chunk_vectors_staging memory_vectors_staging memory_chunk_vectors_staging "
            "code_hnsw_staging conversations_hnsw_staging entities_hnsw_staging "
            "other_hnsw_staging tracker_hnsw_staging"
        ).split()
    },
    **{
        f"loom.{n}": Table("fenced", rule="reseal")
        for n in (
            "connected_accounts",
            "query_history_sources",
            "qa_sources",
            "org_embedding_endpoints",
        )
    },
    **{f"loom.{n}": Table("fenced", rule="objects") for n in ("blob_uploads", "document_blobs")},
    **{
        f"loom.{n}": Table("window")
        for n in ("idempotency", "erasure_requests", "erasure_reversals", "speaker_erasure_items")
    },
    "loom.revoked_tokens": Table("predicate", finder="the keys of X's subjects and X's own keys"),
    "loom.memory_webhook_outbox": Table("drained"),
    "loom.memory_webhook_attempts": Table("drained", finder="the ids of X's memory_webhooks"),
    # `observe.record` queues a capture here only under ClickHouse-only
    # (`capture_landing.may_queue`), and a cell runs the Postgres authority.
    "loom.capture_inbox": Table("empty"),
    **{f"loom.{n}": Table("cache") for n in ("llm_response_cache", "embedding_cache")},
    # context.pack's stored advice and a mentor read under a label scope, which a process
    # that finds no row computes.
    **{f"loom.{n}": Table("cache") for n in ("stored_advice", "scoped_advice")},
    **{
        f"loom.{n}": Table("coord")
        for n in (
            "acl_versions",
            "knowledge_uploads",
            "agent_run_claims",
            "graph_projections",
            "task_leases",
            "upstream_budgets_km",
        )
    },
    **{
        f"loom.{n}": Table("coord", finder=_GLOBAL)
        for n in (
            "cell_heartbeats",
            "instances",
            "knowledge_mirror_latch",
            "namespace_write_keys",
            "oauth_signin_state",
        )
    },
    "loom.control_state": Table("coord", finder=STAMPS),
    "loom.scim_users": Table("scim", finder="the cell's SCIM application's people, under no org"),
    "loom.instance_transfer_orgs": Table("refused"),
    **{
        f"loom.{n}": Table("refused", finder="the transfers X's instance_transfer_orgs rows name")
        for n in ("instance_transfer_parts", "instance_transfers")
    },
    # The content writers' batch logs, which a restore on C2 replays, the content slices'
    # term statistics and the org's IVF lists, which name shards by the ids C2 holds them
    # under too. A batch log row C1 wrote before its upgrade to this build names no org and
    # stops the move (`cell_move_content.blockers`).
    **{
        f"loom.{n}": Table("fenced")
        for n in ("content_batch_logs", "content_term_stats", "content_org_lists")
    },
    **{f"loom.{n}": Table("cell") for n in ("oauth_state", "org_directory")},
    **{
        f"loom.{n}": Table("cell", finder=_CELL)
        for n in (
            "analysis_secrets assistant_service audit_checkpoints audit_keys "
            "audit_removal_markers auth_attempts authority_copy backup_points "
            "blacklist_version carry_acks deployment_config deployment_moves "
            "embedder_calibration entity_hash_key frontend_assets keyring_readers "
            "knowledge_hold_key move_partitions provider_configuration retention_backfills "
            "retention_tables runtime_overrides signing_keys storage_authority "
            "usage_acted_credits worker_status"
        ).split()
    },
}


def waiting(store: Mapping[str, Table], klasses: frozenset[str]) -> dict[str, str]:
    """The tables of `klasses` whose copy waits on a rule this build lacks, with the
    rule."""
    return {name: t.rule for name, t in store.items() if t.klass in klasses and t.rule not in BUILT}


def copied_now(store: Mapping[str, Table], klasses: frozenset[str]) -> list[str]:
    """The tables of `klasses` this build copies, found by org, a cascading child left to
    its parent's unit."""
    return sorted(
        name
        for name, t in store.items()
        if t.klass in klasses and t.rule in BUILT and not t.parent and t.finder == BY_ORG
    )


def cleared(store: Mapping[str, Table]) -> list[str]:
    """The tables a move's first pass and its abort empty of X at the target: every table
    of a copied class found by org, a cascading child left to its parent's delete and a
    security mirror to its head's deliveries."""
    return sorted(
        name
        for name, t in store.items()
        if t.klass in COPIED and not t.parent and t.finder == BY_ORG and t.rule != MIRROR
    )


# Removed at the source as well as the copied classes: nothing of X there is served.
REMOVED = frozenset({"drained", "coord", "cache"})
# Rebuilt tables also removed at the source: a graph build's staging tables hold copies of
# X's vectors, and no build of X's namespaces runs there again to clear them.
REMOVED_STAGING = frozenset(
    name for name, t in CLICKHOUSE.items() if t.klass == "rebuilt" and name.endswith("_staging")
)
# Copied tables the source keeps after removal: ClickHouse's erasure ledgers, which expire
# by their own TTL and record what C1 erased of X while it served X.
KEPT_AT_SOURCE = frozenset(
    {"loom.erasure_requests", "loom.erasure_reversals", "loom.speaker_erasure_items"}
)
# Deleted last by removal, once every other table is empty of X: what the source's own
# erasures of X recorded.
LEDGER = "erasure_ledger"


def removed(store: Mapping[str, Table]) -> list[str]:
    """The tables removal empties of X at the source, found by org, a cascading child left
    to its parent's delete and the Postgres ledger to removal's last step."""
    return sorted(
        name
        for name, t in store.items()
        if (t.klass in COPIED or t.klass in REMOVED or name in REMOVED_STAGING)
        and not t.parent
        and t.finder == BY_ORG
        and name not in KEPT_AT_SOURCE
        and name != LEDGER
    )


def refused(store: Mapping[str, Table]) -> list[str]:
    """The tables whose rows of X stop a move at `plan`, found by org: removal deletes
    nothing there, and its proof reads that X still holds none."""
    return sorted(
        name
        for name, t in store.items()
        if t.klass == "refused" and not t.parent and t.finder == BY_ORG
    )

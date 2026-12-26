"""Every table of a cell's two stores, classed for `loom cell move`
(docs/architecture/cells.md, "Moving an org"): how the move treats an org X's rows there,
and how it finds them. `tests/unit/test_cell_move_inventory.py` holds the lists to the
Postgres migrations and to `schemas/schema.sql`, so a new table fails until it is classed
here.

The classes, and what a move does with X's rows in each:

- `fenced`: copied by every precopy pass and by the delta (Postgres: every org table the
  move's fence guards; ClickHouse: every org table whose writers wait for their insert).
- `revocation`: a narrowing write's table, copied by precopy and merged at the last pass.
- `window`: replay and erasure ledgers, copied in the delta alone, by org unit.
- `predicate`: revoked tokens, found by subject and key, copied at the last pass.
- `unfenced`: a ClickHouse table some writer sends without waiting for the insert, or a
  log; no constraint can guard it, so precopy and the last pass copy it.
- `mv` and `refresh`: a ClickHouse view's target, copied with its source.
- `drained`: deliveries and outboxes, drained at C1 before the delta, never copied.
- `kept`: what each cell keeps for itself (`audit_log`), never copied or deleted by a move.
- `scim`, `coord`, `cache`, `cell`, `move`, `rebuilt`, `derived`, `empty`: never copied:
  a cell's own SCIM people, leases and claims, caches, its own state, the move's own
  records, a target C2 rebuilds, counts C2's triggers keep, and tables that hold no row
  wherever a move opens.
- `registry`: `loom.orgs`, never copied: the mover writes X's row at C2 under C2's own
  change_seq after the flip begins, and a copy would land C1's seq there.
- `refused`: tables whose rows stop a move at `plan`.

Removal (`loom cell move remove`) empties the source of X's rows in every table of a
copied class (but a refresh target, which its next refresh replaces from the emptied
sources), and in the `drained`, `coord` and `cache` tables, which no reader of X there is
served; the source keeps `kept`, `cell`, `scim` and `registry` tables and ClickHouse's
erasure ledgers (`KEPT_AT_SOURCE`) to their own expiry.

A table's `rule` names how its copy differs from a plain one. `staged`: a view's source
or target, copied into a staging table and moved into place by partition, so the target's
views do not fire again. `refresh`: a refreshable view's target, which the target's next
refresh fills from the copied sources; a move neither copies nor deletes its rows. The
rest name a rule this build does not carry yet (re-sealing values sealed under a cell's
root, object locations, the journal's partitions); `plan` and `precopy` refuse an org
with rows there, naming the table, so nothing is copied that the target could not serve.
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
    }
)
CLASSES = COPIED | NEVER
# The rules a table's copy follows (`Table.rule`).
STAGED = "staged"
REFRESH = "refresh"
RULES = ("reseal", "objects", "journal", STAGED, REFRESH)
# The rules this build copies by; `REFRESH` needs no copy.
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
    "record_schemas",
    "records",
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
    # Each child travels in its parent's unit: a delete of the parent at the target takes
    # it with it.
    **{
        n: Table("fenced", parent="jobs")
        for n in ("job_headers", "job_memories", "job_part_hashes", "job_users")
    },
    "record_fields": Table("fenced", parent="records"),
    "shared_sources": Table("fenced", parent="shared_current"),
    # Values sealed under the cell's root, which the target opens only once re-sealed.
    **_all("fenced", "code_repos knowledge_sources knowledge_source_push", rule="reseal"),
    **_all("fenced", "content_keys content_key_retirements", rule="reseal"),
    "content_key_wraps": Table("fenced", rule="reseal", parent="content_key_retirements"),
    # Rows naming objects in the cell's bucket, whose locations the copy rewrites.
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
        "audit_keys auth_attempt_slots auth_attempts authority cell_first cell_heartbeats "
        "cell_probe cell_readers cell_self content_key_rewrites content_seal control_state "
        "embedder_calibration governance_journal governance_journal_head "
        "governance_journal_keys instances knowledge_mirror_latch mode_step_passes "
        "oauth_signin_state offloads_backfill org_registry_state org_sync_state "
        "provider_configuration revocation_seq runtime_overrides saved_states_backfill "
        "signing_keys suites_backfill tenancy_mode threads_backfill",
        finder=_CELL,
    ),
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
}

# ---- ClickHouse --------------------------------------------------------------------------

_CH_FENCED = (
    "agent_runs",
    "analysis_canary",
    "blacklist",
    "categories",
    "chunk_ivf",
    "chunk_supersessions",
    "chunk_vector_state",
    "chunk_vectors",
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
    "code_hook_events",
    "code_index_state",
    "code_paths_batches",
    "code_paths_parts",
    "code_pr_decision_reads",
    "code_pr_history",
    "code_pr_reviews",
    "code_registrations",
    "code_repair_done",
    "code_repo_audience",
    "code_repo_groups",
    "code_repos",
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
    "collections",
    "compliance_exports",
    "conflict_allowlist",
    "conversation_embeddings",
    "conversation_states",
    "conversation_threads",
    "corrections",
    "dataset_rows",
    "datasets",
    "decision_proposals",
    "decision_reviews",
    "decision_sources",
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
    "documents",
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
    "knowledge_reports",
    "knowledge_schema_checks",
    "knowledge_source_archive_imports",
    "knowledge_source_cards",
    "knowledge_source_changes",
    "knowledge_source_controls",
    "knowledge_source_kept_items",
    "knowledge_source_listings",
    "knowledge_source_passes",
    "knowledge_source_push",
    "knowledge_source_rules",
    "knowledge_source_stats",
    "knowledge_source_unread",
    "knowledge_sources",
    "knowledge_suite_drafts",
    "knowledge_suite_results",
    "knowledge_suites",
    "label_item_sets",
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
    "memory_chunks",
    "memory_code_links",
    "memory_copy_rule_runs",
    "memory_copy_rules",
    "memory_embeddings",
    "memory_event_refs",
    "memory_extraction_queue",
    "memory_instruction_refs",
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
    "namespaces",
    "ontology_code_refs",
    "operator_edges",
    "org_admins",
    "org_deletions",
    "org_identity_groups",
    "org_identity_people",
    "org_model_calls",
    "org_retention",
    "person_aliases",
    "policy_decisions",
    "principal_groups",
    "procedure_runs",
    "profile_schemas",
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
    "user_state",
    "vector_centroids",
    "working_memory",
)

CLICKHOUSE: Mapping[str, Table] = {
    **{f"loom.{n}": Table("fenced") for n in _CH_FENCED},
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
            "document_links memory_evidence item_links memory memory_records session_briefs "
            "shared"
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
            "document_link_targets entity_degree item_link_ends memory_code_link_queue "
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
    **{
        f"loom.{n}": Table("fenced", rule="reseal")
        for n in ("connected_accounts", "query_history_sources", "qa_sources")
    },
    **{f"loom.{n}": Table("fenced", rule="objects") for n in ("blob_uploads", "document_blobs")},
    **{
        f"loom.{n}": Table("window")
        for n in ("idempotency", "erasure_requests", "erasure_reversals", "speaker_erasure_items")
    },
    "loom.revoked_tokens": Table("predicate", finder="the keys of X's subjects and X's own keys"),
    "loom.memory_webhook_outbox": Table("drained"),
    "loom.memory_webhook_attempts": Table("drained", finder="the ids of X's memory_webhooks"),
    **{f"loom.{n}": Table("cache") for n in ("llm_response_cache", "embedding_cache")},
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
            "control_state",
            "instances",
            "knowledge_mirror_latch",
            "namespace_write_keys",
            "oauth_signin_state",
        )
    },
    "loom.scim_users": Table("scim", finder="the cell's SCIM application's people, under no org"),
    "loom.instance_transfer_orgs": Table("refused"),
    **{
        f"loom.{n}": Table("refused", finder="the transfers X's instance_transfer_orgs rows name")
        for n in ("instance_transfer_parts", "instance_transfers")
    },
    **{f"loom.{n}": Table("cell") for n in ("oauth_state", "org_directory")},
    **{
        f"loom.{n}": Table("cell", finder=_CELL)
        for n in (
            "analysis_secrets assistant_service audit_checkpoints audit_keys "
            "audit_removal_markers auth_attempts authority_copy backup_points "
            "blacklist_version carry_acks deployment_config embedder_calibration "
            "entity_hash_key frontend_assets keyring_readers knowledge_hold_key "
            "provider_configuration retention_backfills retention_tables runtime_overrides "
            "signing_keys storage_authority usage_acted_credits worker_status"
        ).split()
    },
}


def waiting(store: Mapping[str, Table], klasses: frozenset[str]) -> dict[str, str]:
    """The tables of `klasses` whose copy waits on a rule this build lacks, with the rule."""
    return {
        name: t.rule
        for name, t in store.items()
        if t.klass in klasses and t.rule not in BUILT and t.rule != REFRESH
    }


def copied_now(store: Mapping[str, Table], klasses: frozenset[str]) -> list[str]:
    """The tables of `klasses` this build copies, found by org, a cascading child left to
    its parent's unit."""
    return sorted(
        name
        for name, t in store.items()
        if t.klass in klasses and t.rule in BUILT and not t.parent and t.finder == BY_ORG
    )


def cleared(store: Mapping[str, Table]) -> list[str]:
    """The tables a move's first pass empties of X at the target before it records a unit:
    every table of a copied class found by org but a refresh target, which its next
    refresh replaces whole, a cascading child left to its parent's delete."""
    return sorted(
        name
        for name, t in store.items()
        if t.klass in COPIED and t.rule != REFRESH and not t.parent and t.finder == BY_ORG
    )


# Removed at the source as well as the copied classes: nothing of X there is served.
REMOVED = frozenset({"drained", "coord", "cache"})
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
        if (t.klass in COPIED or t.klass in REMOVED)
        and t.rule != REFRESH
        and not t.parent
        and t.finder == BY_ORG
        and name not in KEPT_AT_SOURCE
        and name != LEDGER
    )


def proved(store: Mapping[str, Table]) -> list[str]:
    """The tables removal's proof reads for X beyond those it empties: a refresh target,
    which its next refresh empties of X once X's source rows are gone, and a table whose
    rows of X stop a move at `plan`."""
    return sorted(
        name
        for name, t in store.items()
        if ((t.klass in COPIED and t.rule == REFRESH) or t.klass == "refused")
        and not t.parent
        and t.finder == BY_ORG
    )

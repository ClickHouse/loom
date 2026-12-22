"""Which tables carry the label columns, and the columns themselves (docs/architecture/labels.md).

A row written from reads of other namespaces is stored in its target's derived shadow
(`naming.shadow_of`) with the label entries it needs a reader to hold. A head table carries
the four head columns; a dependent table, whose rows a read takes without their head (chunks,
embeddings), carries the label set id and the removals. Every content table the erasure census
knows is one of the two or is listed in `UNLABELLED_TABLES` with the reason it needs neither
(`tests/unit/test_label_table_census.py`).

No build writes a value other than the defaults below yet; every version write carries the
columns from the row it replaces, so a row a later build labels keeps its label through this
build's rewrites.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Final

# The migration that adds the columns and the label state tables
# (schemas/migrations/350_label_state.sql). A default label is written only once every live
# build reads it: this build's gate refuses a namespace that has one to every caller.
LABEL_READER_MIGRATION: Final = 350

# The head tables: those a write that stores content writes.
LABELLED_TABLES: Final = frozenset(
    {
        "loom.documents",
        "loom.memory",
        "loom.memory_records",
        "loom.conversations",
        "loom.session_briefs",
        "loom.skills",
        "loom.knowledge_reports",
        # Loaded ahead of each turn by any namespace-wide reader of its namespace, so a block
        # written after a restricted read is labelled too.
        "loom.working_memory",
    }
)
# The tables whose rows a read takes without their head.
DEPENDENT_TABLES: Final = frozenset(
    {
        "loom.chunks",
        "loom.memory_embeddings",
        "loom.memory_chunks",
        "loom.conversation_embeddings",
        "loom.memory_record_fields",
    }
)
# A table that holds every version of a head table carries the head columns too.
LABELLED_HISTORY: Final[Mapping[str, str]] = MappingProxyType(
    {
        "loom.memory_versions": "loom.memory",
        "loom.memory_record_versions": "loom.memory_records",
        "loom.session_brief_revisions": "loom.session_briefs",
    }
)

# A head row's label: the sorted entries a reader must hold ('<namespace>#<incarnation>' or
# 'user:<subject>'), their set id (0: unlabelled), the removals the row carries
# ('<namespace>#<incarnation>:<rule>') and the run it was derived in.
HEAD_COLUMNS: Final[Mapping[str, Any]] = MappingProxyType(
    {"input_namespaces": (), "label_set_id": 0, "reach_removed": (), "derived_from_run": ""}
)
DEPENDENT_COLUMNS: Final[Mapping[str, Any]] = MappingProxyType(
    {"label_set_id": 0, "reach_removed": ()}
)
# The dependent columns as a table that adds them declares them.
DEPENDENT_COLUMNS_DDL: Final = (
    "`label_set_id` UInt64 DEFAULT 0, `reach_removed` Array(String) DEFAULT []"
)


def head_defaults() -> dict[str, Any]:
    """`HEAD_COLUMNS` as a new row stores them: fresh lists, never shared."""
    return {c: list(v) if isinstance(v, tuple) else v for c, v in HEAD_COLUMNS.items()}


def as_bigint(label_set_id: int) -> int:
    """A `label_set_id` as a Postgres `bigint` holds it: the same 64 bits, signed."""
    return label_set_id - (1 << 64) if label_set_id >= 1 << 63 else label_set_id


def carried(row: object, columns: Mapping[str, Any] = HEAD_COLUMNS) -> dict[str, Any]:
    """The label `columns` of `row`, the row a write replaces or the head a dependent row is
    built from, each as it is stored: a column the row lacks takes its default. `row` is a
    mapping of column to value, or an object with the columns as attributes."""
    get = row.get if isinstance(row, Mapping) else lambda c, d=None: getattr(row, c, d)
    out: dict[str, Any] = {}
    for column, default in columns.items():
        value = get(column, None)
        if isinstance(default, tuple):
            out[column] = list(value or ())
        elif isinstance(default, int):
            out[column] = int(value or 0)
        else:
            out[column] = str(value or "")
    return out


def is_labelled(row: object) -> bool:
    """Whether `row` (as `carried` reads it) holds a head column other than its default."""
    return carried(row) != head_defaults()


# --- Content tables that carry no label column, each with its reason ---------------------

_PROMOTED = (
    "a promoted copy of a memory row: promotion copies no row that carries a label or a "
    "removal, so no copy holds derived content"
)
_INDEX_COPY = (
    "a graph index copy of base rows: each candidate is read again on its base row, whose "
    "read applies the label condition, and no shadow is indexed"
)
_DERIVED_FROM_ITEM = (
    "derived from the items it points at or describes; a reader is checked on those items"
)
_CODE = (
    "the code index of a repository and what code ops derive from it: written from the "
    "repository's files and history and read under the repository's own access"
)
_KEYS_OF_ROWS = (
    "keys and identifiers of the rows it points at, no text; a read through it is checked "
    "on those rows"
)
_LEDGER = (
    "a record of calls, runs, jobs and their outcomes for audit, quotas and operators; no "
    "search or fetch serves it as content"
)
_OPERATOR_COPY = "an operator's copy of an org's rows for transfer or restore; no request reads it"
_REPLAY = "a stored answer, replayed only to the caller whose call made it"
_CACHE = "a cache keyed by its input, served only to a call in the same namespace with that input"
_PIPELINE = (
    "derived by Loom's own pipelines (extraction, consolidation, the entity graph, word "
    "statistics) from rows of its own namespace, and read in that namespace"
)
_DOCUMENT_PART = (
    "part of a document's stored form (bytes, parses, anchors, links, marks, drafts, held "
    "values, tables), written with the document and read through it"
)
_SOURCE_STATE = (
    "a source's sync state (listings, statistics, members, uploads, pushes), written by its "
    "sync from the upstream"
)
_CONFIG = (
    "the registry and configuration of namespaces, sources, grants, rules and live "
    "registrations, which an admin or the sync writes"
)
_ADMIN_TEXT = (
    "text a namespace's writers or admins write about it (guides, schema checks, suites, "
    "corrections, reviews, learnings); no write stores a read of another namespace there"
)
_TASKS = (
    "work items agents hand one another in a namespace, listed to its members as tasks; no "
    "search or fetch serves them as content"
)
_IDENTITY = "who a person is and what they consented to: identifiers, no content"
_ENTITY_RECORD = (
    "the identity records of a namespace's entity kinds, written only by the source that "
    "owns each key (a catalogue or an identity stream) from its upstream"
)
_LABEL_STATE = (
    "the label entries of the label sets and the removal records: namespace names, "
    "subjects and rules, read only to decide a label"
)

UNLABELLED_TABLES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "loom.shared": _PROMOTED,
        "loom.shared_versions": _PROMOTED,
        "loom.chunk_vectors": _INDEX_COPY,
        "loom.memory_vectors": _INDEX_COPY,
        **dict.fromkeys(
            (
                "loom.item_links",
                "loom.item_link_ends",
                "loom.address_aliases",
                "loom.address_alias_owners",
                "loom.document_facets",
                "loom.document_facet_items",
                "loom.item_derivations",
                "loom.link_audit_labels",
            ),
            _DERIVED_FROM_ITEM,
        ),
        **dict.fromkeys(
            (
                "loom.code_answers",
                "loom.code_call_sites_unresolved",
                "loom.code_caller_guards",
                "loom.code_chunks",
                "loom.code_chunks_prefix",
                "loom.code_context_packs",
                "loom.code_contract_facets",
                "loom.code_coverage_files",
                "loom.code_coverage_watches",
                "loom.code_doc_stats",
                "loom.code_edges",
                "loom.code_files",
                "loom.code_gh_items",
                "loom.code_index_state",
                "loom.code_paths_batches",
                "loom.code_paths_parts",
                "loom.code_pr_decision_reads",
                "loom.code_pr_history",
                "loom.code_pr_reviews",
                "loom.code_repair_done",
                "loom.code_review_briefs",
                "loom.code_scip_batches",
                "loom.code_scip_parts",
                "loom.code_summaries",
                "loom.code_symbol_ids",
                "loom.code_symbol_names",
                "loom.code_symbol_stats",
                "loom.code_symbols",
                "loom.code_term_df",
                "loom.code_term_freq",
                "loom.code_test_facets",
                "loom.code_test_map",
                "loom.code_unit_risk",
                "loom.code_unit_signal",
                "loom.ontology_code_refs",
            ),
            _CODE,
        ),
        **dict.fromkeys(
            (
                "loom.memory_code_links",
                "loom.memory_code_link_queue",
                "loom.memory_event_refs",
                "loom.memory_instruction_refs",
                "loom.memory_belief_sources",
                "loom.memory_chunk_sources",
                "loom.operator_edges",
            ),
            _KEYS_OF_ROWS,
        ),
        **dict.fromkeys(
            (
                "loom.agent_events",
                "loom.agent_events_private",
                "loom.agent_run_claims",
                "loom.agent_runs",
                "loom.agent_spend_hourly",
                "loom.code_hook_events",
                "loom.code_run_links",
                "loom.code_search_outcome",
                "loom.code_search_trace",
                "loom.consolidation_runs",
                "loom.delete_version_checks",
                "loom.document_mark_events",
                "loom.erasure_hold_waits",
                "loom.events",
                "loom.knowledge_ingest_cancels",
                "loom.knowledge_ingestions",
                "loom.memory_copy_rule_runs",
                "loom.memory_drops",
                "loom.memory_exposures",
                "loom.memory_extraction_queue",
                "loom.memory_projection_failures",
                "loom.memory_suggestion_jobs",
                "loom.memory_usage_events",
                "loom.memory_webhook_outbox",
                "loom.procedure_runs",
                "loom.read_receipts",
                "loom.read_receipts_private",
                "loom.run_checks",
                "loom.run_intents",
                "loom.run_state",
                "loom.search_misses",
                "loom.search_trace_log",
                "loom.session_outcomes_by_user",
                "loom.stewardship_events",
                "loom.subject_last_seen",
                "loom.task_events",
            ),
            _LEDGER,
        ),
        "loom.tasks": _TASKS,
        **dict.fromkeys(
            (
                "loom.instance_transfers",
                "loom.instance_transfer_parts",
                "loom.instance_transfer_orgs",
            ),
            _OPERATOR_COPY,
        ),
        "loom.idempotency": _REPLAY,
        "loom.live_handles": _REPLAY,
        **dict.fromkeys(
            (
                "loom.llm_response_cache",
                "loom.embedding_cache",
                "loom.code_commit_cache",
                "loom.code_search_memo",
                "loom.memory_ask_precedents",
            ),
            _CACHE,
        ),
        **dict.fromkeys(
            (
                "loom.chunk_term_freq",
                "loom.chunk_terms",
                "loom.conversation_states",
                "loom.conversation_threads",
                "loom.decision_proposals",
                "loom.decision_sources",
                "loom.derived_facts",
                "loom.discussion_turns",
                "loom.entity_canonical_map",
                "loom.entity_communities",
                "loom.entity_decisions",
                "loom.entity_degree",
                "loom.entity_edge_memories",
                "loom.entity_edge_rows",
                "loom.entity_edges",
                "loom.entity_name_keys",
                "loom.entity_summaries",
                "loom.entity_triple_memories",
                "loom.entity_triple_rows",
                "loom.entity_triples",
                "loom.entity_type_rows",
                "loom.entity_vectors",
                "loom.knowledge_gaps",
                "loom.memory_categories",
                "loom.memory_doc_stats",
                "loom.memory_evidence",
                "loom.memory_record_conflicts",
                "loom.memory_reinforcement",
                "loom.memory_spelling_freq",
                "loom.memory_suggestion_rejections",
                "loom.memory_suggestions",
                "loom.memory_term_freq",
                "loom.memory_user_corrections",
                "loom.query_nodes",
                "loom.session_brief_marks",
                "loom.session_summaries",
                "loom.session_term_freq",
            ),
            _PIPELINE,
        ),
        **dict.fromkeys(
            (
                "loom.blob_uploads",
                "loom.context_blobs",
                "loom.dataset_rows",
                "loom.datasets",
                "loom.document_anchors",
                "loom.document_blobs",
                "loom.document_drafts",
                "loom.document_link_targets",
                "loom.document_links",
                "loom.document_marks",
                "loom.document_open_marks",
                "loom.document_parses",
                "loom.knowledge_held_items",
            ),
            _DOCUMENT_PART,
        ),
        **dict.fromkeys(
            (
                "loom.knowledge_group_members",
                "loom.knowledge_mirrors",
                "loom.knowledge_source_changes",
                "loom.knowledge_source_kept_items",
                "loom.knowledge_source_listings",
                "loom.knowledge_source_push",
                "loom.knowledge_source_stats",
                "loom.knowledge_uploads",
                "loom.knowledge_source_archive_imports",
                "loom.knowledge_catalog_index",
            ),
            _SOURCE_STATE,
        ),
        **dict.fromkeys(
            (
                "loom.chunk_vector_state",
                "loom.collections",
                "loom.document_rules",
                "loom.knowledge_source_cards",
                "loom.knowledge_source_controls",
                "loom.knowledge_source_rules",
                "loom.knowledge_sources",
                "loom.legal_holds",
                "loom.live_sources",
                "loom.live_specs",
                "loom.memory_copy_rules",
                "loom.memory_vector_state",
                "loom.namespace_grants",
                "loom.namespace_invites",
                "loom.namespaces",
                "loom.query_history_sources",
                "loom.conflict_allowlist",
                "loom.speaker_suppressions",
            ),
            _CONFIG,
        ),
        **dict.fromkeys(
            (
                "loom.corrections",
                "loom.decision_reviews",
                "loom.knowledge_schema_checks",
                "loom.knowledge_suite_drafts",
                "loom.knowledge_suite_results",
                "loom.knowledge_suites",
                "loom.learnings_queue",
                "loom.learnings_supporters",
                "loom.namespace_guides",
            ),
            _ADMIN_TEXT,
        ),
        **dict.fromkeys(
            (
                "loom.connected_accounts",
                "loom.delegation_consents",
                "loom.person_aliases",
                "loom.principal_groups",
            ),
            _IDENTITY,
        ),
        "loom.entity_records": _ENTITY_RECORD,
        "loom.label_sets": _LABEL_STATE,
        "loom.label_removals": _LABEL_STATE,
    }
)

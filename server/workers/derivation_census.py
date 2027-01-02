"""How each background worker treats the label of what it writes (docs/architecture/labels.md,
"Derivation census").

A labelled row is stored in its target's derived shadow and served only to readers of
every namespace it came from. A worker that writes rows from rows it read must not carry
a labelled row's content into an unlabelled one. Each row of the worker registry
(`server.workers.registry`) takes one rule here, with the reason it holds:

- `no_content`: it writes no row of a labelled or dependent table (`label_scope`);
- `carries`: it rewrites, copies, republishes or retires rows, each keeping the label
  columns of the row it replaces;
- `skips_shadow`: it writes new rows from what it reads, reads a namespace's own rows
  and never its derived shadow, and leaves out a row that carries removals
  (`reach_removed`, a label that only drops namespaces; `labels.derive_from`), so nothing
  it writes holds content a label names or a removal drops;
- `union`: it writes new rows from rows it read, each labelled with the union of their
  labels; a worker that reads no labelled row carries the union of their removals;
- `ingest`: it stores content an upstream carries in, read by no run, so its label is the
  implicit `labels: []` the ingest ops declare when no run recorded a read;
- `unlabelled`: it stores content a caller sent or another namespace holds with no label
  computed yet, as the op it replays or serves does.

`tests/unit/test_label_derivation_census.py` holds the table to the registry: a worker
added without a row, or a row left for a worker that is gone, fails it.

A derivation leg is a function that writes rows built from stored rows for no request:
each `union` and `skips_shadow` worker's, a copy rule's copy, a consolidation's summary and
a decision mined from a document. `DERIVATION_LEGS` names each one and how it labels what
it writes:

- `labels`: it computes each row's label through the label computation before it writes:
  `labels.derive_label`, the form for a leg with no request, or `labels.label_for_copy`
  for a copy labelled as its owner's write;
- `carries`: it writes each row with the label columns or removals of the rows it was built
  from as they are stored (`labels.removals_of`, `labels.joined`), and computes no label
  of its own;
- `skips_shadow`: it leaves out every source row that carries a label or a removal before
  it reads their text (`labels.derive_from`), so what it writes carries neither;
- `no_content`: it writes no row of a labelled or dependent table.

`tests/unit/test_derivation_legs.py` walks each leg's call graph and fails on a leg that
writes rows before it reaches what its rule names, on a `union` or `skips_shadow` worker
with no leg or a leg its census rule does not allow, and on a `no_content` worker whose
pass reaches a write of a labelled or dependent row.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal

DerivationRule = Literal["no_content", "carries", "skips_shadow", "union", "ingest", "unlabelled"]

_SWEEP: Final = "deletes or expires rows, and writes none"
_ERASURE: Final = "deletes or scrubs rows in place within an erasure, keeping their columns"
_GRAPH: Final = "writes graph, link or suggestion side tables, none of them labelled"
_CODE: Final = "writes code index tables, which hold no labelled row"
_TASKS: Final = "writes task, run or delivery state, none of it a labelled row"
_INDEX: Final = "builds, checks or drops an index copy of rows, which is never labelled"
_DIRECTORY: Final = "writes org, directory or usage state, none of it a labelled row"
_STAMPS: Final = "rewrites retention stamps of stored rows, keeping their label columns"
_PUBLISH: Final = (
    "publishes rows a request committed to the Postgres authority, with the label columns "
    "the request stored"
)
_MARKS: Final = "marks rows whose code or decisions changed, in side tables"

DERIVATION_CENSUS: Final[Mapping[str, tuple[DerivationRule, str]]] = MappingProxyType(
    {
        "embedding_worker": (
            "carries",
            "writes the vector rows of stored memories, each with its memory row's label set "
            "and removals",
        ),
        "audit_verifier": ("no_content", "verifies the audit log's signatures"),
        "adoption_telemetry": ("no_content", "counts usage"),
        "recalibration": ("no_content", "stores the embedder calibration"),
        "code_calibration": ("no_content", _CODE),
        "erasure_recovery": ("carries", _ERASURE),
        "org_delete": ("no_content", _SWEEP),
        "erasure_reclaim": ("no_content", _SWEEP),
        "retention_reconcile": ("no_content", "rewrites table retention clauses"),
        "retention_recalc": ("no_content", "recalculates the expiry stored parts record"),
        "retention_backfill": ("carries", _STAMPS),
        "retention_restamp": ("carries", _STAMPS),
        "document_blob_gc": ("no_content", _SWEEP),
        "context_offload_gc": ("no_content", _SWEEP),
        "knowledge_ingest": (
            "unlabelled",
            "stores an upload's extracted text as the document knowledge.ingest names, which "
            "computes no label yet",
        ),
        "knowledge_transcribe": (
            "unlabelled",
            "stores a recording's transcript as the document knowledge.ingest names, which "
            "computes no label yet; a source worker's recording carries the label its put "
            "computed",
        ),
        "namespace_gc": ("no_content", _SWEEP),
        "projection_repair": (
            "carries",
            "replays a memory write's raw chunks and side rows with the memory row's label "
            "set and removals",
        ),
        "pg_delivery": ("carries", _PUBLISH),
        "knowledge_pg_delivery": ("carries", _PUBLISH),
        "pg_retention_sweep": ("no_content", _SWEEP),
        "knowledge_pg_retention_sweep": ("no_content", _SWEEP),
        "auth_pg_retention_sweep": ("no_content", _SWEEP),
        "identity_pg_retention_sweep": ("no_content", _SWEEP),
        "code_pg_retention_sweep": ("no_content", _SWEEP),
        "tasks_pg_retention_sweep": ("no_content", _SWEEP),
        "pg_journal_partitions": ("no_content", "adds and drops journal partitions"),
        "usage_fold": ("no_content", "folds usage totals onto counter side tables"),
        "usage_reconcile": ("no_content", "raises usage counter rows"),
        "curator": (
            "carries",
            "stores finding counts and opinions on pending proposals, beside the rows, drafts "
            "review candidates and correction plans from documents that carry no label set and "
            "no removal, accepts the pending team copies a publication rule allows, and expires, "
            "rejects, pins or unpins the rows a maintenance rule picks, each in a version that "
            "keeps its label columns",
        ),
        "namespace_reminder": ("no_content", "writes reminder tasks"),
        "copy_rule_runs": (
            "union",
            "copies a rule's source rows, read in the source namespace, each labelled as its "
            "owner's write citing the row (labels.label_for_copy): its label, the removals it "
            "carries and its namespace's default label, with the namespace itself unless the "
            "owner's reach stands in for it",
        ),
        "label_upkeep": (
            "no_content",
            "recounts the label removal summary, an estimate beside the rows",
        ),
        "record_relabel": (
            "carries",
            "publishes a record head again at its version with the label columns of its "
            "writer's memory row, which every Postgres read of the head judges it by",
        ),
        "label_item_upkeep": (
            "no_content",
            "stores the ids of the label sets whose items left Loom, beside the rows",
        ),
        "keeper_sweep": ("no_content", _SWEEP),
        "org_directory_sync": ("no_content", _DIRECTORY),
        "org_backfill": ("no_content", _DIRECTORY),
        "identity_index_reconcile": ("no_content", _DIRECTORY),
        "org_usage_recount": ("no_content", _DIRECTORY),
        "usage_cost_rollup": ("no_content", _DIRECTORY),
        "instance_transfers": (
            "carries",
            "imports an export's rows with the label columns they were exported with",
        ),
        "conflict_resolver": (
            "carries",
            "retires or revises the rows a verdict names, each keeping its label columns",
        ),
        "link_suggestions": ("no_content", _GRAPH),
        "graph_relink": ("no_content", _GRAPH),
        "entity_redecide": ("no_content", _GRAPH),
        "redacted_operand_sweep": ("no_content", _SWEEP),
        "anonymized_history_scrub": (
            "carries",
            "redacts versions in place, each keeping its label columns, and deletes the "
            "operands, records, chunks, cached answers and change requests that hold their text",
        ),
        "orphan_vector_reconcile": (
            "carries",
            "tombstones vector rows of deleted memories, keeping their label columns",
        ),
        "sensitivity_sweep": (
            "carries",
            "rewrites a memory's sensitivity in a new version that keeps its label columns",
        ),
        "conversation_embed_repair": (
            "unlabelled",
            "embeds the stored turns conversation.append left without a vector and stores each "
            "vector row as that op stores it, with no label yet",
        ),
        "conversation_titler": (
            "union",
            "titles a thread from its plain turns, of a namespace that records conversations, "
            "which no derived shadow does (no op names one); the title carries the removals "
            "of the turns it read",
        ),
        "query_history": (
            "no_content",
            "drafts definitions from an upstream query log into the review queue, no labelled "
            "table",
        ),
        "live_promotion": (
            "no_content",
            "drafts named live operations from the counts of proven query shapes into the "
            "review queue, no labelled table",
        ),
        "knowledge_gaps": ("no_content", "groups unanswered queries into gap rows"),
        "profile_consolidation": (
            "skips_shadow",
            "folds a user's plain memories into a profile section, of a namespace that turns "
            "consolidation on, which no derived shadow does (no op names one)",
        ),
        "structured_profile": (
            "skips_shadow",
            "fills a user's structured profile from plain memories of a namespace that "
            "registered a profile schema, which no derived shadow does (no op names one)",
        ),
        "reflection_distill": (
            "skips_shadow",
            "distils reflections from session digests whose every source is a plain row of "
            "the namespace",
        ),
        "entity_extractor": (
            "carries",
            "stores extracted entities on a memory's new version, keeping its label columns; "
            "a labelled row is never sent to the model",
        ),
        "memory_code_links": (
            "carries",
            "links memories to code in graph side tables, and revises a memory's text for the "
            "renames its links followed in a version that keeps its label columns",
        ),
        "code_doc_anchors": ("no_content", _MARKS),
        "code_doc_anchors_reconcile": ("no_content", _MARKS),
        "ontology_code_refs": ("no_content", _MARKS),
        "ontology_code_refs_reconcile": ("no_content", _MARKS),
        "doc_decision_links": ("no_content", _MARKS),
        "memory_expiry_sweep": (
            "carries",
            "applies an expired row's post-action in a version that keeps its label columns",
        ),
        "delete_version_check": (
            "carries",
            "finishes a delete's checks on rows that keep their label columns",
        ),
        "observe_extract": (
            "unlabelled",
            "extracts memories from a session's observations, which observe.record stores "
            "with no label yet, into the namespace with no label",
        ),
        "capture_sweep": (
            "unlabelled",
            "lands the captures observe.record left in loom.capture_inbox: the tool call its "
            "caller sent, stored as that op stores it, with no label yet",
        ),
        "extraction_queue": (
            "unlabelled",
            "replays a queued memory.set_from_messages request: the messages its caller sent, "
            "stored as that op stores them, with no label yet; a request per-item reads "
            "attribute is never queued",
        ),
        "code_ingest": ("no_content", _CODE),
        "code_scip_apply": ("no_content", _CODE),
        "code_scip_delta": ("no_content", _CODE),
        "code_scip_ts_delta": ("no_content", _CODE),
        "code_scip_py_delta": ("no_content", _CODE),
        "code_scip_go_delta": ("no_content", _CODE),
        "code_scip_jvm_delta": ("no_content", _CODE),
        "code_scip_full": ("no_content", _CODE),
        "code_crossref": ("no_content", _CODE),
        "code_pr_history": ("no_content", _CODE),
        "code_pr_decisions": (
            "ingest",
            "writes the decisions a merged pull request's description states on its trunk: "
            "text the forge carries in, which no run read",
        ),
        "knowledge_source_sync": (
            "ingest",
            "stores a registered source's changed files as its documents",
        ),
        "discussion_turn_backfill": (
            "no_content",
            "writes the turn maps of stored transcripts, beside their documents",
        ),
        "knowledge_store_check": ("no_content", "checks a recording source's stored transcripts"),
        "knowledge_source_requests": (
            "ingest",
            "runs the sync turn a request waits on, which stores a source's changed files as "
            "its documents",
        ),
        "knowledge_source_retire": (
            "carries",
            "retires a removed source's copies in versions that keep their label columns",
        ),
        "worker_account_link_sweep": ("no_content", _SWEEP),
        "knowledge_retired_purge": ("no_content", _SWEEP),
        "knowledge_document_purge": (
            "carries",
            "tombstones a removed document still live, keeping its label columns, then "
            "deletes its versions",
        ),
        "content_recount": (
            "no_content",
            "writes a content shard's term counts and clears its recount marks, no labelled table",
        ),
        "content_metering": (
            "no_content",
            "writes a content shard's hourly usage counts per namespace, no labelled table",
        ),
        "content_term_stats": (
            "no_content",
            "copies content shards' term counts into the cell's term statistics, no labelled table",
        ),
        "content_masking": (
            "no_content",
            "deletes ended rows from content shards; it writes its run's keys and watermarks, "
            "a dropped namespace's placement and the org lists' sums, and deletes the org list "
            "records of a dropped namespace, or of a model a namespace stopped serving, no "
            "labelled table",
        ),
        "content_compaction": (
            "no_content",
            "deletes masked and expired rows and unreferenced access groups from content shards; "
            "it writes its run's keys and watermarks, recomputed vector centres, rebuilt "
            "access bitmaps and the org code rows it moves off emptied lists, no labelled table",
        ),
        "content_retired_purge": (
            "no_content",
            "deletes retired versions' rows from content shards; it writes its run's keys and "
            "watermarks, no labelled table",
        ),
        "content_backups": (
            "no_content",
            "backs up content shards whole to an object store and deletes old backups there; "
            "it writes no table",
        ),
        "content_embed_drain": (
            "no_content",
            "sends content shards' queued chunks to the embedder; it writes their vectors "
            "through the namespaces' writers, token meters and unembedded counts, and deletes "
            "or parks queue rows, no labelled table",
        ),
        "content_recall": (
            "no_content",
            "writes a content slice's probes mark from its recall counts, no labelled table",
        ),
        "knowledge_source_governance": (
            "carries",
            "retires documents past retention and retags copies in versions that keep their "
            "label columns",
        ),
        "decision_mining": (
            "union",
            "mines decisions from a source's documents, each labelled with the label derived "
            "from its document's served row and the decisions its placement read "
            "(labels.derive_label); a per-item document's decisions are written to and "
            "labelled for its namespace's mirror",
        ),
        "decision_cascade": (
            "carries",
            "retires, restores or repairs mined decisions in versions that keep their label "
            "columns",
        ),
        "decision_rederive": (
            "union",
            "states again a decision version a removal stripped from its remaining sources' "
            "quotes, labelled from those sources' documents",
        ),
        "knowledge_derived_share": (
            "no_content",
            "counts the deleted rows of the link, alias, facet and entity tables into gauges",
        ),
        "knowledge_vector_index": ("no_content", _INDEX),
        "knowledge_vector_method_watch": (
            "no_content",
            "records search timing and threshold checks in the vector index state tables",
        ),
        "chunk_vector_clear": (
            "carries",
            "empties the vectors chunk rows still hold, in place, keeping every other column, "
            "label columns included",
        ),
        "knowledge_chunk_terms": ("no_content", _INDEX),
        "memory_vector_index": ("no_content", _INDEX),
        "code_vector_index": ("no_content", _INDEX),
        "conversations_vector_index": ("no_content", _INDEX),
        "entities_vector_index": ("no_content", _INDEX),
        "tracker_vector_index": ("no_content", _INDEX),
        "other_vector_index": ("no_content", _INDEX),
        "knowledge_source_push": ("no_content", "renews upstream change channels"),
        "code_embed_recovery": ("no_content", _CODE),
        "entity_communities": (
            "no_content",
            "writes communities of the entity graph with no label or removal, for the "
            "registered namespaces (the consolidation opt-ins and those whose graph was read "
            "lately), which no derived shadow is (no op names one): no row with a label or "
            "removals feeds the graph at this build, and a reader for whom a removal of the "
            "namespace lapsed is served no community (`graph_support.withheld`)",
        ),
        "code_graph_stats": ("no_content", _CODE),
        "tracker_test_daily": ("no_content", "writes tracker rollups"),
        "code_summary": ("no_content", _CODE),
        "task_lease_sweep": ("no_content", _TASKS),
        "task_event_send": ("no_content", _TASKS),
        "oauth_signin_state_sweep": ("no_content", _SWEEP),
        "mcp_session_run_sweep": (
            "carries",
            "closes idle runs and applies their retention to the rows they wrote, in versions "
            "that keep their label columns",
        ),
        "task_webhook_deliver": ("no_content", _TASKS),
        "memory_webhook_deliver": ("no_content", _TASKS),
        "tracker_links": ("no_content", "writes tracker links"),
        "tracker_embed": ("no_content", "writes tracker vectors"),
        "code_backport_gaps": ("no_content", _CODE),
        "code_coverage_notify": ("no_content", _CODE),
        "code_coverage_import": ("no_content", _CODE),
        "live_registration_check": (
            "ingest",
            "checks live registrations, and after a check that found other tables starts the "
            "run that writes their schema cards: documents of the upstream's own schema, "
            "which no run read",
        ),
        "governance_journal_drainer": (
            "no_content",
            "appends the governance outbox to its journal, no labelled table",
        ),
        "credential_upkeep": ("no_content", "counts stored credentials by age; writes no row"),
        "embedding_route_recheck": (
            "no_content",
            "verifies embedding routes with fixed canary texts; stores their verdicts",
        ),
        "security_canary": (
            "no_content",
            "sends the requests the deployment must refuse and stores each check's status",
        ),
        "patch_fold": ("no_content", "folds tables' patch parts into their parts; adds no row"),
        "content_key_retire": ("no_content", "retires content key wraps, no labelled table"),
        "key_tables_rewrite": ("no_content", "rewrites the content key tables, no labelled table"),
        "entity_resolution": ("no_content", _GRAPH),
        "entity_catalog": (
            "no_content",
            "stores a live catalogue's rows as entity records of its declared identity columns, "
            "and their aliases, none of them a labelled row",
        ),
        "memory_clean_up": (
            "carries",
            "expires machine-captured memories in versions that keep their label columns",
        ),
        "code_paths_apply": ("no_content", _CODE),
        "knowledge_item_derive": (
            "carries",
            "writes a source's items again from their stored rows, each keeping its row's "
            "label columns",
        ),
        "link_target_check": (
            "union",
            "a check row carries its link row's removals; reserved namespaces, shadows "
            "included, are never visited",
        ),
        "knowledge_source_probes": ("no_content", "probes failed sources and stores their state"),
    }
)

LegRule = Literal["labels", "carries", "skips_shadow", "no_content"]


@dataclass(frozen=True, slots=True)
class DerivationLeg:
    """A function that writes rows derived from stored rows (`function` of `module`), its
    name (the worker's, for a worker's leg), how it labels them and why."""

    name: str
    module: str
    function: str
    rule: LegRule
    reason: str


DERIVATION_LEGS: Final[tuple[DerivationLeg, ...]] = (
    DerivationLeg(
        "decision_extract",
        "server.memory.app.decision_extract",
        "extract_document",
        "labels",
        "labels each decision it writes from the document's served row and the decisions "
        "its placement showed the model (`labels.derive_label`); a per-item document's "
        "decisions are written to its namespace's mirror and labelled for it",
    ),
    DerivationLeg(
        "decision_mining",
        "server.knowledge.app.decision_mining",
        "_mine_one",
        "labels",
        "mines one document through `decision_extract.extract_document`, which labels each "
        "decision it writes from the document's served row and the decisions its placement "
        "showed the model (`labels.derive_label`)",
    ),
    DerivationLeg(
        "decision_rederive",
        "server.memory.app.decision_rederive",
        "run_one",
        "labels",
        "labels each version it states again with the label derived from its remaining "
        "sources' served rows (`labels.derive_label`)",
    ),
    DerivationLeg(
        "copy_rule_runs",
        "server.memory.app.copy_ops",
        "copy_one",
        "labels",
        "labels each copy as its owner's write citing the source row it copies "
        "(`labels.label_for_copy`)",
    ),
    DerivationLeg(
        "memory.consolidate",
        "server.memory.app.consolidate",
        "_write_canonical",
        "carries",
        "stores a summary with the union of the merged rows' labels and removals",
    ),
    DerivationLeg(
        "conversation_titler",
        "server.knowledge.workers.conversation_titler",
        "run_pass",
        "carries",
        "titles a thread from its plain turns and stores their removals on the thread",
    ),
    DerivationLeg(
        "profile_consolidation",
        "server.memory.workers.profile_consolidation",
        "_consolidate_identity",
        "skips_shadow",
        "folds a user's plain memories into a profile section, which profile.set stores with "
        "no label",
    ),
    DerivationLeg(
        "structured_profile",
        "server.memory.workers.structured_profile",
        "build_profile",
        "skips_shadow",
        "fills a user's structured profile from plain memories, stored with no label",
    ),
    DerivationLeg(
        "reflection_distill",
        "server.memory.app.session_outcomes",
        "run_distillation",
        "skips_shadow",
        "distils reflections from session digests whose every source is a plain row",
    ),
    DerivationLeg(
        "link_target_check",
        "server.knowledge.app.link_checks",
        "_new_links",
        "carries",
        "a check row copies its one link row's removals through labels.removals_of, with "
        "label set 0",
    ),
)

"""Every reader of the document store applies the withhold bound or is exempt for a
stated reason.

The copies of an assigned source whose connection nobody verified within the bound are
served by no read (`server.knowledge.app.copy_freshness`). This file reads syntax trees,
with no import of a handler, and fails when a function under `server/` reads documents
or chunks through a store module without the bound and without a reason here, and when
a module names one of the two tables in a statement of its own without being listed.

Four tables:

- `READS` and `NOT_READS` classify every public function of the store modules in
  `STORES`.
- `APPLIES` names the functions that read and apply the bound: each calls
  `copy_freshness.hidden`, `copy_freshness.served`, `copy_freshness.withheld` or
  another function listed there.
- `EXEMPT` names the functions that read without the bound, each with one reason of
  `REASONS`.
- `TABLE_MODULES` names every module whose text names `loom.documents` or
  `loom.chunks`.

Names are dotted paths under `server/`: `knowledge.app.query._live_versions`,
`knowledge.app.inspect._Inspect.listed`. A function nested in another counts as the
outer one, and code outside every function as its module.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server"

# The store modules whose callers are walked.
STORES = (
    "server/knowledge/store/documents.py",
    "server/knowledge/store/pg_documents.py",
    "server/knowledge/store/document_text.py",
    "server/knowledge/store/chunks.py",
    "server/knowledge/store/inspect.py",
    "server/knowledge/store/tune.py",
)

# The only reasons a read may see a withheld copy.
REASONS = {
    "worker": "the worker subject's own page of stored copies and its turn: a worker that "
    "verifies again must find its copies, or it would upload and embed them again",
    "erasure": "erasure removes a withheld copy as any other",
    "retirement and sync": "a pass that retires, mirrors or syncs copies",
    "writer": "a write reads the stored head to keep storage consistent",
    "offline": "an operator's command with no caller",
    "count": "it answers a number or a flag over stored rows and names no document",
    "audit note": "it notes the label rows of addresses its caller named for the request's "
    "audit rows and answers nothing: a note narrows who lists an audit row",
    "mirror": "it reads a mirror namespace, which holds no assigned source",
    "inner": "it is reached only through listed functions that applied the bound",
    "hold": "a legal hold's coverage, its refusals and its admin's list of what it "
    "preserves: a hold preserves a withheld copy as any other",
    "bound": "it is the bound: the tags it reads of addresses its caller holds decide which "
    "of them a read leaves out",
    "label term": "it reads the label columns of the documents at the addresses another "
    "table's rows name only to keep the rows whose document the label condition admits, and "
    "answers no document",
}

# The functions of a store module that return documents, chunks, their addresses,
# their heads or a figure over them.
READS: dict[str, frozenset[str]] = {
    "knowledge.store.documents": frozenset(
        {
            "admitted_at",
            "admitted_heads",
            "committed_lists",
            "committed_lists_with_parts",
            "copies_owed",
            "copies_owed_at",
            "copies_under",
            "current_document_counts",
            "current_document_counts_by_writer",
            "current_document_tally",
            "directory_entries",
            "document_heads",
            "fields_under",
            "get_many_by_uris",
            "get_one",
            "head_columns",
            "head_facts",
            "head_labels",
            "head_reach",
            "head_versions",
            "heads_owed_among",
            "heads_owed_at",
            "heads_owed_in",
            "held_items",
            "highest_number",
            "holds_protected",
            "item_addresses",
            "known_uris",
            "label_hidden",
            "label_judged",
            "labels_of_versions",
            "label_split",
            "list_deleted",
            "list_rows_at",
            "list_with_chunk_counts",
            "live_addresses",
            "live_uris_by_link",
            "live_versions",
            "live_versions_on_replicas",
            "mark_label_heads",
            "mining_heads",
            "moved_away",
            "ordinary_live_source_uris",
            "own_document_counts",
            "owner_rows_at",
            "page_documents",
            "prefixes_owed",
            "protected_in",
            "protections",
            "publication_may_land",
            "publications_owed",
            "reconcile_page",
            "reconcile_rows",
            "revision_by_ingestion",
            "revision_heads",
            "section_slice",
            "served_deleted_at",
            "served_live_at",
            "served_tags",
            "set_members",
            "share_heads",
            "shared_document_count",
            "shared_document_exists",
            "shared_items",
            "tags_of",
            "uris_at_address_sha256",
            "written_outside",
            "written_since",
        }
    ),
    "knowledge.store.pg_documents": frozenset(
        {
            "backlog",
            "committed_revision",
            "erasure_evidence_age",
            "head_hashes",
            "head_lists",
            "head_lists_with_metadata",
            "head_page",
            "head_revisions",
            "heads",
            "held_sources",
            "owed_ending",
            "owed_heads",
            "owed_heads_among",
            "owed_heads_at",
            "owed_originals",
            "owed_prefixes",
            "parked_count",
            "publication_may_land",
            "purge_residue",
            "purged_heads",
            "revision_copies_left",
            "revision_deliveries_left",
            "serving",
            "settled_age",
            "text_page",
            "uncovered_of",
            "uncovered_since",
            "unpublished",
        }
    ),
    "knowledge.store.document_text": frozenset({"text_at"}),
    "knowledge.store.chunks": frozenset(
        {
            "count_active_by_uri",
            "count_active_for_doc",
            "count_matching_chunk_hashes",
            "count_revision",
            "count_version",
            "embedding_models",
            "find_chunk_duplicate_clusters",
            "find_doc_by_content_sha256",
            "find_doc_duplicate_clusters",
            "first_written_s",
            "list_for_doc",
            "live_inputs",
            "live_keys_by_uri",
            "live_versions_by_uri",
            "revision_chunks",
        }
    ),
    "knowledge.store.inspect": frozenset(
        {
            "chunk_health",
            "chunk_models",
            "document_chunks",
            "document_groups",
            "document_retired_versions",
            "extraction_by_format",
            "extraction_health",
            "format_unavailable_sources",
            "head_notes",
            "hidden_text_by_reason",
            "hidden_text_health",
            "ingestion_health",
            "longer_document_uris",
            "newest_documents",
            "one_document",
            "retired_versions",
            "source_jobs",
            "sources_without_document",
            "stored_names",
        }
    ),
    "knowledge.store.tune": frozenset(
        {
            "document_writers",
            "sample_documents",
        }
    ),
}

# The rest: a write, a claim, a row builder, a pure helper, a read of no document row.
NOT_READS: dict[str, frozenset[str]] = {
    "knowledge.store.documents": frozenset(
        {
            "addresses_term",  # a term over the key columns, no statement
            "agent_opens",  # the `knowledge.get` calls of the event log, at any address
            "authority_unanswered",  # a failure kept in the request's memo, no statement
            "document_orgs",  # the orgs that hold a document row, no address
            "build_document_row",
            "carry_sticky",
            "check_storable",
            "deleted_heads_and",  # a term over the key and label columns, no statement
            "documents_term",  # a term over the key columns, no statement
            "drop_committed",
            "excluded_sql",
            "follow_newest",  # a head moved onto ClickHouse's row: a write
            "head_metadata",  # a head row's metadata decoded, no statement
            "held_addresses_sql",  # a term over the key columns, no statement
            "hidden_sql",  # a term over the hidden-text columns, no statement
            "holds_hidden_sql",  # a term over the hidden-text columns, no statement
            "insert_many",
            "insert_one",
            "judged_and",  # a judged-rows term over the key columns, no statement
            "judged_scope",  # a target's label scope and the store-figure hold, no document
            "judges_deleted_heads",  # the names and the org's label gate, no document
            "list_filters_sql",
            "moved_and",  # a judged-rows term and the store-figure hold, no document
            "new_source",
            "outranked_and",  # a judged-rows term over the key columns, no statement
            "not_replaced_sql",
            "path_after_sql",
            "prefix_term",
            "prefixes_sql",
            "property_equals_sql",
            "protected_term",  # a term over the protection columns, no statement
            "publish",
            "row_of",
            "serves_original",
            "source_homes_term",
            "version_of",
            "version_past",
        }
    ),
    "knowledge.store.pg_documents": frozenset(
        {
            "claim_due",
            "commit",
            "complete",
            "complete_own",
            "content_key",  # a claimed delivery's key read again: no document
            "decode_row",
            "delete_pg_knowledge_by_uris",
            "delete_revisions",
            "drop_purged",
            "drop_unbacked",
            "drop_version",
            "copy_texts",
            "encode_row",
            "failed",
            "first_heads",  # inserts first heads at ClickHouse's rows: a write
            "follow_clickhouse",
            "heads_answer",  # probes availability without returning a document
            "hold_for_republish",
            "hold_heads",
            "hold_tombstones",
            "locked_floors",
            "refuse_unstorable_keys",
            "release",
            "release_held",
            "rotate_keys",  # a purge's seal again of a source's rows under its new key: a write
            "sweep_erasure_evidence",
            "sweep_settled",
        }
    ),
    "knowledge.store.document_text": frozenset(),
    "knowledge.store.chunks": frozenset(
        {
            "build_chunk_rows",
            "carry_retirements",  # a rebuild's retirement rows under its label: a write
            "copy_revision",
            "copy_revisions",
            "delete_versions",
            "insert_chunks",
            "mark_doc_superseded",
            "mark_docs_superseded",
            "moves_params",  # the bindings of a statement, no statement
            "moves_parts",  # the bindings of a statement, no statement
            "moves_revision_params",  # the bindings of a statement, no statement
            "noise_flags",  # each chunk's noise label, no statement
            "retire_versions",
            "revision_params",  # the bindings of a statement, no statement
        }
    ),
    "knowledge.store.inspect": frozenset(
        {
            "format_sql",
        }
    ),
    "knowledge.store.tune": frozenset({}),
}

# Readers that apply the bound, and the helpers they apply it through.
APPLIES = frozenset(
    {
        "knowledge.app.access_explain._withheld",
        "knowledge.app.citation_credits.live_items",
        "knowledge.app.citations._compared",
        "knowledge.app.citations._identified",
        "knowledge.app.citations.first_unshared",
        "knowledge.app.citations.served_revision_heads",
        "knowledge.app.consolidate._name",
        "knowledge.app.covering._read_page",
        "knowledge.app.covering._rows",
        "knowledge.app.covering.covering_rows",
        "knowledge.app.covering.hook_documents",
        "knowledge.app.datasets._approve",
        "knowledge.app.datasets.handle_knowledge_dataset_get",
        "knowledge.app.decision_strata._drawn_rows",
        "knowledge.app.decision_strata.admitted",
        "knowledge.app.decision_strata.heads_and_hidden",
        "knowledge.app.decision_strata.item_texts",
        "knowledge.app.decision_strata.live_heads",
        "knowledge.app.dedup.handle_knowledge_dedup_list",
        "knowledge.app.deleted_documents.list_deleted",
        "knowledge.app.discussion_reads.item_facts",
        "knowledge.app.discussion_reads.turn_texts",
        "knowledge.app.doc_set_resolve._Reads._keep",
        "knowledge.app.document_checks._served_targets",
        "knowledge.app.document_reads._ordinary_get_row",
        "knowledge.app.document_reads._served_as_get",
        "knowledge.app.document_reads.served_heads",
        "knowledge.app.document_reads.document_heads",
        "knowledge.app.document_reads.document_heads_split",
        "knowledge.app.document_reads.handle_knowledge_outline",
        "knowledge.app.document_reads.known_documents",
        "knowledge.app.document_reads.ordinary_source_uris",
        "knowledge.app.document_reads.readable_heads",
        "knowledge.app.document_reads.run_checked_list",
        "knowledge.app.document_reads.served_chunks",
        "knowledge.app.document_reads.stored_apart",
        "knowledge.app.document_state.head_states",
        "knowledge.app.draft_citations._documents",
        "knowledge.app.download_routes._download",
        "knowledge.app.drafts._replaced",
        "knowledge.app.drafts.get_reads",
        "knowledge.app.facet_dictionaries.served_catalogs",
        "knowledge.app.grep.run_grep",
        "knowledge.app.held_items._admitted_item",
        "knowledge.app.held_items._listable",
        "knowledge.app.held_items.handle_knowledge_source_held",
        "knowledge.app.hit_documents.fill",
        "knowledge.app.hit_documents.page_rows",
        "knowledge.app.hit_documents.source_states",
        "knowledge.app.inspect._Inspect.document_living",
        "knowledge.app.inspect._Inspect.extraction",
        "knowledge.app.inspect._Inspect.findings",
        "knowledge.app.inspect._Inspect.ingestions",
        "knowledge.app.inspect._Inspect.listed",
        "knowledge.app.inspect._Inspect.named",
        "knowledge.app.inspect._Inspect.one",
        "knowledge.app.inspect._Inspect.withheld",
        "knowledge.app.item_links_read.OwnerCheck.__call__",
        "knowledge.app.item_links_read._named_heads",
        "knowledge.app.item_links_read._readable_heads",
        "knowledge.app.item_links_read._resolve",
        "knowledge.app.item_links_read.seed_refs",
        "knowledge.app.item_links_read.visible",
        "knowledge.app.link_audits._read",
        "knowledge.app.link_audits._readable",
        "knowledge.app.link_filters._holding_among",
        "knowledge.app.link_filters._not_linked",
        "knowledge.app.link_filters._readable",
        "knowledge.app.link_targets.not_withheld",
        "knowledge.app.link_targets._usable_targets",
        "knowledge.app.link_targets.newly_replaced",
        "knowledge.app.link_targets.readable",
        "knowledge.app.link_targets.readable_rows",
        "knowledge.app.link_targets.reached_rows",
        "knowledge.app.links_read._dependants",
        "knowledge.app.links_read._judged_replacers",
        "knowledge.app.links_read._named",
        "knowledge.app.links_read.named_sources",
        "knowledge.app.links_read.serve",
        "knowledge.app.list_directory.list_directory",
        "knowledge.app.past_time._get_at",
        "knowledge.app.past_time._get_revision",
        "knowledge.app.past_time._head",
        "knowledge.app.past_time._kept",
        "knowledge.app.past_time.passages_as_served",
        "knowledge.app.query._live_versions",
        "knowledge.app.report_counts._held",
        "knowledge.app.report_refs.revisions_now",
        "knowledge.app.resting_documents._known_resting",
        "knowledge.app.resting_documents.resting_documents",
        "knowledge.app.search._held_where",
        "knowledge.app.search._where",
        "knowledge.app.source_claims.served_document_heads",
        "knowledge.app.source_corpus.load",
        "knowledge.app.source_locate._served",
        "knowledge.app.source_profile._readable",
        "knowledge.app.source_profile._sampled",
        "knowledge.app.source_profile.preview",
        "knowledge.app.sources._served_documents",
        "knowledge.app.tune._chunking",
        "knowledge.app.tune._routes",
        "knowledge.app.vector_index_read._read_legs",
        "knowledge.app.vector_index_read.plan",
        "knowledge.app.worklist.open_reports",
        "knowledge.app.worklist.stale_sections",
        "memory.app.declassify.Reader.admits",
        "memory.app.declassify.Reader.served",
        "memory.app.labelled_list._derived",
        "tasks.app.run._documents_read",
        "tracker.app.loom_gate.read_scope",
    }
)

# Readers that do not: name -> reason, and for `inner` the listed functions every chain
# of calls that reaches it ends at (`chain_ends`).
EXEMPT: dict[str, str | tuple[str, ...]] = {
    # the revisions of documents `listed` and `one` served, which applied the bound
    "knowledge.app.inspect._Inspect.revisions": (
        "inner",
        "knowledge.app.inspect._Inspect.listed",
        "knowledge.app.inspect._Inspect.one",
    ),
    # what each name holds at the addresses `listed` and `one` served, which say whose
    # history a document's revisions are
    "knowledge.app.inspect._Inspect.names_at": (
        "inner",
        "knowledge.app.inspect._Inspect.listed",
        "knowledge.app.inspect._Inspect.one",
    ),
    "knowledge.app.copy_freshness.kept": "bound",
    # The copy of a namespace's documents into its content shard.
    "knowledge.app.content_cutover._copy_page": "retirement and sync",
    "knowledge.app.consolidate._blocked": "count",
    "knowledge.app.consolidate._held_if": "count",
    "knowledge.app.consolidate._repoint": "retirement and sync",
    "knowledge.app.consolidate._require_repointable": "count",
    "knowledge.app.consolidate._retiring": "count",
    # it splits a retiring copy's addresses, whose names go through `_name`'s bound
    "knowledge.app.consolidate._shown": "retirement and sync",
    "cli.instance_export.refuse_unpublished_documents": "offline",
    "cli.instance_import._held_uri": "offline",
    "cli.ops._Rechunk._page": "offline",
    "cli.ops._Rechunk.pages": "offline",
    "health._backlog": "count",
    "health._postgres_block": "count",
    "knowledge.app.address_copies.fields_page": "retirement and sync",
    "knowledge.app.address_copies.held": "retirement and sync",
    "knowledge.app.address_copies.held_at": "retirement and sync",
    "knowledge.app.address_copies.outside": "retirement and sync",
    "knowledge.app.address_copies.owed": "retirement and sync",
    "knowledge.app.address_copies.page": "retirement and sync",
    # the pending sweep reads a stored document's text for the names a section cites
    "knowledge.app.anchor_pass._cited_names": "writer",
    # the anchor reconcile re-parses stored documents to keep their derived rows current
    "knowledge.app.anchor_reconcile._focused": "writer",
    "knowledge.app.anchor_reconcile._org": "writer",
    "knowledge.app.anchor_reconcile._probe_if_due": "writer",
    "knowledge.app.anchor_reconcile._scope_page": "writer",
    "knowledge.app.anchor_reconcile._wave": "writer",
    # a tag rewrite reads the heads it writes over, under their claims
    "knowledge.app.catalog_tags._rewrite_held": "writer",
    # the text of the documents `_compared` chose, at the addresses it bound again
    "knowledge.app.citations._stored_rows": ("inner", "knowledge.app.citations._compared"),
    # a code draft's index page is written from the purpose lines of its modules' own
    # documents, the drafter decides what it writes by the heads its write goes over, and
    # its protection refusal reads its own document's head
    "knowledge.app.code_drafts.code_draft_states": "writer",
    "knowledge.app.code_drafts.purpose_lines": "writer",
    "knowledge.app.code_drafts.refuse_protected": "writer",
    # the heads of a covering page only drop the rows `page_rows` read
    "knowledge.app.covering._deleted_at_head": ("inner", "knowledge.app.covering._read_page"),
    # the hook slices one section of a row its `covering_rows` built from a page `page_rows` read
    "knowledge.app.covering._section_text": ("inner", "knowledge.app.covering.hook_documents"),
    "knowledge.app.datasets._switch": "writer",
    # the decision mining worker's pass, which serves no caller: its discovery pages the
    # addresses written since its cursor, and it reads its sources' document heads to keep
    # each document's mining row at its head's revision and to choose what it mines; the
    # text it mines is read through the bound (`document_reads.ordinary_read`)
    "knowledge.app.decision_mining._discover": "writer",
    "knowledge.app.decision_mining._heads": "writer",
    "knowledge.app.decision_mining._pend": "writer",
    # the documents of its sources stored in a home's derived shadow alone, which take no
    # row and are never mined: the pass's outcome counts them
    "knowledge.app.decision_mining._stored_apart": "count",
    # a facet count's check that the committed head of one copy of each admitted access
    # list still carries that list, read in the list's mirror
    "knowledge.app.facet_reads._committed": "mirror",
    # a docs check plans a mirror's writes over the heads they would replace, in the
    # repository's code namespace, and answers only the texts sent; it also calls
    # `served_live_at` for the texts' link targets in that code namespace, the trunk
    "knowledge.app.document_checks._parsed": "mirror",
    "knowledge.app.document_rules.judge_scope_change": "writer",
    # a write's review of the documents its `replaces` names, which `link_targets` served
    "knowledge.app.document_rules._protections": "writer",
    # a draft's decision reads its own document's head before and under the document's
    # claim, and the drafts listed read the revision of each one's document
    "knowledge.app.drafts._draft_read": "writer",
    "knowledge.app.drafts._claimed_reads": "writer",
    "knowledge.app.drafts._lives": "count",
    # a code draft's write reads the live head of its own document to decide what it writes
    "knowledge.app.drafts.live_heads": "writer",
    "knowledge.app.drafts._publish": "writer",
    "knowledge.app.document_rules.rules_note": "count",
    "knowledge.app.document_gate.admit": "writer",
    # a write's label reads the label columns of the newest copy of each address that a
    # mirror the namespace marks holds, in that mirror, once the copy's access list
    # admitted it (`source_documents.admitted_copies`)
    "knowledge.app.document_reads._admitted_copy_heads": "mirror",
    "knowledge.app.document_reads._ordinary_rows": (
        "inner",
        "knowledge.app.document_reads.run_checked_list",
    ),
    "knowledge.app.document_reads.document_counts": "count",
    "knowledge.app.document_reads.document_counts_by_writer": "count",
    "knowledge.app.document_reads.document_tally": "count",
    "knowledge.app.document_reads.has_shared_document": "count",
    # which of the addresses its caller's drafts cite the label condition leaves out
    "knowledge.app.document_reads.hidden_by_label": "count",
    "knowledge.app.document_reads.note_documents": "audit note",
    "knowledge.app.document_reads.own_document_counts": "count",
    "knowledge.app.document_reads.shared_document_count": "count",
    "knowledge.app.source_profile.known_numbers": "count",
    # the texts of the items `_readable` served the preview
    "knowledge.app.source_profile._texts": ("inner", "knowledge.app.source_profile.preview"),
    # the lineage of a mined decision records its document's head as stored
    "knowledge.app.document_state.head_facts": "writer",
    # whether another document keeps each mined decision live, for the decision counts and
    # ids of a removal preview and the deleted list (`decision_lineage._live_elsewhere`),
    # which name no document. A withheld copy is stored all the same and keeps its decision
    # live, as the cascade keeps it; the label condition leaves out a document the caller's
    # labels hide
    "knowledge.app.document_state.admitted_head_facts": "count",
    # whether the namespace stores a live document at each hash a keep-out entry holds, for
    # its count of documents kept out whole: a flag per hash its caller names, naming no
    # document, and a withheld copy is stored all the same
    "knowledge.app.document_state.stored_at": "count",
    # a github source's board step, in a sync worker's turn: each member link and tombstone
    # copies its owner head's revision and label columns, and a withheld copy is still
    # stored; a links read serves none of its links (`item_links_read.visible`). Its live
    # heads also decide the board's member and pending counts, numbers that name no document
    "knowledge.app.github_boards._heads": "writer",
    "knowledge.app.grep.served": ("inner", "knowledge.app.grep.run_grep"),
    # the title of the one item `_admitted_item` admitted, which applied the bound
    "knowledge.app.held_items._confirm_required": (
        "inner",
        "knowledge.app.held_items.handle_knowledge_source_held",
    ),
    "knowledge.app.held_items._head": "writer",
    "knowledge.app.hold_release._retire": "retirement and sync",
    # the label check of a hold's document targets: an address whose newest row the
    # request's scope leaves out, or whose tombstone a shadow row it leaves out outranks,
    # answers as one with no stored copy
    "knowledge.app.legal_holds._hidden_targets": "bound",
    "knowledge.app.ingest._recheck": "writer",
    # a retry compares the stored head's times with the job's, so an older file never
    # overwrites the document or brings a deleted one back; no text reaches the caller
    "knowledge.app.ingest._require_rerunnable": "writer",
    "knowledge.app.ingest.handle_knowledge_ingest": "writer",
    "knowledge.app.ingest_run._finish_published": "writer",
    # the head a published transcript's turn map is written at, its own revision
    "knowledge.app.ingest_run._map_published": "writer",
    "knowledge.app.ingest_run._overtaken": "writer",
    "knowledge.app.ingest_run._own_publish": "writer",
    "knowledge.app.ingest_run._publish": "writer",
    "knowledge.app.ingest_run._rechecked": "writer",
    "knowledge.app.ingest_run._rechunk_or_reflag": "writer",
    "knowledge.app.ingest_run._refuse_early": "writer",
    "knowledge.app.inspect._Inspect.chunks": "count",
    "knowledge.app.inspect._Inspect.decisions": "count",
    "knowledge.app.inspect._Inspect.documents": "count",
    "knowledge.app.inspect._Inspect.history": ("inner", "knowledge.app.inspect._Inspect.one"),
    "knowledge.app.inspect._Inspect.hidden_text": "count",
    "knowledge.app.inspect._Inspect.served": ("inner", "knowledge.app.inspect._Inspect.listed"),
    "knowledge.app.inspect._Inspect.unpublished": "count",
    "knowledge.app.inspect_living.document_living": (
        "inner",
        "knowledge.app.inspect._Inspect.document_living",
    ),
    # a sync's catch-up reads the heads it claimed: a copy left out would read as deleted
    # and lose every link, explicit ones too
    "knowledge.app.item_links_write.catch_up_wave": "writer",
    # which addresses a hold check reads as holding nothing: a hold covers a withheld copy
    # as any other
    "knowledge.app.legal_holds._stored_heads": "hold",
    # a source's re-derivation reads its own stored copies to write each one again over
    # the version it read: a withheld copy is derived as the sync derives it
    "knowledge.app.item_derive._Page._keyed": "retirement and sync",
    # a sync's catch-up strips its source's stored copies again, each written over the
    # version it read: a withheld copy is stripped as the sync strips it
    "knowledge.app.boilerplate.restrip": "retirement and sync",
    # a move reads the old address's identity columns, of a retired head too, for the
    # aliases it writes under the new one
    "knowledge.app.item_links_write.record_move": "writer",
    # the heads of the items a caller names by address (`_named_heads`), those a links
    # read starts from and the one an issue's address holds; those a links read resolves
    # an end or an owner to, those a search's expansion places each hit's item by, those
    # of the documents a later page of a link-filtered search serves again, those of the
    # sample a source profile preview draws, those of a link audit's sampled owners, and
    # those of the items an entity suggestion's example or an address decision's dry run
    # names a mention by (`OwnerCheck`), each then checked by `visible`; and those a
    # source profile preview reads once a chunk is planned, of items it checked before it
    # read their text, to leave out one whose head moved since
    "knowledge.app.item_links_read.head_rows": (
        "inner",
        "knowledge.app.item_links_read.OwnerCheck.__call__",
        "knowledge.app.item_links_read._named_heads",
        "knowledge.app.item_links_read._readable_heads",
        "knowledge.app.item_links_read._resolve",
        "knowledge.app.link_audits._readable",
        "knowledge.app.link_filters._holding_among",
        "knowledge.app.source_profile._sampled",
        "knowledge.app.source_profile.preview",
    ),
    # a leak probe checks the canary copy its turn put, read only in the source's mirror
    "knowledge.app.leak_probe._probe": "mirror",
    # the heads a write or the links leg observes a page's sources against, and the live
    # documents an erasure's focus names
    "knowledge.app.link_targets.document_heads": "writer",
    # the label check of a page's replacers, whose reach and withheld copies are checked
    # next for the replacers it keeps
    "knowledge.app.links_read._label_judged": (
        "inner",
        "knowledge.app.links_read._judged_replacers",
    ),
    "knowledge.app.links_read.titled": (
        "inner",
        "knowledge.app.drafts._replaced",
        "knowledge.app.links_read._dependants",
        "knowledge.app.links_read._judged_replacers",
        "knowledge.app.links_read._named",
        "knowledge.app.links_read.named_sources",
        "knowledge.app.resting_documents.resting_documents",
    ),
    # whether a live document replaces each of a search's hits, the rule of their
    # `replaced_by` mark: a flag per hit that names no replacer
    "knowledge.app.links_read.superseded": "count",
    # an uploaded mail thread's write reads the revision its part holds at the uploader's
    # own address, so the same text again is `unchanged` and a newer one is not overwritten
    "knowledge.app.mail_ingest._write_own": "writer",
    # a mark wave reads the labels of the shadow documents and versions it raises
    # episodes from, under the wave's claims, to label each episode it writes
    "knowledge.app.mark_writes._described": "writer",
    "knowledge.app.mark_writes._shadow_labels": "writer",
    # a source media job reads the stored copy's revision: a withheld store transcript or
    # a newer revision still supersedes the job, or the job would write over the copy
    "knowledge.app.media_sources._head_revision": "writer",
    "knowledge.app.move._arrived_s": "writer",
    "knowledge.app.move._claimed": "writer",
    "knowledge.app.move._copy": "writer",
    "knowledge.app.move._head_is": "writer",
    "knowledge.app.move._move": "writer",
    "knowledge.app.move._rows_there": "writer",
    "knowledge.app.move._serves": "writer",
    "knowledge.app.move.handle_knowledge_move": "writer",
    # a declassify's move of a document whose label emptied, read by its head
    "knowledge.app.move.relabel": "writer",
    # the items a source and another registration of its tenant both hold, after a turn
    "knowledge.app.overlap._counted": "count",
    "knowledge.app.pg_serving.stale": "retirement and sync",
    "knowledge.app.recording_summaries._link": "retirement and sync",
    "knowledge.app.recording_summaries._lost_turns": "retirement and sync",
    "knowledge.app.restore._claimed": "writer",
    "knowledge.app.restore._served_row": "writer",
    "knowledge.app.restore._undo": "writer",
    "knowledge.app.restore._write_back": "writer",
    "knowledge.app.restore_reconcile._matched_by_purges": "offline",
    "knowledge.app.restore_reconcile.delete_purged_heads": "offline",
    "knowledge.app.restore_reconcile.held_sources": "offline",
    "knowledge.app.restore_reconcile.hold": "offline",
    "knowledge.app.restore_reconcile.hold_documents_behind": "offline",
    "knowledge.app.restore_reconcile.past_horizon": "offline",
    "knowledge.app.restore_reconcile.documents_ahead": "offline",
    "knowledge.app.texts_boot.mode_step": "offline",
    # a rolling source's sweep purges the versions below each live head, a withheld one too
    "knowledge.app.rolling_sweep._purge_versions": "retirement and sync",
    "knowledge.app.source_claims.document_pair": "writer",
    "knowledge.app.source_claims.heads_under_claim": "writer",
    "knowledge.app.source_claims.served_document": (
        "inner",
        "knowledge.app.document_reads._ordinary_get_row",
        "knowledge.app.document_reads.handle_knowledge_outline",
        "knowledge.app.document_reads.served_chunks",
        "knowledge.app.past_time._head",
    ),
    # a recheck reads the rows of the copies past their source's age, each in its mirror,
    # to ask their source about them
    "knowledge.app.source_access.ReadPlan.confirm": "mirror",
    # a write's label reads the documents it replaces, by their label columns alone; the
    # one reader, a decision's evidence, applies the bound to the addresses before it asks
    "knowledge.app.source_claims.served_documents": "writer",
    "knowledge.app.source_claims.served_heads": (
        "inner",
        "knowledge.app.past_time._kept",
        "knowledge.app.past_time.passages_as_served",
        "knowledge.app.source_claims.served_document_heads",
        "tasks.app.run._documents_read",
    ),
    "knowledge.app.source_governance._purge_owed": "retirement and sync",
    # the label check of the addresses a request's exclusion names: an address whose newest
    # row its scope leaves out answers as one with no copy
    "knowledge.app.source_retirements._label_hidden": "bound",
    "knowledge.app.source_retirements._owed": "retirement and sync",
    "knowledge.app.source_retirements.copies_at": "retirement and sync",
    "knowledge.app.source_retirements.holding_at": "count",
    "knowledge.app.source_retirements._settled": "retirement and sync",
    "knowledge.app.source_sync._free": "retirement and sync",
    "knowledge.app.source_sync._queue_heads": "retirement and sync",
    "knowledge.app.source_sync.retire_kept_out": "retirement and sync",
    "knowledge.app.source_sync_connected.turn": "retirement and sync",
    "knowledge.app.source_sync_crawl._publish": "retirement and sync",
    "knowledge.app.source_sync_linear_teams._read_copies": "retirement and sync",
    "knowledge.app.source_sync_mirror._in_mirror": "retirement and sync",
    "knowledge.app.source_sync_mirror._refresh_lists": "retirement and sync",
    "knowledge.app.source_sync_mirror.refresh_lists": "retirement and sync",
    "knowledge.app.source_sync_mirror.write_listing": "retirement and sync",
    "knowledge.app.source_sync_mirror.write_lists": "retirement and sync",
    "knowledge.app.source_sync_recording._vouch": "retirement and sync",
    # an archive import reads the address's head for its owner and import job before it writes
    "knowledge.app.source_sync_slack._ArchiveSide.write": "retirement and sync",
    "knowledge.app.source_sync_slack._mirrored_turn": "retirement and sync",
    # the sync's own unpublished copies of a stopped Slack channel, handed to removal
    "knowledge.app.source_sync_slack._owed_stopped": "retirement and sync",
    "knowledge.app.source_sync_worker._vouch": "retirement and sync",
    # the label check of the addresses a document rule or a hold's document names: a form
    # whose newest row the request's scope leaves out answers as one with no stored copy
    "knowledge.app.sources.judged_document_addresses": "bound",
    # A speaker preview lists the person's words in every copy the erasure that follows it
    # rewrites, a withheld one too.
    "knowledge.app.speaker_documents.derived_heads": "erasure",
    "knowledge.app.speaker_documents.head_titles": "erasure",
    "knowledge.app.speaker_documents.heads_of": "erasure",
    "knowledge.app.speaker_documents.load_current": "erasure",
    "knowledge.app.speaker_documents.load_deleted": "erasure",
    "knowledge.app.speaker_documents.owed_heads": "erasure",
    "knowledge.app.speaker_documents.unpublished_heads": "erasure",
    # A publish's pin refusal reads the labels of addresses its pins just resolved through
    # `document_reads.document_heads`, which applied the bound, and answers only whether
    # one is a rolling source's copy.
    "knowledge.app.suite_pins._refuse_rolling": "count",
    # The turn backfill reads a source's stored transcripts to map them, and to apply the
    # namespace's speaker suppression and attribution opt-out list to the maps: a
    # recording or Drive source's copies are never withheld.
    "knowledge.app.turn_backfill._drive_maps": "retirement and sync",
    "knowledge.app.turn_backfill._kept_out_maps": "retirement and sync",
    "knowledge.app.turn_backfill._zoom_one": "retirement and sync",
    "knowledge.app.source_worker_turns.keeps_chunks": "worker",
    # The head a worker's original is written over: the worker's own copy.
    "knowledge.app.worker_originals._refresh": "worker",
    "knowledge.app.media_sources._write_original": "worker",
    "knowledge.app.tune.document_drafts": "count",
    "knowledge.app.writes._bulk_delete": "writer",
    "knowledge.app.writes._bulk_delete_served": "writer",
    "knowledge.app.writes._bulk_heads_before_claims": "writer",
    "knowledge.app.writes._bulk_priors": "writer",
    "knowledge.app.writes._bulk_write": "writer",
    "knowledge.app.writes._claim_rows": "writer",
    "knowledge.app.writes._delete": "writer",
    "knowledge.app.writes._delete_found": "writer",
    "knowledge.app.writes._delete_stored": "writer",
    "knowledge.app.writes._duplicate_chunks": "writer",
    "knowledge.app.writes._duplicate_of": "writer",
    "knowledge.app.writes._heads_above": "writer",
    "knowledge.app.writes._heads_left_out": "writer",
    "knowledge.app.writes._live_versions": "writer",
    "knowledge.app.writes._moved_away": "writer",
    "knowledge.app.writes._moved_under_claim": "writer",
    "knowledge.app.writes._over_unserved": "writer",
    "knowledge.app.writes._prior_counts": "writer",
    "knowledge.app.writes._publish_under_claim": "writer",
    "knowledge.app.writes._rebuild": "writer",
    "knowledge.app.writes._remove_document": "writer",
    "knowledge.app.writes._remove_landed_over": "writer",
    "knowledge.app.writes._replaced_now": "writer",
    "knowledge.app.writes._retire_late_chunks": "writer",
    "knowledge.app.writes._retire_leftovers": "writer",
    "knowledge.app.writes._retire_orphans": "writer",
    "knowledge.app.writes._retire_overtaken": "writer",
    "knowledge.app.writes._settled_after_head_moved": "writer",
    "knowledge.app.writes._shown_plan": "writer",
    "knowledge.app.writes._supersede_other_name": "writer",
    "knowledge.app.writes._unchanged": "writer",
    "knowledge.app.writes.head_refusal": "writer",
    "knowledge.app.writes.judge_addresses": "writer",
    "knowledge.app.writes.prepare_text": "writer",
    "knowledge.app.writes.refuse_unserved_held": "writer",
    "knowledge.workers.pg_delivery._read_backlog": "count",
    "knowledge.workers.pg_retention_sweep.sweeps": "count",
}

# Modules that name `loom.documents` or `loom.chunks`: `store` (walked above), `listed`
# (functions of it are in APPLIES or EXEMPT), `text` (it names the table in prose, a
# constant, a setting or DDL and holds no statement that reads its rows), or, separated
# by commas, one part for each kind of statement it holds: `through: <function>` (the
# statements take their WHERE from that APPLIES function, or their keys from a statement
# that did) and reasons of REASONS.
TABLE_MODULES: dict[str, str] = {
    "server/cli/authority_mover.py": "offline",
    # A restore's note of the settings that shape a table's definition names the table.
    "server/cli/backup.py": "text",
    # `loom document-label-heads-fill`'s help and its handler's docstring name the tables
    # it copies between; the label heads store holds the statements.
    "server/cli/app.py": "text",
    "server/cli/ops.py": "text",
    # `loom doctor --rollback-to` counts the live documents a live kept copy in the
    # target's shadow stands beside at the same address; it names no document.
    "server/cli/doctor_rollback.py": "offline",
    "server/cli/instance_export.py": "offline",
    "server/cli/instance_import.py": "offline",
    # An export writes each mirrored document's address with hashes of its text and of its
    # readers; an import checks its own copy against them, and accepts no wider reader list.
    "server/cli/instance_mirrored.py": "offline",
    # The governance journal names the tables a removal path deletes from, and its
    # inventory the table whose stamped row is a removal; neither reads one.
    "server/core/governance_fields.py": "text",
    "server/core/governance_journal.py": "text",
    "server/core/hashing.py": "text",
    # The label table lists name the tables a label column is on; it reads none.
    "server/core/label_scope.py": "text",
    "server/core/retention_stamps.py": "text",
    "server/core/schema/migrate.py": "text",
    # A migration's precheck counts the live heads that would break its constraint.
    "server/core/schema/prechecks.py": "offline",
    "server/core/schema/chunks_text_index_merges.py": "text",
    "server/core/vectors/codes_state.py": "text",
    "server/core/vectors/index/classes.py": "text",
    # The statement that counts each namespace's live chunk rows of a model: the copy
    # back-fill's list of namespaces and `loom doctor`'s vector copy line.
    "server/core/vectors/index/domain.py": "count",
    # The parts of a fill of the coded copy from the chunk rows, which the upgrade's
    # back-fill and a derived shadow's fill run: the walk's next range and its count, and
    # the rows a statement copies, a withheld copy's too.
    "server/core/vectors/index/copy_fill.py": "retirement and sync, count",
    "server/core/vectors/placeholders.py": "text",
    # The label reach step's prose names the table whose rows of a taken version go last;
    # it holds no statement, and reads and deletes documents through `steps_labels` and the
    # document steps (`hold_waits.run_page` and `run_originals`,
    # `speaker_documents.purge_revisions`).
    "server/erasure/app/label_reach.py": "text",
    "server/erasure/app/saga_steps.py": "erasure",
    # A speaker erasure's residue names the tables as its census keys; it reads documents
    # through `speaker_documents`.
    "server/erasure/app/speaker_saga.py": "text",
    # A namespace erasure's tables of the counts its receipt may tell name the tables as
    # census keys; they hold no statement.
    "server/erasure/domain/count_readers.py": "text",
    # A table TTL is refused while a hold is active where the namespace's retention
    # reaches the document tables; the text names them for that check.
    "server/identity/app/namespace.py": "text",
    "server/erasure/store/census.py": "erasure",
    "server/erasure/store/derived_rows.py": "erasure",
    "server/erasure/store/exports.py": "erasure",
    "server/erasure/store/health.py": "erasure",
    # The hold waits' note of the scopes whose release deletes rows of the documents table
    # names it; its statements read the waits alone.
    "server/erasure/store/hold_waits.py": "text",
    "server/erasure/store/mutations.py": "erasure",
    "server/erasure/store/predicates.py": "erasure",
    "server/erasure/store/org_deletions.py": "erasure",
    # The Words kept out list reads the label columns of the documents an entry's drops
    # name, to count only the drops in a document the caller's label condition admits.
    "server/erasure/store/speaker_suppressions.py": "label term",
    "server/erasure/store/stamped.py": "erasure",
    "server/erasure/store/steps_held.py": "erasure",
    "server/erasure/store/steps_index_vectors.py": "erasure",
    # An erasure of a label namespace reads the stored versions of the documents other
    # namespaces hold labelled with it, their revisions and originals, and deletes the
    # versions its plan admits with their chunks, a withheld copy's too; its count of the
    # reached versions it leaves counts every one.
    "server/erasure/store/steps_labels.py": "erasure",
    "server/erasure/store/steps_living_documents.py": "erasure",
    "server/erasure/store/steps_memory.py": "erasure",
    "server/erasure/store/steps_pg.py": "erasure",
    "server/insights/app/ops.py": "text",
    "server/insights/store/mentor.py": "count",
    "server/insights/store/provider_index.py": "text",
    "server/knowledge/api/models_knowledge.py": "text",
    "server/knowledge/api/models_sources.py": "text",
    "server/knowledge/app/bm25.py": "count",
    "server/knowledge/app/chunk_writes.py": "writer",
    "server/knowledge/app/download_routes.py": "listed",
    "server/knowledge/app/drafts.py": "listed",
    "server/knowledge/app/hit_documents.py": "listed",
    "server/knowledge/app/ingest_run.py": "listed",
    "server/knowledge/app/legal_holds.py": "text",
    "server/knowledge/app/lexical_leg.py": "text",
    # Names `loom.documents.access_keys` in a docstring; its statements are the access
    # sets store's below.
    "server/knowledge/app/mirror_access_sets.py": "text",
    "server/knowledge/app/past_time.py": "listed",
    "server/knowledge/app/pg_delivery.py": "writer",
    "server/knowledge/app/restore_reconcile.py": "listed",
    "server/knowledge/app/source_claims.py": "listed",
    "server/knowledge/app/source_controls.py": "text",
    "server/knowledge/app/search.py": "listed",
    "server/knowledge/app/speaker_documents.py": "text",
    "server/knowledge/app/vector_index_read.py": "listed",
    "server/knowledge/app/writes.py": "listed",
    "server/knowledge/domain/access_list.py": "text",
    "server/knowledge/domain/assigned_source.py": "text",
    "server/knowledge/domain/chunk_metadata.py": "text",
    "server/knowledge/domain/chunk_terms.py": "text",
    "server/knowledge/domain/docset.py": "text",
    "server/knowledge/domain/document_heads.py": "text",
    # `item_key_sql`'s text names the chunk rows it keys; it holds no statement.
    "server/knowledge/domain/facet_counts.py": "text",
    # Which namespaces store no vector in the chunk rows; it holds no statement.
    "server/knowledge/domain/vector_copy.py": "text",
    "server/knowledge/domain/legal_holds.py": "hold",
    "server/knowledge/domain/list_order.py": "text",
    "server/knowledge/domain/live_chunks.py": "text",
    # Pure: `serves_document` says whether a head serves a `loom.documents` row of a
    # given revision, and its text names the table for that row.
    "server/knowledge/domain/serving.py": "text",
    "server/knowledge/domain/vector_index.py": "text",
    # A mirror's access-set audit reads its live documents' access keys to find the copy
    # rows of one source whose set is not their document's; it serves no row.
    "server/knowledge/store/access_sets.py": "mirror, retirement and sync",
    # The copy of a namespace's documents into its content shard, a withheld copy's too, and
    # the counts it is checked by; it serves no row.
    "server/knowledge/store/content_cutover.py": "retirement and sync, count",
    # `import_copies` pages the live copies one import job wrote, under the source's key
    # range of the documents table.
    "server/knowledge/store/archive_imports.py": "retirement and sync",
    "server/knowledge/store/blobs.py": "writer",
    # A worker source's card check asks which of the hosts it names its copies' links
    # name: a flag per asked host, never a document. The card tags' leg reads an owner's
    # own copies, a withheld one too, to retag them.
    "server/knowledge/store/catalog.py": "retirement and sync, count",
    # The lexical leg's key set and its tie group are read under a search's scope.
    "server/knowledge/store/chunk_terms.py": "retirement and sync, count, "
    "through: knowledge.app.search._where",
    # The clear pass counts the vectors left in each partition and empties them in place:
    # it returns no row and names no document.
    "server/knowledge/store/chunk_vector_clear.py": "count",
    "server/knowledge/store/chunks.py": "store",
    # A recording source's link legs and the turn backfill read its documents' addresses,
    # a confirm and inspect count its transcripts, and inspect reads the precision of the
    # documents it lists; a recording or Drive source's copies are never withheld.
    "server/knowledge/store/discussion_turns.py": "retirement and sync, count",
    # A decision sample's candidate and linked documents are read under its draw's
    # withhold term.
    "server/knowledge/store/decision_strata.py": (
        "through: knowledge.app.decision_strata._drawn_rows"
    ),
    # A page's keys and sizes are read under its withhold term, and its text for the
    # keys the sizes' statement returned.
    "server/knowledge/store/document_grep.py": "through: knowledge.app.grep.run_grep",
    # A draft's state reads the live revision of the draft's own document.
    "server/knowledge/store/document_drafts.py": "writer",
    # A search's facet counts and a facets dataset's presence read the chunks under the
    # count set's terms, which `facet_reads.count_set` takes from a search's scope; the
    # mirror groups read them under that scope over the mirrors alone (`_admission`'s
    # `_filters_where(q, mirrors)`), not the count set. The groups and the admission term
    # read the mirrors' copies, each judged by its access list.
    "server/knowledge/store/document_facets.py": "through: knowledge.app.search._where, mirror",
    # The document check's broken anchors and inspect's anchor totals read the documents at
    # the anchors' addresses only to keep the anchors of a live document the label
    # condition admits; the check's places then pass the inspection's withheld filter.
    "server/knowledge/store/document_anchors.py": "label term",
    # A source's re-derivation pages its own copies' keys and counts them, and the alias
    # pass pages every item's key: no text, and a withheld copy is derived as any other.
    "server/knowledge/store/item_derive.py": "retirement and sync, count",
    # A removed document's purge deletes every version and copy, a withheld one too, and
    # its residue check counts what is left.
    "server/knowledge/store/document_purge.py": "retirement and sync, count",
    # A delete's refresh of the label heads copies the newest row each address still
    # stores, a withheld copy's too, and answers no row; `loom document-label-heads-fill`
    # copies every row the view never saw and counts the rows of each namespace and month.
    "server/knowledge/store/document_label_heads.py": "writer, offline",
    # The document check's statements, the near-duplicate rule's too: a report names no
    # address the inspection hides, and its counts count every live document.
    "server/knowledge/store/document_links.py": "through: knowledge.app.inspect._Inspect.named",
    # A stale_since page reads the documents its marks belong to only to keep those the
    # label condition admits; the list's document term carries the bound.
    "server/knowledge/store/document_marks.py": "through: "
    "knowledge.app.document_reads.run_checked_list",
    "server/knowledge/store/document_parses.py": "count, "
    "through: knowledge.app.inspect._Inspect.named",
    "server/knowledge/store/documents.py": "store",
    "server/knowledge/store/document_text.py": "store",
    # A facets dataset's statement reads the chunks under the count set's terms, which
    # `facet_reads.count_set` takes from a search's scope.
    "server/knowledge/store/facet_query.py": "through: knowledge.app.search._where",
    # The held list's page and the held values' count read the label heads of the held
    # rows' documents only to keep the rows the label condition admits; the count names
    # no document.
    "server/knowledge/store/held_items.py": "label term, count",
    "server/knowledge/store/inspect.py": "store",
    "server/knowledge/store/item_links.py": "through: knowledge.app.link_filters._not_linked",
    "server/knowledge/store/near_duplicates.py": "count, "
    "through: knowledge.app.inspect._Inspect.named",
    "server/knowledge/store/legal_holds.py": "hold",
    # After a Postgres restore, whether any document under a mirror's name is left.
    "server/knowledge/store/mirrors.py": "count",
    # A source's group evidence preview counts the access-list groups its copies in the
    # namespace's mirror name, and names no document.
    "server/knowledge/store/org_identity.py": "mirror, count",
    "server/knowledge/store/lexical.py": "through: knowledge.app.search._where",
    # A document's passages and its ingestions are read for the addresses these gave,
    # and the ingestions under another embedding model under a search's scope;
    # `retained_from` is a figure over the chunks the caller may read and `holds_imported`
    # a flag over the documents the caller may read.
    "server/knowledge/store/past_time.py": "through: knowledge.app.past_time._get_at, "
    "through: knowledge.app.past_time._get_revision, through: knowledge.app.past_time._kept, "
    "through: knowledge.app.past_time.passages_as_served, "
    "through: knowledge.app.search._where, "
    "through: knowledge.app.inspect._Inspect.listed, through: knowledge.app.inspect._Inspect.one, "
    "count",
    "server/knowledge/store/pg_documents.py": "store",
    "server/knowledge/store/restore.py": "writer",
    "server/knowledge/store/retired_purge.py": "retirement and sync",
    # A rolling source's sweep reads the addresses whose chunks outlived its window, a
    # withheld copy's too, to remove them.
    "server/knowledge/store/rolling.py": "retirement and sync",
    # Explain reads the namespace's own document at the item's address beside its mirrored
    # copies, and drops the rows a read withholds.
    "server/knowledge/store/source_access.py": "mirror, "
    "through: knowledge.app.access_explain._withheld",
    "server/knowledge/store/source_candidates.py": "through: knowledge.app.search._where, mirror",
    # A link check's read of the namespace's documents that store a link: the check keeps
    # only the matches the bound serves.
    "server/knowledge/store/source_documents.py": "mirror, through: knowledge.app.source_locate._served",
    # A source's retention plan reads its own copies, a withheld one too, to delete those
    # past it.
    "server/knowledge/store/source_governance.py": "retirement and sync",
    # A source's sync, retirement and worker turns read its copies, a withheld one too;
    # inspect drops the documents a read leaves out before it names them.
    "server/knowledge/store/sources.py": "worker, retirement and sync, count, "
    "through: knowledge.app.sources._served_documents",
    # A speaker preview's statements find one person's words wherever the erasure that
    # follows it reaches, a withheld copy too.
    "server/knowledge/store/speaker_matches.py": "erasure",
    "server/knowledge/store/tune.py": "store",
    # The vector copy's rows of the chunks a write copies, picked as the chunk copy picks,
    # and a namespace's count of chunk rows. A write's stored vectors of the inputs it
    # embeds (a vector, never a document's text), and the copy rows of the chunks a
    # search's scope selects or a page read at their keys. A derived shadow's fill copies
    # the vectors of its chunk rows, a withheld copy's too, and the fill and the re-stamp
    # read the keys of its chunk rows to delete the copy rows of chunks gone meanwhile.
    "server/knowledge/store/vector_copy.py": "writer, retirement and sync, count, "
    "through: knowledge.app.search._where",
    "server/knowledge/store/vector_index.py": "writer",
    # The vector method watch counts each scope's chunk rows of the serving model, every
    # org's at once, and names no document.
    "server/knowledge/store/vector_method_watch.py": "count",
    "server/knowledge/workers/blob_gc.py": "text",
    "server/knowledge/workers/chunk_terms.py": "text",
    "server/knowledge/workers/chunk_vector_clear.py": "text",
    "server/knowledge/workers/retired_purge.py": "text",
    # A declassify and the labelled lists name the document table to tell a row's kind;
    # their statements are the store's below.
    "server/memory/app/declassify.py": "text",
    "server/memory/app/declassify_places.py": "text",
    "server/memory/app/labelled_list.py": "text",
    "server/memory/store/curator.py": "count",
    # A declassify's selection, the lists' pages and a Declared complete write's head serve
    # a document's title only when `Reader.admits` finds its address served; a cited
    # document's head is read only for the addresses `_derived` kept. A confirm reads the
    # heads it rewrites, and the counts, runs and label sets name no document.
    "server/memory/store/declassify.py": "writer, count, "
    "through: memory.app.declassify.Reader.admits, through: memory.app.labelled_list._derived",
    # The decision cascade reads whether each edge's document is stored live, a withheld
    # copy included: a copy withheld is not removed, so the decisions mined from it stay.
    # The fingerprints and the orphan check are figures over the namespace.
    "server/memory/store/decision_sources.py": "retirement and sync, count",
    # A decision sample's precision candidates keep the decisions whose first document a
    # read serves, under its draw's withhold term.
    "server/memory/store/decision_sample.py": (
        "through: knowledge.app.decision_strata._drawn_rows"
    ),
    # The removal summary's upkeep counts the rows of a target and its shadow that carry
    # each removal entry, and reads which entries they carry; it answers no row.
    "server/memory/store/label_removals.py": "count",
    "server/memory/store/learnings.py": "count",
    # A derived shadow's served rows and current documents, counted by label set.
    "server/memory/store/reads.py": "count",
    "server/memory/store/term_freq.py": "count",
    "server/observability/integrity_census.py": "count",
    "server/observability/state_inputs.py": "text",
    "server/settings/catalog.py": "text",
    "server/storage/retention_overrides.py": "text",
    "server/storage/retention_state.py": "text",
    # A tracker binding on Loom's store reads its items' documents and the owners of its
    # links under the read scope's condition, which carries the withhold's term.
    "server/tracker/domain/store_loom.py": "through: tracker.app.loom_gate.read_scope",
}

_TABLE = re.compile(r"\bloom\.(documents|chunks)\b")
_BOUND = frozenset(
    {
        "server.knowledge.app.copy_freshness.hidden",
        "server.knowledge.app.copy_freshness.kept",
        "server.knowledge.app.copy_freshness.kept_at",
        "server.knowledge.app.copy_freshness.served",
        "server.knowledge.app.copy_freshness.withheld",
        "server.knowledge.app.copy_freshness.withheld_for",
    }
)
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _store_name(path: str) -> str:
    return path.removeprefix("server/").removesuffix(".py").replace("/", ".")


def _dotted(path: Path) -> str:
    """`server/knowledge/app/query.py` as `server.knowledge.app.query`."""
    parts = path.relative_to(ROOT).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


@cache
def public_functions() -> dict[str, frozenset[str]]:
    """The public functions each store module defines at its top level."""
    out = {}
    for path in STORES:
        tree = ast.parse((ROOT / path).read_text())
        out[_store_name(path)] = frozenset(
            node.name
            for node in tree.body
            if isinstance(node, _DEFS) and not node.name.startswith("_")
        )
    return out


@dataclass
class Found:
    """What one function references: reads of the store, the bound, and other functions;
    and the module it is in, as a dotted name under `server`."""

    reads: set[str] = field(default_factory=set)
    bound: bool = False
    calls: set[str] = field(default_factory=set)
    module: str = ""


def walk_module(module: str, source: str, reads: dict[str, frozenset[str]]) -> dict[str, Found]:
    """Each function of `module` (a dotted name under `server`) with what it references.
    `reads` maps a store module's name under `server` to its reading functions. A
    reference counts whether it is called or passed on, through a module alias, a name
    imported from the module or the dotted module itself, in the function or in one
    nested in it."""
    tree = ast.parse(source)
    package = module.rsplit(".", 1)[0]
    targets: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    targets[alias.asname] = alias.name
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                up = package.split(".")
                up = up[: len(up) - (node.level - 1)]
                base = ".".join([*up, base] if base else up)
            for alias in node.names:
                targets[alias.asname or alias.name] = f"{base}.{alias.name}"
    top = {node.name for node in tree.body if isinstance(node, (*_DEFS, ast.ClassDef))}

    def resolved(node: ast.AST, cls: str) -> str:
        """The dotted name an expression refers to, or ''."""
        chain: list[str] = []
        while isinstance(node, ast.Attribute):
            chain.append(node.attr)
            node = node.value
        if not isinstance(node, ast.Name):
            return ""
        chain.reverse()
        if node.id in ("self", "cls") and cls:
            return ".".join([module, cls, *chain])
        if node.id in targets:
            return ".".join([targets[node.id], *chain])
        if node.id in top:
            return ".".join([module, node.id, *chain])
        return ".".join([node.id, *chain])

    out: dict[str, Found] = {}

    def visit(owner: str, body: list[ast.AST], cls: str) -> None:
        found = out.setdefault(owner, Found(module=module.removeprefix("server.")))
        for stmt in body:
            for node in ast.walk(stmt):
                if not isinstance(node, (ast.Attribute, ast.Name)):
                    continue
                name = resolved(node, cls)
                if not name.startswith("server."):
                    continue
                if name in _BOUND:
                    found.bound = True
                store, _, function = name.removeprefix("server.").rpartition(".")
                if function in reads.get(store, ()):
                    found.reads.add(f"{store}.{function}")
                else:
                    found.calls.add(name.removeprefix("server."))

    name = module.removeprefix("server.")
    rest: list[ast.AST] = []
    for node in tree.body:
        if isinstance(node, _DEFS):
            visit(f"{name}.{node.name}", [node], "")
        elif isinstance(node, ast.ClassDef):
            inner: list[ast.AST] = []
            for member in node.body:
                if isinstance(member, _DEFS):
                    visit(f"{name}.{node.name}.{member.name}", [member], node.name)
                else:
                    inner.append(member)
            visit(f"{name}.{node.name}", inner, node.name)
        else:
            rest.append(node)
    visit(name, rest, "")
    return out


@cache
def walked() -> dict[str, Found]:
    """Every function under `server/` outside the store packages: the app, worker,
    transport and command-line modules of every plane, and the modules beside them. A
    store module's own statements are pinned by `TABLE_MODULES`."""
    out: dict[str, Found] = {}
    for path in sorted(SERVER.rglob("*.py")):
        if "store" in path.relative_to(SERVER).parts[:-1]:
            continue
        out.update(walk_module(_dotted(path), path.read_text(), READS))
    return out


def readers() -> dict[str, set[str]]:
    """The functions that reference a reading function of a store, with what they read."""
    return {name: found.reads for name, found in walked().items() if found.reads}


def applies_bound(found: Found) -> bool:
    """Whether the function references the bound or a function listed in APPLIES."""
    return found.bound or bool(found.calls & APPLIES)


def chain_ends(name: str, found: dict[str, Found], applies: frozenset[str] = APPLIES) -> set[str]:
    """Where the chains of calls that reach `name` end. A caller in `applies` ends its
    chain. A caller in the module of `name` that is not in `applies` is followed to its
    own callers. Any other function ends its chain unlisted: one of another module, or
    one that nothing calls."""
    ends: set[str] = set()
    seen, todo = {name}, [name]
    while todo:
        callee = todo.pop()
        callers = {caller for caller, refs in found.items() if callee in refs.calls}
        if not callers and callee != name:
            ends.add(callee)
        for caller in callers - seen:
            if caller in applies or found[caller].module != found[name].module:
                ends.add(caller)
            else:
                seen.add(caller)
                todo.append(caller)
    return ends


def table_modules() -> set[str]:
    """The modules under `server/` whose text names one of the two tables."""
    return {
        path.relative_to(ROOT).as_posix()
        for path in sorted(SERVER.rglob("*.py"))
        if _TABLE.search(path.read_text())
    }


_HOW = (
    "Apply the bound before the store is asked (`copy_freshness.hidden` for one "
    "address, `copy_freshness.served` for a list of them, `copy_freshness.withheld` for "
    "a statement over many) and add the function "
    "to APPLIES, or add it to EXEMPT with one of REASONS."
)


def test_every_public_function_of_the_document_stores_is_classified() -> None:
    for store, public in public_functions().items():
        reads, others = READS.get(store, frozenset()), NOT_READS.get(store, frozenset())
        assert not reads & others, f"{store}: in READS and in NOT_READS: {sorted(reads & others)}"
        assert sorted(public - reads - others) == [], (
            f"{store}: add each new function to READS when it returns documents, chunks, "
            "their addresses, their heads or a figure over them, else to NOT_READS"
        )
        assert sorted((reads | others) - public) == [], f"{store}: no longer defined"
    assert set(READS) == set(NOT_READS) == set(public_functions())


def test_every_reader_of_the_document_store_applies_the_bound_or_is_exempt() -> None:
    found = walked()
    assert sorted(APPLIES & set(EXEMPT)) == [], "listed as applying the bound and as exempt"
    unlisted = {
        name: sorted(reads)
        for name, reads in readers().items()
        if name not in APPLIES and name not in EXEMPT
    }
    assert unlisted == {}, f"these read the document store and are on neither list. {_HOW}"
    assert sorted(APPLIES - set(found)) == [], "listed in APPLIES and no longer defined"
    unbound = sorted(name for name in APPLIES if not applies_bound(found[name]))
    assert unbound == [], (
        "listed in APPLIES, yet none of these calls copy_freshness.hidden, "
        f"copy_freshness.served, copy_freshness.withheld or a function of APPLIES. {_HOW}"
    )
    stale = sorted(name for name in EXEMPT if name not in readers())
    assert stale == [], "listed in EXEMPT and no longer a reader of the document store"


def test_every_exemption_has_a_reason() -> None:
    found = walked()
    for name, entry in EXEMPT.items():
        reason, callers = (entry, ()) if isinstance(entry, str) else (entry[0], entry[1:])
        assert reason in REASONS, f"{name}: {reason!r} is not one of REASONS"
        if reason != "inner":
            assert callers == (), f"{name}: only an `inner` entry names callers"
            continue
        assert callers, f"{name}: an `inner` entry names the listed functions that reach it"
        ends = chain_ends(name, found)
        assert ends == set(callers), (
            f"{name}: `inner` holds only while every chain of calls that reaches it ends "
            f"at a function named in the entry; the chains end at {sorted(ends)}"
        )
        for caller in callers:
            assert caller in APPLIES, f"{name}: {caller}, which reaches it, must be in APPLIES"


def test_every_module_that_names_the_document_tables_is_known() -> None:
    named = table_modules()
    assert sorted(named - set(TABLE_MODULES)) == [], (
        "these modules name loom.documents or loom.chunks and are not in TABLE_MODULES: a "
        "statement that reads documents or chunks goes through a walked store, or its "
        f"module is listed with why it may see a withheld copy. {_HOW}"
    )
    assert sorted(set(TABLE_MODULES) - named) == [], "listed and names neither table now"
    listed = APPLIES | set(EXEMPT)
    for module, why in TABLE_MODULES.items():
        dotted = module.removeprefix("server/").removesuffix(".py").replace("/", ".")
        if why == "store":
            assert module in STORES, f"{module}: `store` is for the modules of STORES"
        elif why == "listed":
            assert any(name.startswith(f"{dotted}.") for name in listed), (
                f"{module}: `listed` needs a function of it in APPLIES or EXEMPT"
            )
        elif why != "text":
            for part in why.split(", "):
                if part.startswith("through: "):
                    through = part.removeprefix("through: ")
                    assert through in APPLIES, f"{module}: {through!r} is not in APPLIES"
                    continue
                assert part in REASONS and part != "inner", (
                    f"{module}: {part!r} is not a reason a module may give"
                )
    assert sorted(set(STORES) - set(TABLE_MODULES)) == []


_FIXTURE = """
from server.knowledge.app import copy_freshness
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.chunks import list_for_doc as chunks_of


async def direct(org, namespace, uri):
    from server.knowledge.store import documents

    return await documents.get_one(org, namespace, uri)


async def through_an_alias(org, namespace, uris):
    return await documents_repo.get_many_by_uris(org, namespace, uris)


async def by_an_imported_name(org, namespace, uri):
    return await chunks_of(org, namespace, uri)


class Reader:
    async def method(self, org, namespace, uri):
        if await self.checked(org, namespace, uri):
            return None
        return await documents_repo.get_one(org, namespace, uri)

    async def checked(self, org, namespace, uri):
        return await copy_freshness.hidden(org, namespace, uri)


async def nested(org, namespace, uris):
    async def one(uri):
        return await documents_repo.document_heads(org, namespace, [uri])

    return [await one(uri) for uri in uris]


async def passed_on(run):
    return await run(documents_repo.live_versions)


async def a_write(row):
    await documents_repo.insert_one(row)
"""


def test_the_walk_sees_each_kind_of_call() -> None:
    """A direct call, a call through an imported alias, a method of a class, a call
    inside a nested function and a function passed on are each found, and a write is
    not: a change to the walk cannot make it blind."""
    found = walk_module("server.fixture.app.sample", _FIXTURE, READS)
    documents = "knowledge.store.documents"
    reads = {name.removeprefix("fixture.app.sample."): f.reads for name, f in found.items()}
    assert reads == {
        "fixture.app.sample": set(),  # the code outside every function
        "direct": {f"{documents}.get_one"},
        "through_an_alias": {f"{documents}.get_many_by_uris"},
        "by_an_imported_name": {"knowledge.store.chunks.list_for_doc"},
        "Reader": set(),
        "Reader.method": {f"{documents}.get_one"},
        "Reader.checked": set(),
        "nested": {f"{documents}.document_heads"},
        "passed_on": {f"{documents}.live_versions"},
        "a_write": set(),
    }
    assert found["fixture.app.sample.Reader.checked"].bound
    assert not found["fixture.app.sample.Reader.method"].bound
    assert "fixture.app.sample.Reader.checked" in found["fixture.app.sample.Reader.method"].calls
    assert not found["fixture.app.sample.direct"].bound


_CHAIN = """
from server.knowledge.app import copy_freshness
from server.knowledge.store import pg_documents


async def page(org, keys):
    return await _batch(org, await copy_freshness.kept_at(org, keys))


async def _batch(org, keys):
    return await _heads(org, keys)


async def _heads(org, keys):
    return await pg_documents.serving(org, keys)
"""

_UNBOUND = """

async def unbound(org, keys):
    return await _batch(org, keys)
"""

_ELSEWHERE = """
from server.fixture.app import sample
from server.knowledge.app import copy_freshness


async def bound(org, namespaces, keys):
    await copy_freshness.withheld(org, namespaces)
    return await relay(org, keys)


async def relay(org, keys):
    return await sample._batch(org, keys)
"""


def test_an_inner_chain_ends_at_a_listed_function_or_names_what_breaks_it() -> None:
    """A reader two calls below the function that applied the bound is reached through
    that function alone. A function of its module that reaches it without the bound ends
    a chain unlisted, and so does a caller in another module, whose own callers are not
    followed: an `inner` entry that names only listed functions then fails."""
    heads, page = "fixture.app.sample._heads", "fixture.app.sample.page"
    listed = frozenset({page, "fixture.app.other.bound"})
    found = walk_module("server.fixture.app.sample", _CHAIN, READS)
    assert chain_ends(heads, found, listed) == {page}
    found = walk_module("server.fixture.app.sample", _CHAIN + _UNBOUND, READS)
    assert chain_ends(heads, found, listed) == {page, "fixture.app.sample.unbound"}
    found = walk_module("server.fixture.app.sample", _CHAIN, READS)
    found |= walk_module("server.fixture.app.other", _ELSEWHERE, READS)
    assert chain_ends(heads, found, listed) == {page, "fixture.app.other.relay"}

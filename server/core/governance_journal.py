"""The governance journal's write side: the outbox, and the rule every removal follows.

A removal takes served rows out of a table that can hold memory content (the erasure
census's `content_tables`) at a caller's request: a delete, a clear, a demote, a redaction,
a source, collection or namespace removal, an erasure, a background retirement. It writes one
restrictive record to the governance outbox before its first write (`removal`), so a
restore that reaches a point after it can take the rows out again. Inside the removal its
ClickHouse inserts are quorum inserts and its mutations wait for every active replica
(`ch.quorum_writes`). A removal whose head commits in Postgres writes its record in that
transaction instead (`commit_pending`), and under the ClickHouse authority a document or
memory removal has its store write it once the store's own refusals passed, right before
its first write (`record_pending`: the document store, the memory write fence), so a
tombstone the store refuses leaves none.

The outbox follows the memory authority: Postgres under the Postgres authority, else
ClickHouse (`outbox_store`). With no journal store configured no record is written, and
the write rule holds all the same.

Every delete path on a content table has an entry in `REMOVAL_PATHS`: a removal, which
records, or a replace or housekeeping delete, which says why it needs no record (a newer
version supersedes the row, or no reader is served it). A unit test finds each function
that deletes from a content table, through its own statements, the constants it names or
a delete helper it calls with the table, and fails until its path is classified and holds
those tables (`tests/unit/test_governance_removal_paths.py`);
docs/architecture/governance-journal.md describes the rule.

Core imports no plane: callers pass their actor, identity and the ids of a record's body.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import re
import sys
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from itertools import chain
from typing import Any, Final, Literal

from server.core import ch, pg
from server.core.error_summary import error_summary
from server.core.errors import GovernanceOutboxUnavailable
from server.core.governance_fields import (
    GOVERNANCE_TABLES,
    GOVERNED_FIELDS,
    ORDINARY_FIELDS,
    TABLE_KEYS,
    TOMBSTONES,
    UNREAD,
    Effect,
    FiledOn,
    classify,
    record_key,
    record_place,
    rows_by_key,
    unclassified_fields,
)
from server.core.logging_config import request_id_var
from server.core.sql_comments import LEADING_COMMENTS
from server.core.store import governance_outbox as outbox
from server.core.vectors.index.classes import CLASS_INDEXES
from server.settings import settings

log = logging.getLogger(__name__)

DeleteClass = Literal["removal", "replace", "housekeeping"]
Via = Literal["op", "route", "worker", "cli"]

# A PathRule's tables: every content table.
ALL: Final = "*"
# not a setting: a record is ids, hashes and offsets, so a larger body is a caller's bug
BODY_MAX_BYTES: Final = 16_384
# not a setting: as BODY_MAX_BYTES; a long list is paged (`paged`)
BODY_MAX_IDS: Final = 500
# The most ids one body of a paged list holds (`paged`): 200 SHA-256 hex digests with their
# quotes and commas take 13.4 KB. A page of longer ids holds fewer, cut at BODY_MAX_BYTES.
BODY_PAGE_IDS: Final = 200
# A free-text value up to this many bytes of JSON is recorded as given, a longer one by
# its SHA-256 and length (`text_field`).
# not a setting: as BODY_MAX_BYTES, which it keeps a body under
TEXT_RECORD_MAX: Final = 4096
# The kinds whose body may pass BODY_MAX_BYTES, in bytes: an erasure's request keeps its
# scope whole up to this bound less BODY_MAX_BYTES (`text_field`), since a replay after a
# restore runs the erasure again from it. A speaker scope selecting one label in a
# document takes the document's address and 76 bytes, so 5,000 such documents fit while
# their addresses average up to 130 characters.
# not a setting: as BODY_MAX_BYTES
BODY_BOUNDS: Final[Mapping[str, int]] = {"erasure.request": 1_048_576}
# Keys that would carry memory or document text, refused at any depth of a body.
CONTENT_KEYS: Final = frozenset({"content", "text", "title", "summary", "query", "prompt"})
# Keys whose values name a person, sealed at any depth of a record under the month key of
# its append once the journal takes it (`governance_journal_store`): ids, the governance
# tables' columns that name who made, holds or owns a row, a requester (an erasure's, a
# source rule's) and the digest a long one is named by (`text_field`), an erasure's scope,
# a blacklist pattern, the person columns of a keep-out entry's row record, and a source's
# audience bindings, whose members hold a digest of their accountable person's login
# handle. A person hash is salted by the org alone, so a guessed email would reverse it;
# sealed, it reads only while its month key exists.
SEALED_KEYS: Final = frozenset(
    {
        "actor",
        "requester",
        "requester_sha256",
        "user_id",
        "subject",
        "subjects",
        "email",
        "emails",
        "contact_email",
        "user_name",
        "principal",
        "person_id",
        "members",
        "owner",
        "owner_email",
        "owner_subject",
        "created_by",
        "accepted_by",
        "granted_by",
        "linked_by",
        "placed_by",
        "released_by",
        "removed_by",
        "revoked_by",
        "updated_by",
        "registrant_subject",
        "worker_subject",
        "sa_subject",
        "scope_value",
        "pattern",
        "email_sha256",
        "slack_id_sha256",
        "name_sha256",
        "title_token_sha256",
        "uid_sha256",
        "form_sha256",
        "selected",
        "audience_admission",
    }
)
# A keep-out entry's columns that hold document and item address hashes, not a person's:
# kept plain in the journal. A person-hash column of `loom.speaker_suppressions` is in one
# of the two sets (tests/unit/test_governance_journal_notes.py reads the schema).
PLAIN_ADDRESS_KEYS: Final = frozenset(
    {"retitled_sha256", "kept_titles", "added_sha256", "unit_sha256"}
)
# The namespace of the deterministic record ids: a removal's that may be recorded again
# and an evidence record's (`stable_record_id`), and the genesis, coverage and rotation
# records' (`governance_journal_store.genesis_id`, `coverage_id`, `rotation_id`).
OUTBOX_NS: Final = uuid.UUID("5f0c2e3a-6d4b-5e7f-9a1b-2c3d4e5f6a7b")
# The body key of a governed write's records that names the write: one id each
# `governed_write` call draws, which its restrictive and widening records share. The
# request id cannot tell two writes apart: a caller may send one `X-Request-Id` on every
# call.
WRITE_ID: Final = "write_id"
# The records that change nothing and are kept as evidence: a sealed audit checkpoint, an
# evidence pack's manifest, an erasure's completion, an applied `loom reconcile` and a
# step of a source consolidation, whose removal records itself. `evidence_change` builds
# each one `restrictive`, since it widens nothing, under a `stable_record_id` that every
# attempt at it shares. A restore never applies one: it is read when the journal is
# checked against what the stores hold.
EVIDENCE_KINDS: Final = frozenset(
    {
        "audit.checkpoint",
        "compliance.export",
        "erasure.receipt",
        "restore.reconciled",
        "source_consolidation",
    }
)


@dataclass(frozen=True)
class Change:
    """One governance record. `body` holds ids, offsets, filters and org-salted person
    hashes, never memory content (`canonical`)."""

    kind: str
    effect: Effect
    org: str
    namespace: str
    filed_on: FiledOn
    body: Mapping[str, Any]
    change_id: str = ""  # '' -> the request id, else a fresh id
    actor: str = ""
    config_generation: str = ""  # the configuration generation it applied ('' for none)
    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"
    record_id: str = field(default_factory=lambda: str(uuid.uuid4()))


@dataclass(frozen=True)
class PathRule:
    """How a delete path on content tables is journalled.

    A `removal` with a `kind` records before its writes; one with `through` is recorded by
    the nested removal it calls. A `replace` or `housekeeping` delete records nothing, and
    its `reason` says why."""

    cls: DeleteClass
    tables: frozenset[str]  # census names ("loom.memory", "pg:loom.memory_current") or {ALL}
    via: Via | tuple[Via, ...]  # what runs it, named in the reference page's table
    kind: str = ""
    through: str = ""
    reason: str = ""
    # The governance tables it deletes or rewrites with its scope's content, besides those
    # `tables` names: an erasure's and an org deletion's record covers every row of them.
    governance: frozenset[str] = frozenset()


# Every content table of a shard a dropped namespace leaves (`content_passes.DROPPED`, less
# the tables holding ids and times alone): what the masking pass and a restore delete whole.
_SHARD_CONTENT = frozenset(
    f"content.{t}"
    for t in (
        "heads",
        "segments",
        "vectors",
        "vector_codes",
        "vector_codes_org",
        "vector_centres",
        "chunk_terms",
        "postings",
        "pair_postings",
        "term_df",
        "term_changes",
        "document_blobs",
        "held_keys",
        "sync_entries",
        "access_groups",
        "access_members",
        "access_principal_groups",
        "datasets",
        "dataset_rows",
        "discussion_turns",
        "document_parses",
        "document_anchors",
        "document_facets",
        "document_facet_items",
        "document_links",
        "document_link_targets",
        "document_marks",
        "document_mark_events",
        "document_open_marks",
        "item_derivations",
        "knowledge_held_items",
        "item_links",
        "item_link_ends",
        "address_aliases",
        "address_alias_owners",
        "link_audit_labels",
    )
)

_MEMORY = frozenset(
    {
        "loom.memory",
        "loom.memory_embeddings",
        "loom.memory_vectors",
        "pg:loom.memory_current",
    }
)
# A memory's delete retires what it derived too: a procedure's run ledger.
_MEMORY_RETIRE = _MEMORY | {"loom.procedure_runs"}
_DOCUMENTS = frozenset(
    {
        "loom.documents",
        "loom.chunks",
        "loom.chunk_vectors",
        "loom.chunk_vectors_2",
        "loom.chunk_vectors_3",
        "loom.chunk_vectors_4",
        "loom.chunk_terms",
        "loom.chunk_ivf",
        "pg:loom.knowledge_heads",
    }
)
_CONVERSATIONS = frozenset(
    {
        "loom.conversations",
        "loom.conversation_threads",
        "loom.conversation_embeddings",
        "pg:loom.conversation_threads",
    }
)

# A namespace's shared copy of a memory, and its search vector.
_SHARED = frozenset(
    {
        "loom.shared",
        "loom.shared_versions",
        "loom.memory_embeddings",
        "loom.memory_vectors",
        "pg:loom.shared_current",
        "pg:loom.shared_sources",
    }
)
_DATASETS = frozenset({"loom.datasets", "loom.dataset_rows", "pg:loom.knowledge_datasets"})
# A document's removal takes its published datasets with it.
_DOCUMENT_REMOVAL = _DOCUMENTS | _DATASETS
# A source's removal takes its copies, its registry rows, its listings and, for an
# observed source, who presented to it and what their accounts listed; its presenter
# sets stay with the mirror.
_SOURCES = _DOCUMENT_REMOVAL | {
    "loom.knowledge_sources",
    "loom.knowledge_source_listings",
    "loom.knowledge_source_presenters",
    "loom.knowledge_presenter_listing",
}
_EVERY = frozenset({ALL})
# Each vector class's graph index table and its staging table, and its state table.
_CLASS_GRAPHS = frozenset(
    table for spec in CLASS_INDEXES.values() for table in (spec.index_table, spec.staging_table)
)
_CLASS_STATES = frozenset(spec.state_table for spec in CLASS_INDEXES.values())
# The Postgres tables an authority migration's pre-copy holds a scope's content in
# (`authority_copy.SCOPE_TABLES`); its journal floor (`SUMMARY_TABLES`) holds none.
_AUTHORITY_COPY = frozenset(
    {
        "pg:loom.knowledge_datasets",
        "pg:loom.knowledge_heads",
        "pg:loom.memory_current",
    }
)

# What a purge below a floor deletes: every row and original of a document's versions
# below it, their extractor audit samples and the decision sample rows pinned to them, and
# the link, alias and facet keys the owner no longer asserts, with the target checks of
# those links. A version's rows in an index build's staging table leave with the build's
# drop, as its index rows do.
_DOCUMENT_PURGE = _DOCUMENT_REMOVAL | {
    "loom.chunk_vectors_staging",
    "loom.document_blobs",
    "loom.blob_uploads",
    "loom.decision_strata",
    "loom.discussion_turns",
    "loom.document_anchors",
    "loom.document_parses",
    "loom.knowledge_held_items",
    "loom.item_links",
    "loom.item_link_ends",
    "loom.link_target_checks",
    "loom.address_aliases",
    "loom.address_alias_owners",
    "loom.document_facets",
    "loom.document_facet_items",
    "loom.link_audit_labels",
    "pg:loom.document_catalog",
    "pg:loom.document_uploaders",
    "pg:loom.knowledge_deliveries",
    "pg:loom.knowledge_jobs",
    "pg:loom.knowledge_published",
}


def _removal(
    tables: frozenset[str], via: Via = "op", governance: frozenset[str] = frozenset()
) -> PathRule:
    return PathRule("removal", tables, via, governance=governance)


# Path id -> rule. A recording removal's kind is its path id.
_PATHS: dict[str, PathRule] = {
    # -- removals: a record before the first write
    "memory.delete": _removal(_MEMORY_RETIRE),
    "memory.delete_version": _removal(_MEMORY_RETIRE),
    "memory.clear": _removal(_MEMORY),
    "memory.demote": _removal(_SHARED),
    # The version's text and every row derived from it: search documents, excerpts, the
    # operands stated beside its text, kind records and the decision proposals built on
    # them, cached answers and precedents that quote the key, link suggestions, and what
    # agents asked to change on the memory.
    "memory.redact": _removal(
        frozenset(
            {
                "loom.memory",
                "loom.memory_embeddings",
                "loom.memory_chunks",
                "loom.derived_facts",
                "loom.memory_records",
                "loom.memory_record_versions",
                "loom.memory_record_fields",
                "loom.memory_record_conflicts",
                "loom.decision_proposals",
                "loom.memory_suggestions",
                "loom.memory_change_requests",
                "loom.code_answers",
                "loom.llm_response_cache",
                "loom.memory_ask_precedents",
                "pg:loom.memory_current",
                "pg:loom.memory_redactions",
                "pg:loom.memory_vector_stage",
                "pg:loom.records",
            }
        )
    ),
    "knowledge.delete": _removal(_DOCUMENT_REMOVAL),
    "knowledge.bulk_delete": _removal(_DOCUMENT_REMOVAL),
    "knowledge.move.source": _removal(_DOCUMENT_REMOVAL),
    "knowledge.source.remove": _removal(_SOURCES),
    "knowledge.source_retire": _removal(_SOURCES, "worker"),
    # The versions below a meeting map's head that still name a person its namespace's
    # attribution opt-out lists; recorded by address hash for each page of maps. Run by
    # the source governance worker's opt-out leg, and by the rewrite a confirmed list or a
    # meeting moved in starts after its op answers.
    "namespace.attribution_opt_out": _removal(_DOCUMENT_PURGE, "worker"),
    # A namespace admin's purge of a held value: the document's versions below the
    # rewrite that masks it, and the older versions of the value's row, which hold it
    # sealed; recorded by the document's address hash and the item id.
    "knowledge.source.held": _removal(_DOCUMENT_PURGE),
    # The read receipts of the copies of a rolling source whose credential was revoked,
    # by the copies' addresses or the source's id, in both receipt stores of each
    # namespace that files them; recorded by the source and the addresses' hashes. Run by
    # the source governance worker's revocation leg, and by its release leg for a copy a
    # hold kept.
    "knowledge.revocation_receipts": _removal(
        frozenset({"loom.read_receipts", "loom.read_receipts_private"}), "worker"
    ),
    "conversation.unsave": _removal(
        frozenset(
            {"loom.conversations", "loom.conversation_embeddings", "pg:loom.conversation_states"}
        )
    ),
    "working_memory.delete": _removal(frozenset({"loom.working_memory", "pg:loom.working_memory"})),
    "session.brief_delete": _removal(
        frozenset(
            {"loom.session_briefs", "loom.session_brief_revisions", "loom.session_brief_marks"}
        )
    ),
    "skill.delete": _removal(frozenset({"loom.skills"})),
    "connected_account.remove": _removal(
        frozenset({"loom.connected_accounts", "loom.knowledge_sources"})
    ),
    # The source worker accounts, enrollment challenges, reader links and worker source
    # rows a revoked owner held before the revocation's cutoff, deleted when the directory
    # deletes the owner and again by `loom reconcile` after a Postgres restore; recorded
    # by the owner and the cutoff. Not `connected_account.remove`, whose record names one
    # account's connection.
    "source_worker.owner_delete": _removal(
        frozenset(
            {
                "loom.knowledge_sources",
                "pg:loom.mcp_worker_accounts",
                "pg:loom.mcp_worker_enrollment_challenges",
                "pg:loom.mcp_worker_source_readers",
            }
        ),
        "route",
    ),
    "blacklist.sweep": _removal(frozenset({"loom.memory", "pg:loom.memory_current"})),
    "facts.expire_by_adapter": _removal(
        frozenset({"loom.entity_triples", "loom.entity_triple_memories"})
    ),
    "collection.delete": _removal(_EVERY),
    "code.repo.remove": _removal(_EVERY),
    "code.repo.remove_all": _removal(_EVERY),
    "namespace.delete": _removal(_EVERY),
    "erasure.request": _removal(_EVERY, governance=GOVERNANCE_TABLES),
    # recorded by the org_delete job once an org's stop wait ends, before its first erase
    "org.delete": _removal(_EVERY, "worker", GOVERNANCE_TABLES),
    # -- removals another removal records
    "conversation.delete": PathRule(
        "removal",
        _CONVERSATIONS,
        "op",
        through="erasure.request",
        reason="the session erasure saga it opens records it",
    ),
    "namespace.gc": PathRule(
        "removal",
        _EVERY,
        "worker",
        through="erasure.request",
        reason="erases idle bench namespaces through erasure requests, each of which records it",
    ),
    "tracker.source.remove": PathRule(
        "removal",
        _EVERY,
        "op",
        through="namespace.delete",
        reason="each of the source's namespaces is removed by namespace.delete, which records it",
    ),
    # -- replace: a newer row serves in the removed row's place
    "memory.move": PathRule(
        "replace",
        _MEMORY_RETIRE,
        "op",
        reason=(
            "the moved copy is the row a restore lacks; the source key stays live in a "
            "restore, as the recovery point left it"
        ),
    ),
    "memory.move_to_team": PathRule(
        "replace",
        _MEMORY_RETIRE,
        "op",
        reason=(
            "the team's memory is the row a restore lacks; the private note stays live in a "
            "restore, as the recovery point left it"
        ),
    ),
    "memory.consolidate": PathRule(
        "replace",
        _MEMORY,
        "op",
        reason="the summary serves in the members' place; a restore leaves the members live",
    ),
    "knowledge.reingest": PathRule(
        "replace",
        _DOCUMENT_REMOVAL
        | {
            "loom.discussion_turns",
            "loom.document_blobs",
            "loom.knowledge_held_items",
            "pg:loom.document_catalog",
            "pg:loom.knowledge_deliveries",
            "pg:loom.knowledge_published",
        },
        "op",
        reason=(
            "a new version supersedes the old one, or a writer takes back its own write; "
            "a restore keeps the version the recovery point held"
        ),
    ),
    # The versions below a chat document's rewrite: run by the source governance worker's
    # thread leg, which cuts the messages past the source's retention, and by the chat
    # sync once a write dropped messages the stored version held.
    "knowledge.rewrite_purge": PathRule(
        "replace",
        _DOCUMENT_PURGE,
        "worker",
        reason=(
            "the rewrite serves in place of the versions below it; a restore keeps the "
            "versions the recovery point held, and the purges owed there run again"
        ),
    ),
    # Under the Postgres authority the write-back is a head and the delivery that
    # publishes it.
    "knowledge.restore_undo": PathRule(
        "replace",
        frozenset({"loom.documents", "pg:loom.knowledge_heads", "pg:loom.knowledge_deliveries"}),
        "op",
        reason=(
            "takes back a document restore's own write-back; the delete that first retired "
            "the document recorded it"
        ),
    ),
    "conversation.state_reconcile": PathRule(
        "replace",
        frozenset(
            {
                "loom.conversations",
                "loom.conversation_states",
                "loom.conversation_embeddings",
                "pg:loom.conversation_states",
            }
        ),
        "cli",
        reason=(
            "brings the message heads and their projection together after a restore, run by "
            "`loom reconcile` once the erasures ran again"
        ),
    ),
    "context_offload.reconcile": PathRule(
        "housekeeping",
        frozenset({"pg:loom.context_offloads"}),
        "cli",
        reason=(
            "deletes the offload heads whose bytes a restore left in no store; no reader is "
            "served them, run by `loom reconcile` once the erasures ran again"
        ),
    ),
    "knowledge.reconcile": PathRule(
        "housekeeping",
        frozenset({"pg:loom.knowledge_heads", "pg:loom.knowledge_published"}),
        "cli",
        reason=(
            "deletes the head of a live document whose text a restore left in no store, past "
            "the restore horizon with no row of its source in ClickHouse, and its source's "
            "published copies; no reader is served it, run by `loom reconcile` once the "
            "erasures ran again, which names its writer"
        ),
    ),
    # A record rewritten in place by an erasure (`records.restamp_records` with `scrub`)
    # drops its rows below the rewrite and the conflict rows holding its earlier values.
    "store.superseded": PathRule(
        "replace",
        frozenset(
            {
                "loom.instance_transfers",
                "loom.legal_holds",
                "loom.memory_records",
                "loom.memory_record_fields",
                "loom.memory_record_versions",
                "loom.memory_record_conflicts",
                "pg:loom.records",
            }
        ),
        "worker",
        reason="drops versions below a newer row of the same key, which serves in their place",
    ),
    # Under Postgres a keyed record's head is its open version: the write replaces it, a
    # retirement deletes it once its writer's row is gone, and a supersede once it is
    # superseded.
    "record.write": PathRule(
        "replace",
        frozenset({"pg:loom.records"}),
        "op",
        reason=(
            "a record write replaces its key's head (its writer's own, for a requirement, "
            "hypothesis or experiment) with the new version, which serves in its place"
        ),
    ),
    "record.retire": PathRule(
        "housekeeping",
        frozenset({"pg:loom.records"}),
        "worker",
        reason=(
            "closes the record heads whose writer's row a recorded delete removed, publishing "
            "each one's closed version in its place, run by the publication of the delete"
        ),
    ),
    "record.supersede": PathRule(
        "replace",
        frozenset({"pg:loom.records"}),
        "op",
        reason=(
            "closes the record heads of the decisions a `decision.record` supersedes, "
            "publishing each one's closed version in its place; the new decision serves"
        ),
    ),
    "provider.index_reset": PathRule(
        "replace",
        frozenset(
            {
                "loom.chunk_vectors",
                "loom.chunk_vectors_2",
                "loom.chunk_vectors_3",
                "loom.chunk_vectors_4",
                "loom.memory_vectors",
                "loom.memory_chunk_vectors",
                "loom.chunk_vectors_staging",
                "loom.memory_vectors_staging",
                "loom.memory_chunk_vectors_staging",
                "loom.knowledge_catalog_index",
            }
        )
        | _CLASS_GRAPHS,
        "worker",
        reason=(
            "clears the old model's indexes at publication. The new indexes are built from "
            "the published vectors and catalogue cards"
        ),
    ),
    # A content namespace's change of embedding model (`model_switch.advance`).
    "knowledge.model_switch": PathRule(
        "housekeeping",
        frozenset({"content.vectors", "content.vector_centres", "content.vector_codes"}),
        "worker",
        reason=(
            "deletes a namespace's space under a model its directory row retired, which no "
            "search embeds with: the old one once the row names the new model alone, or one "
            "a boot with another content model abandoned"
        ),
    ),
    # The bitmaps of a content namespace's access groups after a compaction pass deleted
    # some (`vector_codes.rebuild_bitmaps`).
    "knowledge.bitmap_rebuild": PathRule(
        "housekeeping",
        frozenset({"content.access_principal_groups"}),
        "worker",
        reason=(
            "deletes the bitmap rows that hold a deleted access group's index and inserts "
            "them again from the groups the namespace keeps: a bitmap only narrows a "
            "search's candidates, and the head check decides what is served"
        ),
    ),
    # A content namespace's access groups that no head row referenced at two compaction runs
    # a day apart (`access_groups.delete`).
    "knowledge.group_deletion": PathRule(
        "housekeeping",
        frozenset({"content.access_groups", "content.access_members"}),
        "worker",
        reason=(
            "deletes the access groups no head row of any state referenced at two compaction "
            "runs a day apart, with their members: a group names who may read, no content, "
            "and a batch that references one writes it again"
        ),
    ),
    # An org's IVF lists (`server/knowledge/store/org_lists.py`): a generation no writer
    # codes into and no search reads, a re-list's or a move's rows of versions that ended,
    # a namespace's rows and records under a model it no longer serves, every org's sets
    # after a restore of the cell's ClickHouse, and an org's, with its rows on the restored
    # shard and its restored namespaces' on their other shards, after a restore of its rows
    # on a content shard.
    "knowledge.org_lists": PathRule(
        "housekeeping",
        frozenset({"loom.content_org_lists", "content.vector_codes_org"}),
        ("worker", "cli"),
        reason=(
            "deletes centre sets and org list rows no search reads: a generation a newer one "
            "replaced or a stopped training left, the rows a cut re-list left, the copies a "
            "re-list or a move wrote of versions that ended meanwhile, which the masking pass "
            "deleted already, a moved row's old copy, a namespace's rows and records under a "
            "model it no longer serves once their members left the sums, and every set whose "
            "sums a restore may have outdated, with its org's rows on a restored shard and "
            "the restored namespaces' on their other shards; a set is derived, and the org "
            "trains again"
        ),
    ),
    # A content slice's training deleting every generation of a model's space but the one
    # it keeps (`vector_codes.delete_centres_but`, `delete_codes_but`).
    "knowledge.vector_training": PathRule(
        "housekeeping",
        frozenset({"content.vector_centres", "content.vector_codes"}),
        "worker",
        reason=(
            "deletes the centres and code rows of a generation no search reads: the one a "
            "training replaced once the next is complete, or one a stopped training left "
            "incomplete; the generation kept holds a code row of every chunk"
        ),
    ),
    # A content slice's centre recompute replacing its centres (`vector_codes.replace_centres`).
    "knowledge.centre_recompute": PathRule(
        "housekeeping",
        frozenset({"content.vector_centres"}),
        "worker",
        reason=(
            "deletes the centre rows a recompute replaced with the unit means of what their "
            "lists keep, after inserting the new ones: a centre is derived from the code "
            "rows, which stay"
        ),
    ),
    # The content shards' masking pass (`server/erasure/app/content_masking.py`): its
    # deletes of the rows of ended versions, by key, and of a dropped namespace, whole.
    "content.masking": PathRule(
        "housekeeping",
        _SHARD_CONTENT,
        "worker",
        reason=(
            "deletes the rows of versions whose newest head ended them, which the head check "
            "already refuses to every read, and every row of a namespace an erasure gave a "
            "fresh id, which no directory row names, or an org deletion set dropping; the "
            "head, erasure, deletion and drop that ended them were recorded"
        ),
    ),
    # The retired-version purge on content shards
    # (`server/erasure/app/content_retired_purge.py`): every row of a version of an
    # imported document past the retirement window, or deleted past the restore window.
    "content.retired_purge": PathRule(
        "housekeeping",
        _SHARD_CONTENT,
        "worker",
        reason=(
            "deletes the rows of versions a later version superseded, or a delete ended, "
            "past the windows main's retired-version purge keeps them for, which the head "
            "check already serves only to history reads and restores"
        ),
    ),
    # The content shards' compaction pass (`server/erasure/app/content_compaction.py`).
    "content.compaction": PathRule(
        "housekeeping",
        frozenset({"content.heads", "content.vectors", "content.chunk_terms"}),
        "worker",
        reason=(
            "rewrites parts without the rows a recorded delete already removed from every "
            "read, and deletes an erased head once its evidence window has passed and no "
            "earlier head row of its version is left"
        ),
    ),
    # A content shard's restore (`server/knowledge/app/content_restore.py`): on the shard
    # it brings back, the rows of a namespace no directory row places there, and an org's
    # rows a per-org restore copies back from its backup.
    "content.restore": PathRule(
        "housekeeping",
        _SHARD_CONTENT,
        "cli",
        reason=(
            "deletes from a restored shard the rows of a namespace an erasure gave a fresh "
            "id, an org deletion dropped or a move took elsewhere, which no directory row "
            "places there, and an org's current rows before their backed-up copy and the "
            "batch logs since bring them back; what ended them was recorded"
        ),
    ),
    # A split's source shard (`server/knowledge/app/content_move.py`): the rows of the
    # buckets it moved, once a backup of the target holds them.
    "content.move": PathRule(
        "housekeeping",
        _SHARD_CONTENT,
        "cli",
        reason=(
            "deletes from a split's source shard the rows of the writer buckets the split "
            "moved, once a backup of the target that holds them is complete; every read "
            "serves those buckets from the target since the flip"
        ),
    ),
    # A dropped content namespace's batch logs, term statistics and org lists' records,
    # once its shard rows are gone (`content_masking.finish_drops`), from the masking pass
    # or `loom content restore`.
    "content.namespace_drop": PathRule(
        "housekeeping",
        frozenset({"loom.content_batch_logs", "loom.content_term_stats", "loom.content_org_lists"}),
        ("worker", "cli"),
        reason=(
            "deletes the batch logs, the term statistics and the org lists' records of a "
            "namespace an erasure gave a fresh id or an org deletion dropped, once its rows "
            "have left its shards; the erasure or the deletion was recorded"
        ),
    ),
    "reembed.delete_old": PathRule(
        "housekeeping",
        frozenset(
            {"loom.memory_embeddings", "loom.entity_vectors", "loom.conversation_embeddings"}
        ),
        "cli",
        reason=(
            "deletes the vectors of another embedding model, which no search reads, after "
            "`loom reembed --delete-old` wrote the configured model's for each row it "
            "embeds; an org whose rows wait for theirs keeps its old ones"
        ),
    ),
    # Under Postgres a working-memory block has one row across its namespace and the
    # namespace's derived shadow.
    "working_memory.write": PathRule(
        "replace",
        frozenset({"pg:loom.working_memory"}),
        "op",
        reason=(
            "a working-memory write stores the block under the name its label selects and "
            "deletes the block's row under the other name, which the new row serves in "
            "place of"
        ),
    ),
    "store.derived": PathRule(
        "replace",
        frozenset(
            {
                "loom.entity_communities",
                "loom.entity_edge_rows",
                "loom.entity_triple_rows",
                "loom.decision_sources",
                "loom.memory_code_links",
                "loom.memory_event_refs",
                "loom.memory_term_freq",
                "loom.memory_spelling_freq",
                "loom.chunk_term_freq",
                "loom.session_term_freq",
                # A decision's lineage links its rebuilt set does not keep.
                "loom.item_links",
                "loom.item_link_ends",
            }
        ),
        "worker",
        reason=(
            "derived rows and term statistics rebuilt from the memories and documents they "
            "come from, a decision's lineage links rebuilt from the decision, and the "
            "lineage edges of a purged or moved decision, which the `deleted` edge at its "
            "key replaces or, once no row is left of one an erasure purged, the erasure's "
            "own record covers"
        ),
    ),
    "authority.move": PathRule(
        "replace",
        _AUTHORITY_COPY,
        "cli",
        reason=(
            "replaces a scope's Postgres memory and document heads and datasets with the "
            "copy ClickHouse holds, which serves in their place, run by the authority mover"
        ),
    ),
    "instance.import": PathRule(
        "housekeeping",
        _EVERY,
        "cli",
        reason=(
            "lands another instance's rows, deleted versions included, as its export held "
            "them; the import's receipt is their record"
        ),
    ),
    "backup.restore": PathRule(
        "housekeeping",
        _EVERY,
        "cli",
        reason=(
            "empties the tables of a fresh database of what its own migration wrote, then "
            "restores a backup into them before any server starts; `loom reconcile` runs "
            "the removals after the backup's point again"
        ),
    ),
    "pg.boot_copy": PathRule(
        "replace",
        frozenset({"pg:loom.knowledge_schema_checks"}),
        "worker",
        reason=(
            "the boot's copy of ClickHouse rows into Postgres drops a row whose ClickHouse "
            "copy is detached; ClickHouse's state serves in its place"
        ),
    ),
    "memory.promote": PathRule(
        "replace",
        frozenset({"pg:loom.shared_sources"}),
        "op",
        reason="a new shared version's source list replaces the last version's",
    ),
    "shared.reconcile": PathRule(
        "replace",
        frozenset({"loom.shared", "loom.memory_embeddings"}),
        "cli",
        reason=(
            "brings the shared copies and their search vectors back to their Postgres heads "
            "after a restore, run by `loom reconcile` once the erasures ran again"
        ),
    ),
    # -- housekeeping: no reader is served the rows, or a recorded removal reaches them
    # The expired rows, and below the shell an `anonymize` expiry wrote, the rows derived
    # from the text of the versions the scrub redacts in place
    # (`server/memory/app/anonymize_scrub.py`).
    "memory.expiry_sweep": PathRule(
        "housekeeping",
        frozenset(
            {
                "loom.memory",
                "pg:loom.memory_current",
                "loom.derived_facts",
                "loom.memory_chunks",
                "loom.memory_records",
                "loom.memory_record_versions",
                "loom.memory_record_fields",
                "loom.memory_record_conflicts",
                "loom.decision_proposals",
                "loom.code_answers",
                "loom.memory_change_requests",
            }
        ),
        ("worker", "op"),
        reason=(
            "reads already skip an expired row and a restored one is expired again by the "
            "next pass; the shell and the stamp on each version below it record the removal "
            "in the memory tables, and the `anonymized_history_scrub` worker scrubs again "
            "below every shell stamped since the lap its status row names"
        ),
    ),
    "authority.copy_forget": PathRule(
        "housekeeping",
        _AUTHORITY_COPY,
        "worker",
        reason=(
            "takes namespaces out of an authority migration's pre-copy, which serves no "
            "reader, for its next pass to copy again, run by whichever op, worker or "
            "command makes the removal that reaches the copy"
        ),
    ),
    "authority.abort": PathRule(
        "housekeeping",
        _AUTHORITY_COPY | {"pg:loom.idempotency"},
        "cli",
        reason=(
            "empties an authority migration's pre-copy, which serves no reader, when an "
            "operator undoes it with `loom authority migrate --abort`"
        ),
    ),
    # Every leg of the `knowledge_retired_purge` pass. Its old tombstones and drafts are
    # not the document purge's: a closed mark, an ended link and an expired draft are no
    # recorded removal.
    "knowledge.retired_purge": PathRule(
        "housekeeping",
        frozenset(
            {
                "loom.chunks",
                "loom.chunk_vectors",
                "loom.chunk_vectors_2",
                "loom.chunk_vectors_3",
                "loom.chunk_vectors_4",
                "loom.chunk_terms",
                "loom.chunk_ivf",
                "loom.discussion_turns",
                "loom.document_parses",
                "loom.document_anchors",
                "loom.document_open_marks",
                "loom.document_links",
                "loom.document_link_targets",
                "loom.document_drafts",
            }
        ),
        "worker",
        reason=(
            "removes what no reader is served: chunk versions a replace retired, or a "
            "delete once its restore window has passed, the turn maps of revisions their "
            "documents no longer serve and document side-table keys whose newest row is an "
            "old tombstone; and drafts past their keep window, which a restore brings back "
            "past it again"
        ),
    ),
    # The upkeep of a clustered document copy (`vector_ivf_maintenance`), and the
    # generations an erasure's re-centre leaves unserved.
    "knowledge.vector_upkeep": PathRule(
        "housekeeping",
        frozenset({"loom.chunk_ivf", "loom.vector_centroids"}),
        "worker",
        reason=(
            "moves coded-copy rows into another cluster, each deleted row's key held under "
            "the cluster it moved to; drops a moved row whose source a purge took meanwhile, "
            "the copies a stopped split made of rows still in place, and the centroid "
            "generations no read routes by"
        ),
    ),
    # The fill and re-stamp of a derived shadow's copy (`shadow_copy`).
    "knowledge.shadow_copy": PathRule(
        "housekeeping",
        frozenset({"loom.chunk_ivf"}),
        "worker",
        reason=(
            "moves a derived shadow's coded-copy rows that no writer stamped into their "
            "chunk's label set, each deleted row written first under that set; deletes "
            "the copy rows the fill or re-stamp wrote of a chunk deleted while it ran"
        ),
    ),
    # An access mirror's sets (`mirror_access_sets`): a stored list's re-stamp and a sync
    # turn's upkeep.
    "knowledge.mirror_access_sets": PathRule(
        "housekeeping",
        frozenset({"loom.chunk_ivf", "loom.vector_access_sets"}),
        ("op", "worker"),
        reason=(
            "moves an access mirror's coded-copy rows to the access set of their document's "
            "list, each deleted row written first under its new set; drops a set no copy row "
            "holds once its grace has passed, which a later write of the set adds again"
        ),
    ),
    "knowledge.document_purge": PathRule(
        "housekeeping",
        # A whole purge also takes the rest of `document_purge.WHOLE_ONLY`: the address's
        # ingestions, drafts, marks, links, derivation records, per-item labels' references
        # and item reads, the decision proposals that quote it and its mining state.
        _DOCUMENT_PURGE
        | {
            "loom.knowledge_ingestions",
            "loom.document_drafts",
            "loom.document_open_marks",
            "loom.document_marks",
            "loom.document_mark_events",
            "loom.document_links",
            "loom.document_link_targets",
            "loom.item_derivations",
            "loom.label_item_sets",
            "pg:loom.label_item_sets",
            "loom.run_reads",
            "pg:loom.run_read_items",
            "loom.decision_proposals",
            "loom.decision_mining",
            "loom.document_label_heads",
        },
        # The purge workers, and `loom reconcile` after a Postgres restore, which deletes
        # the head of a document whose removal is purged.
        ("worker", "cli"),
        reason="purges rows and originals a recorded removal already took out of service",
    ),
    # The `document_blob_gc` sweep, apart from the purge: most of what it deletes no
    # recorded removal took out of service (what a re-upload or a retention expiry left,
    # an upload never ingested, a write whose row never landed).
    "knowledge.blob_gc": PathRule(
        "housekeeping",
        frozenset(
            {
                "loom.document_blobs",
                "loom.blob_uploads",
                "pg:loom.document_catalog",
                "pg:loom.document_uploaders",
            }
        ),
        "worker",
        reason=(
            "sweeps originals that no live document names and no pending write still needs, "
            "with their upload records, and bytes rows no catalog row holds; no reader is "
            "served them, and the next pass sweeps a restored one again"
        ),
    ),
    # Each document's label head, written again after a delete of loom.documents rows.
    "knowledge.label_heads": PathRule(
        "housekeeping",
        frozenset({"loom.document_label_heads"}),
        # after the deletes of a restore that takes itself back, a document purge and a
        # purge of named revisions, whichever op, worker or command runs them
        ("op", "worker", "cli"),
        reason=(
            "writes each document's label head again from the newest row loom.documents still "
            "holds, after a delete there that no view sees; no reader is served it"
        ),
    ),
    # The `knowledge_chunk_terms` pass: its orphan step and its answer to a reset.
    "knowledge.chunk_terms": PathRule(
        "housekeeping",
        frozenset({"loom.chunk_terms"}),
        "worker",
        reason=(
            "removes postings no reader is served: those of versions whose chunks are gone, "
            "and a namespace's own before the worker writes them again after a reset"
        ),
    ),
    # Every partition drop of a vector index build, of a graph table or its staging
    # table, and its sweep's delete of a build row, the document index's, the memory
    # indexes' and each vector class's alike (`server/core/vectors/index/build.py`).
    "vector_index.build": PathRule(
        "housekeeping",
        frozenset(
            {
                "loom.chunk_vectors",
                "loom.chunk_vectors_2",
                "loom.chunk_vectors_3",
                "loom.chunk_vectors_4",
                "loom.memory_vectors",
                "loom.memory_chunk_vectors",
                "loom.chunk_vectors_staging",
                "loom.memory_vectors_staging",
                "loom.memory_chunk_vectors_staging",
                "loom.chunk_vector_state",
                "loom.memory_vector_state",
            }
        )
        | _CLASS_GRAPHS
        | _CLASS_STATES,
        "worker",
        reason=(
            "drops index and staging partitions no search reads, before the build copies "
            "them again, once its staging rows are moved in or no longer needed, once the "
            "index is turned off and for a namespace with no method row: their rows are "
            "copies of vectors their source tables hold, or of rows already deleted from "
            "those tables on a path of their own; and deletes the build row "
            "of a namespace with no method row, which a build wrote behind an erasure "
            "that deleted the namespace's index state"
        ),
    ),
    # The deletes of a namespace's `ivf` builds, its documents'
    # (`server/knowledge/app/vector_ivf_build.py`), a derived shadow's
    # (`server/knowledge/app/shadow_clusters.py`) and its memories'
    # (`server/memory/app/vector_ivf_build.py`): their rewrites', prunes' and memory's
    # upkeep.
    "vector_index.ivf_build": PathRule(
        "housekeeping",
        frozenset(
            {"loom.chunk_ivf", "loom.memory_ivf", "loom.memory_chunk_ivf", "loom.vector_centroids"}
        ),
        "worker",
        reason=(
            "deletes the coded copy rows an `ivf` build's rewrite inserted again under their "
            "cluster, which serve in their place; the centroid generations below the one "
            "the namespace serves, once no read routes by them; and a memory copy's rows of "
            "versions no longer their key's head and of namespaces no longer `ivf`, which no "
            "read serves; all are copies or means of vectors, and a removal of their source "
            "rows deletes those on its own path"
        ),
    ),
    "conflict.unallow": PathRule(
        "housekeeping",
        frozenset({"pg:loom.conflict_allowlist"}),
        "op",
        reason=(
            "takes a key pair off the conflict allow list: the pair names two keys and serves "
            "no memory, and a restore keeps the pair as the recovery point held it"
        ),
    ),
    "schema_check.detach": PathRule(
        "housekeeping",
        frozenset({"pg:loom.knowledge_schema_checks"}),
        "op",
        reason=(
            "ends a target's schema check: the definition serves no memory, and a restore "
            "keeps the check as the recovery point held it"
        ),
    ),
    "code.twin_purge": PathRule(
        "housekeeping",
        frozenset({"loom.code_chunks_prefix"}),
        "worker",
        reason=(
            "deletes a namespace's prefix-twin rows up to a cutoff once a copy past it of "
            "each key the twin and its base table both serve has landed: what goes is older "
            "versions, tombstones and keys the index dropped, which no answer serves, and "
            "rows a twin fill landed around the copy, copies of rows the base table "
            "serves, which a rerun of the fill writes again"
        ),
    ),
    # The check after a store cannot tell an erasure from a redact, nor from a mark it
    # could not read, so its deletes are the cache's own and on neither removal's path.
    "code.answer_cache": PathRule(
        "housekeeping",
        frozenset({"loom.code_answers"}),
        "op",
        reason=(
            "invalidates a cached answer whose cited code changed, which once restored fails "
            "the same hash check on its next read; and deletes an answer stored while an "
            "erasure or a redact may have passed it, with the answers quoting its memory "
            "keys: the erasure or the redact that passed it recorded their removal, and "
            "where neither is known what goes is a cached answer, which the next ask "
            "stores again; and deletes an answer a negative outcome marked wrong, which "
            "the next ask answers again"
        ),
    ),
    # A writer can store a procedure under a mined decision's key: `memory.set` keeps the
    # key's memory id and takes the caller's type, and the cascade reads heads by identity.
    "decision.cascade": PathRule(
        "housekeeping",
        frozenset({"loom.procedure_runs"}),
        "worker",
        reason=(
            "deletes the run ledger of a procedure stored under a mined decision's key, once "
            "the cascade tombstoned that row because the documents its lineage names were "
            "removed; a restore brings the row and its ledger back, and the cascade "
            "tombstones the row again when it reads those documents gone"
        ),
    ),
    "decision.purge": PathRule(
        "housekeeping",
        _MEMORY
        | {
            # A memory index build's staging copies leave with its index's at the rebuild,
            # and the chunk index's copies of the purged chunks the same way; the memory
            # copies' rows go at the `ivf` build's purge.
            "loom.memory_vectors_staging",
            "loom.memory_chunk_vectors",
            "loom.memory_chunk_vectors_staging",
            "loom.memory_ivf",
            "loom.memory_chunk_ivf",
            "loom.memory_versions",
            "loom.memory_chunks",
            "loom.memory_records",
            "loom.memory_record_versions",
            "loom.memory_record_fields",
            "loom.memory_record_conflicts",
            "loom.memory_doc_stats",
            "loom.memory_reinforcement",
            "loom.memory_folds",
            "loom.memory_categories",
            "loom.memory_belief_sources",
            "loom.memory_code_links",
            "loom.memory_event_refs",
            "loom.memory_instruction_refs",
            "loom.memory_ask_precedents",
            "loom.code_answers",
            "loom.derived_facts",
            "loom.decision_proposals",
            "loom.decision_rederivations",
            "loom.decision_reviews",
            "loom.entity_type_rows",
            "loom.entity_vectors",
            "loom.entity_edge_rows",
            "loom.entity_edge_memories",
            "loom.entity_triple_rows",
            "loom.entity_triple_memories",
            "loom.entity_edges",
            "loom.entity_triples",
            # The names only the purged rows projected (`entity_names.prune_names`).
            "loom.entity_canonical_map",
            "loom.entity_name_keys",
            "loom.entity_degree",
            "loom.entity_decisions",
            # A row derived from a decision a provider's terms purge, and its copies.
            "loom.shared",
            "loom.shared_versions",
            "loom.memory_chunk_sources",
            "loom.memory_user_corrections",
            "loom.memory_suggestions",
            "loom.memory_suggestion_rejections",
            "loom.memory_change_requests",
            "loom.procedure_runs",
            "loom.learnings_queue",
            "pg:loom.records",
            "pg:loom.memory_journal",
            "pg:loom.memory_redactions",
            "pg:loom.memory_vector_stage",
            "pg:loom.memory_unconfirmed",
            "pg:loom.shared_current",
        },
        "worker",
        reason=(
            "removes the decisions mined from a document a recorded removal or erasure took "
            "out, and for a provider's terms the rows derived from them, as that removal's "
            "cascade"
        ),
    ),
    "erasure.fence": PathRule(
        "housekeeping",
        _EVERY,
        "op",
        reason=(
            "deletes a row a running or recent erasure raced or left, which the erasure "
            "recorded; where an erasure is only presumed (its ledger or directory could not "
            "be read), the row the same call just wrote; and the index copies of a "
            "namespace with no index, which no search reads"
        ),
        governance=GOVERNANCE_TABLES,
    ),
    "pg.delivery": PathRule(
        "housekeeping",
        _MEMORY | _DOCUMENTS | {"loom.shared", "loom.shared_versions"},
        "worker",
        reason=(
            "publishes Postgres-held rows, removals included, to their ClickHouse projection; "
            "each removal was recorded at its Postgres commit"
        ),
    ),
    "projection.repair": PathRule(
        "housekeeping",
        _MEMORY | _DOCUMENTS,
        "worker",
        reason="rewrites a projection row from its Postgres head",
    ),
    "pg.retention_sweep": PathRule(
        "housekeeping",
        frozenset(
            {
                "pg:loom.idempotency",
                "pg:loom.memory_journal",
                "pg:loom.memory_redactions",
                "pg:loom.memory_vector_stage",
                "pg:loom.knowledge_deliveries",
                "pg:loom.knowledge_jobs",
                "pg:loom.knowledge_published",
                "pg:loom.knowledge_uploads",
                "pg:loom.conversation_threads",
                "pg:loom.conversation_states",
                "pg:loom.context_offloads",
                "pg:loom.jobs",
                "pg:loom.tasks",
                "pg:loom.run_reads",
                "pg:loom.run_read_items",
            }
        ),
        "worker",
        reason=(
            "drops Postgres rows past their keep window: copies ClickHouse holds, settled "
            "deliveries, published texts past the restore horizon, finished jobs, expired "
            "replay keys, uploads and offload heads, run-read records and their item entries "
            "past their expiry (a reply writing a record's run key drops its expired records "
            "too), and conversation heads and ended tasks past their retention, which a "
            "restore brings back past it again"
        ),
    ),
    "entity.record_expiry": PathRule(
        "housekeeping",
        frozenset({"loom.entity_records"}),
        "worker",
        reason=(
            "deletes each entity catalogue record retired before the history window, every "
            "version up to the retired one, which no read serves; a version written after the "
            "retirement stays. A restored retired version keeps its past retirement time, so "
            "reads skip it, and a live one restored from before the retirement serves until "
            "the catalogue's next run or removal retires it again"
        ),
    ),
    "entity.suggestion_expiry": PathRule(
        "housekeeping",
        frozenset({"loom.entity_pairs"}),
        "worker",
        reason=(
            "drops expired suggestions up to the dropped version of each pair, leaving "
            "decisions and newer suggestions intact. Restored dropped suggestions remain "
            "eligible for expiry"
        ),
    ),
    "entity.suggestion_recheck": PathRule(
        "housekeeping",
        frozenset({"loom.entity_pairs"}),
        "worker",
        reason=(
            "deletes an open entity suggestion of a mention and a record, every version up "
            "to the one checked, once no item every reader of the namespace reads names its "
            "mention, a copy withheld for now included: the suggestion pass's own row, "
            "leaving decisions and newer versions intact. A restored suggestion is checked "
            "again on the pass's next lap"
        ),
    ),
    "store.settled": PathRule(
        "housekeeping",
        frozenset(
            {
                "loom.memory_webhook_outbox",
                "loom.memory_extraction_queue",
                "loom.memory_projection_failures",
                "loom.code_coverage_watches",
                "loom.code_index_state",
                "loom.knowledge_uploads",
                "loom.learnings_queue",
                "loom.instance_transfer_parts",
                "loom.code_paths_parts",
                "loom.agent_run_claims",
                "loom.capture_inbox",
                "loom.idempotency",
                "loom.instance_transfers",
                "loom.erasure_hold_waits",
                "content.term_changes",
                "pg:loom.idempotency",
                "pg:loom.jobs",
                "pg:loom.task_outbox",
                "pg:loom.conversation_states",
                "pg:loom.mcp_worker_accounts",
                "pg:loom.mcp_worker_enrollment_challenges",
                "pg:loom.learning_candidates",
                "pg:loom.knowledge_deliveries",
                "pg:loom.memory_unconfirmed",
                "pg:loom.memory_vector_stage",
            }
        ),
        "worker",
        reason=(
            "drops queue, outbox, delivery, staging, claim and challenge rows once their work "
            "is done, a worker's cursors and owed items, and an account link nothing "
            "activated, or a row the authority holds a copy of; no reader is served them"
        ),
    ),
    "knowledge.content_term_stats": PathRule(
        "housekeeping",
        frozenset({"loom.content_term_stats"}),
        "worker",
        reason=(
            "takes back the term statistics a refresh wrote for a content slice whose "
            "namespace left `active` meanwhile, so none outlives the step that deletes them; "
            "term ids and counts, no text"
        ),
    ),
    "knowledge.decision_mining": PathRule(
        "housekeeping",
        frozenset({"loom.decision_mining"}),
        "worker",
        reason=(
            "deletes the mining state of a document the decision mining worker reads as "
            "removed or no longer finds: its address and revisions, never its text, which no "
            "reader is served"
        ),
    ),
    # The listing pass of an observed source (`presenters.delete_superseded`).
    "knowledge.observed_listing": PathRule(
        "housekeeping",
        frozenset({"loom.knowledge_presenter_listing"}),
        "worker",
        reason=(
            "deletes an observed source's listings that no presenting or waiting person's "
            "row names: those a later complete listing replaced, failed ones and a stopped "
            "person's, upstream addresses and edit times that no read admits by"
        ),
    ),
    "knowledge.catalog_index_purge": PathRule(
        "housekeeping",
        frozenset({"loom.knowledge_catalog_index"}),
        "worker",
        reason=(
            "purges catalogue index tombstones past their keep, with the line versions under "
            "them, and the refresh marker of a namespace whose index holds no other row, at "
            "each index refresh: a tombstone hides its card from every reader, a marker holds "
            "a time and whether its refresh finished, and a line a restore brings back for a "
            "card that is gone gets a new tombstone at the next refresh; also run beside "
            "`knowledge.source.add`, `knowledge.source.remove` and a `knowledge.source.update` "
            "that changes a card's `description`, `item_descriptions`, `modes`, `lag_bounds` "
            "or `terms`, in the index refresh each starts"
        ),
    ),
    "knowledge.gaps_off": PathRule(
        "housekeeping",
        frozenset({"loom.search_misses", "loom.knowledge_gaps"}),
        "worker",
        reason=(
            "drops the stored misses and gap builds of a namespace whose capture level is "
            "off; the worker drops them again while the level stays off"
        ),
    ),
    "conversation.state_retention": PathRule(
        "housekeeping",
        frozenset(
            {"loom.conversations", "loom.conversation_states", "pg:loom.conversation_states"}
        ),
        "worker",
        reason="removes message heads whose message has no row left; no reader is served them",
    ),
    "tasks.reminder_posted": PathRule(
        "housekeeping",
        frozenset({"loom.tasks", "loom.task_events", "pg:loom.tasks", "pg:loom.task_outbox"}),
        "worker",
        reason="removes a reminder once it is posted, the end of its life",
    ),
}
REMOVAL_PATHS: Final[Mapping[str, PathRule]] = {
    path: replace(rule, kind=path) if rule.cls == "removal" and not rule.through else rule
    for path, rule in _PATHS.items()
}


def _rule(path: str, *, recording: bool) -> PathRule:
    rule = REMOVAL_PATHS[path]
    if recording and (rule.cls != "removal" or not rule.kind):
        raise ValueError(f"{path} is not a recording removal path")
    if not recording and rule.cls == "removal" and not rule.through:
        raise ValueError(f"{path} is a removal; use removal()")
    return rule


# -- where records go ---------------------------------------------------------------------


def store() -> Literal["bucket", "postgres"] | None:
    """The journal store: the configured one, else the document bucket when originals go
    to S3, else Postgres under the Postgres authority, else none."""
    if settings.governance_journal_store:
        return settings.governance_journal_store
    if settings.document_object_store == "s3":
        return "bucket"
    return "postgres" if pg.enabled() else None


def outbox_store() -> Literal["clickhouse", "postgres"] | None:
    """Where records wait for the journal: the memory authority's store, whatever table the
    change touches, so the drainer reads one outbox; none without a journal store."""
    if store() is None:
        return None
    return pg.authority()


# A lone surrogate (half a UTF-16 pair, as in a token subject) has no UTF-8 form.
_LONE_SURROGATE: Final = re.compile("[\ud800-\udfff]")


def dumps(value: Any) -> str:
    """`value` as JSON text: sorted keys, no spaces, UTF-8. A lone surrogate is written as
    its JSON escape, as a control character is, and reads back as itself."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m[0]):04x}", text)


def canonical(body: Mapping[str, Any], kind: str = "") -> str:
    """The body as stored: sorted keys, no spaces, UTF-8. Refuses a content key at any
    depth, a list of more than BODY_MAX_IDS items and more bytes than the kind's bound
    (`BODY_BOUNDS`, else BODY_MAX_BYTES): a ValueError, a caller's bug, since bodies are
    built from ids."""
    max_bytes = BODY_BOUNDS.get(kind, BODY_MAX_BYTES)
    _check_body(body)
    text = dumps(body)
    if len(text.encode()) > max_bytes:
        raise ValueError(f"a governance record body is over {max_bytes} bytes")
    return text


def _check_body(value: Any) -> None:
    if isinstance(value, Mapping):
        if refused := CONTENT_KEYS.intersection(value):
            raise ValueError(f"a governance record body holds content keys {sorted(refused)}")
        for item in value.values():
            _check_body(item)
    elif isinstance(value, list | tuple):
        if len(value) > BODY_MAX_IDS:
            raise ValueError(f"a governance record body lists more than {BODY_MAX_IDS} items")
        for item in value:
            _check_body(item)


def paged(key: str, ids: Sequence[Any], **rest: Any) -> list[dict[str, Any]]:
    """The bodies of a removal over a long list: `rest` and a page of `ids` under `key`
    each, one record per page. A page holds at most BODY_PAGE_IDS ids, and fewer when
    theirs would take its body over BODY_MAX_BYTES (long names)."""
    shell = {**rest, key: []}
    return [{**rest, key: page} for page in _pages(ids, shell)]


def _pages(items: Sequence[Any], shell: Any) -> list[list[Any]]:
    """`items` in pages of at most BODY_PAGE_IDS, each fitting BODY_MAX_BYTES with the
    bytes of `shell`, the body around its empty page."""
    room = BODY_MAX_BYTES - len(dumps(shell).encode())
    pages: list[list[Any]] = [[]]
    used = 0
    for item in items:
        size = len(dumps(item).encode()) + 1  # with its comma
        if pages[-1] and (len(pages[-1]) == BODY_PAGE_IDS or used + size > room):
            pages.append([])
            used = 0
        pages[-1].append(item)
        used += size
    return pages


def text_field(key: str, value: str, kind: str = "") -> dict[str, Any]:
    """A free-text value of a body (an erasure's scope, a blacklist pattern): `{key: value}`,
    or for one over its bound as JSON, its SHA-256 and length in characters under
    `<key>_sha256` and `<key>_length`. JSON, since a control character takes six. The bound
    is TEXT_RECORD_MAX, and for a record of a `BODY_BOUNDS` kind its body's bound less
    BODY_MAX_BYTES, which the rest of its body stays under."""
    limit = BODY_BOUNDS[kind] - BODY_MAX_BYTES if kind in BODY_BOUNDS else TEXT_RECORD_MAX
    if len(dumps(value).encode()) <= limit:
        return {key: value}
    digest = hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()
    return {f"{key}_sha256": digest, f"{key}_length": len(value)}


def stable_record_id(kind: str, key: str) -> str:
    """The record id of a removal that may be recorded again, an erasure's saga run or an
    org deletion's job pass, and of an evidence record (`EVIDENCE_KINDS`): the same for
    every attempt at the removal or evidence `key` names, so the outbox keeps one record
    of it."""
    return str(uuid.uuid5(OUTBOX_NS, f"{kind}:{key}"))


def erasure_record_id(erasure_id: str) -> str:
    """The record id the saga of erasure `erasure_id` writes its record under, and
    `loom reconcile` finds that record by."""
    return stable_record_id("erasure", erasure_id)


# -- writing ------------------------------------------------------------------------------

# Refused outbox writes by effect, and the records left unwritten after a failed removal
# (`removal_after_error`), since this process started.
FAILED: Counter[str] = Counter()
# kind -> when its last refusal was logged (`time.monotonic()`).
_WARNED: dict[str, float] = {}
# The record id of the journalled change a reconcile is making again (`replaying`).
_replaying: ContextVar[str] = ContextVar("governance_replaying", default="")
# Whether a restore drill is running (`drilling`).
_drilling: ContextVar[bool] = ContextVar("governance_drilling", default=False)
# The (actor, generation) of the deployment configuration a block applies (`configuration`).
_configured: ContextVar[tuple[str, str] | None] = ContextVar("governance_configured", default=None)


@contextmanager
def replaying(record_id: str) -> Iterator[None]:
    """Inside the block `loom reconcile` makes the journalled change `record_id` again:
    `record` writes no outbox row and answers that id, since the replay is that change and
    the journal holds it already."""
    token = _replaying.set(record_id)
    try:
        yield
    finally:
        _replaying.reset(token)


@contextmanager
def drilling() -> Iterator[None]:
    """Inside the block a restore drill (`loom reconcile --journal-read-only`) runs over
    restored copies of the stores: `record` writes no outbox row and answers the ids it
    would have written, so nothing the drill changes reaches, through a drainer of its
    outbox, the journal it reads."""
    token = _drilling.set(True)
    try:
        yield
    finally:
        _drilling.reset(token)


@contextmanager
def configuration(actor: str, generation: int) -> Iterator[None]:
    """Inside the block the governed writes apply the deployment's configuration at
    `generation`: their records name `actor` and carry the generation. The configuration
    writes such a change again at the next start, so a restore that lacks it reports it as
    re-applied from configuration and lists nothing to make again."""
    token = _configured.set((actor, str(generation)))
    try:
        yield
    finally:
        _configured.reset(token)


def _row(change: Change) -> dict[str, Any]:
    change_id = change.change_id or request_id_var.get() or uuid.uuid4().hex
    return {
        "record_id": change.record_id,
        "org": change.org,
        "namespace": change.namespace,
        "kind": change.kind,
        "effect": change.effect,
        "filed_on": change.filed_on,
        "change_id": change_id,
        "actor": change.actor,
        "config_generation": change.config_generation,
        "body": canonical(change.body, change.kind),
        "agent": change.agent,
        "user_id": change.user_id,
        "session_id": change.session_id,
    }


async def record(changes: Change | Sequence[Change], *, pg_conn: Any = None) -> list[str]:
    """Write the changes' outbox rows and return their record ids; [] with no journal
    store, writing nothing. A restrictive change calls it before its own write, a widening
    one after its commit, or inside its Postgres transaction (`pg_conn`). A write that
    fails is GovernanceOutboxUnavailable, and the change must not be made."""
    where = outbox_store()
    if where is None:
        return []
    batch = [changes] if isinstance(changes, Change) else list(changes)
    if replayed := _replaying.get():
        return [replayed] * len(batch)
    rows = [_row(c) for c in batch]
    if not rows or _drilling.get():
        return [r["record_id"] for r in rows]
    try:
        if where == "postgres":
            await outbox.insert_pg(rows, conn=pg_conn)
        else:
            with ch.quorum_writes():
                await outbox.insert_ch(rows)
    except Exception as e:  # any failed write refuses the change, retryable
        FAILED[rows[0]["effect"]] += 1
        kind = rows[0]["kind"]
        now = time.monotonic()
        if now - _WARNED.get(kind, -60.0) >= 60.0:
            _WARNED[kind] = now
            # The class only: the error's text can name a host.
            log.warning("governance outbox write refused for %s: %s", kind, type(e).__name__)
        if rows[0]["effect"] == "restrictive" and _org_moving(e):
            # A move's fence refused the record: the change answers as one refused at its
            # own row would. A widening record stays wrapped, since its write has landed.
            raise
        raise GovernanceOutboxUnavailable() from e
    return [r["record_id"] for r in rows]


def _org_moving(e: BaseException) -> bool:
    """Whether `e` is a move fence's refusal, raw (SQLSTATE LT002) or mapped."""
    from server.core.errors import OrgMovingError

    return isinstance(e, OrgMovingError) or getattr(e, "sqlstate", None) == pg.ORG_MOVING_SQLSTATE


def removal_change(
    path: str,
    *,
    org: str,
    namespace: str,
    body: Mapping[str, Any],
    actor: str = "",
    agent: str = "-",
    user_id: str = "-",
    session_id: str = "-",
    filed_on: FiledOn = "namespace",
    record_id: str = "",
) -> Change:
    """The restrictive record of a removal on `path`, under `record_id` when the removal may
    be recorded again (`stable_record_id`)."""
    change = Change(
        _rule(path, recording=True).kind,
        "restrictive",
        org,
        namespace,
        filed_on,
        body,
        actor=actor,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
    )
    return replace(change, record_id=record_id) if record_id else change


def evidence_change(
    kind: str,
    key: str,
    *,
    body: Mapping[str, Any],
    actor: str,
    filed_on: FiledOn,
    org: str = "",
    namespace: str = "",
) -> Change:
    """The record of an evidence kind (`EVIDENCE_KINDS`) that `key` names: restrictive,
    under the `stable_record_id` every attempt at it shares."""
    if kind not in EVIDENCE_KINDS:
        raise ValueError(f"not an evidence kind: {kind}")
    return Change(
        kind,
        "restrictive",
        org,
        namespace,
        filed_on,
        body,
        actor=actor,
        record_id=stable_record_id(kind, key),
    )


# The content tables the current task is inside a delete path for.
_scope: ContextVar[frozenset[str]] = ContextVar("governance_scope", default=frozenset())
# The governance tables the current task may write: its `governed_write`'s table, a
# removal path's (`PathRule.governance` and the governance tables of its `tables`), and
# every one inside `ungoverned`.
_governed: ContextVar[frozenset[str]] = ContextVar("governance_written", default=frozenset())


@dataclass
class _Pending:
    """The records of a removal its store writes with its first write (`at_store_write`)."""

    changes: list[Change]
    written: bool = False


# The innermost removal's; None inside a removal that recorded before its block.
_pending: ContextVar[_Pending | None] = ContextVar("governance_pending", default=None)


def scope_tables() -> frozenset[str]:
    """The content tables the current task is inside a removal path for ({ALL}: every one)."""
    return _scope.get()


@contextmanager
def _entered(rule: PathRule) -> Iterator[None]:
    token = _scope.set(_scope.get() | rule.tables)
    try:
        with _governing(rule.governance | (rule.tables & GOVERNANCE_TABLES)):
            yield
    finally:
        _scope.reset(token)


@contextmanager
def _governing(tables: frozenset[str]) -> Iterator[None]:
    token = _governed.set(_governed.get() | tables)
    try:
        yield
    finally:
        _governed.reset(token)


@asynccontextmanager
async def removal(
    path: str,
    *,
    org: str,
    namespace: str,
    body: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    actor: str = "",
    agent: str = "-",
    user_id: str = "-",
    session_id: str = "-",
    filed_on: FiledOn = "namespace",
    at_store_write: bool = False,
) -> AsyncIterator[list[str]]:
    """A removal on `path`: its record (one per body of a `paged` list), then the block's
    writes as quorum writes. Yields the record ids ([] with no journal store).

    The records are written before the block runs, unless `at_store_write`: then the
    store the block writes through writes them, once its own refusals passed, so a write
    it refuses leaves none. Under the Postgres authority the head's transaction writes
    them in its commit (`commit_pending`); under the ClickHouse authority the document
    store (`documents.insert_many`) and the memory write fence
    (`handlers._write_tombstone_row`) write them on their own right before their first
    write (`record_pending`), as does a block that writes before its head's commit or
    makes none. A caller whose store does neither passes False. When the block ends with
    no such write, or raises, they are written on the way out, unless the block found it
    removed nothing (`removed_nothing`). A failed write there never hides the block's own
    error, which is raised as it was."""
    bodies = [body] if isinstance(body, Mapping) else list(body)
    changes = [
        removal_change(
            path,
            org=org,
            namespace=namespace,
            body=b,
            actor=actor,
            agent=agent,
            user_id=user_id,
            session_id=session_id,
            filed_on=filed_on,
        )
        for b in bodies
    ]
    pending = _Pending(changes) if at_store_write and outbox_store() is not None else None
    rids = [c.record_id for c in changes] if pending is not None else await record(changes)
    token = _pending.set(pending)
    failed = False
    try:
        with _entered(REMOVAL_PATHS[path]), ch.quorum_writes():
            yield rids
    except BaseException:
        failed = True
        raise
    finally:
        _pending.reset(token)
        if pending is not None and (failed or not pending.written):
            await _flush(pending, failed=failed)


async def _flush(pending: _Pending, *, failed: bool) -> None:
    """The records of a removal whose store did not write them, or whose Postgres
    transaction may have rolled back after it did: written again (Postgres keeps one row
    per record id), since replaying a restrictive record only restricts."""
    try:
        await record(pending.changes)
    except Exception as e:  # after a failed removal its own error is raised
        if not failed:
            raise
        # The block's error is the answer; this one would replace it.
        FAILED["removal_after_error"] += 1
        log.error(
            "governance removal record not written after a failed removal: %s", error_summary(e)
        )


async def commit_pending(conn: Any) -> None:
    """Inside a Postgres head transaction: write the innermost removal's pending records on
    `conn`, so the removal and its record commit together. Every commit in the removal
    writes them, so a retried commit after a rollback still carries them. No-op outside a
    removal its store records (`at_store_write`)."""
    pending = _pending.get()
    if pending is not None:
        await record(pending.changes, pg_conn=conn)
        pending.written = True


async def record_pending() -> None:
    """Inside a removal its store records (`at_store_write`), right before a write that
    precedes its Postgres head commit or has none to follow (chunks of a source with no
    live head), and under the ClickHouse outbox before the first write of the document
    store or of the memory write fence, once their refusals passed: the records are
    written now, on their own, so no later commit, write or exit writes them again. A
    refused write raises GovernanceOutboxUnavailable and drops them too: nothing was
    removed. No-op once this wrote them or the block dropped them (`removed_nothing`), in
    a removal that recorded before its block, and outside a removal: a memory tombstone
    that no removal records (a move, the decision cascade, a derived erasure, a version a
    keyed write supersedes) passes through the write fence without a record. A head
    commit that carried them (`commit_pending`) may have rolled back, so they are written
    again after one: Postgres keeps one row per record id."""
    pending = _pending.get()
    if pending is not None and pending.changes:
        try:
            await record(pending.changes)
        finally:
            pending.changes.clear()


def removed_nothing() -> None:
    """Inside a removal its store records (`at_store_write`) whose block removed nothing
    after all (its store refused the write before writing anything, or the key had moved
    on): the records no write carried yet are dropped, so none is written on the way out.
    After a head commit carried them (`commit_pending`) it still drops them, so a commit
    that was refused and rolled back does not have them written again on the way out; one
    that landed holds them already. No-op once `record_pending` wrote them, and in a
    removal that recorded before its block."""
    pending = _pending.get()
    if pending is not None:
        pending.changes.clear()


@contextmanager
def not_journalled(path: str) -> Iterator[None]:
    """A replace or housekeeping delete, or a removal recorded by the nested path it calls:
    no record of its own."""
    with _entered(_rule(path, recording=False)):
        yield


@contextmanager
def journalled_by(path: str) -> Iterator[None]:
    """Writes a record on `path` already covers (an erasure saga's steps, a background
    batch recorded first), as quorum writes."""
    with _entered(_rule(path, recording=True)), ch.quorum_writes():
        yield


# -- governed writes ----------------------------------------------------------------------

# The writing principal, installed at boot (`install`): core reads no request auth.
_actor: Callable[[], str] = str
# The content tables (`census.content_tables()`), installed at boot: the guard's removals.
_census: frozenset[str] = frozenset()


def install(*, content_tables: frozenset[str], actor: Callable[[], str]) -> None:
    """At boot: the erasure census's content tables, which the guard watches for removals,
    and the function naming the writing principal of a governed write."""
    global _census, _actor
    _census, _actor = frozenset(content_tables), actor


def census() -> frozenset[str]:
    return _census


def _kind(table: str) -> str:
    return table.removeprefix("loom.")


def refuse_keyed_apart(table: str) -> None:
    """Under the Postgres authority, refuse the table's own stored-row read of a table whose
    head keys its rows apart from the ClickHouse table (in `PG_GOVERNANCE_TABLES`, not
    `in_postgres`): its caller passes the head's rows (`governed_write`'s `stored`). Its
    ClickHouse rows are not the head: a narrowing compared with them could be read as no
    change, and its restrictive record never written. The unit suite's stand-in for the
    read refuses by this too (`tests/unit/conftest.py`)."""
    if pg.enabled() and table in PG_GOVERNANCE_TABLES and not TABLE_KEYS[table].in_postgres:
        raise RuntimeError(
            f"{table}'s Postgres head keys its rows apart from its ClickHouse table: "
            "pass the head's rows as the governed write's stored rows"
        )


async def stored_rows(
    table: str, rows: Sequence[Mapping[str, Any]], pg_conn: Any = None, *, client: Any = None
) -> Sequence[Mapping[str, Any]]:
    """The stored rows of the keys `rows` name, read from the table's store at sequential
    consistency, never a cache: a Postgres head on the caller's connection when there is
    one, else ClickHouse's newest version, through `client` when given. Refused under the
    Postgres authority for a head keyed apart (`refuse_keyed_apart`)."""
    spec = TABLE_KEYS[table]
    refuse_keyed_apart(table)
    keys = list(rows_by_key(table, rows))
    if not keys:
        return []
    names = spec.names
    if spec.in_postgres and pg.enabled():
        unnest = ", ".join(f"${i + 1}::text[]" for i in range(len(names)))
        sql = (
            f"SELECT * FROM {table} WHERE ({', '.join(f'{n}::text' for n in names)}) "
            f"IN (SELECT * FROM unnest({unnest}))"
        )
        args = [[str(k[i]) for k in keys] for i in range(len(names))]
        found = await (pg_conn.fetch(sql, *args) if pg_conn is not None else pg.fetch(sql, *args))
        return [dict(r) for r in found]
    types = [t for _, t in spec.columns]
    if len(names) == 1:
        where, param = f"{names[0]} IN {{keys:Array({types[0]})}}", [k[0] for k in keys]
    else:
        where = f"({', '.join(names)}) IN {{keys:Array(Tuple({', '.join(types)}))}}"
        param = [tuple(k) for k in keys]
    with ch.sequential_reads():
        return await (client or ch.get_client()).query_all(
            f"SELECT * FROM {table} FINAL WHERE {where}", params={"keys": param}
        )


# The parts of a field's fragment bounded where they are built: a set difference's member
# lists, which `_entries` pages, and a row record (`governance_fields._row_record`).
_BOUNDED_PARTS: Final = frozenset({"added", "removed", "row"})


def _fitted(fragment: Mapping[str, Any]) -> dict[str, Any]:
    """A field's fragment as a body holds it: each value as given, or one whose JSON is
    over TEXT_RECORD_MAX bytes or would fail `canonical` (a content key, a long list) by
    that JSON's SHA-256 and length, under `<part>_sha256` and `<part>_length` as
    `text_field` names them."""
    out: dict[str, Any] = {}
    for part, value in fragment.items():
        if part in _BOUNDED_PARTS:
            out[part] = value
            continue
        text = dumps(value)
        if len(text.encode()) <= TEXT_RECORD_MAX and _storable(value):
            out[part] = value
        else:
            out[f"{part}_sha256"] = hashlib.sha256(text.encode()).hexdigest()
            out[f"{part}_length"] = len(text)
    return out


def _storable(value: Any) -> bool:
    try:
        _check_body(value)
    except ValueError:
        return False
    return True


def _entries(
    key: Mapping[str, Any], fields: Mapping[str, Any], rest: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """One row's change as the entries of its records: whole when it fits one body, else
    each set difference's member list (the only list a field's fragment holds) in pages
    of entries of their own, each naming the key, after an entry of its other fields. A
    body holds `rest` beside its entries."""
    fields = {name: _fitted(fragment) for name, fragment in fields.items()}
    whole = {"key": key, "fields": fields}
    lists = [
        (name, side, members)
        for name, fragment in fields.items()
        if isinstance(fragment, Mapping)
        for side, members in fragment.items()
        if side in ("added", "removed")
    ]
    fits = len(dumps({**rest, "rows": [whole]}).encode()) <= BODY_MAX_BYTES
    if fits and all(len(members) <= BODY_PAGE_IDS for *_, members in lists):
        return [whole]
    paged_names = {name for name, *_ in lists}
    unpaged = {name: f for name, f in fields.items() if name not in paged_names}
    out = [{"key": key, "fields": unpaged}] if unpaged else []
    for name, side, members in lists:
        shell = {**rest, "rows": [{"key": key, "fields": {name: {side: []}}}]}
        out += [{"key": key, "fields": {name: {side: page}}} for page in _pages(members, shell)]
    return out


def _changes(
    table: str,
    pairs: Sequence[tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]],
    *,
    actor: str,
    default: Any,
) -> tuple[list[Change], list[Change]]:
    """The restrictive and the widening records of a write: one per effect and filing
    place, each naming the keys it changed and every changed field of each, paged to fit
    a record body, and the write's id (`WRITE_ID`)."""
    write = {WRITE_ID: str(uuid.uuid4())}
    by: dict[tuple[Effect, FiledOn, str, str], list[dict[str, Any]]] = {}
    for old, new in pairs:
        found = classify(table, old, new, default=default)
        for name in found.unclassified:
            _unclassified(table, name)
        for name, value in found.unlisted:
            _unclassified(table, name, value)
        row = new if new is not None else old or {}
        for effect, fields in (("restrictive", found.restrictive), ("widening", found.widening)):
            if fields:
                filed = found.filed_on[effect]  # type: ignore[index]
                place = (effect, filed, *record_place(table, row, filed))
                by.setdefault(place, []).extend(_entries(record_key(table, row), fields, write))  # type: ignore[arg-type]
    out: dict[Effect, list[Change]] = {"restrictive": [], "widening": []}
    change_id = request_id_var.get() or uuid.uuid4().hex
    recorded_actor, generation = _configured.get() or (actor, "")
    for (effect, filed, org, namespace), entries in by.items():
        for body in paged("rows", entries, **write):
            out[effect].append(
                Change(
                    _kind(table),
                    effect,
                    org,
                    namespace,
                    filed,
                    body,
                    change_id=change_id,
                    actor=recorded_actor,
                    config_generation=generation,
                )
            )
    return out["restrictive"], out["widening"]


async def _held(
    table: str,
    keyed: Sequence[Mapping[str, Any]],
    pg_conn: Any,
    stored: Sequence[Mapping[str, Any]]
    | Callable[[], Awaitable[Sequence[Mapping[str, Any]]]]
    | None,
) -> Sequence[Mapping[str, Any]]:
    """The stored rows a governed write compares: the caller's, its reader's, else the
    table's own read."""
    if stored is None:
        return await stored_rows(table, keyed, pg_conn)
    return await stored() if callable(stored) else stored


async def one_row(row: Awaitable[Mapping[str, Any] | None]) -> list[Mapping[str, Any]]:
    """A `stored` reader of one row: the row a store helper's own read returns, if any."""
    held = await row
    return [] if held is None else [held]


def _named(table: str, row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        n: v
        for n, v in row.items()
        if (table, n) in GOVERNED_FIELDS or (table, n) in ORDINARY_FIELDS
    }


async def governed_write[T](
    table: str,
    rows: Sequence[Mapping[str, Any]],
    write: Callable[[], Awaitable[T]],
    *,
    stored: Sequence[Mapping[str, Any]]
    | Callable[[], Awaitable[Sequence[Mapping[str, Any]]]]
    | None = None,
    sets: Mapping[str, Any] | None = None,
    fields: Sequence[str] = (),
    default: Any = UNREAD,
    below_stored: bool = False,
    wrote: Callable[[T], bool] | None = None,
    pg_conn: Any = None,
) -> T:
    """The one way to write a governance table. `rows` are the rows the write commits,
    whole, or with `sets` the keys of rows it updates in place to `sets`; `fields` the
    columns of a write that names no key (a statement over many rows), each of which must
    be ordinary; `default` what a runtime override reads as with no row or a cleared one;
    `below_stored` that a row lands only where its key has no stored row (an
    autoregistration's, versioned below any other), so only those rows are compared;
    `wrote` whether the write's answer says it changed a row, for a write that may find
    none to change: one that did not records no widening.
    Each key's stored row is compared with its committed one (`governance_fields.classify`):
    `stored` when the caller holds the rows a sequential read just returned, or the reader
    `stored` names for a table whose Postgres head keys its rows apart from its ClickHouse
    table, else read from the table's store; and only when a journal store is configured,
    since nothing else reads them. A restrictive record is written before the write, as
    quorum writes (a refused one is GovernanceOutboxUnavailable, and nothing changed); a
    widening one after it returns, or inside `pg_conn`'s transaction under a savepoint. A
    failed widening record leaves the change in place: the record it misses is a restore's
    audit event of a widening. The records name the writing principal (`install`).

    A field the inventory does not classify, or a value its `per_value` rule does not list
    (which records nothing), is counted with the guard's bypasses; under STRICT it raises
    KeyError."""
    for name in fields:
        if unclassified_fields(table, {name: None}) or (table, name) in GOVERNED_FIELDS:
            _unclassified(table, name)
    restrictive: list[Change] = []
    widening: list[Change] = []
    if rows and outbox_store() is not None:
        old = rows_by_key(table, await _held(table, rows, pg_conn, stored))
        new = rows_by_key(table, rows)
        if sets is not None:  # a stored row's read aliases are no committed column
            new = {k: {**_named(table, old[k]), **sets} for k in new if k in old}
        pairs = [(old.get(k), r) for k, r in new.items() if not (below_stored and k in old)]
        restrictive, widening = _changes(table, pairs, actor=_actor(), default=default)
    else:
        for r in rows if sets is None else [sets]:
            for name in unclassified_fields(table, r):
                _unclassified(table, name)
    with _governing(frozenset({table})):
        if restrictive:
            await record(restrictive, pg_conn=pg_conn)
            with ch.quorum_writes():
                result = await write()
        else:
            result = await write()
    if widening and (wrote is None or wrote(result)):
        await record_widening(widening, what=table, pg_conn=pg_conn)
    return result


async def record_widening(
    changes: Change | Sequence[Change], *, what: str, pg_conn: Any = None
) -> bool:
    """The records of a widening change once its write returned, or inside `pg_conn`'s
    transaction under a savepoint. One that fails leaves the change in place: it is logged
    under `what` and counted (`FAILED["widening_after_write"]`), since the record it misses
    is a restore's audit event of a widening and the change is already made. False then,
    so a caller that answers the change may name the missing record."""
    try:
        if pg_conn is None:
            await record(changes)
        else:
            # Under a savepoint: a refused insert would otherwise abort the caller's
            # transaction, and the change with it.
            async with pg_conn.transaction():
                await record(changes, pg_conn=pg_conn)
    # ValueError: a body `canonical` refuses, which the change must not answer for now
    except (GovernanceOutboxUnavailable, ValueError) as e:
        FAILED["widening_after_write"] += 1
        log.error("governance widening record not written for %s: %s", what, type(e).__name__)
        return False
    return True


# -- the guard -----------------------------------------------------------------------------
# It sees every ClickHouse write and every statement on the Postgres pool, and counts a
# write to a governance table outside `governed_write`, a removal from a content table
# outside its removal path, and a field or value `classify` cannot classify. It never
# refuses in production, where a refused revocation would leave access open: it logs,
# counts and reports (`bypasses`, the `governance_journal_bypass` check of `ops.health`).

# Set by the `strict_guard` fixture (tests/unit/conftest.py): a bypass raises
# GovernanceBypass, an unclassified field or value KeyError.
STRICT: bool = False
# (kind, table, field, value, site) -> count, since this process started. `value` is the
# enum word a `per_value` field was given and its rule does not list, else "".
_BYPASS: Counter[tuple[str, str, str, str, str]] = Counter()
# The governance tables' Postgres heads, and the table each one's rows belong to.
PG_GOVERNANCE_TABLES: Final[Mapping[str, str]] = {
    **{t: t for t, spec in TABLE_KEYS.items() if spec.in_postgres},
    "loom.revoked_tokens": "loom.revoked_tokens",
    "loom.scim_users": "loom.scim_users",
    "loom.machine_identities": "loom.machine_identities",
    "loom.principal_groups": "loom.principal_groups",
    "loom.principal_group_members": "loom.principal_groups",
}


class GovernanceBypass(RuntimeError):
    """Under STRICT: a governance write or a content removal outside its scope."""

    def __init__(self, table: str, site: str) -> None:
        super().__init__(f"{table} written outside its governed path, from {site}")
        self.table = table
        self.site = site


def _caller_site() -> str:
    """`<module>.<function>` of the first server frame outside core, else the query tag
    (the op or worker pass), as for a Postgres statement asyncpg reports from the loop."""
    frame = sys._getframe(1)
    while frame is not None:
        module = str(frame.f_globals.get("__name__", ""))
        if module.startswith("server.") and not module.startswith("server.core."):
            return f"{module.removeprefix('server.')}.{frame.f_code.co_name}"
        frame = frame.f_back  # type: ignore[assignment]
    return ch.query_tag_var.get().split(" ")[0] or "?"


def _count(
    kind: Literal["bypass", "unclassified"], table: str, field: str = "", value: str = ""
) -> str:
    site = _caller_site()
    entry = (kind, table, field, value, site)
    _BYPASS[entry] += 1
    if _BYPASS[entry] == 1:
        # SQL can contain credentials. Only a name from the inventory goes to the log.
        tables = chain(GOVERNANCE_TABLES, TOMBSTONES, _census)
        name = next((t for t in tables if t == table), "<unknown>")
        log.error(
            "governance journal %s: %s from %s (request %s)",
            kind,
            name,
            site,
            request_id_var.get(),
        )
    return site


def _unclassified(table: str, field: str, value: str = "") -> None:
    """A field the inventory does not classify, or with `value` a value its `per_value`
    rule does not list."""
    _count("unclassified", table, field, value)
    if STRICT:
        raise KeyError(
            f"{table}.{field} value {value!r} is not listed in its per_value rule"
            if value
            else f"{table}.{field} is not classified in the governance inventory"
        )


def _check(table: str) -> None:
    """Count a write outside its scope: a governance table's outside `governed_write`, its
    removal path or `ungoverned`; a content table's removal outside its removal path."""
    if table in GOVERNANCE_TABLES:
        covered = table in _governed.get()
    else:
        scope = _scope.get()
        covered = table in scope or (ALL in scope and table in _census)
    if covered:
        return
    site = _count("bypass", table)
    if STRICT:
        raise GovernanceBypass(table, site)


def _qualified(table: str, database: str) -> str:
    table = table.strip("`")
    return table if "." in table else f"{database}.{table}"


def observe_insert(table: str, rows: Sequence[Mapping[str, Any]], database: str = "loom") -> None:
    """`CHClient.insert`: a governance table's rows, or a content table's removal rows. An
    unqualified table is `database`'s: `content` for a content shard's client, whose tables
    the census names `content.<table>`."""
    t = _qualified(table, database)
    if t in GOVERNANCE_TABLES or ((tomb := TOMBSTONES.get(t)) and any(tomb(r) for r in rows)):
        _check(t)


_CH_WRITE = re.compile(
    LEADING_COMMENTS
    + r"(?:(?P<insert>INSERT\s+INTO)|(?P<delete>DELETE\s+FROM)"
    + r"|(?P<truncate>TRUNCATE(?:\s+TABLE)?(?:\s+IF\s+EXISTS)?)|(?P<update>UPDATE)"
    + r"|ALTER\s+TABLE)\s+(?P<t>[\w.`]+)(?:\s+ON\s+CLUSTER\s+\S+)?"
    + r"(?:\s+(?P<alter>UPDATE|DELETE|DROP\s+PARTITION))?",
    re.IGNORECASE,
)


@functools.lru_cache(maxsize=4096)
def _ch_target(sql: str, database: str) -> tuple[str, bool] | None:
    """The table a ClickHouse write statement writes, an unqualified one in `database`, and
    whether it removes rows; None for any other statement (a read, DDL, an ALTER that
    changes no row)."""
    m = _CH_WRITE.match(sql)
    if m is None:
        return None
    alter = (m["alter"] or "").upper()
    is_alter = not (m["insert"] or m["delete"] or m["truncate"] or m["update"])
    if is_alter and not alter:
        return None
    removes = bool(m["delete"] or m["truncate"]) or alter.startswith(("DELETE", "DROP"))
    return _qualified(m["t"], database), removes


def observe_statement(sql: str, database: str = "loom") -> None:
    """`CHClient.execute`: an `INSERT … SELECT`, a mutation, a lightweight delete or update,
    an unqualified table in `database` (`observe_insert`)."""
    found = _ch_target(sql, database)
    if found is not None:
        table, removes = found
        if table in GOVERNANCE_TABLES or (removes and table in _census):
            _check(table)


_PG_WRITE = re.compile(
    r"\b(?:(INSERT\s+INTO|UPDATE)|(DELETE\s+FROM|TRUNCATE(?:\s+TABLE)?))\s+(loom\.\w+)",
    re.IGNORECASE,
)


@functools.lru_cache(maxsize=4096)
def _pg_targets(query: str) -> tuple[str, ...]:
    """The tables a Postgres statement makes the guard check: a governance head it writes,
    a content table it deletes from (`pg:<table>`)."""
    out = []
    for m in _PG_WRITE.finditer(query):
        table = m[3].lower()
        if table in PG_GOVERNANCE_TABLES:
            out.append(PG_GOVERNANCE_TABLES[table])
        elif m[2]:
            out.append(f"pg:{table}")
    return tuple(out)


def observe_pg(query: str) -> None:
    """A statement on the Postgres pool (asyncpg's query logger, in a copy of the caller's
    context)."""
    for table in _pg_targets(query):
        if not table.startswith("pg:") or table in _census:
            _check(table)


def bypasses() -> list[dict[str, Any]]:
    """Every counted entry: `{kind, table, field, value, site, count}`, code sites, tables
    and the enum words of writers' code only."""
    return [
        {"kind": k, "table": t, "field": f, "value": v, "site": s, "count": n}
        for (k, t, f, v, s), n in sorted(_BYPASS.items())
    ]


@contextmanager
def ungoverned(reason: str) -> Iterator[None]:
    """Writes that copy governance rows between stores or tables without changing a value
    (a boot copy into a Postgres head, an instance import, a migration), so no record:
    `reason` says why, and the guard stays silent for every governance table. A content
    removal inside stays its removal path's."""
    del reason  # the call site's argument documents it
    with _governing(GOVERNANCE_TABLES):
        yield

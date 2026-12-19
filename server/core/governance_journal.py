"""The governance journal's write side: the outbox, and the rule every removal follows.

A removal takes served rows out of a table that can hold memory content (the erasure
census's `content_tables`) at a caller's request: a delete, a clear, a demote, a redaction,
a source, collection or namespace removal, an erasure, a background retirement. It writes one
restrictive record to the governance outbox before its first write (`removal`), so a
restore that reaches a point after it can take the rows out again. Inside the removal its
ClickHouse inserts are quorum inserts and its mutations wait for every active replica
(`ch.quorum_writes`). A removal whose head commits in Postgres writes its record in that
transaction instead (`commit_pending`).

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

import hashlib
import json
import logging
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Final, Literal

from server.core import ch, pg
from server.core.error_summary import error_summary
from server.core.errors import GovernanceOutboxUnavailable
from server.core.logging_config import request_id_var
from server.core.store import governance_outbox as outbox
from server.settings import settings

log = logging.getLogger(__name__)

Effect = Literal["restrictive", "widening"]
FiledOn = Literal["namespace", "org", "deployment"]
DeleteClass = Literal["removal", "replace", "housekeeping"]
Via = Literal["op", "route", "worker", "cli"]

# A PathRule's tables: every content table.
ALL: Final = "*"
# The migration that created the outbox, from which a build writes records:
# `machines.fleet_at(ch, OUTBOX_MIGRATION)` holds once every live replica runs it
# (`instances.schema_version` counts ClickHouse migrations).
OUTBOX_MIGRATION: Final = 279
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
# Keys that would carry memory or document text, refused at any depth of a body.
CONTENT_KEYS: Final = frozenset({"content", "text", "title", "summary", "query", "prompt"})
# The namespace of the deterministic record ids: a widening change's, and a removal's that
# may be recorded again (`stable_record_id`).
OUTBOX_NS: Final = uuid.UUID("5f0c2e3a-6d4b-5e7f-9a1b-2c3d4e5f6a7b")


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
    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"
    record_id: str = ""  # '' -> a fresh uuid4 (restrictive) or a uuid5 of the change (widening)


@dataclass(frozen=True)
class PathRule:
    """How a delete path on content tables is journalled.

    A `removal` with a `kind` records before its writes; one with `through` is recorded by
    the nested removal it calls. A `replace` or `housekeeping` delete records nothing, and
    its `reason` says why."""

    cls: DeleteClass
    tables: frozenset[str]  # census names ("loom.memory", "pg:loom.memory_current") or {ALL}
    via: Via  # what runs it, named in the reference page's table
    kind: str = ""
    through: str = ""
    reason: str = ""


_MEMORY = frozenset(
    {
        "loom.memory",
        "loom.memory_embeddings",
        "loom.memory_vectors",
        "pg:loom.memory_current",
        "pg:loom.memory_revisions",
    }
)
# A memory's delete retires what it derived too: a procedure's run ledger.
_MEMORY_RETIRE = _MEMORY | {"loom.procedure_runs"}
_DOCUMENTS = frozenset(
    {
        "loom.documents",
        "loom.chunks",
        "loom.chunk_vectors",
        "loom.chunk_terms",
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
_SOURCES = _DOCUMENT_REMOVAL | {"loom.knowledge_sources", "loom.knowledge_source_listings"}
_EVERY = frozenset({ALL})
# The Postgres tables an authority migration's pre-copy holds of a scope
# (`authority_copy.SCOPE_TABLES`).
_AUTHORITY_COPY = frozenset(
    {
        "pg:loom.knowledge_datasets",
        "pg:loom.knowledge_heads",
        "pg:loom.memory_current",
        "pg:loom.memory_revisions",
    }
)


def _removal(tables: frozenset[str], via: Via = "op") -> PathRule:
    return PathRule("removal", tables, via)


# Path id -> rule. A recording removal's kind is its path id.
_PATHS: dict[str, PathRule] = {
    # -- removals: a record before the first write
    "memory.delete": _removal(_MEMORY_RETIRE),
    "memory.delete_version": _removal(_MEMORY_RETIRE),
    "memory.clear": _removal(_MEMORY),
    "memory.demote": _removal(_SHARED),
    # The version's text and every row derived from it: search documents, excerpts, kind
    # records, cached answers and precedents that quote the key, and link suggestions.
    "memory.redact": _removal(
        frozenset(
            {
                "loom.memory",
                "loom.memory_embeddings",
                "loom.memory_chunks",
                "loom.memory_records",
                "loom.memory_record_versions",
                "loom.memory_record_fields",
                "loom.memory_record_conflicts",
                "loom.memory_suggestions",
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
    "blacklist.sweep": _removal(frozenset({"loom.memory", "pg:loom.memory_current"})),
    "facts.expire_by_adapter": _removal(
        frozenset({"loom.entity_triples", "loom.entity_triple_memories"})
    ),
    "collection.delete": _removal(_EVERY),
    "code.repo.remove": _removal(_EVERY),
    "code.repo.remove_all": _removal(_EVERY),
    "namespace.delete": _removal(_EVERY),
    "erasure.request": _removal(_EVERY),
    # recorded by the org_delete job once an org's stop wait ends, before its first erase
    "org.delete": _removal(_EVERY, "worker"),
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
            "pg:loom.document_catalog",
            "pg:loom.knowledge_deliveries",
        },
        "op",
        reason=(
            "a new version supersedes the old one, or a writer takes back its own write; "
            "a restore keeps the version the recovery point held"
        ),
    ),
    "knowledge.restore_undo": PathRule(
        "replace",
        frozenset({"loom.documents", "pg:loom.knowledge_heads"}),
        "op",
        reason=(
            "takes back a document restore's own write-back; the delete that first retired "
            "the document recorded it"
        ),
    ),
    "code.reindex": PathRule(
        "replace",
        frozenset({"loom.code_index_state", "loom.code_files", "loom.code_chunks"}),
        "worker",
        reason="re-derived from the repository at its indexed commit; a restore re-indexes",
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
    "store.superseded": PathRule(
        "replace",
        frozenset({"loom.instance_transfers", "loom.legal_holds"}),
        "worker",
        reason="drops versions below a newer row of the same key, which serves in their place",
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
            }
        ),
        "worker",
        reason=(
            "derived rows and term statistics rebuilt from the memories and documents they "
            "come from"
        ),
    ),
    "authority.move": PathRule(
        "replace",
        _AUTHORITY_COPY,
        "cli",
        reason=(
            "replaces a scope's Postgres memory and document heads, revisions and datasets "
            "with the copy ClickHouse holds, which serves in their place, run by the "
            "authority mover"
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
    "memory.expiry_sweep": PathRule(
        "housekeeping",
        frozenset({"loom.memory", "pg:loom.memory_current"}),
        "worker",
        reason=(
            "reads already skip an expired row; a restored one keeps its past expires_at "
            "and the next pass expires it again"
        ),
    ),
    "authority.copy_forget": PathRule(
        "housekeeping",
        _AUTHORITY_COPY,
        "worker",
        reason=(
            "takes namespaces out of an authority migration's pre-copy, which serves no "
            "reader, for its next pass to copy again"
        ),
    ),
    "knowledge.retired_purge": PathRule(
        "housekeeping",
        frozenset({"loom.chunks", "loom.chunk_vectors", "loom.chunk_terms"}),
        "worker",
        reason="removes chunk versions no reader is served",
    ),
    "knowledge.document_purge": PathRule(
        "housekeeping",
        _DOCUMENT_REMOVAL
        | {
            "loom.document_blobs",
            "loom.blob_uploads",
            "loom.discussion_turns",
            "loom.document_anchors",
            "loom.document_parses",
            "loom.document_links",
            "loom.document_link_targets",
            "loom.document_open_marks",
            "pg:loom.document_catalog",
            "pg:loom.document_uploaders",
            "pg:loom.knowledge_deliveries",
            "pg:loom.knowledge_jobs",
        },
        "worker",
        reason="purges rows and originals a recorded removal already took out of service",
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
    "code.answer_cache": PathRule(
        "housekeeping",
        frozenset({"loom.code_answers"}),
        "op",
        reason=(
            "invalidates a cached answer whose cited code changed; a restored stale entry "
            "fails the same hash check on its next read"
        ),
    ),
    "decision.purge": PathRule(
        "housekeeping",
        _MEMORY
        | {
            "loom.memory_versions",
            "loom.memory_chunks",
            "loom.memory_records",
            "loom.memory_record_versions",
            "loom.memory_record_fields",
            "loom.memory_record_conflicts",
            "loom.memory_doc_stats",
            "loom.memory_reinforcement",
            "loom.memory_categories",
            "loom.memory_belief_sources",
            "loom.memory_code_links",
            "loom.memory_event_refs",
            "loom.memory_instruction_refs",
            "loom.memory_ask_precedents",
            "loom.code_answers",
            "loom.derived_facts",
            "loom.decision_reviews",
            "loom.entity_type_rows",
            "loom.entity_vectors",
            "loom.entity_edge_rows",
            "loom.entity_edge_memories",
            "loom.entity_triple_rows",
            "loom.entity_triple_memories",
            "pg:loom.records",
            "pg:loom.memory_journal",
            "pg:loom.memory_redactions",
            "pg:loom.memory_vector_stage",
            "pg:loom.memory_unconfirmed",
        },
        "worker",
        reason=(
            "removes the decisions mined from a document a recorded removal or erasure took "
            "out, as that removal's cascade"
        ),
    ),
    "erasure.fence": PathRule(
        "housekeeping",
        _EVERY,
        "op",
        reason="deletes a row a running or recent erasure raced or left; the erasure recorded it",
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
                "pg:loom.knowledge_uploads",
                "pg:loom.conversation_threads",
                "pg:loom.conversation_states",
                "pg:loom.context_offloads",
                "pg:loom.jobs",
                "pg:loom.tasks",
            }
        ),
        "worker",
        reason=(
            "drops Postgres rows past their keep window: copies ClickHouse holds, settled "
            "deliveries, finished jobs, expired replay keys, uploads and offload heads, and "
            "conversation heads and ended tasks past their retention, which a restore brings "
            "back past it again"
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
                "loom.knowledge_uploads",
                "loom.learnings_queue",
                "loom.instance_transfer_parts",
                "loom.agent_run_claims",
                "loom.idempotency",
                "loom.instance_transfers",
                "loom.erasure_hold_waits",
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
            "is done, and an account link nothing activated, or a row the authority holds a "
            "copy of; no reader is served them"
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


def _dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical(body: Mapping[str, Any]) -> str:
    """The body as stored: sorted keys, no spaces, UTF-8. Refuses a content key at any
    depth, a list of more than BODY_MAX_IDS items and more than BODY_MAX_BYTES: a
    ValueError, a caller's bug, since bodies are built from ids."""
    _check_body(body)
    text = _dumps(body)
    if len(text.encode()) > BODY_MAX_BYTES:
        raise ValueError(f"a governance record body is over {BODY_MAX_BYTES} bytes")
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
    room = BODY_MAX_BYTES - len(_dumps({**rest, key: []}).encode())
    pages: list[list[Any]] = [[]]
    used = 0
    for item in ids:
        size = len(_dumps(item).encode()) + 1  # with its comma
        if pages[-1] and (len(pages[-1]) == BODY_PAGE_IDS or used + size > room):
            pages.append([])
            used = 0
        pages[-1].append(item)
        used += size
    return [{**rest, key: page} for page in pages]


def text_field(key: str, value: str) -> dict[str, Any]:
    """A free-text value of a body (an erasure's scope, a blacklist pattern): `{key: value}`,
    or for one over TEXT_RECORD_MAX bytes as JSON, its SHA-256 and length in characters
    under `<key>_sha256` and `<key>_length`. JSON, since a control character takes six."""
    if len(json.dumps(value, ensure_ascii=False).encode()) <= TEXT_RECORD_MAX:
        return {key: value}
    digest = hashlib.sha256(value.encode()).hexdigest()
    return {f"{key}_sha256": digest, f"{key}_length": len(value)}


def stable_record_id(kind: str, key: str) -> str:
    """The record id of a removal that may be recorded again, an erasure's saga run or an
    org deletion's job pass: the same for every attempt at the removal `key` names, so the
    outbox keeps one record of it."""
    return str(uuid.uuid5(OUTBOX_NS, f"{kind}:{key}"))


# -- writing ------------------------------------------------------------------------------

# Refused outbox writes by effect, and the records left unwritten after a failed removal
# (`removal_after_error`), since this process started.
FAILED: Counter[str] = Counter()
# kind -> when its last refusal was logged (`time.monotonic()`).
_WARNED: dict[str, float] = {}


def _row(change: Change, n: int) -> dict[str, Any]:
    change_id = change.change_id or request_id_var.get() or uuid.uuid4().hex
    record_id = change.record_id or (
        str(uuid.uuid5(OUTBOX_NS, f"{change_id}:{change.kind}:{n}"))
        if change.effect == "widening"
        else str(uuid.uuid4())
    )
    return {
        "record_id": record_id,
        "org": change.org,
        "namespace": change.namespace,
        "kind": change.kind,
        "effect": change.effect,
        "filed_on": change.filed_on,
        "change_id": change_id,
        "actor": change.actor,
        "body": canonical(change.body),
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
    rows = [_row(c, n) for n, c in enumerate(batch)]
    if not rows:
        return []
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
        raise GovernanceOutboxUnavailable() from e
    return [r["record_id"] for r in rows]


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
    """The restrictive record of a removal on `path`."""
    return Change(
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
        record_id=record_id or str(uuid.uuid4()),
    )


# The content tables the current task is inside a delete path for.
_scope: ContextVar[frozenset[str]] = ContextVar("governance_scope", default=frozenset())


@dataclass
class _Pending:
    """The records of a Postgres-held removal, which its head's transaction writes."""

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
        yield
    finally:
        _scope.reset(token)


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
    in_pg_commit: bool = False,
) -> AsyncIterator[list[str]]:
    """A removal on `path`: its record (one per body of a `paged` list), then the block's
    writes as quorum writes. Yields the record ids ([] with no journal store).

    The records are written before the block runs, unless `in_pg_commit` and the outbox
    is Postgres's: then the head transaction the block commits writes them
    (`commit_pending`), a block that writes before that commit, or makes none, writes them
    first (`record_pending`), and when the block ends with no such commit they are written
    on the way out, unless the block found it removed nothing (`removed_nothing`). A failed
    write there never hides the block's own error, which is raised as it was."""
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
    pending = _Pending(changes) if in_pg_commit and outbox_store() == "postgres" else None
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
    """The record of a Postgres-held removal whose head commit did not write it, or whose
    transaction may have rolled back after it did: written again (one row per record id),
    since replaying a restrictive record only restricts."""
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
    Postgres-held removal."""
    pending = _pending.get()
    if pending is not None:
        await record(pending.changes, pg_conn=conn)
        pending.written = True


async def record_pending() -> None:
    """Inside a Postgres-held removal, before the block's first write when that write
    precedes its head commit or has none to follow (chunks of a source with no live head):
    the records are written now, on their own, so no later commit or exit writes them
    again. A refused write raises GovernanceOutboxUnavailable and drops them too: nothing
    was removed. No-op in a removal that recorded before its block."""
    pending = _pending.get()
    if pending is not None and pending.changes:
        try:
            await record(pending.changes)
        finally:
            pending.changes.clear()


def removed_nothing() -> None:
    """Inside a Postgres-held removal whose block removed nothing after all (its store
    refused the commit before writing anything, or the key had moved on): the records no
    write carried yet are dropped, so none is written on the way out. No-op in a removal
    that recorded before its block."""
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

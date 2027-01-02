"""Repository for the loom.documents table (chunk-level rows live in knowledge_repo).

ReplacingMergeTree(version) keyed on (org, namespace, source_uri); FINAL
collapses to the latest version of each doc.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence, Set
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime
from typing import Any, Final, Literal, NamedTuple, NotRequired, TypedDict, cast

from clickhouse_connect.driver.exceptions import DatabaseError
from pydantic import BaseModel, ConfigDict, Field

from server.core import (
    audit_label,
    ch_params,
    governance_journal,
    label_scope,
    replica_versions,
    request_work,
)
from server.core.ch import (
    decision_reads,
    decision_settings,
    own_write_reads,
    plain_reads,
    query_step_tag,
    sequential_reads,
    uncounted_in_request,
)
from server.core.ch_errors import TOO_MANY_ROWS_CODE, error_code
from server.core.errors import (
    BackendUnavailableError,
    HoldsUnreadableError,
    LegalHoldError,
    ValidationError,
)
from server.core.final_reads import keyed_by_index
from server.core.hashing import hash_text, sha256_document_text, sha256_text
from server.core.key_range import after_key_params, after_key_sql
from server.core.listed_names import quoted_names
from server.core.naming import (
    every_key_name,
    is_mirror_name,
    is_reserved_name,
    is_shadow,
    key_names,
    shadow_name_sql,
    shadow_of,
    target_of,
    target_sql,
)
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.core.rmt_carry import register
from server.core.tag_sql import TagFilter, tag_where
from server.erasure.domain.scopes import ERASED, PERSON_COLUMNS
from server.knowledge.domain import hidden_text, list_order
from server.knowledge.domain.addresses import MIRROR_SUFFIX
from server.knowledge.domain.assigned_source import outside_copies_sql
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.document_gate import DocumentAdmission
from server.knowledge.domain.document_heads import TEXT_FIELDS
from server.knowledge.domain.legal_holds import PRESERVED, source_names_of, unreadable_message
from server.knowledge.domain.list_order import PathBound, Position
from server.knowledge.domain.live_chunks import has_live_chunks_sql, live_chunk_sql
from server.knowledge.domain.sealed_documents import CONTENT_BYTES
from server.knowledge.domain.source_fields import CREATED_KEY, LINK_KEY, PARTS_INLINE_KEY
from server.knowledge.domain.sources import SOURCE_TAG_PREFIX, json_object
from server.knowledge.store import document_parses, document_removals, erasure_hold
from server.knowledge.store import legal_holds as holds_store
from server.observability.store.event_reads import MASKED_EVENTS, served_labels
from server.settings import settings

log = logging.getLogger(__name__)


class DocumentRow(BaseModel):
    """Read shape. `metadata` stays the JSON-encoded string the column stores."""

    model_config = ConfigDict(frozen=True)

    org: str
    namespace: str
    source_uri: str
    doc_id: str
    title: str = ""
    description: str = ""
    content: str
    tags: list[str] = []
    metadata: str = "{}"
    version: int
    superseded_at: datetime | None = None
    ingested_at: datetime
    content_sha256: str = ""
    blob_path: str = ""
    blob_size: int = 0
    blob_content_type: str = ""
    original_filename: str = ""
    blob_erased_at: datetime | None = None
    # Who wrote it and what it is (provenance, erasure by user); access never reads these.
    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"
    actor: str = ""
    source_class: str = ""
    # Who wrote the text (`provenance`: '' unknown, person, bot or agent) and how its
    # writer knows it ('' unknown, firsthand, reported or inferred).
    author_kind: str = ""
    evidence_class: str = ""
    # The source's revision (1, 2, ... per source_uri; 0 on a row no write numbered)
    # and, for a file Loom parsed, its format, extraction artifact (a sha256 in
    # loom.document_blobs), parser, coverage JSON and the ingestion that published it.
    revision: int = 0
    format: str = ""
    artifact_sha256: str = ""
    parser: str = ""
    coverage: str = ""
    ingestion_id: str = ""
    # A mirrored document's permission list (`domain.access_list`); "" elsewhere. No read
    # op returns it.
    access_json: str = ""
    auto_anchors_off: int = 0  # 1: automatic anchors are off for this document
    # Hidden text: 1 when this revision's extraction checked for it; the spans of the
    # passages the original hid, over `content` (`hidden_text.spans_json`: '' not checked).
    hidden_checked: int = 0
    hidden_json: str = ""
    # A person's review of the hidden passages (sticky): the passage hashes served to
    # every reader, who set them and when, and the detected hashes the text held then.
    hidden_visible: list[str] = Field(default_factory=list)
    hidden_visible_by: str = ""
    hidden_visible_at: datetime | None = None
    hidden_reviewed: list[str] = Field(default_factory=list)
    check_off: int = 0  # 1: the content checks leave this document out
    # The person who protected the document against agents' writes ('' when it is not
    # protected), when, and through which client.
    protected_by: str = ""
    protected_at: datetime | None = None
    protected_channel: str = ""
    # What the revision's write changes and why, as sent; and the person who published it
    # from an agent's draft ('' for a direct write). Neither passes to the next revision.
    change_note: str = ""
    published_by: str = ""
    # The row's label (docs/architecture/labels.md, `label_scope.HEAD_COLUMNS`), sticky:
    # the one knowledge.upsert computed, else taken from the row a write replaces.
    input_namespaces: list[str] = Field(default_factory=list)
    label_set_id: int = 0
    reach_removed: list[str] = Field(default_factory=list)
    derived_from_run: str = ""
    # The quoted sections the write appended after the item's text from links to its
    # source's listed hosts (`server.knowledge.domain.unfurl.Sections`); '' for none. Of
    # this revision's text alone.
    unfurl_json: str = ""


def _hydrate(row: dict[str, Any]) -> DocumentRow:
    return DocumentRow(
        org=row["org"],
        namespace=row["namespace"],
        source_uri=row["source_uri"],
        doc_id=str(row["doc_id"]),
        title=row.get("title", "") or "",
        description=row.get("description", "") or "",
        content=row["content"],
        tags=list(row.get("tags") or []),
        metadata=row.get("metadata") or "{}",
        version=int(row["version"]),
        superseded_at=row.get("superseded_at"),
        ingested_at=row["ingested_at"],
        content_sha256=hash_text(row.get("content_sha256")),
        blob_path=row.get("blob_path") or "",
        blob_size=int(row.get("blob_size") or 0),
        blob_content_type=row.get("blob_content_type") or "",
        original_filename=row.get("original_filename") or "",
        blob_erased_at=row.get("blob_erased_at"),
        agent=row.get("agent") or "-",
        user_id=row.get("user_id") or "-",
        session_id=row.get("session_id") or "-",
        actor=row.get("actor") or "",
        source_class=row.get("source_class") or "",
        author_kind=row.get("author_kind") or "",
        evidence_class=row.get("evidence_class") or "",
        revision=int(row.get("revision") or 0),
        format=row.get("format") or "",
        artifact_sha256=row.get("artifact_sha256") or "",
        parser=row.get("parser") or "",
        coverage=row.get("coverage") or "",
        ingestion_id=row.get("ingestion_id") or "",
        access_json=row.get("access_json") or "",
        auto_anchors_off=int(row.get("auto_anchors_off") or 0),
        hidden_checked=int(row.get("hidden_checked") or 0),
        hidden_json=row.get("hidden_json") or "",
        hidden_visible=list(row.get("hidden_visible") or []),
        hidden_visible_by=row.get("hidden_visible_by") or "",
        hidden_visible_at=row.get("hidden_visible_at"),
        hidden_reviewed=list(row.get("hidden_reviewed") or []),
        check_off=int(row.get("check_off") or 0),
        protected_by=row.get("protected_by") or "",
        protected_at=row.get("protected_at"),
        protected_channel=row.get("protected_channel") or "",
        change_note=row.get("change_note") or "",
        published_by=row.get("published_by") or "",
        unfurl_json=row.get("unfurl_json") or "",
        **label_scope.carried(row),
    )


async def get_one(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    include_superseded: bool = False,
    own_write: bool = False,
    ch: _CHClient | None = None,
) -> DocumentRow | None:
    """Fetch one document by (org, namespace, source_uri).

    include_superseded=False returns only the live row; True returns the
    latest row regardless of supersede state (audit/replay). Under the Postgres
    authority the newer of the source's head and ClickHouse's row answers
    (`get_many_by_uris`, which says what `own_write` does).
    """
    found = await get_many_by_uris(
        org,
        namespace,
        [source_uri],
        include_superseded=include_superseded,
        own_write=own_write,
        ch=ch,
    )
    return found[0] if found else None


async def revision_by_ingestion(
    org: str, namespace: str, source_uri: str, ingestion_id: str, *, ch: _CHClient | None = None
) -> int | None:
    """The revision an ingestion job published for the source, from any version
    row of it that names the job, the latest or not: a later write of the
    source (a text write, which names no job) does not hide it. Read without
    FINAL; None when no row names the job (it did not publish, or merges have
    folded its row into a later write's). Under the Postgres authority a commit not yet
    published counts (`pg_documents.committed_revision`)."""
    from server.core import pg

    if pg.enabled():
        from server.knowledge.store import pg_documents

        committed = await pg_documents.committed_revision(org, namespace, source_uri, ingestion_id)
        if committed is not None:
            return committed
    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT revision FROM loom.documents"
        " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
        " AND ingestion_id = {id:String} ORDER BY version DESC LIMIT 1",
        params={"org": org, "ns": namespace, "uri": source_uri, "id": ingestion_id},
    )
    return int(row["revision"]) if row else None


# A document that still serves its original: a write without fresh bytes carries
# such a row's original forward, and the sweep keeps every original one names.
LIVE_ORIGINAL_SQL = "blob_path != '' AND superseded_at IS NULL AND blob_erased_at IS NULL"

# The columns of a row whose original the sweep took: a restore or a move writes them.
NO_ORIGINAL: dict[str, Any] = {
    "blob_path": "",
    "blob_size": 0,
    "blob_content_type": "",
    "original_filename": "",
}


def serves_original(row: DocumentRow | None) -> bool:
    """`LIVE_ORIGINAL_SQL` for a row already read."""
    return (
        row is not None
        and bool(row.blob_path)
        and row.superseded_at is None
        and row.blob_erased_at is None
    )


async def _current_where(org: str, namespace: str, params: dict[str, Any]) -> str:
    """The condition of the documents `current_document_tally` counts, under the request's
    label scope, its values bound into `params`. The count scans the namespace by its
    names, so the read holds the request's store figures back by its scope
    (`request_work.decided_scope`)."""
    params["org"] = org
    label = await request_work.decided_scope(org, [namespace])
    names = label_scope.namespaces_sql(label, params)
    return f"org = {{org:String}} AND {names} AND superseded_at IS NULL"


async def current_document_tally(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> tuple[int, datetime | None]:
    """Current documents of the namespace (superseded versions left out), and the
    newest ingest among them (None when there is none)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {}
    where = await _current_where(org, namespace, params)
    row = await ch.query_one(
        "SELECT count() AS n, if(n = 0, NULL, max(ingested_at)) AS latest "
        f"FROM loom.documents FINAL WHERE {where}",
        params=params,
    )
    return (int(row["n"]), row["latest"]) if row else (0, None)


async def current_document_counts_by_writer(
    org: str, namespace: str, *, not_by: Sequence[str], ch: _CHClient | None = None
) -> tuple[int, int]:
    """How many current documents of the namespace `current_document_tally` counts, and how
    many of them no actor in `not_by` wrote, in one statement."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"not_by": list(not_by)}
    where = await _current_where(org, namespace, params)
    row = await ch.query_one(
        "SELECT count() AS n, countIf(actor NOT IN {not_by:Array(String)}) AS others "
        f"FROM loom.documents FINAL WHERE {where}",
        params=params,
    )
    return (int(row["n"]), int(row["others"])) if row else (0, 0)


async def own_document_counts(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> tuple[int, int]:
    """Current documents of the namespace itself, without its shadow's, that the request
    reads, and how many of them carry no removal entry. A document that carries none
    passes every term of any request's condition, so the second count is the same for
    every reader of the namespace. The count scans the namespace by its name, so the read
    holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    label = label_scope.without_shadows(await label_scope.scope(org, [namespace]))
    await request_work.withhold_store_parts_under(org, label)
    names = label_scope.namespaces_sql(label, params)
    row = await ch.query_one(
        "SELECT count() AS n, countIf(empty(reach_removed)) AS bare "
        "FROM loom.documents FINAL "
        f"WHERE org = {{org:String}} AND {names} AND superseded_at IS NULL",
        params=params,
    )
    return (int(row["n"]), int(row["bare"])) if row else (0, 0)


async def shared_document_exists(org: str, namespace: str, *, ch: _CHClient | None = None) -> bool:
    """Whether the namespace holds a current document written for no one user
    (`user_id` is '-'). The read scans the namespace by its names, so it holds the
    request's store figures back by its scope (`request_work.decided_scope`)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    label = await request_work.decided_scope(org, [namespace])
    names = label_scope.namespaces_sql(label, params)
    row = await ch.query_one(
        "SELECT 1 AS found FROM loom.documents FINAL "
        f"WHERE org = {{org:String}} AND {names} "
        "AND superseded_at IS NULL AND user_id = '-' LIMIT 1",
        params=params,
    )
    return row is not None


async def shared_document_count(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """How many current documents the namespace holds written for no one user (`user_id`
    is '-'). The count scans the namespace by its names, so it holds the request's store
    figures back by its scope (`request_work.decided_scope`)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    label = await request_work.decided_scope(org, [namespace])
    names = label_scope.namespaces_sql(label, params)
    row = await ch.query_one(
        "SELECT count() AS n FROM loom.documents FINAL "
        f"WHERE org = {{org:String}} AND {names} "
        "AND superseded_at IS NULL AND user_id = '-'",
        params=params,
    )
    return int((row or {}).get("n") or 0)


async def current_document_counts(
    org: str, namespaces: list[str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """Live documents directly in each requested namespace, including empty ones. The
    count scans the namespaces by their names, so it holds the request's store figures
    back by its scope (`request_work.decided_scope`)."""
    if not namespaces:
        return {}
    ch = ch or _default_client()
    # One group per target and one per its shadow.
    params: dict[str, Any] = {"org": org, "lim": 2 * len(namespaces)}
    label = await request_work.decided_scope(org, namespaces)
    names = label_scope.namespaces_sql(label, params)
    rows = await ch.query_all(
        "SELECT namespace, count() AS n FROM loom.documents FINAL "
        f"WHERE org = {{org:String}} AND {names} "
        "AND superseded_at IS NULL GROUP BY namespace LIMIT {lim:UInt32}",
        params=params,
    )
    counts = dict.fromkeys(namespaces, 0)
    for r in rows:
        shown = label_scope.present(str(r["namespace"]))
        counts[shown] = counts.get(shown, 0) + int(r["n"])
    return counts


async def get_many_by_uris(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    include_superseded: bool = False,
    own_write: bool = False,
    ch: _CHClient | None = None,
) -> list[DocumentRow]:
    """Bulk read across N URIs in one round-trip. Empty list → no CH call.

    Under the Postgres authority each source's head and its latest ClickHouse row are
    read, and the newer version answers: the head serves a commit ClickHouse does not
    have yet, and ClickHouse a write of a build that commits no heads (one serving
    beside this one in a rolling upgrade, or after a rollback), which the source's next
    commit adopts (`pg_documents.commit`). At one version ClickHouse's copy answers,
    with ERASED for a person's name the head holds so (`_erased_names`). A head that owes
    nothing while ClickHouse holds no row at its version, read with sequential
    consistency, is not served and stays: the reconcile after a ClickHouse restore
    publishes it unless its privacy removal is purged, a user or namespace erasure
    deletes it, and a speaker erasure waits for it.

    Before a head still owed answers above ClickHouse's row, the `purged` privacy removal
    records at its address are read. A head that carries the document id such a record
    names, or was committed before the record entered that state and is not above a
    version the record holds, is confirmed with sequential consistency: while ClickHouse
    holds no row of its address it is not served and stays, until the reconcile of a
    Postgres restore deletes it, and over a row there the newer of the two answers. A
    read that cannot read the records raises.

    With `own_write` the read sees the caller's own acknowledged write on any replica
    (`_first_read`), and under the Postgres authority reads again, with sequential
    consistency, every source with no head and every row newer than its head
    (`_unanswered`).

    Inside a request those reads past the heads and ClickHouse's first statement (the
    purge records, the text, a read with sequential consistency) run uncounted whatever
    the head is (`_newest`): the read takes a head under every label and its caller judges
    it after, so the statements a head in its state takes tell nothing of one the caller
    is not served."""
    newest = await _newest(org, namespace, source_uris, include_superseded, ch, own_write=own_write)
    return [
        _hydrate(r) for r in newest.values() if include_superseded or r.get("superseded_at") is None
    ]


# Each mirror suffix at an address's end, with the blanks before it, as
# `addresses.canonical` strips them, in RE2.
_MIRROR_SUFFIXES_RE = rf"(?:\s*{MIRROR_SUFFIX})+$"


async def highest_number(
    org: str,
    namespace: str,
    prefix: str,
    pattern: str,
    group: int,
    *,
    ch: _CHClient | None = None,
) -> int | None:
    """The highest number group `group` (1-based) of the RE2 `pattern` reads from the
    address of any document stored under `prefix` in the namespace, a mirrored copy's
    with its `#<source id>` suffixes stripped first; None when no document is stored under
    it. A key-prefix range read of each address as stored: in canonical form it would
    lose the range. It reads every stored version with no FINAL: numbers only grow, so
    the maximum over every version is the answer. `pattern` is one
    `reference_rules.compile_pattern` accepted, and ClickHouse reads it with the same RE2."""
    row = await (ch or _default_client()).query_one(
        "SELECT max(toUInt64OrZero(extractGroups(replaceRegexpOne(source_uri, "
        "{suffix:String}, ''), {pattern:String})[{group:UInt8}])) AS n, count() AS seen "
        "FROM loom.documents WHERE org = {org:String} AND namespace = {ns:String} "
        "AND startsWith(source_uri, {prefix:String}) SETTINGS max_execution_time = 5",
        params={
            "org": org,
            "ns": namespace,
            "prefix": prefix,
            "suffix": _MIRROR_SUFFIXES_RE,
            "pattern": pattern,
            "group": group,
        },
    )
    if row is None or not int(row["seen"]):
        return None
    return int(row["n"])


# What a read that only asks whether a source has a document selects; with the label
# columns, for a namespace the label condition narrows; and for an address judged under a
# target and its shadow (`label_scope.judged_rows`), the entries a capped shadow's row is
# judged by and each row's deletion too.
_SOURCE_VERSION = ("source_uri", "version")
_SOURCE_LABELS = (*_SOURCE_VERSION, *label_scope.DEPENDENT_COLUMNS)
_SOURCE_JUDGED = (*_SOURCE_LABELS, "input_namespaces", "superseded_at")


async def known_uris(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> set[str]:
    """The sources among `source_uris` that have a document, deleted ones included, as
    `get_many_by_uris` finds them but without reading any text. Its callers count deleted
    ones, so each source is judged and read as `label_hidden` with `deleted_heads` judges
    and reads it: in an org that may hold a labelled row, by the version and label columns
    of its newest rows under the namespace and its derived shadow, so a head the label
    condition leaves out, or a tombstone a shadow row it leaves out outranks, is unknown;
    in an org that holds none, by its row under the namespace alone, whose label columns
    are read only while the condition leaves rows of the namespace out. A derived shadow's
    head is judged under its target's scope (`label_hidden`). The request's store figures
    are held back by that scope first (`judged_scope`)."""
    scope = await judged_scope(org, namespace)
    if not source_uris:
        return set()
    both = await judges_deleted_heads(org, namespace)
    return set((await _by_label(org, namespace, source_uris, scope, ch, deleted_heads=both))[0])


async def uris_at_address_sha256(
    org: str, namespace: str, address_sha256s: Sequence[str], *, ch: _CHClient | None = None
) -> list[str]:
    """The addresses of the namespace's documents, deleted ones included, whose sha256
    (`removal_audit.address_sha256`) is among `address_sha256s`, in one statement: no table
    keys a document by its address hash, so it hashes every row of the namespace. It reads
    every row whatever the label condition hides: its caller (`document_state.stored_at`)
    answers hashes alone, each judged by its address's head under the condition. It reads
    rows the caller may not be served, so the read holds the request's store figures back
    where the org may hold a labelled row (`request_work.withhold_store_parts_in`)."""
    at = sorted(set(address_sha256s))
    if not at:
        return []
    await request_work.withhold_store_parts_in(org)
    # `hex` answers upper case: the hashes are upper-cased once, not each row lowered.
    among, params = ch_params.one_of("hex(SHA256(source_uri))", [h.upper() for h in at], "at")
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT source_uri FROM loom.documents"
        f" WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {among}"
        " LIMIT {n:UInt32}",
        {"org": org, "ns": namespace, "n": len(at), **params},
    )
    return [str(r["source_uri"]) for r in rows]


# What a reader that compares a stored reference with a document's head selects: no
# title and no text.
_HEAD_FACTS = (
    "source_uri",
    "version",
    "superseded_at",
    "user_id",
    "doc_id",
    "revision",
    "metadata",
    "tags",
    "blob_path",
    "artifact_sha256",
)


async def head_facts(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, Any]]:
    """Each source's newest row as `get_many_by_uris` finds it, deleted and user-owned ones
    included, `_HEAD_FACTS` only. Under the Postgres authority the newer of the head and
    the ClickHouse row (`_newest`)."""
    return await _newest(org, namespace, source_uris, True, ch, _HEAD_FACTS)


# What a reader that labels a document it cites selects: its title and metadata, no text,
# and the label columns a serving reader applies `label_scope.admits` to.
_HEAD_LABELS = (
    "source_uri",
    "version",
    "superseded_at",
    "revision",
    "title",
    "tags",
    "metadata",
    *label_scope.DEPENDENT_COLUMNS,
)


async def head_labels(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    include_superseded: bool = False,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Any]]:
    """Each source's newest row as `get_many_by_uris` finds it, `_HEAD_LABELS` only; a
    deleted head is left out unless `include_superseded` (`head_columns`)."""
    return await head_columns(
        org, namespace, source_uris, _HEAD_LABELS, deleted=include_superseded, ch=ch
    )


def head_metadata(row: Mapping[str, Any]) -> dict[str, Any]:
    """The metadata of a head row `head_labels` or `head_columns` answers: a dict under the
    Postgres authority, JSON text on ClickHouse."""
    raw = row.get("metadata")
    return raw if isinstance(raw, dict) else json_object(str(raw or ""))


async def head_columns(
    org: str,
    namespace: str,
    source_uris: list[str],
    columns: Sequence[str],
    *,
    deleted: bool,
    own_write: bool = False,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Any]]:
    """Each source's newest row as `get_many_by_uris` finds it: its address, version and
    `superseded_at`, then `columns`; a deleted head is left out unless `deleted`. Under the
    Postgres authority the newer of the head and the ClickHouse row (`_newest`).
    `own_write` is as in `get_many_by_uris`."""
    selected = tuple(dict.fromkeys(("source_uri", "version", "superseded_at", *columns)))
    newest = await _newest(org, namespace, source_uris, deleted, ch, selected, own_write)
    if deleted:
        return newest
    return {u: r for u, r in newest.items() if r.get("superseded_at") is None}


async def tags_of(
    org: str, namespace: str, source_uris: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, list[str]]:
    """{address: tags} of `source_uris`: every tag any stored row of the address carries,
    of any version, a deleted one included, as `held_addresses_sql` reads them, so a read
    that holds addresses alone leaves out what a statement leaves out. An address with no
    row is absent. One statement for each list of addresses a parameter carries, which
    takes every row whatever label columns it carries: its caller holds the request's store
    figures back first (`copy_freshness.kept`). A reader that serves an address only a head
    its label scope admits reads `served_tags`."""
    client = ch or _default_client()
    out: dict[str, list[str]] = {}
    for part in ch_params.chunks(sorted(set(source_uris))):
        rows = await client.query_all(
            "SELECT source_uri, groupUniqArrayArray(tags) AS tags FROM loom.documents "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND source_uri IN {uris:Array(String)} GROUP BY source_uri LIMIT {limit:UInt32}",
            params={"org": org, "ns": namespace, "uris": part, "limit": len(part)},
        )
        out.update((str(r["source_uri"]), list(r["tags"] or ())) for r in rows)
    return out


async def served_tags(
    org: str,
    scope: label_scope.LabelScope,
    source_uris: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, list[str]]:
    """{address: tags} of `source_uris` under `scope`, a request's label scope of one target
    (any other raises `ValueError`): every tag of the versions, a deleted one included, of
    the names at each address that decide whether a read under that scope withholds the
    document it serves. The first is the name of the head the condition admits: of the
    target and the derived shadows the scope reads, the name whose head (`FINAL`) the
    condition admits, a live head before a deleted one, then the newest, then the target's.
    The second is the target, whenever the condition admits its head, a deleted one
    included: a document a labelled revision moved into the shadow is still the target's
    document. A name whose head the scope hides gives none of its versions a say. The
    target's tags are every version's, an older one the scope hides included, as `tags_of`
    takes them; a shadow's are those of the versions the condition admits: a version there
    it hides, of a label set the caller does not read or carrying a removal they do not
    hold, is never served to them. The heads judged are those ClickHouse holds, as the
    statements that leave held addresses out read them, and under the Postgres authority the
    authority's heads as well (`_said_by_authority`): a name either gives a say has one, and
    each head the authority's judgement picks adds its own tags. So a revision committed but
    not published yet withholds what its own tags and the versions ClickHouse holds of the
    names it gives a say withhold, and what the head it replaces withholds. An address with
    no head the scope admits is absent. One statement for each list of addresses a parameter
    carries; it reads every row of the scope's names in its range twice, hidden ones
    included, and under the Postgres authority each name's heads are read before it."""
    if scope.targets is None or len(scope.targets) != 1:
        shown = "every name" if scope.targets is None else quoted_names(scope.targets)
        raise ValueError(f"served_tags reads one target's names, not {shown or 'other names'}")
    from server.core import pg

    client = ch or _default_client()
    uris = sorted(set(source_uris))
    target_name = scope.targets[0]
    said: dict[str, set[str]] = {}
    out: dict[str, list[str]] = {}
    if pg.enabled():
        said, out = await _said_by_authority(org, scope, target_name, uris, ch)
    target = f"NOT {shadow_name_sql()}"
    for part in ch_params.chunks(uris):
        params: dict[str, Any] = {"org": org, "uris": part, "limit": len(part)}
        names = label_scope.namespaces_sql(scope, params)
        # The scope's names alone, whatever label columns a row carries: every version of
        # the target counts, hidden ones included.
        keys = label_scope.key_sql(scope, params)
        params["pairs"] = len(part) * len(params[label_scope.names_param()])
        # Each name's head is judged after FINAL resolves it: the name whose admitted head
        # is live, else the newest (the target's on a tie), and the target when admitted.
        # The outer read takes every version of the target there and the versions of a
        # shadow the condition admits, by name, marking those of the names judged here;
        # the loop below keeps those and the names the authority's heads judge.
        rows = await client.query_all(
            "SELECT source_uri, namespace, groupUniqArrayArray(tags) AS tags,"
            " (namespace, source_uri) IN (SELECT"
            " arrayJoin(judged) AS judged_name, source_uri FROM (SELECT source_uri,"
            " arrayDistinct(arrayPushFront(groupArrayIf(namespace, "
            f"{target}), argMax(namespace, (superseded_at IS NULL, version, {target}))))"
            " AS judged FROM loom.documents FINAL WHERE org = {org:String}"
            f" AND {names} AND source_uri IN {{uris:Array(String)}}"
            " GROUP BY source_uri LIMIT {limit:UInt32})) AS has_say FROM loom.documents"
            f" WHERE org = {{org:String}} AND {keys} AND source_uri IN {{uris:Array(String)}}"
            f" AND ({target} OR {names}) GROUP BY source_uri, namespace LIMIT {{pairs:UInt32}}",
            params=params,
        )
        for r in rows:
            uri = str(r["source_uri"])
            if r["has_say"] or uri in said.get(str(r["namespace"]), ()):
                out[uri] = list(dict.fromkeys([*out.get(uri, ()), *(r["tags"] or ())]))
    return out


async def _said_by_authority(
    org: str,
    scope: label_scope.LabelScope,
    target: str,
    source_uris: list[str],
    ch: _CHClient | None,
) -> tuple[dict[str, set[str]], dict[str, list[str]]]:
    """Under the Postgres authority, {name: addresses}: at each of `source_uris`, the name
    whose head a read under `scope`, the request's scope of `target`, serves, and the
    target whenever the scope admits its head, judged by the heads the authority answers
    (`head_columns`, a deleted one included) as `served_tags` judges ClickHouse's; and
    {address: tags} of the heads so picked. A head committed but not published yet is
    one of them, so it can give its name a say that ClickHouse's head does not, and its
    tags are in no ClickHouse row yet. The shadow's read runs uncounted in the request
    (`_newest`); the target's is counted, after its caller held the request's store
    figures back."""
    names = (target, *label_scope.reads_shadows(scope, [target]))
    columns = (*_HEAD_REACH, "tags")
    found = await asyncio.gather(
        *(head_columns(org, name, source_uris, columns, deleted=True, ch=ch) for name in names)
    )
    said: dict[str, set[str]] = {}
    tags: dict[str, list[str]] = {}
    for uri in source_uris:
        admitted = {
            name: heads[uri]
            for name, heads in zip(names, found, strict=True)
            if uri in heads and label_scope.admits(heads[uri], scope)
        }
        ranked = sorted(
            admitted.items(),
            key=lambda h: (h[1].get("superseded_at") is None, int(h[1]["version"]), h[0] == target),
        )
        if ranked:
            for name in {ranked[-1][0], target} & admitted.keys():
                said.setdefault(name, set()).add(uri)
                tags.setdefault(uri, []).extend(admitted[name].get("tags") or ())
    return said, {uri: list(dict.fromkeys(t)) for uri, t in tags.items()}


def held_addresses_sql(
    params: dict[str, Any],
    org: str,
    tagged: Collection[tuple[str, str]],
    unread_native: Collection[str],
) -> str:
    """A term over `namespace` and `source_uri` that holds for each address a native
    withhold leaves out, its values set in `params`: an address of a namespace of
    `tagged` that is no copy address and that a stored row of `org` carries the tag of
    that namespace's pair on, or any `source:` tag in a namespace of `unread_native`;
    '' when both are empty. Right over any table that names a document's address: the
    held addresses are those `loom.documents` stores, read as one range of its key per
    namespace and built once a statement. No FINAL: an address that any version row
    tags with a withheld source stays held, which only leaves more out."""
    if not tagged and not unread_native:
        return ""
    params.update(
        wh_org=org,
        wh_native_ns=sorted({namespace for namespace, _ in tagged} | set(unread_native)),
        wh_tagged=sorted(tagged),
        wh_unread_native=sorted(unread_native),
        wh_source=SOURCE_TAG_PREFIX,
    )
    return (
        "(namespace, source_uri) IN (SELECT namespace, source_uri FROM loom.documents"
        " WHERE org = {wh_org:String} AND namespace IN {wh_native_ns:Array(String)}"
        f" AND {outside_copies_sql(params)} AND ("
        "arrayExists(t -> has({wh_tagged:Array(Tuple(String, String))}, (namespace, t)), tags)"
        " OR (namespace IN {wh_unread_native:Array(String)}"
        " AND arrayExists(t -> startsWith(t, {wh_source:String}), tags))))"
    )


async def judged_scope(org: str, namespace: str) -> label_scope.LabelScope:
    """The request's scope of `namespace`'s target, for a read that takes the target's heads,
    counted, whatever label columns they carry, and judges them by it: by address after the
    read, or in its own statement, as `list_deleted` judges each address across the target
    and its derived shadow. The request holds its store figures back by the scope and the
    org first (`request_work.withhold_store_parts_under`), for a list of no address too: a
    caller may pass what its own read of the target found, and the hold must not tell
    whether that read found a row."""
    scope = await label_scope.scope(org, [target_of(namespace)])
    await request_work.withhold_store_parts_under(org, scope)
    return scope


async def admitted_heads(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    columns: Sequence[str] = _HEAD_LABELS,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Any]]:
    """Each live head of `source_uris` as `get_many_by_uris` finds it (`head_columns`),
    `columns` and the label columns, less the heads the label condition leaves out: what a
    read that serves a head's existence, revision or labels without its text answers
    from. A derived shadow's head is judged under its target's scope with its entries too,
    which a capped shadow's head is judged by (`label_scope.admits`). The request's store
    figures are held back by that scope first (`judged_scope`)."""
    scope = await judged_scope(org, namespace)
    if not source_uris:
        return {}
    entries = ("input_namespaces",) if is_shadow(namespace) else ()
    selected = (*columns, *label_scope.DEPENDENT_COLUMNS, *entries)
    heads = await head_columns(org, namespace, source_uris, selected, deleted=False, ch=ch)
    return _admitted(heads, namespace, scope)


def _admitted(
    rows: dict[str, dict[str, Any]], namespace: str, scope: label_scope.LabelScope
) -> dict[str, dict[str, Any]]:
    """Those of `rows`, read in `namespace` by source, that `scope` keeps; a row without
    the label columns reads as one that carries no removal."""
    return {
        uri: row
        for uri, row in rows.items()
        if label_scope.admits({**row, "namespace": namespace}, scope)
    }


async def label_hidden(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    own_write: bool = False,
    ch: _CHClient | None = None,
    scope: label_scope.LabelScope | None = None,
    deleted_heads: bool = False,
) -> set[str]:
    """The sources among `source_uris` whose newest row, a deleted one included, the label
    condition leaves out: each answers as missing, at every time. Empty, with no read,
    while the condition leaves no row of the namespace out; a derived shadow is always
    read, its rows judged by label set under its target's scope (`label_scope.scope`).
    Outside a request (a worker, auth off, a process with no loader) that scope is the
    plain filter of the target, which reads no set of its shadow, so every shadow source
    answers as missing there, as it does from `revision_heads`, `known_uris` and
    `admitted_heads`: a worker that reads a shadow's heads does not call them.
    `own_write` is as in `get_many_by_uris`. `scope` is the request's scope of
    `namespace`'s target when the caller took it already. The request's store figures are
    held back by that scope first (`judged_scope`), whether or not the condition leaves a
    row of the namespace out: the caller reads the target's rows at these addresses,
    counted, before or after.

    `deleted_heads`, for a read of a target that answers from a deleted head (a
    tombstone in its restore window, a deleted document's state or its facts), and that
    no reserved name (a mirror, a code store) takes: a source whose rows under the
    target and its derived shadow, judged as `label_split` judges them, the condition
    keeps none of is left out too. A labelled write over a document of the target stores
    it in the shadow and leaves a tombstone under the target that carries no label,
    which the live row in the shadow outranks: judged by its removal entries alone, the
    tombstone would tell a reader who does not read that row's set that the address
    holds a document. A person's kept version the condition leaves out decides nothing,
    as a restore judges it: the shared document under the target is judged as if no one
    kept a version. Both names are then read whatever they hold, and whatever the
    condition leaves out of the target, unless the org holds no labelled row
    (`label_scope.may_hold_labelled_rows`), where no shadow row can outrank a tombstone.
    A read of live heads alone needs none of this: the tombstone serves it nothing."""
    judged = await label_judged(
        org,
        namespace,
        source_uris,
        own_write=own_write,
        ch=ch,
        scope=scope,
        deleted_heads=deleted_heads,
    )
    return judged[1]


async def label_judged(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    own_write: bool = False,
    ch: _CHClient | None = None,
    scope: label_scope.LabelScope | None = None,
    deleted_heads: bool = False,
) -> tuple[dict[str, dict[str, Any]], set[str]]:
    """`label_hidden`'s judgement with the rows it keeps: the newest row of each source the
    label condition keeps, by address, with its version and label columns, and apart from
    them the sources it leaves out. Both empty, with no read, while the condition leaves no
    row of the namespace out and, with `deleted_heads` (as in `label_hidden`), the org
    holds no labelled row either; so a derived shadow's sources always come with their
    rows. With `deleted_heads` a kept source comes with its row under the target, and a
    source with only a shadow row there is left out or absent. The sources are read in
    slices of one parameter's bound (`ch_params.chunks`), each name's statements once per
    slice."""
    if scope is None:
        scope = await judged_scope(org, namespace)
    else:
        await request_work.withhold_store_parts_under(org, scope)
    if not source_uris:
        return {}, set()
    both = deleted_heads and await judges_deleted_heads(org, namespace)
    if not scope.leaves_out(namespace) and not both:
        return {}, set()
    kept: dict[str, dict[str, Any]] = {}
    hidden: set[str] = set()
    for part in ch_params.chunks(list(dict.fromkeys(source_uris))):
        rows, out = await _by_label(org, namespace, part, scope, ch, own_write, deleted_heads=both)
        kept |= {uri: found[0] for uri, found in rows.items()}
        hidden |= out
    return kept, hidden


async def judges_deleted_heads(org: str, *namespaces: str) -> bool:
    """Whether a read that answers from deleted heads of `namespaces` judges them under
    their derived shadows too (`label_hidden`'s `deleted_heads`, `known_uris`, the heads
    `source_claims` serves with deleted ones, the lists that keep deleted documents and
    the stale list's page, `judged_and` and `outranked_and`, and the writes, deletes and
    inspect reads of an address, `moved_away` and `moved_and`): whether an address there may
    hold a tombstone a labelled write left when it stored the document in the derived
    shadow. A labelled write lands in the shadow of a namespace a caller writes, never of a
    reserved name (a mirror, a code store, a shadow), and only in an org that may hold a
    labelled row. Decided by the names and the org's label state, never by a row, so
    `knowledge.bulk_add` decides by it whether it reads the target's holds whatever its
    addresses hold (`writes._Bulk.hides_heads`)."""
    return any(not is_reserved_name(n) for n in namespaces) and (
        await label_scope.may_hold_labelled_rows(org)
    )


async def moved_away(
    org: str,
    namespace: str,
    source_uris: Sequence[str],
    scope: label_scope.LabelScope | None,
    *,
    own_write: bool = False,
) -> set[str]:
    """`label_hidden` with `deleted_heads` of `source_uris` under `scope`, for a write
    or a delete that decides over the namespace's head at each address: a tombstone a
    labelled write left there when it stored the document in the derived shadow reads as
    no document to a request that does not read the row it moved, and the head itself is
    judged by the write's own label checks. A write or a delete passes every address
    where it is served no live document, whatever it holds; the legal hold check under a
    request's scope (`legal_holds.assert_not_held`) passes every address it names
    whenever the target's holds name a source (`legal_holds._stored_heads`): a delete's
    check before its claim names every address of the call, and its check under the
    claim only an address whose served document is stored in the shadow. Which addresses
    are passed depends on no row the caller is not served, so the request sends the same
    statements over such a tombstone as over an address that never held a document.
    Empty, with no read, without a scope and where the target may hold no such tombstone
    (`judges_deleted_heads`): under a reserved name, and in an org that holds no labelled
    row."""
    if scope is None or not source_uris or not await judges_deleted_heads(org, namespace):
        return set()
    return await label_hidden(
        org, namespace, list(source_uris), own_write=own_write, scope=scope, deleted_heads=True
    )


async def label_split(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    own_write: bool = False,
    ch: _CHClient | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    """Each source judged by its address under `namespace`'s target and the target's derived
    shadow, as a keyed memory read judges a key: the newest row under each name, a deleted
    one included, with its version, deletion and label columns alone (its entries among
    them, which a capped shadow's row is judged by), read whatever the label condition
    leaves out; of those, the live rows, else the newest deleted one
    (`label_scope.judged_rows`). The rows the condition keeps of those, by address, and
    apart from them the sources it keeps none of, which answer as missing. A document a
    labelled write stored in the shadow is judged by its row there, not by the tombstone it
    left under the target, which carries that row's own label. For a read that notes the
    rows it keeps (`audit_label.note`): a row the condition keeps for this reader may carry
    a label another reader of the namespace does not read. `own_write` is as in
    `get_many_by_uris`. The shadow's rows are read uncounted in a request (`_newest`), the
    target's counted but for its confirm reads (`_confirm`), and the request's store
    figures are held back by the target's scope first (`judged_scope`)."""
    scope = await judged_scope(org, namespace)
    if not source_uris:
        return {}, set()
    return await _by_label(
        org, target_of(namespace), source_uris, scope, ch, own_write, both_names=True
    )


async def _by_label(
    org: str,
    namespace: str,
    source_uris: list[str],
    scope: label_scope.LabelScope,
    ch: _CHClient | None,
    own_write: bool = False,
    *,
    both_names: bool = False,
    deleted_heads: bool = False,
) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    """The sources among `source_uris` that have a document, deleted ones included, split
    into the rows `scope` keeps of those each is judged by, by address, and the sources
    whose judged rows it keeps none of. Under `namespace` alone a source is judged by its
    newest row, whose label columns are read only while `scope` leaves rows of the
    namespace out, and under a derived shadow with its entries, which a capped shadow's
    row is judged by; with `both_names`, by its newest rows under `namespace`, a target, and
    under its derived shadow (`label_scope.judged_rows`), read uncounted in a request.
    With `deleted_heads`, under both names too, less a person's kept version `scope` does
    not admit, which decides nothing (`label_scope.decides`), as `source_claims.judged_head`
    judges it; a source is kept only where `scope` keeps its newest row under `namespace`,
    if it has one, and one of the rows both names judge it by, and its row under
    `namespace` is what it keeps.
    Each name is read apart, the reads sent at once (`_newest`): one statement of
    `loom.documents`, and under the Postgres authority a read of the name's committed
    heads too, for a head still owed above ClickHouse's row a read of the `purged` privacy
    removal records at its address (`_of_purged_documents`), and a second statement of
    `loom.documents` at sequential consistency for a published head newer than the row
    ClickHouse showed, for a head at such a record's address that is matched, gone or at
    another version, or, with `own_write`, for a row no head answers for."""
    names = key_names(namespace) if both_names or deleted_heads else [namespace]
    if both_names or deleted_heads or is_shadow(namespace):
        columns = _SOURCE_JUDGED
    else:
        columns = _SOURCE_LABELS if scope.leaves_out(namespace) else _SOURCE_VERSION
    found = await asyncio.gather(
        *(_newest(org, name, source_uris, True, ch, columns, own_write) for name in names)
    )
    kept: dict[str, list[dict[str, Any]]] = {}
    hidden: set[str] = set()
    for uri in dict.fromkeys(source_uris):
        rows = [
            {**by_uri[uri], "namespace": name}
            for name, by_uri in zip(names, found, strict=True)
            if uri in by_uri
        ]
        if deleted_heads:
            # A kept version the reader is not served leaves the shared document's judgement
            # as it is with no kept version: it tells no reader whether someone kept one.
            rows = [row for row in rows if label_scope.decides(row, scope)]
        admitted = label_scope.admitted_judged(rows, scope)
        if deleted_heads:
            # The target's own row, a tombstone included, is what a read of it answers from.
            own = [row for row in rows if row["namespace"] == namespace]
            if (rows and not admitted) or not all(label_scope.admits(r, scope) for r in own):
                hidden.add(uri)
            elif own:
                kept[uri] = own
        elif admitted:
            kept[uri] = admitted
        elif rows:
            hidden.add(uri)
    return kept, hidden


# What a write's label reads of a document it cites, and a read of the document a request
# is served reads of its head: the head's namespace, revision and label columns.
_HEAD_REACH = ("namespace", "revision", "label_set_id", "input_namespaces", "reach_removed")


async def head_reach(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    sized: bool = False,
    deleted: bool = False,
    own_write: bool = True,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Any]]:
    """Each source's newest row as `get_many_by_uris` finds it, a deleted one only with
    `deleted`, `_HEAD_REACH` only, no text (`head_columns`), read as an own write unless
    `own_write` is False, for a read that holds its own consistency. Its answer decides
    what a request is served. Without `sized`: a write's label reads the documents it
    cites (`document_reads.readable_heads`); `source_claims.served_documents` reads the
    documents `knowledge.bulk_add`'s entries replace and those of a decision's evidence
    windows (`decision_evidence._namespace_windows`); and a past-time `knowledge.get`
    reads the heads it serves (`past_time._kept`, `past_time.passages_as_served`, through
    `source_claims.served_heads`). With `sized`, a citation check and a proposal's sources
    read the heads `knowledge.get` serves (`source_claims.served_document_heads`). So each
    statement is a decision statement, tagged `label_heads` or `sized_heads`. With
    `sized`, also the UTF-8 bytes of each head's text (`CONTENT_BYTES`), read in the
    statement that reads the row they measure: under the Postgres authority a head newer
    than ClickHouse's row answers with the measure it keeps, which for text Postgres keeps
    in base64 (`pg.keep_text`) is of that form, larger than the text."""
    columns = (*_HEAD_REACH, CONTENT_BYTES) if sized else _HEAD_REACH
    with query_step_tag("sized_heads" if sized else "label_heads"), decision_reads():
        return await head_columns(
            org, namespace, source_uris, columns, deleted=deleted, own_write=own_write, ch=ch
        )


# What decides whether a row every reader of a namespace reads may cite a document: each
# live head's user and its label columns.
_SHARE_HEAD = ("namespace", "user_id", "label_set_id", "input_namespaces", "reach_removed")


async def share_heads(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, Any]]:
    """Each live source's newest row as `get_many_by_uris` finds it with `own_write`,
    `_SHARE_HEAD` only, no text (`head_columns`), whatever the request's label scope
    admits: what decides whether a row every reader of the namespace reads may cite it
    (`citations.first_unshared`), so each statement is a decision statement."""
    with query_step_tag("share_heads"), decision_reads():
        return await head_columns(
            org, namespace, source_uris, _SHARE_HEAD, deleted=False, own_write=True, ch=ch
        )


# What an episode version of a document stored in a derived shadow takes of its head: its
# label, and the hash of its text, which says whether a new episode's parse is the head's.
_MARK_HEAD = ("label_set_id", "reach_removed", "content_sha256")


async def mark_label_heads(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, Any]]:
    """Each source's newest row as `get_many_by_uris` finds it with `own_write`, a deleted
    one included, `_MARK_HEAD` only, no text (`head_columns`), whatever the request's label
    scope admits: the label each episode version of a document stored in a derived shadow
    carries (`mark_writes.write_wave`), read under the documents' claims. That label decides
    who reads the episode, so each statement is a decision statement."""
    with query_step_tag("mark_label_heads"), decision_reads():
        return await head_columns(
            org, namespace, source_uris, _MARK_HEAD, deleted=True, own_write=True, ch=ch
        )


# The label of each named version of a document: its row of `loom.documents` while one is
# stored, which outranks its chunks (a relabel may have rewritten theirs), else its chunks'.
_VERSION_LABELS = """
SELECT namespace, source_uri, version, argMax(label, own) AS label FROM (
    SELECT namespace, source_uri, version, (label_set_id, reach_removed) AS label, 1 AS own
    FROM loom.documents WHERE org = {org:String}
      AND (namespace, source_uri, version) IN {keys:Array(Tuple(String, String, UInt64))}
    UNION ALL
    SELECT namespace, source_uri, doc_version AS version,
           (label_set_id, reach_removed) AS label, 0 AS own
    FROM loom.chunks WHERE org = {org:String}
      AND (namespace, source_uri, doc_version) IN {keys:Array(Tuple(String, String, UInt64))}
)
GROUP BY namespace, source_uri, version LIMIT {n:UInt32}"""


async def labels_of_versions(
    org: str, keys: Sequence[tuple[str, str, int]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str, int], label_scope.RowLabel]:
    """(namespace, source_uri, version) -> the label set and removals of each named
    version of a document: from its row of `loom.documents` while a merge has not taken it,
    else from the chunks written with it; a version with neither is absent. The keys bound
    a slice at a time. A decision statement read sequentially consistent: the label is what
    an episode a pass raises from that version's parse carries (`mark_writes.write_wave`),
    which a reach erasure of it finds the episode by."""
    wanted = sorted(set(keys))
    with query_step_tag("labels_of_versions"), decision_reads(), sequential_reads():
        rows = await query_all_sliced(
            ch or _default_client(),
            _VERSION_LABELS,
            {"org": org, "keys": wanted, "n": len(wanted)},
            "keys",
        )
    return {
        (str(r["namespace"]), str(r["source_uri"]), int(r["version"])): (
            int(r["label"][0]),
            tuple(r["label"][1]),
        )
        for r in rows
    }


_SOURCE_METADATA = (
    "source_uri",
    "version",
    "superseded_at",
    "access_json",
    "tags",
    "blob_erased_at",
)


async def ordinary_live_source_uris(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> set[str]:
    """Live sources that need only the caller's namespace grant."""
    newest = await _newest(org, namespace, source_uris, False, ch, _SOURCE_METADATA)
    return {
        uri
        for uri, row in newest.items()
        if row.get("superseded_at") is None
        and not row.get("access_json")
        and not any(tag.startswith("source-id:") for tag in row.get("tags") or [])
        and row.get("blob_erased_at") is None
    }


async def _of_purged_documents(
    org: str, namespace: str, owed: Mapping[str, int], ch: _CHClient | None
) -> list[str]:
    """Of `owed`, source to version of the heads still owed above ClickHouse's row, the
    sources a document read confirms before it answers one. Those a privacy removal
    record in state `purged` matches as the reconcile of a Postgres restore matches a
    head (`pg_documents.purged_heads`, answered `named` or `timed`); a head answered as
    neither was written above the version its record holds. And those at the address of
    such a record that are gone, or at another version, when read again: the first read
    no longer answers for them. One ClickHouse read of the records at these addresses of
    the caller's org and namespace (`document_removals.purges`), and Postgres only at an
    address a record names. A read that fails raises."""
    from server.knowledge.store import pg_documents

    if not owed:
        return []
    at = {sha256_text(uri): uri for uri in owed}
    records = [
        (at[address], doc_id, below, entered)
        for _, _, address, doc_id, below, entered in await document_removals.purges(
            [(org, namespace, address) for address in at], ch=ch
        )
    ]
    if not records:
        return []
    answered = await pg_documents.purged_heads(org, namespace, records)
    matched = {u for u, (_, named, timed) in answered.items() if named or timed}
    rest = sorted({u for u, _, _, _ in records} - matched)
    still = await pg_documents.heads(org, namespace, rest, columns=_SOURCE_VERSION) if rest else {}
    moved = {u for u in rest if u not in still or int(still[u].row["version"]) != owed[u]}
    return sorted(matched | moved)


async def _newest(
    org: str,
    namespace: str,
    source_uris: list[str],
    include_superseded: bool,
    ch: _CHClient | None,
    columns: tuple[str, ...] = (),
    own_write: bool = False,
) -> dict[str, dict[str, Any]]:
    """Each source's newest row as `get_many_by_uris` finds it (`_newest_rows`). Its rows
    are read under every label and judged after the read, and what the read costs depends
    on what the name holds at the addresses: the bytes of the first statement, and under
    the Postgres authority the statements a head owed, unbacked or headless takes
    (`_confirm`). Inside a request those statements run uncounted under either name
    (`ch.uncounted_in_request`): in no `ch` or `pg` part of `Server-Timing`, the request's
    ledger row or its write trace, its statements under the op in `log_comment`. A
    target's read counts its head read and its first statement alone, whatever the
    address holds, and its caller holds back the bytes that statement reads where a row it
    is not served may be there (`request_work.withhold_store_parts_in`). A derived shadow's
    read counts nothing, so a row the caller's labels hide there adds nothing to the
    request's counted work. A row the caller is served adds nothing either. A worker pass
    reads for no caller, and counts the read."""
    with uncounted_in_request(is_shadow(namespace)):
        return await _newest_rows(
            org, namespace, source_uris, include_superseded, ch, columns, own_write
        )


async def _newest_rows(
    org: str,
    namespace: str,
    source_uris: list[str],
    include_superseded: bool,
    ch: _CHClient | None,
    columns: tuple[str, ...],
    own_write: bool,
) -> dict[str, dict[str, Any]]:
    """Each source's newest row as `get_many_by_uris` finds it. With `columns` a row holds
    those columns alone (`source_uri` and `version` among them). A head still owed above
    ClickHouse's row (the first statement's, or the one read with sequential consistency
    where an own-write read reads its source again, `_unanswered`) that a `purged`
    privacy removal record matches (`_of_purged_documents`) is confirmed with sequential
    consistency and, while ClickHouse holds no row of its address, is not served. No read
    deletes a head. Inside a request every statement past the head read and the first
    statement runs uncounted (`_confirm`)."""
    from server.core import pg

    if not source_uris:
        return {}
    if not pg.enabled():
        with _first_read(own_write, postgres=False):
            rows = await _read(org, namespace, source_uris, include_superseded, ch, columns)
        return {str(r["source_uri"]): r for r in rows}
    from server.knowledge.store import document_text, pg_documents

    texts = [c for c in columns or TEXT_FIELDS if c in document_text.TEXT_COLUMNS]
    at_head = tuple(c for c in columns if c not in document_text.TEXT_COLUMNS)
    heads = await pg_documents.heads(org, namespace, source_uris, columns=at_head)
    with _first_read(own_write, postgres=True):
        rows = await _read(org, namespace, source_uris, True, ch, columns)
    newest = {r["source_uri"]: r for r in rows}
    # Past these two statements every one confirms a head or a row in its state, which a
    # head the caller is not served takes as a served one does: none counts in a request.
    with uncounted_in_request():
        await _confirm(org, namespace, heads, newest, own_write, texts, ch, columns)
    for uri, head in heads.items():
        # At one version ClickHouse's copy answers: it differs only by a stamp made in
        # place (an older build's erasure tombstone, an erased original), and by a name
        # a user erasure replaced, which the head answers (`_erased_names`).
        if uri not in newest or int(newest[uri]["version"]) < int(head.row["version"]):
            newest[uri] = head.row
        elif int(newest[uri]["version"]) == int(head.row["version"]):
            newest[uri] = _erased_names(newest[uri], head.row)
    return newest


async def _confirm(
    org: str,
    namespace: str,
    heads: dict[str, Any],
    newest: dict[str, dict[str, Any]],
    own_write: bool,
    texts: list[str],
    ch: _CHClient | None,
    columns: tuple[str, ...],
) -> None:
    """`_newest_rows`'s statements past its head read and its first read of ClickHouse,
    sent only for a head or a row in its state: the `purged` privacy removal records at
    the address of a head still owed (`_of_purged_documents`), a read with sequential
    consistency of a head that owes nothing above ClickHouse's row, of one such a record
    matches and of a row an own-write read reads again (`_unanswered`), and the text of a
    head newer than ClickHouse's row (`_head_texts`). `heads` loses each head left out,
    and `newest` takes each row the confirming read found, or loses its source."""
    # A head that owes nothing is published: a replica showing nothing at its version is
    # behind, or ClickHouse holds no row of that version (one restored to an earlier
    # point, or erased by a build that keeps no heads, which leaves older writers' rows).
    # Confirmed with sequential consistency, then left out of the answer: the head stays
    # for the reconcile after a ClickHouse restore to publish, unless its privacy removal
    # is purged, or a user or namespace erasure to delete; a speaker erasure waits for it.
    unbacked = [
        u
        for u, h in heads.items()
        if not h.owed and int(newest.get(u, {}).get("version", 0)) < int(h.row["version"])
    ]
    again = _unanswered(own_write, newest, heads)
    owed = {
        u: int(h.row["version"])
        for u, h in heads.items()
        if h.owed and int(newest.get(u, {}).get("version", 0)) < int(h.row["version"])
    }
    purged = await _of_purged_documents(org, namespace, owed, ch)
    if unbacked or again or purged:
        with sequential_reads():
            confirmed = {
                r["source_uri"]: r
                for r in await _read(org, namespace, unbacked + again + purged, True, ch, columns)
            }
        _adopt(newest, again, confirmed)
        # A source of an own-write read whose first statement showed a row above its head:
        # the row read with sequential consistency decides whether the head is owed above it.
        late = {
            u: int(heads[u].row["version"])
            for u in again
            if u in heads
            and heads[u].owed
            and int(confirmed.get(u, {}).get("version", 0)) < int(heads[u].row["version"])
        }
        purged += await _of_purged_documents(org, namespace, late, ch)
        for uri in unbacked:
            got = confirmed.get(uri)
            if got is not None and int(got["version"]) >= int(heads[uri].row["version"]):
                newest[uri] = got
                continue
            heads.pop(uri)
            if got is not None:
                newest[uri] = got
            else:
                newest.pop(uri, None)
        # A purged document's head is left out only while ClickHouse holds no row of its
        # address: the purge leaves none, so a row there is a later document's, and the
        # head above it, which may be its delete, answers as any head does.
        for uri in purged:
            if uri in confirmed:
                newest[uri] = confirmed[uri]
            else:
                heads.pop(uri)
                newest.pop(uri, None)
    if texts:
        await _head_texts(org, namespace, heads, newest, texts, ch, columns)


async def _head_texts(
    org: str,
    namespace: str,
    heads: dict[str, Any],
    newest: dict[str, dict[str, Any]],
    texts: list[str],
    ch: _CHClient | None,
    columns: tuple[str, ...],
) -> None:
    """The text `texts` of each head newer than ClickHouse's row, which serves its source:
    such a head owes ClickHouse its commit, so its delivery holds the text
    (`document_text.text_at`). A head whose text the read left out was published and
    moved on, or taken back, since its read: its source is answered as one with no head,
    from ClickHouse's newest row read with sequential consistency, or not at all."""
    from server.knowledge.store import document_text, pg_documents

    serving = {
        u: (int(h.row["version"]), h.owed)
        for u, h in heads.items()
        if u not in newest or int(newest[u]["version"]) < int(h.row["version"])
    }
    if not serving:
        return
    got = await document_text.text_at(org, namespace, serving, columns=tuple(texts), ch=ch)
    gone = [u for u in serving if u not in got]
    for uri, text in got.items():
        heads[uri] = pg_documents.Head({**heads[uri].row, **text}, heads[uri].owed)
    if not gone:
        return
    with sequential_reads():
        again = {r["source_uri"]: r for r in await _read(org, namespace, gone, True, ch, columns)}
    for uri in gone:
        heads.pop(uri)
        if uri in again:
            newest[uri] = again[uri]
        else:
            newest.pop(uri, None)


async def follow_newest(
    org: str, namespace: str, read: Mapping[str, int], ch: _CHClient | None
) -> tuple[set[str], set[str]]:
    """Point each head of `read` (source -> the version its caller read) at ClickHouse's
    newest row of its source, read whole with sequential consistency
    (`pg_documents.follow_clickhouse`); a head whose source ClickHouse holds no row of is
    dropped (`pg_documents.drop_unbacked`). The reconcile's steps call it under their
    journal path. The sources moved, and the sources whose head it dropped."""
    from server.knowledge.store import pg_documents

    with sequential_reads():
        rows = {r["source_uri"]: r for r in await _read(org, namespace, sorted(read), True, ch)}
    dropped: set[str] = set()
    for uri in sorted(set(read) - set(rows)):
        if await pg_documents.drop_unbacked(org, namespace, uri, read[uri]):
            dropped.add(uri)
    moved = await pg_documents.follow_clickhouse(
        org, namespace, {u: (read[u], rows[u]) for u in rows}
    )
    return moved, dropped


def _erased_names(row: dict[str, Any], head: Mapping[str, Any]) -> dict[str, Any]:
    """`row`, ClickHouse's copy at the head's version, with ERASED in each person column
    (`PERSON_COLUMNS`) the head holds it in. A user erasure rewrites the head before
    ClickHouse, and a replica read without sequential consistency may not hold that
    rewrite yet: a write would store the name again."""
    erased = {c: ERASED for c in PERSON_COLUMNS if c in row and head.get(c) == ERASED}
    return {**row, **erased} if erased else row


def _first_read(own_write: bool, *, postgres: bool) -> AbstractContextManager[None]:
    """The scope of a document read's first ClickHouse statement. An `own_write` read
    sees the caller's own acknowledged write on any replica: under the ClickHouse
    authority it reads with sequential consistency; under the Postgres authority the
    source's head answers for the write, so it reads without, inside a caller's
    sequential scope too, and a source no head answers for is read again: by a read of
    rows every source with no head and every row newer than its head (`_unanswered`),
    by a read of heads alone the live sources with no head (`_headless`)."""
    if not own_write:
        return nullcontext()
    return plain_reads() if postgres else own_write_reads()


def _unanswered(
    own_write: bool, newest: Mapping[str, Mapping[str, Any]], heads: Mapping[str, Any]
) -> list[str]:
    """The sources of a read's first statement that no head answers for, which an
    own-write read of rows under the Postgres authority reads again with sequential
    consistency: a source with no head, live or deleted, and one whose ClickHouse row
    is newer than its head. A lagging replica may still show such a row erased, taken
    back, or with a name a user erasure replaced in place, and a write under the
    source's claim stores what it reads. A source the first statement did not find
    stays missing. Empty for a read that is no own write."""
    if not own_write:
        return []
    return [
        uri
        for uri, row in newest.items()
        if uri not in heads or int(row["version"]) > int(heads[uri].row["version"])
    ]


def _headless(own_write: bool, live: Iterable[str], heads: Collection[str]) -> list[str]:
    """The live sources no head backs, which an own-write read of heads alone
    (`document_heads`) under the Postgres authority reads again with
    sequential consistency: a lagging replica may still show one erased or taken back.
    Without a head a source only moves toward deleted, absent or an earlier row, so a
    stale deleted or absent answer is left as missing there; the read of rows reads a
    deleted one again too (`_unanswered`)."""
    if not own_write:
        return []
    return [uri for uri in live if uri not in heads]


def _adopt(newest: dict[str, Any], uris: list[str], confirmed: Mapping[str, Any]) -> None:
    """Each of `uris` as the read with sequential consistency found it, or dropped."""
    for uri in uris:
        if uri in confirmed:
            newest[uri] = confirmed[uri]
        else:
            newest.pop(uri)


# A column a head keeps in its row that ClickHouse computes: the UTF-8 bytes of the text,
# `length(content)` read from the size stream (FINAL skips that rewrite of length() and
# would read every document's text).
_COLUMN_SQL = {CONTENT_BYTES: f"content.size AS {CONTENT_BYTES}"}


async def _read(
    org: str,
    namespace: str,
    source_uris: list[str],
    include_superseded: bool,
    ch: _CHClient | None,
    columns: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """The sources' latest loom.documents rows in ClickHouse (only live ones unless
    `include_superseded`); with `columns`, those columns alone."""
    ch = ch or _default_client()
    where = [
        "org = {org:String}",
        "namespace = {ns:String}",
        "source_uri IN {uris:Array(String)}",
    ]
    if not include_superseded:
        where.append("superseded_at IS NULL")
    projection = (
        ", ".join(_COLUMN_SQL.get(c, c) for c in columns)
        if columns
        else """org, namespace, source_uri, doc_id, title, description, content,
               tags, metadata, version, superseded_at, ingested_at, blob_path, blob_size,
               toString(blob_content_type) AS blob_content_type,
               original_filename, content_sha256, blob_erased_at,
               agent, user_id, session_id, actor, toString(source_class) AS source_class,
               toString(author_kind) AS author_kind,
               toString(evidence_class) AS evidence_class,
               revision, toString(format) AS format, artifact_sha256, parser, coverage,
               ingestion_id, access_json, auto_anchors_off, hidden_checked, hidden_json,
               hidden_visible, hidden_visible_by, hidden_visible_at, hidden_reviewed,
               check_off, protected_by, protected_at, protected_channel, change_note,
               published_by, input_namespaces, label_set_id, reach_removed,
               derived_from_run, unfurl_json"""
    )
    return await ch.query_all(
        f"""
        SELECT {projection}
        FROM loom.documents FINAL
        WHERE {" AND ".join(where)}
        """,
        params={"org": org, "ns": namespace, "uris": source_uris},
    )


async def live_versions(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    every_reader: bool = False,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """Each source's live document version, in one read of each source's version
    only, not its content; a source with no live document is absent. With
    `every_reader`, so is one whose live document carries a removal entry: what is
    taken from a document once and served to every reader of the namespace is taken
    only from one each of them reads."""
    if not source_uris:
        return {}
    ch = ch or _default_client()
    removed = " AND empty(reach_removed)" if every_reader else ""
    rows = await ch.query_all(
        "SELECT source_uri, version FROM loom.documents FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        f" AND source_uri IN {{uris:Array(String)}} AND superseded_at IS NULL{removed}"
        " LIMIT {n:UInt32}",
        params={"org": org, "ns": namespace, "uris": source_uris, "n": len(source_uris)},
    )
    return {str(r["source_uri"]): int(r["version"]) for r in rows}


# `live_versions` as one replica holds it: each source's index in the list asked, and the
# version of its live document.
_LIVE_ON_REPLICA_SQL = (
    "SELECT indexOf({uris:Array(String)}, source_uri) AS i, version AS v "
    "FROM loom.documents FINAL WHERE org = {org:String} AND namespace = {ns:String} "
    "AND source_uri IN {uris:Array(String)} AND superseded_at IS NULL LIMIT {n:UInt32}"
)


async def live_versions_on_replicas(
    org: str,
    namespace: str,
    source_uris: list[str],
    cluster: str,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, int]] | None:
    """`live_versions` as each replica of `cluster` holds them, one dict per replica, in
    one statement (`replica_versions.versions_on_replicas`): on a self-hosted
    ReplicatedMergeTree a replica may not hold yet a row another acknowledged, and no read
    on one replica, a sequentially consistent one included, rules that out. Each replica
    reads its own parts, and one that does not answer fails the statement. None when
    fewer distinct servers answered than the cluster lists."""
    if not source_uris:
        return []
    params = {"org": org, "ns": namespace, "uris": source_uris, "n": len(source_uris)}
    found = await replica_versions.versions_on_replicas(
        ch or _default_client(), cluster, [("documents", _LIVE_ON_REPLICA_SQL)], params
    )
    if found is None:
        return None
    return [{source_uris[i - 1]: v for i, v in replica.items()} for replica in found["documents"]]


class PageDocument(TypedDict):
    """What a page of search hits reads of one live document: its address and title,
    the text its `metadata` holds under `source_link` and `source_modified_at` ('' for
    none, unchecked: a hit serves them through `source_fields.served`), who wrote it,
    its `metadata`, its version and content hash (which decide whether its parse record
    is current), its tags, format and source class (where its text is changed and how
    far to trust it, for a read that has no hit to carry them), who protected it, and its
    text's revision, hidden spans and the passages a person shows to agents (where a
    hit's text, when cut from that revision, sits in the text a read serves)."""

    namespace: str
    source_uri: str
    title: str
    source_link: str
    source_modified_at: str
    actor: str
    metadata: str
    version: int
    content_sha256: str
    tags: list[str]
    format: str
    source_class: str
    protected_by: str  # who protected it; '' for none
    revision: int
    hidden_json: str
    hidden_visible: tuple[str, ...]


async def page_documents(
    org: str, addresses: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[PageDocument]:
    """The live documents at these `(namespace, source_uri)` addresses, in keyed reads
    of a form field's worth of addresses each (one for a page of search hits): each
    address is one point of the sort key, and no document text is read. No address, no
    read."""
    wanted = sorted(set(addresses))
    if not wanted:
        return []
    params: dict[str, Any] = {"org": org, "addresses": wanted}
    names = await label_scope.where_stored(params, org=org, stored=[ns for ns, _ in wanted])
    # No LIMIT: the addresses bound the answer at one live row each, and with a LIMIT
    # ClickHouse reads the wide columns in a second pass over the same granules.
    rows = await query_all_sliced(
        ch or _default_client(),
        "SELECT namespace, source_uri, title, source_link, "
        "JSONExtractString(metadata, 'source_modified_at') AS source_modified_at, "
        "actor, metadata, version, content_sha256, tags, format, source_class, protected_by, "
        "revision, hidden_json, hidden_visible "
        "FROM loom.documents FINAL "
        "WHERE org = {org:String} "
        "AND (namespace, source_uri) IN {addresses:Array(Tuple(String, String))} "
        f"AND {names} AND superseded_at IS NULL",
        params,
        "addresses",
    )
    return [
        PageDocument(
            namespace=str(r["namespace"]),
            source_uri=str(r["source_uri"]),
            title=str(r.get("title") or ""),
            source_link=str(r.get("source_link") or ""),
            source_modified_at=str(r.get("source_modified_at") or ""),
            actor=str(r.get("actor") or ""),
            metadata=str(r.get("metadata") or ""),
            version=int(r.get("version") or 0),
            content_sha256=hash_text(r.get("content_sha256")),
            tags=[str(t) for t in r.get("tags") or ()],
            format=str(r.get("format") or ""),
            source_class=str(r.get("source_class") or ""),
            protected_by=str(r.get("protected_by") or ""),
            revision=int(r.get("revision") or 0),
            hidden_json=str(r.get("hidden_json") or ""),
            hidden_visible=tuple(str(p) for p in r.get("hidden_visible") or ()),
        )
        for r in rows
    ]


async def set_members(
    org: str, addresses: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """What a document set holds of the live documents at these `(namespace,
    source_uri)` addresses: `title`, `tags`, `source_link` and the creation time its
    metadata records (`created`, '' for none), in keyed reads as `page_documents` makes
    them. No text and no other metadata is read."""
    wanted = sorted(set(addresses))
    if not wanted:
        return []
    params: dict[str, Any] = {"org": org, "addresses": wanted}
    names = await label_scope.where_stored(params, org=org, stored=[ns for ns, _ in wanted])
    # No LIMIT: the addresses bound the answer at one live row each.
    return await query_all_sliced(
        ch or _default_client(),
        "SELECT namespace, source_uri, title, tags, source_link, "
        f"JSONExtractString(metadata, '{CREATED_KEY}') AS created "
        "FROM loom.documents FINAL "
        "WHERE org = {org:String} "
        "AND (namespace, source_uri) IN {addresses:Array(Tuple(String, String))} "
        f"AND {names} AND superseded_at IS NULL",
        params,
        "addresses",
    )


class SectionSlice(NamedTuple):
    """A section's stored text, its document's hidden spans (`hidden_json`, offsets into
    the whole text) and the passages a person shows to agents (`hidden_visible`)."""

    body: str
    hidden_json: str
    hidden_visible: tuple[str, ...]


async def section_slice(
    org: str, namespace: str, source_uri: str, start: int, end: int, *, ch: _CHClient | None = None
) -> SectionSlice | None:
    """The live document's text from code point `start` to `end` (a section's parse
    offsets), without the rest of its text, and its hidden marks; None when no document
    is live. Under the Postgres authority the text of the head's version is sliced
    (`_head_slice`), and a source with no head reads as not live."""
    from server.core import pg

    if pg.enabled():
        return await _head_slice(org, namespace, source_uri, start, end, ch)
    params: dict[str, Any] = {
        "org": org,
        "uri": source_uri,
        "start": start,
        "n": max(end - start, 0),
    }
    names = await label_scope.where(params, org=org, targets=[namespace])
    # No LIMIT: the key bounds the answer at one live row, as in `page_documents`.
    rows = await (ch or _default_client()).query_all(
        "SELECT substringUTF8(content, {start:UInt32} + 1, {n:UInt32}) AS body, hidden_json, "
        "hidden_visible "
        "FROM loom.documents FINAL "
        f"WHERE org = {{org:String}} AND {names} AND source_uri = {{uri:String}} "
        "AND superseded_at IS NULL",
        params=params,
    )
    if not rows:
        return None
    row = rows[0]
    return SectionSlice(str(row["body"]), str(row["hidden_json"]), tuple(row["hidden_visible"]))


async def _head_slice(
    org: str, namespace: str, source_uri: str, start: int, end: int, ch: _CHClient | None
) -> SectionSlice | None:
    """`section_slice` under the Postgres authority: the live head, then the text of its
    version (`document_text.text_at`). A head whose text the read left out was published
    and moved on, or taken back, when it was owed, and is read once more; one that owed
    nothing is one ClickHouse holds no row of at its version, which the read leaves out
    and in place, as `_newest` does."""
    from server.knowledge.store import document_text, pg_documents

    for _ in range(2):
        heads = await pg_documents.heads(
            org,
            namespace,
            [source_uri],
            columns=("source_uri", "version", "superseded_at", *label_scope.DEPENDENT_COLUMNS),
        )
        head = heads.get(source_uri)
        if head is None or head.row.get("superseded_at") is not None:
            return None
        if not await label_scope.admits_row(org, namespace, {**head.row, "namespace": namespace}):
            return None
        version = int(head.row["version"])
        got = await document_text.text_at(
            org,
            namespace,
            {source_uri: (version, head.owed)},
            columns=("content", "hidden_json", "hidden_visible"),
            ch=ch,
        )
        text = got.get(source_uri)
        if text is not None:
            body = str(text.get("content") or "")[start:end]
            return SectionSlice(
                body, str(text.get("hidden_json") or ""), tuple(text.get("hidden_visible") or ())
            )
        if not head.owed:
            return None
    return None


class ProtectedDoc(NamedTuple):
    """A live document a person protected."""

    namespace: str
    source_uri: str
    protected_by: str
    protected_at: datetime | None


async def protected_in(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> ProtectedDoc | None:
    """The first live protected document of `namespaces`, in address order; None when none
    is. The candidates come from the namespaces' key ranges of one narrow column, then
    FINAL reads only their keys and keeps a document whose newest version is live and
    still protected. It reads every row, whatever its caller is served, so the read holds
    the request's store figures back where the org may hold a labelled row
    (`request_work.withhold_store_parts_in`)."""
    if not namespaces:
        return None
    await request_work.withhold_store_parts_in(org)
    where = "org = {org:String} AND namespace IN {nss:Array(String)} AND protected_by != ''"
    row = await (ch or _default_client()).query_one(
        "SELECT namespace, source_uri, protected_by, protected_at FROM loom.documents FINAL"
        " WHERE superseded_at IS NULL"
        f"{keyed_by_index('loom.documents', 'namespace, source_uri', where)}"
        " ORDER BY namespace, source_uri LIMIT 1",
        {"org": org, "nss": sorted(set(namespaces))},
    )
    if row is None:
        return None
    return ProtectedDoc(
        str(row["namespace"]), str(row["source_uri"]), str(row["protected_by"]), row["protected_at"]
    )


async def holds_protected(org: str, namespace: str, *, ch: _CHClient | None = None) -> bool:
    """Whether a version of a document of the namespace was protected: one narrow column of
    its key range, without FINAL (a protection removed since reads as held, which only a
    note answers). It reads every row, whatever its caller is served, so the read holds
    the request's store figures back where the org may hold a labelled row
    (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    row = await (ch or _default_client()).query_one(
        "SELECT 1 FROM loom.documents WHERE org = {org:String} AND namespace = {ns:String}"
        " AND protected_by != '' LIMIT 1",
        {"org": org, "ns": namespace},
    )
    return row is not None


class Protection(NamedTuple):
    """Who protected a document and when; '' and None when no one did."""

    protected_by: str
    protected_at: datetime | None


_PROTECTION = ("source_uri", "version", "protected_by", "protected_at")


async def protections(
    org: str, namespace: str, source_uris: list[str], *, ch: _CHClient | None = None
) -> dict[str, Protection]:
    """The protection of each source's newest document, deleted ones included, as
    `get_many_by_uris` finds it with `own_write` (the latest write any replica
    acknowledged, as a write's review reads it), reading no text. A source with no
    document is absent."""
    newest = await _newest(org, namespace, source_uris, True, ch, _PROTECTION, own_write=True)
    return {
        uri: Protection(str(r.get("protected_by") or ""), r.get("protected_at"))
        for uri, r in newest.items()
    }


class StoredCopy(NamedTuple):
    """What a comparison reads of one live document under an address prefix: its
    address, who wrote it, and the revision, link, commit, creation date and path facet
    levels its `metadata` names (`source_revision`, `source_link`, `repo_commit`,
    `source_created_at`, `repo_path_segments`; '' for none)."""

    source_uri: str
    actor: str
    revision: str
    link: str
    commit: str
    created: str = ""
    path_segments: str = ""


# One page of the live documents of a namespace whose address starts with a prefix,
# whoever wrote them, in address order past a bound: one range of the sort key.
_UNDER = (
    "FROM loom.documents FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "AND startsWith(source_uri, {prefix:String}) AND source_uri > {after:String} "
    "AND superseded_at IS NULL "
    "ORDER BY source_uri LIMIT {limit:UInt32}"
)


async def copies_under(
    org: str,
    namespace: str,
    prefix: str,
    after: str,
    limit: int,
    *,
    ch: _CHClient | None = None,
) -> list[StoredCopy]:
    """One page of the live documents of `namespace` whose address starts with
    `prefix`, whoever wrote them, in address order past `after`, at most `limit`: one
    range of the sort key, and no document text is read."""
    rows = await (ch or _default_client()).query_all(
        "SELECT source_uri, actor, "
        "JSONExtractString(metadata, 'source_revision') AS source_revision, "
        "source_link AS link, "
        "JSONExtractString(metadata, 'repo_commit') AS commit, "
        "JSONExtractString(metadata, 'source_created_at') AS created, "
        "JSONExtractString(metadata, 'repo_path_segments') AS path_segments " + _UNDER,
        params={"org": org, "ns": namespace, "prefix": prefix, "after": after, "limit": limit},
    )
    return [
        StoredCopy(
            source_uri=str(r["source_uri"]),
            actor=str(r.get("actor") or ""),
            revision=str(r.get("source_revision") or ""),
            link=str(r.get("link") or ""),
            commit=str(r.get("commit") or ""),
            created=str(r.get("created") or ""),
            path_segments=str(r.get("path_segments") or ""),
        )
        for r in rows
    ]


class CopySet(NamedTuple):
    """One source's live copies: the namespace they live in, the tag that marks them its
    own, and the end its stored addresses carry past the item's address ('' for none)."""

    namespace: str
    tag: str
    suffix: str


async def shared_items(
    org: str, own: CopySet, other: CopySet, *, ch: _CHClient | None = None
) -> int:
    """How many item addresses both copy sets hold a live copy of: one statement, which
    reads `other`'s rows only at the stored addresses `own`'s items would have there (the
    table key's `source_uri`), so a small set counted against a large one reads the small
    one's share of it; the text of neither is read. Each set's rows are read by its
    namespace's name, so the read holds the request's store figures back where the org may
    hold a labelled row (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    row = await (ch or _default_client()).query_one(
        "SELECT count() AS n FROM (SELECT DISTINCT source_uri FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {other_ns:String} "
        "AND superseded_at IS NULL AND has(tags, {other_tag:String}) "
        "AND source_uri IN (SELECT concat(address, {other_suffix:String}) FROM ("
        "SELECT DISTINCT if(endsWith(source_uri, {own_suffix:String}), "
        "substring(source_uri, 1, length(source_uri) - length({own_suffix:String})), "
        "source_uri) AS address FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {own_ns:String} "
        "AND superseded_at IS NULL AND has(tags, {own_tag:String}))))",
        params={
            "org": org,
            "own_ns": own.namespace,
            "own_tag": own.tag,
            "own_suffix": own.suffix,
            "other_ns": other.namespace,
            "other_tag": other.tag,
            "other_suffix": other.suffix,
        },
    )
    return int(row["n"]) if row else 0


async def held_items(org: str, held: CopySet, *, ch: _CHClient | None = None) -> int:
    """How many item addresses the copy set holds a live copy of; no text is read. The
    count scans the set's namespace by its name, so it holds the request's store figures
    back where the org may hold a labelled row (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    row = await (ch or _default_client()).query_one(
        "SELECT count(DISTINCT source_uri) AS n FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND superseded_at IS NULL AND has(tags, {tag:String})",
        params={"org": org, "ns": held.namespace, "tag": held.tag},
    )
    return int(row["n"]) if row else 0


class AddressPage(NamedTuple):
    """One page of `item_addresses`: of the page's item addresses, those the other copy
    set holds too (`shared`) and those it does not (`only`), each in stored order; and the
    stored address to read past for the next page, '' once none is left."""

    shared: list[str]
    only: list[str]
    after: str


# A page of one copy set's stored addresses past a bound, read in the table key's order
# from the bound; then the other set's copies at those addresses, point reads of the key.
_STORED_PAGE = (
    "SELECT source_uri FROM loom.documents FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri > {after:String} "
    "AND superseded_at IS NULL AND has(tags, {tag:String}) "
    "ORDER BY source_uri LIMIT {limit:UInt32}"
)
_STORED_AT = (
    "SELECT DISTINCT source_uri FROM loom.documents FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "AND source_uri IN {uris:Array(String)} "
    "AND superseded_at IS NULL AND has(tags, {tag:String})"
)


async def item_addresses(
    org: str,
    own: CopySet,
    other: CopySet,
    *,
    after: str,
    limit: int,
    ch: _CHClient | None = None,
) -> AddressPage:
    """One page of `own`'s live copies past the stored address `after`, at most `limit`,
    split by whether `other` holds a live copy of the same item. An address is the stored
    address less `own`'s suffix, so `address + suffix` is where either set stores it. Each
    statement reads the table key: the page from its bound, then `other`'s copies at the
    page's addresses, one statement per part that fits a form field; no text is read. The
    page scans the set's namespace by its name, so the read holds the request's store
    figures back where the org may hold a labelled row
    (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    client = ch or _default_client()
    rows = await client.query_all(
        _STORED_PAGE,
        params={"org": org, "ns": own.namespace, "tag": own.tag, "after": after, "limit": limit},
    )
    stored = [str(r["source_uri"]) for r in rows]
    addresses = [uri.removesuffix(own.suffix) for uri in stored]
    held: set[str] = set()
    for part in ch_params.chunks([a + other.suffix for a in addresses]):
        found = await client.query_all(
            _STORED_AT,
            params={"org": org, "ns": other.namespace, "tag": other.tag, "uris": part},
        )
        held.update(str(r["source_uri"]) for r in found)
    page = AddressPage([], [], stored[-1] if len(stored) == limit else "")
    for address in addresses:
        (page.shared if address + other.suffix in held else page.only).append(address)
    return page


class StoredFields(NamedTuple):
    """What a writer that rebuilds whole documents compares of one live document under
    an address prefix, besides its text: its address, who wrote it, the title,
    description, tags and `metadata` a write sets, and its live revision, which a
    retirement names so that it deletes nothing another write stored since the read."""

    source_uri: str
    actor: str
    title: str
    description: str
    tags: tuple[str, ...]
    metadata: str
    revision: int = 0


async def fields_under(
    org: str,
    namespace: str,
    prefix: str,
    after: str,
    limit: int,
    *,
    ch: _CHClient | None = None,
) -> list[StoredFields]:
    """One page of the live documents under `prefix`, as `copies_under` pages them, each
    with the fields a write sets beside its text rather than the keys of its `metadata`:
    no document text is read. A decision statement: the page decides which documents a
    writer that rebuilds them retires."""
    rows = await (ch or _default_client()).query_all(
        "SELECT source_uri, actor, title, description, tags, metadata, revision " + _UNDER,
        params={"org": org, "ns": namespace, "prefix": prefix, "after": after, "limit": limit},
        settings=decision_settings(),
    )
    return [
        StoredFields(
            source_uri=str(r["source_uri"]),
            actor=str(r.get("actor") or ""),
            title=str(r.get("title") or ""),
            description=str(r.get("description") or ""),
            tags=tuple(str(t) for t in r.get("tags") or ()),
            metadata=str(r.get("metadata") or ""),
            revision=int(r.get("revision") or 0),
        )
        for r in rows
    ]


async def written_outside(
    org: str,
    namespace: str,
    prefix: str,
    keep: str,
    actor: str,
    after: str,
    limit: int,
    *,
    ch: _CHClient | None = None,
) -> list[str]:
    """One page of the addresses of the live documents of `namespace` that `actor` wrote
    under `prefix` and not under `keep` ('' keeps nothing), in address order past
    `after`, at most `limit`. The range of the sort key under `prefix` is read without
    the range under `keep`, and no document text is read. `actor` and `superseded_at`
    are read from each address's newest version, so a retired document and one another
    writer took over are not returned."""
    rows = await (ch or _default_client()).query_all(
        "SELECT source_uri FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND startsWith(source_uri, {prefix:String}) "
        "AND ({keep:String} = '' OR NOT startsWith(source_uri, {keep:String})) "
        "AND source_uri > {after:String} "
        "AND superseded_at IS NULL AND actor = {actor:String} "
        "ORDER BY source_uri LIMIT {limit:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "prefix": prefix,
            "keep": keep,
            "actor": actor,
            "after": after,
            "limit": limit,
        },
    )
    return [str(r["source_uri"]) for r in rows]


class RevisionHead(NamedTuple):
    """A live document's identifiers: its revision, its row version and the UTF-8 bytes
    of its stored text."""

    revision: int
    version: int
    text_bytes: int


async def revision_heads(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    hidden: Collection[str] | None = None,
    ch: _CHClient | None = None,
) -> dict[str, RevisionHead]:
    """Each source's live document as a `RevisionHead`, read without its text; a source
    with no live document, or whose newest row the label condition leaves out
    (`label_hidden`), is absent. `hidden` is that set when the caller already read it
    over `source_uris`, so it is not read again.

    Under the Postgres authority the newer of the source's head and its latest
    ClickHouse row answers, as in `get_many_by_uris`, so a commit ClickHouse does not
    have yet counts. A head whose text Postgres keeps in base64 is measured larger than
    it is. A head is not confirmed against ClickHouse here: one that owes nothing
    answers though ClickHouse holds no row at its version. Inside a request a derived
    shadow's are read uncounted, as `_newest` reads them, and the label scope
    `label_hidden` judges them by, their target's, is taken first, whatever the shadow
    holds: built inside the read, which takes it only for a live head, it would fill the
    request's memo of scopes only where the shadow holds one. A target's rows are read
    counted and judged after the read, so with no `hidden` the request's store figures are
    held back by that scope first (`judged_scope`), for a list of no address too; a caller
    that passes `hidden` held them back with its own `label_hidden`."""
    from server.core import pg

    scope = await judged_scope(org, namespace) if hidden is None else None
    if not source_uris:
        return {}
    shadow = is_shadow(namespace)
    ch = ch or _default_client()
    authority = pg.enabled()
    with uncounted_in_request(shadow):
        newest = await _revision_rows(ch, org, namespace, source_uris, authority)
        if authority:
            from server.knowledge.store import pg_documents

            heads = await pg_documents.head_revisions(
                org,
                namespace,
                {u: newest[u][0].version if u in newest else 0 for u in source_uris},
            )
            for uri, head in heads.items():
                # At one version ClickHouse's copy answers, as in `get_many_by_uris`.
                if uri not in newest or newest[uri][0].version < head.version:
                    newest[uri] = (
                        RevisionHead(head.revision, head.version, head.text_bytes),
                        head.deleted,
                    )
        found = {uri: head for uri, (head, deleted) in newest.items() if not deleted}
        if hidden is None:
            hidden = await label_hidden(org, namespace, list(found), ch=ch, scope=scope)
    return {uri: head for uri, head in found.items() if uri not in hidden}


async def _revision_rows(
    ch: _CHClient, org: str, namespace: str, uris: list[str], authority: bool
) -> dict[str, tuple[RevisionHead, bool]]:
    """Each source's latest loom.documents row as a `RevisionHead` and whether it is
    deleted; under the ClickHouse authority live rows alone."""
    # `content.size` is length(content) read from the size stream; FINAL skips that
    # rewrite of length() and would read every document's text.
    rows = await ch.query_all(
        "SELECT source_uri, version, revision, content.size AS text_bytes,"
        " superseded_at IS NOT NULL AS deleted FROM loom.documents FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND source_uri IN {uris:Array(String)}"
        + ("" if authority else " AND superseded_at IS NULL")
        + " LIMIT {n:UInt32}",
        params={"org": org, "ns": namespace, "uris": uris, "n": len(uris)},
    )
    return {
        str(r["source_uri"]): (
            RevisionHead(int(r["revision"]), int(r["version"]), int(r["text_bytes"])),
            bool(r["deleted"]),
        )
        for r in rows
    }


class LinkScanTooLarge(Exception):
    """The lookup of documents by their source link passed its row ceiling."""


# The documents a link names, at most this many each: one that the head read confirms is
# enough to resolve the link.
LINK_CANDIDATES = 4  # not a setting: bounds one link's answer
# `source_link` is outside the sort key, so the scan of the namespace reads it with no
# FINAL and its link filter applies before any merge; the FINAL read is keyed by the
# addresses the scan matched, so an older version that carried the link and a document
# deleted since are both dropped, and it alone tests the label columns (`label_scope.fill`).
_BY_LINK_SQL = f"""
SELECT source_link, source_uri, version
FROM loom.documents FINAL
WHERE org = {{org:String}} AND /*label*/
  AND source_uri IN (SELECT source_uri FROM loom.documents
                     WHERE org = {{org:String}} AND /*key*/
                       AND source_link IN {{links:Array(String)}})
  AND superseded_at IS NULL
  AND source_link IN {{links:Array(String)}}
LIMIT {LINK_CANDIDATES} BY source_link
LIMIT {{n:UInt32}}"""


async def live_uris_by_link(
    org: str,
    namespace: str,
    links: list[str],
    *,
    own_write: bool = False,
    ch: _CHClient | None = None,
) -> dict[str, list[str]]:
    """The live documents whose current source link is one of `links`, up to
    `LINK_CANDIDATES` addresses per link; a link no document carries is absent. Unlike
    `source_documents.uris_by_link`, which finds superseded versions too, it reads heads
    alone. Candidates only: a caller confirms each through a head read. The namespace's
    own rows the request's label scope admits are read, not its shadow's, so a document
    stored in the shadow is not found by its link. Raises `LinkScanTooLarge` when the
    statement would read more than `knowledge_citation_link_rows_read` rows.

    `own_write` is as in `document_heads`: under the ClickHouse authority the statement
    reads with sequential consistency. Under the Postgres authority it reads without, as
    that head read does, and a document's head newer than the row the statement found
    answers for the document's link (`_linked_at_heads`); a link only a head carries yet
    is found once the replica that answers holds the commit that gave it. The statement
    scans the namespace by its name, so the read holds the request's store figures back by
    its scope (`request_work.withhold_store_parts_under`)."""
    from server.core import pg

    if not links:
        return {}
    params: dict[str, Any] = {"org": org, "links": links, "n": LINK_CANDIDATES * len(links)}
    scope = label_scope.without_shadows(await label_scope.scope(org, [namespace]))
    await request_work.withhold_store_parts_under(org, scope)
    sql = label_scope.fill(_BY_LINK_SQL, scope, params)
    authority = pg.enabled()
    try:
        with _first_read(own_write, postgres=authority):
            rows = await (ch or _default_client()).query_all(
                sql,
                params=params,
                settings={
                    "max_rows_to_read": settings.knowledge_citation_link_rows_read,
                    "read_overflow_mode": "throw",
                },
            )
    except DatabaseError as e:
        if error_code(e) == TOO_MANY_ROWS_CODE:
            raise LinkScanTooLarge from e
        raise
    if authority and rows:
        rows = await _linked_at_heads(org, namespace, rows)
    found: dict[str, list[str]] = {}
    for r in rows:
        found.setdefault(str(r["source_link"]), []).append(str(r["source_uri"]))
    return found


# What a read that tells whether a head still carries a source link selects.
_HEAD_LINK = ("source_uri", "version", "metadata")


async def _linked_at_heads(
    org: str, namespace: str, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The rows of a lookup by source link whose document still carries the row's link
    under the Postgres authority. A head newer than its row, a commit the replica that
    answered does not hold yet, answers by its `metadata`, as the newer of the two answers
    in `get_many_by_uris`; without one the row answers."""
    from server.knowledge.store import pg_documents

    heads = await pg_documents.heads(
        org, namespace, [str(r["source_uri"]) for r in rows], columns=_HEAD_LINK
    )

    def current(r: dict[str, Any]) -> bool:
        head = heads.get(str(r["source_uri"]))
        if head is None or int(head.row["version"]) <= int(r["version"]):
            return True
        held = json_object(str(head.row.get("metadata") or ""))
        return str(r["source_link"]) == held.get(LINK_KEY)

    return [r for r in rows if current(r)]


class DocumentHead(NamedTuple):
    """A document's row version, its stored `content_sha256` ('' on a row stored
    without one), the user it belongs to ('-' for the namespace's own), the revision
    its text was last written as, whether the head is a deleted one, which only a
    read that asks for deleted heads returns, and the removals its row carries."""

    version: int
    content_sha256: str
    user_id: str
    revision: int
    deleted: bool = False
    reach_removed: tuple[str, ...] = ()


async def document_heads(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    deleted: bool = False,
    own_write: bool = False,
    ch: _CHClient | None = None,
) -> dict[str, DocumentHead]:
    """Each source's live document as a `DocumentHead`, read without its title or text;
    a source with no live document is absent. With `deleted`, a source whose head is
    deleted is returned too, marked, and only a source with no row is absent.

    Under the Postgres authority the newer of the source's head and its latest
    ClickHouse row answers, as in `revision_heads`, so a commit ClickHouse does not
    have yet counts, and Postgres reads the row of such a head alone. A head is not
    confirmed against ClickHouse here: one that owes nothing answers though ClickHouse
    holds no row at its version. `own_write` is as in `get_many_by_uris`, and the read
    again of the live sources no head backs (`_headless`) runs uncounted inside a request
    under either name, as `_newest`'s confirm reads do. Inside a request a derived
    shadow's are read uncounted, as `_newest` reads them."""
    from server.core import pg

    if not source_uris:
        return {}
    ch = ch or _default_client()
    authority = pg.enabled()
    with uncounted_in_request(is_shadow(namespace)):
        with _first_read(own_write, postgres=authority):
            newest = await _head_rows(ch, org, namespace, source_uris, authority or deleted)
        if authority:
            from server.knowledge.store import pg_documents

            heads = await pg_documents.head_hashes(
                org,
                namespace,
                {u: newest[u].version if u in newest else 0 for u in source_uris},
            )
            for uri, head in heads.items():
                # At one version ClickHouse's copy answers, as in `get_many_by_uris`.
                if uri not in newest or newest[uri].version < head.version:
                    newest[uri] = DocumentHead(
                        head.version,
                        head.content_sha256,
                        head.user_id,
                        head.revision,
                        head.deleted,
                        head.reach_removed,
                    )
            live = (u for u, head in newest.items() if not head.deleted)
            headless = _headless(own_write, live, heads)
            if headless:
                with uncounted_in_request(), sequential_reads():
                    confirmed = await _head_rows(ch, org, namespace, headless, True)
                _adopt(newest, headless, confirmed)
    return {uri: head for uri, head in newest.items() if deleted or not head.deleted}


async def _head_rows(
    ch: _CHClient, org: str, namespace: str, uris: list[str], deleted: bool
) -> dict[str, DocumentHead]:
    """Each source's latest loom.documents row as a `DocumentHead`; live rows alone
    unless `deleted`."""
    rows = await ch.query_all(
        "SELECT source_uri, version, content_sha256, user_id, revision,"
        " superseded_at IS NOT NULL AS deleted, reach_removed FROM loom.documents FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND source_uri IN {uris:Array(String)}"
        + ("" if deleted else " AND superseded_at IS NULL")
        + " LIMIT {n:UInt32}",
        params={"org": org, "ns": namespace, "uris": uris, "n": len(uris)},
    )
    return {
        str(r["source_uri"]): DocumentHead(
            int(r["version"]),
            hash_text(r["content_sha256"]),
            str(r["user_id"]),
            int(r["revision"]),
            bool(r["deleted"]),
            tuple(str(e) for e in r["reach_removed"]),
        )
        for r in rows
    }


async def committed_lists(org: str, namespace: str, source_uris: list[str]) -> dict[str, str]:
    """Each source's permission list as its committed head holds it under the Postgres
    authority, a commit ClickHouse has not published yet included; empty under the
    ClickHouse authority, where a sequential read of the rows is already current."""
    from server.core import pg

    if not pg.enabled():
        return {}
    from server.knowledge.store import pg_documents

    return await pg_documents.head_lists(org, namespace, source_uris)


class CommittedList(NamedTuple):
    """A copy's permission list (`access_json`) and the embedded parts its text holds, by
    the ids its metadata names (`source_fields.PARTS_INLINE_KEY`; '' for none)."""

    access_json: str
    parts_inline: str


async def committed_lists_with_parts(
    org: str, namespace: str, source_uris: list[str]
) -> dict[str, CommittedList]:
    """`committed_lists`, each list with the embedded parts its head's text holds, from
    the same read: a list refresh decides from the commit it rewrites."""
    from server.core import pg

    if not pg.enabled():
        return {}
    from server.knowledge.store import pg_documents

    heads = await pg_documents.head_lists_with_metadata(org, namespace, source_uris)
    return {
        uri: CommittedList(listed, _parts_inline(metadata))
        for uri, (listed, metadata) in heads.items()
    }


def _parts_inline(metadata: str) -> str:
    """The parts a copy's `metadata` names as held inline, as ClickHouse's
    `JSONExtractString` reads them: '' for none, a value that is not a string, or metadata
    that is not a JSON object."""
    try:
        meta = json.loads(metadata or "{}")
    except (ValueError, RecursionError):
        return ""
    parts = meta.get(PARTS_INLINE_KEY) if isinstance(meta, dict) else None
    return parts if isinstance(parts, str) else ""


async def publications_owed(
    org: str, namespace: str, uri_suffix: str
) -> Literal["parked", "owed", ""]:
    """Whether a commit of the namespace's documents whose address ends in `uri_suffix`
    still waits on its publication to ClickHouse, under the Postgres authority:
    `parked`, `owed` or "" (`pg_documents.owed_ending`); "" under the ClickHouse
    authority."""
    from server.core import pg

    if not pg.enabled():
        return ""
    from server.knowledge.store import pg_documents

    return await pg_documents.owed_ending(org, namespace, uri_suffix)


async def copies_owed(
    org: str,
    namespace: str,
    prefix: str,
    actor: str,
    after: str,
    limit: int,
    *,
    tombstones: bool = False,
) -> list[str]:
    """The addresses under `prefix` whose newest commit, written by `actor`, still waits
    on its publication to ClickHouse under the Postgres authority, live ones only unless
    `tombstones` (`pg_documents.owed_heads`); none under the ClickHouse authority, where
    a write lands before it answers."""
    from server.core import pg

    if not pg.enabled():
        return []
    from server.knowledge.store import pg_documents

    return await pg_documents.owed_heads(
        org, namespace, prefix, actor, after, limit, tombstones=tombstones
    )


async def prefixes_owed(org: str, namespace: str, prefixes: list[str], actor: str) -> set[str]:
    """Which of `prefixes` hold an address whose live newest commit, written by `actor`,
    still waits on its publication to ClickHouse under the Postgres authority, in one
    statement (`pg_documents.owed_prefixes`); none under the ClickHouse authority."""
    from server.core import pg

    if not pg.enabled() or not prefixes:
        return set()
    from server.knowledge.store import pg_documents

    return await pg_documents.owed_prefixes(org, namespace, prefixes, actor)


async def heads_owed_in(org: str, namespace: str, *, limit: int) -> list[tuple[str, int, bool]]:
    """(address, revision, deleted) of the namespace's heads, any writer, whose newest
    commit still waits on its publication to ClickHouse under the Postgres authority
    (`heads_owed_among`)."""
    return [
        (uri, rev, gone)
        for _, uri, rev, gone in await heads_owed_among(org, [namespace], limit=limit)
    ]


async def heads_owed_among(
    org: str, namespaces: Sequence[str], *, limit: int
) -> list[tuple[str, str, int, bool]]:
    """(namespace, address, revision, deleted) of the heads of `namespaces`, any writer,
    whose newest commit still waits on its publication to ClickHouse under the Postgres
    authority, parked ones included, at most `limit` over them all, in one statement
    (`pg_documents.owed_heads_among`); none under the ClickHouse authority, where a write
    lands before it answers."""
    from server.core import pg

    if not pg.enabled():
        return []
    from server.knowledge.store import pg_documents

    return await pg_documents.owed_heads_among(org, namespaces, limit=limit)


async def copies_owed_at(org: str, namespace: str, uris: list[str], actor: str) -> list[str]:
    """Which of `uris`, in address order, have a live newest commit written by `actor`
    that still waits on its publication to ClickHouse under the Postgres authority
    (`pg_documents.owed_heads_at`); none under the ClickHouse authority."""
    from server.core import pg

    if not pg.enabled() or not uris:
        return []
    from server.knowledge.store import pg_documents

    return await pg_documents.owed_heads_at(org, namespace, uris, actor)


async def heads_owed_at(org: str, namespace: str, uris: Collection[str]) -> set[str]:
    """Which of `uris` have a head, any writer's, whose own delivery to ClickHouse is owed
    or parked under the Postgres authority (`pg_documents.heads`): ClickHouse still
    serves an older version there. None under the ClickHouse authority, where a write
    lands before it answers."""
    from server.core import pg

    if not pg.enabled() or not uris:
        return set()
    from server.knowledge.store import pg_documents

    heads = await pg_documents.heads(org, namespace, list(uris), columns=_SOURCE_VERSION)
    return {uri for uri, head in heads.items() if head.owed}


async def head_versions(org: str, namespace: str, uris: Collection[str]) -> dict[str, int]:
    """The version of the head of each of `uris` under the Postgres authority
    (`pg_documents.heads`), live or deleted, owed to ClickHouse or not, read without a
    title or text; a source with no head is absent. None under the ClickHouse authority,
    where a source has no head."""
    from server.core import pg

    if not pg.enabled() or not uris:
        return {}
    from server.knowledge.store import pg_documents

    heads = await pg_documents.heads(org, namespace, list(uris), columns=_SOURCE_VERSION)
    return {uri: int(head.row["version"]) for uri, head in heads.items()}


class DocumentOwnerRow(TypedDict):
    """A document's address, whether it is retired, what decides where its text is
    changed (`text_owner`), and who protected it, which decides whether an agent may."""

    namespace: str
    source_uri: str
    superseded_at: datetime | None
    tags: list[str]
    # `imported` or `external` for text copied from outside Loom or read live.
    source_class: str
    # What the document's `metadata` holds under `source_link` and `source_modified_at`,
    # '' for none: unchecked, so a read serves them through `source_fields.served`.
    source_link: str
    source_modified_at: str
    # Who wrote it and how: `metadata`'s `source_name` and `repo_path` ('' for none), and
    # its `loom_code_doc` object as JSON ('' for none), stand for its metadata; with the
    # hash of its text they say whether its live text is the text Loom drafted from code.
    actor: str
    format: str
    ingestion_id: str
    source_name: str
    repo_path: str
    code_doc_meta: str
    content_sha256: str
    # Who protected the document; '' for no one.
    protected_by: str
    # A source's copy listed at the address it is served at: the address it is stored at,
    # which its marks are kept under, and its source's id. Never on a namespace's own row;
    # never served.
    stored_at: NotRequired[tuple[str, str]]
    source_id: NotRequired[str]


class DocumentListRow(DocumentOwnerRow):
    """One `knowledge.list` row: the document's listing columns and its live
    chunk count."""

    title: str
    description: str
    ingested_at: datetime
    # The document's date: its source's date, or its write time when it has none.
    dated_at: datetime
    blob_path: str
    blob_size: int
    blob_content_type: str
    original_filename: str
    content_preview: str
    hidden_json: str  # the text's hidden spans: a reader cuts the preview at the first one
    # The extraction's check and a person's review of the hidden passages; `metadata`'s
    # `ingested_format` ('' for none) says what a synced file was extracted from.
    hidden_checked: int
    hidden_visible: list[str]
    hidden_visible_by: str
    hidden_reviewed: list[str]
    ingested_format: str
    # When the document was protected; None for never.
    protected_at: datetime | None
    chunk_count: int
    # Internal, never served: what the row's parse record must match to be current, with
    # `content_sha256`.
    version: int
    # Internal, never served: the revision whose turn map names a transcript's topic.
    revision: NotRequired[int]
    # Internal, never served: a source's copy's `ingested_format` where it is stored; its
    # `ingested_format` is '', as text no extraction checks.
    stored_format: NotRequired[str]


# What `DocumentOwnerRow` reads of loom.documents.
_OWNER_COLUMNS = """namespace, source_uri, superseded_at, tags,
               toString(source_class) AS source_class, source_link,
               JSONExtractString(metadata, 'source_modified_at') AS source_modified_at,
               actor, toString(format) AS format, ingestion_id,
               JSONExtractString(metadata, 'source_name') AS source_name,
               JSONExtractString(metadata, 'repo_path') AS repo_path,
               JSONExtractRaw(metadata, 'loom_code_doc') AS code_doc_meta, content_sha256,
               protected_by"""
# What a knowledge.list row reads of loom.documents (DocumentListRow without chunk_count).
# The preview is the stored `content_preview`, never a substring of `content`: ClickHouse
# reads a column to take a substring of it, so one page would read every document's text
# (12 MB for 37 kB).
_LIST_COLUMNS = f"""{_OWNER_COLUMNS},
               title, description, ingested_at, dated_at, blob_path, blob_size,
               toString(blob_content_type) AS blob_content_type, original_filename,
               content_preview, hidden_json,
               hidden_checked, hidden_visible, hidden_visible_by, hidden_reviewed,
               JSONExtractString(metadata, 'ingested_format') AS ingested_format,
               version, protected_at, revision"""

# A hidden-text filter of a list: `holds` keeps the documents holding a detected hidden
# passage, `not_checked` those of a checked format whose latest extraction did not check.
HiddenFilter = Literal["holds", "not_checked"]


def list_filters_sql(
    params: dict[str, Any],
    *,
    include_superseded: bool,
    tag_filter: TagFilter | None,
    tags_none: Sequence[str],
    dated: DateRange | None,
) -> str:
    """' AND …' terms of a list statement for its deleted documents, tags, left-out tags
    and date range, their values set in `params`; '' when none applies."""
    where = ""
    if not include_superseded:
        where += " AND superseded_at IS NULL"
    if tag_filter is not None:
        where += f" AND {tag_where(tag_filter, params)}"
    left_out = [t for t in tags_none if t]
    if left_out:
        where += " AND NOT hasAny(tags, {tags_none:Array(String)})"
        params["tags_none"] = left_out
    if dated is not None and dated.since is not None:
        where += " AND dated_at >= {dated_since:DateTime}"
        params["dated_since"] = dated.since
    if dated is not None and dated.until is not None:
        where += " AND dated_at <= {dated_until:DateTime}"
        params["dated_until"] = dated.until
    return where


def holds_hidden_sql(params: dict[str, Any]) -> str:
    """The term that holds for a document whose hidden spans list a detected passage
    (`hidden_text.DETECTED`), which reads leave out while no person shows it, its value
    set in `params`. Non-key columns: after `FINAL`, never in PREWHERE. `hidden_json !=
    ''` is false for nearly every row, so the JSON is read only for those that hold
    marks."""
    params["hidden_detected"] = sorted(hidden_text.DETECTED)
    return (
        "hidden_json != '' AND arrayExists(x -> JSONExtractString(x, 'reason')"
        " IN {hidden_detected:Array(String)}, JSONExtractArrayRaw(hidden_json))"
    )


def hidden_sql(params: dict[str, Any], hidden: Collection[HiddenFilter]) -> str:
    """' AND …' keeping the documents every filter of `hidden` keeps, its values set in
    `params`; '' for none. Non-key columns: the caller puts it after `FINAL`, never in
    PREWHERE. `hidden_json != ''` is false for nearly every row, so the JSON is read only
    for the documents that hold marks."""
    where = ""
    if "holds" in hidden:
        where += f" AND {holds_hidden_sql(params)}"
    if "not_checked" in hidden:
        params["hidden_formats"] = list(hidden_text.CHECKED_FORMATS)
        where += (
            " AND hidden_checked = 0 AND (toString(format) IN {hidden_formats:Array(String)}"
            " OR (format = '' AND JSONExtractString(metadata, 'ingested_format')"
            " IN {hidden_formats:Array(String)}))"
        )
    return where


def prefix_term(params: dict[str, Any], prefixes: Sequence[str]) -> str:
    """'(startsWith(source_uri, …) OR …)' over the non-empty `prefixes`, a range of the
    sort key each, bound as `pfx<i>`; '' when none."""
    live = [p for p in prefixes if p]
    params |= {f"pfx{i}": p for i, p in enumerate(live)}
    arms = " OR ".join(f"startsWith(source_uri, {{pfx{i}:String}})" for i in range(len(live)))
    return f"({arms})" if live else ""


def source_homes_term(params: dict[str, Any], homes: Sequence[tuple[str, str]]) -> str:
    """The term that keeps the documents of a source filter's `homes`, each `(namespace,
    tag)` where a selected source's documents live; '' when none. It names the tags alone
    first, which the tags bloom index skips granules by, then binds each to its
    namespace: a source name is unique only there. Each list binds in as many parameters
    as one form field each carries (`ch_params.has_one_of`)."""
    if not homes:
        return ""
    tags = sorted({tag for _, tag in homes})
    any_tag, by_tag = ch_params.has_one_of("tags", tags, "src_tags")
    any_home, by_home = ch_params.has_one_of(
        "arrayMap(t -> (namespace, t), tags)", list(homes), "src_homes", of="Tuple(String, String)"
    )
    params |= by_tag | by_home
    return f"{any_tag} AND {any_home}"


def prefixes_sql(params: dict[str, Any], prefixes: Sequence[str], *, contains: str = "") -> str:
    """Exact directory prefixes and a literal path fragment, before pagination."""
    term = prefix_term(params, prefixes)
    where = f" AND {term}" if term else ""
    if contains:
        params["uri_contains"] = contains
        where += " AND position(caseFoldUTF8(source_uri), caseFoldUTF8({uri_contains:String})) > 0"
    return where


def path_after_sql(params: dict[str, Any], after: PathBound | None) -> str:
    """' AND …' keeping the `(namespace, source_uri)` past `after`, as terms on the two
    key columns the primary key prunes on; '' for None."""
    if after is None:
        return ""
    params["an"], params["au"] = after[0], after[1]
    op = ">=" if after[2] else ">"
    return (
        " AND (namespace > {an:String} OR (namespace = {an:String} AND "
        f"source_uri {op} {{au:String}}))"
    )


def not_replaced_sql(
    params: dict[str, Any], org: str, scope: label_scope.LabelScope, exclude_replaced: bool
) -> str:
    """' AND …' leaving out the documents, under every name the read's label `scope`
    reads, that a live replaces edge names whose declaring document no label hides from
    the caller, when `exclude_replaced` (S5, `document_links.replaced_targets_sql`), else
    ''."""
    if not exclude_replaced:
        return ""
    # Imported here: the links store imports this module.
    from server.knowledge.store.document_links import replaced_targets_sql

    return replaced_targets_sql(params, org, scope)


def excluded_sql(params: dict[str, Any], exclude: Callable[[dict[str, Any]], str] | None) -> str:
    """' AND <term>' for the term `exclude` returns over `namespace` and `source_uri`,
    which sets its values in `params`; '' for no `exclude` or an empty term."""
    term = exclude(params) if exclude is not None else ""
    return f" AND {term}" if term else ""


def property_equals_sql(
    params: dict[str, Any],
    org: str,
    names: Sequence[str],
    pairs: Mapping[str, str] | None,
) -> str:
    """' AND …' keeping the documents whose current parse record holds every pair of
    `pairs` (`property_equals`), read from the records alone; '' for none. `names`: every
    name the statement reads documents under (`label_scope.read_names`), since a labelled
    document's record is stored under its target's shadow."""
    if not pairs:
        return ""
    held = document_parses.property_terms(pairs, params)
    return " AND " + document_parses.current_semi_join(
        params, org=org, namespaces=names, where=held
    )


def addresses_term(
    name: str, addresses: Collection[tuple[str, str]]
) -> Callable[[dict[str, Any]], str]:
    """A term over `namespace` and `source_uri` (a list's `exclude`) that keeps the
    documents at `addresses`, bound in parameters `<name>0`, `<name>1`, ... that each fit
    one form field; one that keeps nothing for no address."""

    def term(params: dict[str, Any]) -> str:
        held = []
        for n, some in enumerate(ch_params.chunks(sorted(addresses))):
            params[f"{name}{n}"] = some
            held.append(f"(namespace, source_uri) IN {{{name}{n}:Array(Tuple(String, String))}}")
        return f"({' OR '.join(held)})" if held else "0"

    return term


async def documents_term(
    org: str,
    namespaces: Sequence[str],
    *,
    include_superseded: bool,
    tag_filter: TagFilter | None,
    tags_none: Sequence[str],
    dated: DateRange | None,
    property_equals: Mapping[str, str] | None,
    exclude_replaced: bool,
    exclude: Callable[[dict[str, Any]], str] | None,
    hidden: Collection[HiddenFilter] = (),
    uri_prefixes: Sequence[str] = (),
    uri_contains: str = "",
) -> Callable[[dict[str, Any]], str]:
    """A term over `namespace` and `source_uri` that keeps the documents of `namespaces`
    a list with these filters keeps (`list_filters_sql`, `property_equals_sql`,
    `not_replaced_sql`, `hidden_sql`, `exclude`, and with `include_superseded` a deleted
    one only where its address is judged by it, `judged_and`): the stale list's document
    filter, so a filter means one thing in every list. `uri_prefixes` and `uri_contains`,
    the list's address filter, which the read it is nested in applies, bound the
    addresses the judgement reads. The statement that takes it scans the namespaces by
    their names, so the request's store figures are held back by its scope
    (`request_work.decided_scope`) before it is built."""
    scope = await request_work.decided_scope(org, namespaces)
    judged_params: dict[str, Any] = {}
    judged = ""
    if include_superseded:
        prefixes = prefixes_sql(judged_params, uri_prefixes, contains=uri_contains)
        judged = await judged_and(
            judged_params, org, namespaces, scope, prefixes=prefixes, org_param="dt_org"
        )

    def term(params: dict[str, Any]) -> str:
        params["dt_org"] = org
        params.update(judged_params)
        names = label_scope.namespaces_sql(scope, params, prefix="dt")
        where = list_filters_sql(
            params,
            include_superseded=include_superseded,
            tag_filter=tag_filter,
            tags_none=tags_none,
            dated=dated,
        )
        where += property_equals_sql(params, org, label_scope.read_names(scope), property_equals)
        where += not_replaced_sql(params, org, scope, exclude_replaced)
        where += hidden_sql(params, hidden) + excluded_sql(params, exclude) + judged
        return (
            "(namespace, source_uri) IN (SELECT namespace, source_uri FROM loom.documents FINAL"
            f" WHERE org = {{dt_org:String}} AND {names}{where})"
        )

    return term


def protected_term(params: dict[str, Any], prefixes: Sequence[tuple[str, str]]) -> str:
    """A list term keeping the protected documents: those a person protected one by one,
    and those under one of `prefixes`, (namespace, prefix) pairs ('' covers a whole
    namespace), a prefix covering its namespace's derived shadow too, whose writes the
    namespace's rules judge; sets its parameters in `params`."""
    params["protected_prefixes"] = sorted(set(prefixes))
    return (
        f"(protected_by != '' OR arrayExists(p -> {target_sql()} = p.1"
        " AND startsWith(source_uri, p.2), {protected_prefixes:Array(Tuple(String, String))}))"
    )


async def list_with_chunk_counts(
    org: str,
    namespaces: list[str],
    *,
    include_superseded: bool = False,
    tag_filter: TagFilter | None = None,
    tags_none: Sequence[str] = (),
    dated: DateRange | None = None,
    uri_prefixes: list[str] | None = None,
    uri_contains: str = "",
    order: str = "ingested",
    cursor: Position | None = None,
    limit: int = 50,
    exclude_replaced: bool = False,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    property_equals: Mapping[str, str] | None = None,
    hidden: Collection[HiddenFilter] = (),
    ch: _CHClient | None = None,
) -> list[DocumentListRow]:
    """Paginated listing of the documents of one or more namespaces, newest first,
    with per-doc live-chunk counts. `tags_none` leaves out a document carrying any one
    of its tags, as written. `dated` keeps the documents whose `dated_at` (the
    source's date, or the write time of a document without one) is inside the range.
    `exclude_replaced` leaves out the documents a live replaces edge names. `hidden` keeps
    the hidden-text documents it names (`hidden_sql`).
    `exclude` sets its values in the statement's parameters and returns a term over
    `namespace` and `source_uri` that the documents read must also hold; '' adds none.
    `property_equals` keeps the documents whose current parse record holds every pair,
    read from the records alone: no document text is read. `include_superseded` keeps a
    deleted document only where it is the row its address is judged by across its
    namespace and the derived shadow, as `list_deleted` judges one (`_judged_sql`), so a
    tombstone a live or newer row under the other name outranks is not listed, whatever
    label that row carries, nor, under the Postgres authority, one whose moved row waits
    on its publication to ClickHouse where the caller reads the address as empty
    (`_moved_in`). It is sent where a labelled write may have moved a document into a
    shadow (`judges_deleted_heads`): in an org that holds no labelled row no shadow row can
    outrank a tombstone.

    `order` names the time that is newest first: the write time (`ingested`) or
    `dated_at` (`recent`). The sort and the keyset are the order's three keys
    (`list_order.keys`), each descending: pass the last row's `list_order.position` as
    `cursor` to skip past it. `FINAL` keeps one row per `(namespace, source_uri)`, so
    the three name one row and no two rows share a position.

    The statement reads every row of the names in the granules it takes, and with the
    deleted documents' term both names' rows whatever the scope hides, and applies the
    label condition after the merge, so the rows and bytes it reads grow with a document
    the caller is not served: the request's store figures are decided by the scope and
    the org before it (`request_work.decided_scope`), whatever it finds.
    """
    ch = ch or _default_client()
    sort_keys = list_order.keys(order)
    params: dict[str, Any] = {"org": org, "lim": int(limit)}
    scope = await request_work.decided_scope(org, namespaces)
    names = label_scope.namespaces_sql(scope, params)
    extra_where = list_filters_sql(
        params,
        include_superseded=include_superseded,
        tag_filter=tag_filter,
        tags_none=tags_none,
        dated=dated,
    )
    prefixes = prefixes_sql(params, uri_prefixes or (), contains=uri_contains)
    extra_where += prefixes
    extra_where += hidden_sql(params, hidden)
    extra_where += _past_sql(params, sort_keys, cursor)
    extra_where += property_equals_sql(params, org, label_scope.read_names(scope), property_equals)
    extra_where += not_replaced_sql(params, org, scope, exclude_replaced)
    extra_where += excluded_sql(params, exclude)
    if include_superseded:
        extra_where += await judged_and(params, org, namespaces, scope, prefixes=prefixes)
    page = await ch.query_all(
        f"""
        SELECT {_LIST_COLUMNS}
        FROM loom.documents FINAL
        WHERE org = {{org:String}} AND {names}
              {extra_where}
        ORDER BY {" DESC, ".join(sort_keys)} DESC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return await _with_chunk_counts(org, page, ch)


def _past_sql(params: dict[str, Any], sort_keys: Sequence[str], cursor: Position | None) -> str:
    """' AND …' keeping the rows a list sorted by `sort_keys`, each descending, holds past
    `cursor`, its values set in `params`; '' for None."""
    if cursor is None:
        return ""
    cur_ts, cur_ns, cur_uri = cursor
    if cur_ts.tzinfo is not None:
        cur_ts = cur_ts.astimezone(UTC).replace(tzinfo=None)
    params.update(cur_ts=cur_ts.strftime("%Y-%m-%d %H:%M:%S"), cur_ns=cur_ns, cur_uri=cur_uri)
    return (
        f" AND ({', '.join(sort_keys)}) < "
        "(toDateTime({cur_ts:String}, 'UTC'), {cur_ns:String}, {cur_uri:String})"
    )


async def live_addresses(
    org: str,
    namespace: str,
    *,
    limit: int,
    tag_filter: TagFilter | None = None,
    uri_prefixes: Sequence[str] = (),
    cursor: Position | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """One page of the namespace's live documents in a list's `ingested` order, newest
    first, each its `source_uri` and `ingested_at` alone: no text, no other column and no
    chunk count, for a pass that reads the rows it handles apart. Pass the last one's
    `list_order.position` as `cursor` to continue past it."""
    sort_keys = list_order.keys("ingested")
    params: dict[str, Any] = {"org": org, "ns": namespace, "lim": int(limit)}
    where = list_filters_sql(
        params, include_superseded=False, tag_filter=tag_filter, tags_none=(), dated=None
    )
    where += prefixes_sql(params, uri_prefixes)
    where += _past_sql(params, sort_keys, cursor)
    return await (ch or _default_client()).query_all(
        "SELECT source_uri, ingested_at FROM loom.documents FINAL"
        f" WHERE org = {{org:String}} AND namespace = {{ns:String}}{where}"
        f" ORDER BY {' DESC, '.join(sort_keys)} DESC LIMIT {{lim:UInt32}}",
        params=params,
    )


async def list_deleted(
    org: str,
    namespace: str,
    *,
    window_start: datetime,
    before: tuple[datetime, str] | None,
    uri_prefixes: Sequence[str] = (),
    exclude: Callable[[dict[str, Any]], str] | None = None,
    limit: int = 50,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The namespace's deleted documents deleted since `window_start`, newest deletion
    first (then address, descending), from past `before` (deleted_at, source_uri); a
    mirrored copy is left out. `exclude` as `list_with_chunk_counts` takes it. No text and
    no preview is read.

    An address is one document across the namespace and its derived shadow, judged as
    `label_split` judges it (`label_scope.judged_rows`): of the newest row under each name,
    whatever label it carries, a live one, else the newest deleted one by version (the
    shadow's at one version). Unlike `label_split`, another person's own kept version, of
    a set the request does not read, takes no part (`label_scope.unkept_and`), so every
    other reader judges the address by the shared document. The address is listed once, by
    the judged row, only when it is deleted and the request's label scope admits it;
    otherwise it answers as an address that holds nothing, so a hidden row there takes no
    place on the page and moves no cursor. Only the addresses the shadow holds a row at are
    judged across the names (`_judged_sql`, which `list_with_chunk_counts` and
    `directory_entries` take with `include_superseded` too). Under the Postgres authority
    the tombstone a labelled write left under the namespace answers as no row too while
    the row it moved waits on its publication to ClickHouse, where the committed heads
    leave the address empty for the request (`_moved_in`). The statement reads those
    rows, and the namespace's, whatever the scope hides, so the scope comes from
    `judged_scope`, which holds the request's store figures back by the scope and the org
    before the read."""
    params: dict[str, Any] = {"org": org, "window_start": window_start, "lim": int(limit)}
    label = await judged_scope(org, namespace)
    names = label_scope.namespaces_sql(label, params)
    prefixes = prefixes_sql(params, uri_prefixes)
    where = prefixes
    if before is not None:
        params["c_at"], params["c_uri"] = before
        where += " AND (superseded_at, source_uri) < ({c_at:DateTime}, {c_uri:String})"
    where += excluded_sql(params, exclude)
    moved = await _moved_term(params, org, [namespace], label)
    where += _judged_sql(params, [namespace], prefixes, label, moved=moved)
    return await (ch or _default_client()).query_all(
        f"""SELECT namespace, source_uri, title, toString(source_class) AS source_class,
               description, tags, ingested_at,
               superseded_at AS deleted_at, toString(doc_id) AS doc_id,
               blob_path != '' AS has_blob, blob_size,
               toString(blob_content_type) AS blob_content_type, original_filename,
               source_link, JSONExtractString(metadata, 'source_modified_at') AS source_modified_at,
               JSONExtractString(metadata, 'source_item_type') AS source_item_type,
               JSONExtractString(metadata, 'ingested_format') AS ingested_format,
               JSONExtractString(metadata, 'source_kind') AS source_kind,
               JSONExtractString(metadata, 'source_created_at') AS source_created_at
        FROM loom.documents FINAL
        WHERE org = {{org:String}} AND {names}
          AND superseded_at IS NOT NULL AND superseded_at >= {{window_start:DateTime}}
          AND NOT arrayExists(t -> startsWith(t, 'source-id:'), tags){where}
        ORDER BY superseded_at DESC, source_uri DESC
        LIMIT {{lim:UInt32}}""",
        params=params,
    )


async def deleted_heads_and(
    org: str, namespace: str, scope: label_scope.LabelScope, params: dict[str, Any]
) -> str:
    """' AND …' for a read of `namespace`'s own rows with `FINAL` that answers from a
    deleted head (a legal hold's page of documents and its counts per source), keeping a
    row only where `label_hidden` with `deleted_heads` keeps its address. A live row is
    kept. A deleted one is left out where the derived shadow's newest row at its address,
    as `FINAL` resolves it, is one `scope` does not admit and no other person's kept
    version the request does not read (`_unkept_sql`), and that row is live, or deleted
    and judged over the namespace's row (`_judged_sql`: at its version or newer). So the
    tombstone a labelled write left when it moved a document into the shadow under a set
    the scope does not read is left out, under the Postgres authority while the moved row
    waits on its publication to ClickHouse too (`_moved_in`); a kept version the scope does
    not read takes no part. The shadow's rows are read only at the addresses of the
    namespace's deleted rows, and the namespace's rows at the addresses whose shadow row is
    deleted and hidden. The rows' own removal entries are the read's to test
    (`label_scope.removals_and`). '' where no shadow row can outrank a tombstone
    (`judges_deleted_heads`: a reserved name, an org that holds no labelled row), so the
    statement is decided by the name and the org's label state, never by a row. Its
    values are set in `params`, beside `org`, under names that start with `jd` and `dh`."""
    if not await judges_deleted_heads(org, namespace):
        return ""
    target, params["jd_shadow"] = key_names(namespace)
    params["jd_target"] = target
    deleted = (
        "SELECT source_uri FROM loom.documents WHERE org = {org:String}"
        " AND namespace = {jd_target:String} AND superseded_at IS NOT NULL"
    )
    admitted = label_scope.namespaces_sql(scope, params, prefix="dh")
    hidden = (
        "SELECT source_uri FROM loom.documents FINAL WHERE org = {org:String}"
        f" AND namespace = {{jd_shadow:String}} AND source_uri IN ({deleted})"
        f" AND NOT {admitted}{_unkept_sql(params, scope, target, 'dhk')}"
    )
    judged = _judged_sql(
        params,
        [namespace],
        f" AND source_uri IN ({hidden} AND superseded_at IS NOT NULL)",
        scope,
        moved=await _moved_term(params, org, [namespace], scope),
    )
    return f"""
          AND (superseded_at IS NULL
               OR (source_uri NOT IN ({hidden} AND superseded_at IS NULL){judged}))"""


def _judged_sql(
    params: dict[str, Any],
    namespaces: Sequence[str],
    prefixes: str,
    label: label_scope.LabelScope,
    *,
    deleted_term: str = "",
    moved: MovedTerm | None = None,
    org: str = "org",
    negated: bool = False,
) -> str:
    """' AND …' keeping every live row, and a deleted row of one of `namespaces`' targets or
    of a target's derived shadow only when it is the row its address is judged by
    (`label_scope.judged_rows`): of each name's newest row at the address, as `FINAL`
    resolves it, no live one, and the newest by version, the shadow's at one version. An
    address is the target's: the rows of two targets at one address are judged apart. A
    newest row of a shadow that is another person's own kept version, of a set the request
    does not read (`label`), takes no part, so every other reader judges the address by the
    shared document. Only the addresses a shadow holds a row at are judged; a row of a
    target at any other one is its address's only row. The rows are read whatever label
    they carry: the read it is added to applies the request's label condition to the
    judged row. `prefixes` is the read's address filter (`prefixes_sql`), its values
    already in `params`, and `org` names the parameter of the org. `negated` keeps the
    rows the term leaves out instead (`outranked_and`).

    `moved`, under the Postgres authority, holds at the (target, address) pairs where the
    request reads the target's head as none by the committed heads while the shadow's head
    there waits on its publication to ClickHouse (`_moved_sql` over `_moved_in` or
    `_moved_unpublished`): a tombstone a labelled write left whose moved row ClickHouse may
    not hold yet. A target's deleted row is left out at each of them too. None, under the
    ClickHouse authority, binds no term.

    With `deleted_term`, a term that holds for a row of the read that answers from a
    target's deleted document at its address (`moved_and`), it keeps every other row, and
    such a row where the address's judged rows, so chosen, hold one the condition keeps,
    as `label_judged` with `deleted_heads` judges the address: it leaves the row out where
    the target's newest row is deleted and the shadow's newest row outranks it, live, or
    deleted at its version or past it, and the condition leaves that row out. A labelled
    write that stored the document in the shadow left such a tombstone under the target,
    which carries no label. It leaves the row out too at each of `moved` where the
    target's newest row is deleted."""
    targets = sorted({target_of(n) for n in namespaces})
    params["jd_names"] = every_key_name(targets)
    params["jd_shadows"] = [shadow_of(t) for t in targets]
    unkept = "".join(_unkept_sql(params, label, t, f"jd{i}") for i, t in enumerate(targets))
    in_shadow = _in_shadow_sql(prefixes, org)
    columns = "superseded_at, label_set_id"
    judged = "jd_target, source_uri, max((version, namespace))"
    keep = f"""superseded_at IS NULL
               OR source_uri NOT IN ({in_shadow})
               OR ({target_sql()}, source_uri, (version, namespace)) IN"""
    having = "countIf(superseded_at IS NULL) = 0"
    judged_at = f"source_uri IN ({in_shadow})"
    if deleted_term:
        admitted = label_scope.namespaces_sql(label, params, prefix="jdl")
        columns, judged = f"{columns}, {admitted} AS admitted", "jd_target, source_uri"
        keep = f"NOT ({deleted_term}) OR (namespace, source_uri) NOT IN"
        outranked = """countIf(namespace != jd_target AND NOT admitted) = 1
                       AND (countIf(namespace != jd_target AND superseded_at IS NULL) = 1
                            OR maxIf(version, namespace != jd_target)
                               >= maxIf(version, namespace = jd_target))"""
        if moved is not None:
            # Narrowed as the read is, so a read of a few addresses reads no other's rows.
            judged_at = f"({judged_at} OR ({moved('namespace')}{prefixes}))"
            outranked = f"({moved('jd_target')} OR ({outranked}))"
        having = f"""countIf(namespace = jd_target AND superseded_at IS NOT NULL) = 1
                     AND {outranked}"""
    term = f"""({keep} (
                   SELECT {judged}
                   FROM (
                       SELECT {target_sql()} AS jd_target, source_uri, namespace, version,
                              {columns}
                       FROM loom.documents
                       WHERE org = {{{org}:String}} AND namespace IN {{jd_names:Array(String)}}
                         AND {judged_at}
                       ORDER BY namespace, source_uri, version DESC
                       LIMIT 1 BY namespace, source_uri)
                   WHERE 1{unkept}
                   GROUP BY jd_target, source_uri
                   HAVING {having}))"""
    if moved is not None and not deleted_term:
        # A target's tombstone at a moved address answers as no row.
        term = f"""((superseded_at IS NULL OR NOT {moved("namespace")})
               AND {term})"""
    return f"""
          AND {"NOT " if negated else ""}{term}"""


# The term `_moved_sql` renders over the column that names a row's target.
MovedTerm = Callable[[str], str]


def _moved_sql(params: dict[str, Any], moved: Mapping[str, Sequence[str]]) -> MovedTerm:
    """The term over a target's name in a column (`namespace`, `jd_target`) and
    `source_uri` that holds at each of `moved`'s addresses of its target: the address in
    the list of every moved address (`jd_moved_at`), which the table's key reads by, and
    the pair in the list of the pairs' keys (`jd_moved`, `_moved_key`). Two lists
    whatever the number of targets: a term for each target, joined with `OR`, took about 9
    times as long over 200 targets and 1,000 addresses, and `has` of one list of (target,
    address) tuples about 25 times as long over 3,000 of one target (clickhouse-local). A
    backlog of the shadows' publication can list more addresses than one form field
    carries: each list is bound in as many parameters as it takes
    (`ch_params.array_unfolded`). Both are bound, empty too, once, and rendered over any
    column."""
    pairs = sorted((target, uri) for target, uris in moved.items() for uri in uris)
    at, bound = ch_params.one_of_unfolded(
        "source_uri", sorted({uri for _, uri in pairs}), "jd_moved_at"
    )
    params.update(bound)
    keys, bound = ch_params.array_unfolded([_moved_key(*pair) for pair in pairs], "jd_moved")
    params.update(bound)

    def at_moved(column: str) -> str:
        key = f"concat(toString(length({column})), ':', {column}, source_uri)"
        return f"({at} AND has({keys}, {key}))"

    return at_moved


def _moved_key(target: str, uri: str) -> str:
    """The key `_moved_sql` tests a (target, address) pair by: the target's length in
    bytes, a colon, the target and the address, which no two pairs share."""
    return f"{len(target.encode())}:{target}{uri}"


async def _moved_term(
    params: dict[str, Any],
    org: str,
    namespaces: Sequence[str],
    label: label_scope.LabelScope,
) -> MovedTerm | None:
    """`_moved_sql` over `_moved_in`'s addresses, its values set in `params`; None where
    `_moved_in` finds none to judge."""
    moved = await _moved_in(org, namespaces, label)
    return None if moved is None else _moved_sql(params, moved)


def _in_shadow_sql(prefixes: str, org: str = "org") -> str:
    """The addresses `_judged_sql` judges: those a target's derived shadow holds a row at,
    of the ones `prefixes` keeps; `jd_shadows` names the shadows."""
    return (
        "SELECT source_uri FROM loom.documents"
        f" WHERE org = {{{org}:String}} AND namespace IN {{jd_shadows:Array(String)}}{prefixes}"
    )


async def judged_and(
    params: dict[str, Any],
    org: str,
    namespaces: Sequence[str],
    scope: label_scope.LabelScope,
    *,
    prefixes: str = "",
    org_param: str = "org",
) -> str:
    """`_judged_sql` for a read of `namespaces`' rows under `scope` that may take a deleted
    one: the list by time and the folder with `include_superseded`, the stale list's
    document filter with it, and the stale list's page under a scope that leaves rows out.
    Sent where a labelled write may have moved a document into a shadow
    (`judges_deleted_heads`); '' where no shadow row can outrank a tombstone. The deleted
    list and `moved_and` send `_judged_sql` themselves. `prefixes` bounds the addresses it
    judges, its values already in `params`; `org_param` names the parameter of the org.
    Under the Postgres authority it leaves out the tombstone of a move whose row waits on
    its publication too (`_moved_in`)."""
    if not await judges_deleted_heads(org, *namespaces):
        return ""
    moved = await _moved_term(params, org, namespaces, scope)
    return _judged_sql(params, namespaces, prefixes, scope, moved=moved, org=org_param)


async def outranked_and(
    params: dict[str, Any],
    org: str,
    namespaces: Sequence[str],
    scope: label_scope.LabelScope,
    *,
    prefixes: str,
) -> str:
    """' AND …' for a read keyed by `(namespace, source_uri)` under the plain filter of
    `namespaces`, which admits its rows without reading their documents (the stale list's
    page): it leaves out each address of a target whose deleted row `judged_and` would not
    keep there, the tombstone a labelled write left when it moved the document into the
    derived shadow. It reads the rows of the targets and their shadows, whatever their
    label, only at the addresses the shadow holds a row at, of those `prefixes` keeps, its
    values already in `params`, so any other address, one with no document row too, keeps
    its place; under the Postgres authority at the addresses of `_moved_in` too, the
    tombstone of a move whose row waits on its publication. '' where `judged_and` sends
    nothing."""
    if not await judges_deleted_heads(org, *namespaces):
        return ""
    moved = await _moved_term(params, org, namespaces, scope)
    outranked = _judged_sql(params, namespaces, prefixes, scope, moved=moved, negated=True)
    params["jo_targets"] = sorted({target_of(n) for n in namespaces})
    judged_at = f"source_uri IN ({_in_shadow_sql(prefixes)})"
    if moved is not None:
        # Narrowed as the read is.
        judged_at = f"({judged_at} OR ({moved('namespace')}{prefixes}))"
    return (
        " AND (namespace, source_uri) NOT IN (SELECT namespace, source_uri FROM loom.documents"
        " FINAL WHERE org = {org:String} AND namespace IN {jo_targets:Array(String)}"
        f" AND {judged_at} AND superseded_at IS NOT NULL{outranked})"
    )


# The term a document row that answers from a deleted document holds (`moved_and`).
DELETED_ROW: Final = "superseded_at IS NOT NULL"


async def moved_and(
    params: dict[str, Any],
    org: str,
    namespace: str,
    *,
    where: str = "",
    deleted: str = DELETED_ROW,
    at: Sequence[str] | None = None,
) -> str:
    """' AND …' for a read of `namespace`'s rows under the request's label condition that
    answers from the target's deleted documents, as a count of them or a report of one: it
    leaves out, of the rows the term `deleted` holds for (a deleted document row, or any
    chunk row of the address for `1`), those at an address where a labelled write left a
    tombstone under the target when it stored the document in the derived shadow, and the
    request does not read the row that outranks it there, as `label_hidden` with
    `deleted_heads` leaves such an address out (`_judged_sql`); a person's kept version
    the request does not read decides nothing there. `where` narrows the addresses it
    judges, its values already in `params`; `at`, for a read of those addresses alone,
    names them. The term reads the shadow's rows whatever label they carry, so the
    request's store figures are held back first (`request_work.withhold_store_parts`). ''
    where a read judges no deleted head under both names (`judges_deleted_heads`): under a
    reserved name, and in an org that holds no labelled row, where no shadow row can
    outrank a tombstone and the figures are kept.

    Under the Postgres authority the moved row can still wait on its publication to
    ClickHouse once the tombstone landed there (a write's own publication failed, and the
    delivery worker publishes the two rows apart): the term leaves the row out too where
    the writes' judgement of the committed heads finds the address empty
    (`_moved_unpublished`). Under the ClickHouse authority a write lands before it
    answers, so no moved row waits and that part of the term is left out: the deployment
    decides it, never a row."""
    from server.core import pg

    if not await judges_deleted_heads(org, namespace):
        return ""
    request_work.withhold_store_parts()
    target = target_of(namespace)
    label = await label_scope.scope(org, [target])
    moved = None
    if pg.enabled():
        found = await _moved_unpublished(org, namespace, label, at)
        moved = _moved_sql(params, {target: found})
    return _judged_sql(params, [namespace], where, label, deleted_term=deleted, moved=moved)


# The most heads owed to ClickHouse that the moved addresses are judged over, of one derived
# shadow for a read of one namespace (`_moved_unpublished`) and of every shadow of the
# namespaces a list reads, once a request (`_moved_in`), as a speaker erasure bounds the
# owed heads it reads (`speaker_documents.MAX_OWED_HEADS`).
MAX_SHADOW_OWED = 1000  # not a setting: past it owed heads are not read in part
# The request's memos: what `_moved_unpublished` found, by org, target and the addresses
# asked (None for every one), and what `_moved_in` found, by org and targets, the addresses
# or the class of the error it failed with past `MAX_SHADOW_OWED`; and the class of the
# error of a Postgres authority that did not answer, by org and target
# (`authority_unanswered`).
_MOVED = "documents.moved_unpublished"
_MOVED_IN = "documents.moved_in"
_UNANSWERED = "documents.moved_unanswered"


class ShadowOwedTooMany(Exception):
    """More heads of the derived shadows a read judges wait on their publication to
    ClickHouse than the moved addresses are judged over (`MAX_SHADOW_OWED`): a part of them
    could leave a moved document's tombstone counted, so no read that judges one is
    answered."""


def authority_unanswered(org: str, namespace: str, error: Exception) -> None:
    """Keep for the rest of the request that the Postgres authority did not answer
    (`error`, a `pg.PostgresUnavailableError` or a `pg.PgPoolBusyError`), for a caller
    that found it so first: every later read of the request that judges the moved
    addresses of `namespace`'s target (`moved_and`) and has no list of them yet fails with
    an error of its class, and the authority is not asked again."""
    request_work.memo(_UNANSWERED)[(org, target_of(namespace))] = type(error)


async def _moved_unpublished(
    org: str, namespace: str, label: label_scope.LabelScope, at: Sequence[str] | None
) -> list[str]:
    """Under the Postgres authority, of the addresses where the head under `namespace`'s
    derived shadow waits on its publication to ClickHouse (`heads_owed_in`, at most
    `MAX_SHADOW_OWED`; with `at`, those of its addresses, `heads_owed_at`), those where
    the request, under `label`, reads the target's head as none (`moved_away`, which reads
    the committed heads beside ClickHouse's rows). Read once a request
    (`request_work.memo`), as private work (`uncounted_in_request`): which addresses it
    judges follows the shadow's heads, whatever label they carry, so its statements and
    what they read count nowhere in the request. Past `MAX_SHADOW_OWED` every read of the
    request that takes the term fails with `ShadowOwedTooMany`. An authority that did not
    answer, here or first elsewhere in the request (`authority_unanswered`), fails every
    later read of the request that has no list yet with an error of the class it failed
    with, and is not asked again in it."""
    from server.core import pg

    target = target_of(namespace)
    key = (org, target, None if at is None else tuple(sorted(set(at))))
    memo, unanswered = request_work.memo(_MOVED), request_work.memo(_UNANSWERED)
    if key in memo:
        if memo[key] is ShadowOwedTooMany:
            raise ShadowOwedTooMany(shadow_of(target))
        return list(memo[key])
    if (org, target) in unanswered:
        raise unanswered[(org, target)]("Postgres did not answer")
    try:
        moved = await _moved_owed(org, target, label, key[2])
    except (pg.PostgresUnavailableError, pg.PgPoolBusyError) as e:
        authority_unanswered(org, namespace, e)
        raise
    except ShadowOwedTooMany:
        memo[key] = ShadowOwedTooMany
        raise
    memo[key] = moved
    return list(moved)


async def _moved_owed(
    org: str, target: str, label: label_scope.LabelScope, at: Sequence[str] | None
) -> list[str]:
    """`_moved_unpublished`'s reads: the shadow's owed heads at the addresses `at`, or at
    most `MAX_SHADOW_OWED` of them, then their judgement."""
    shadow = shadow_of(target)
    with uncounted_in_request():
        if at is not None:
            owed = sorted(await heads_owed_at(org, shadow, at))
        else:
            heads = await heads_owed_in(org, shadow, limit=MAX_SHADOW_OWED + 1)
            if len(heads) > MAX_SHADOW_OWED:
                raise ShadowOwedTooMany(shadow)
            owed = [uri for uri, _, _ in heads]
        return sorted(await moved_away(org, target, owed, label))


async def _moved_in(
    org: str, namespaces: Sequence[str], label: label_scope.LabelScope
) -> dict[str, list[str]] | None:
    """By target of `namespaces`, the addresses where the head under the target's derived
    shadow waits on its publication to ClickHouse, parked ones included, and the request,
    under `label`, reads the target's head as none (`moved_away`, which reads the committed
    heads beside ClickHouse's rows), for a read that keeps a target's deleted rows judged
    across both names (`_judged_sql`): the lists that keep deleted documents, the stale
    list's document filter and page, and a legal hold's page of documents and its counts.
    Every shadow's owed heads are read in one statement, at most `MAX_SHADOW_OWED` over
    them all (`heads_owed_among`), and judged for each target that holds one; once a
    request (`request_work.memo`) and as private work (`uncounted_in_request`), as
    `_moved_unpublished` reads one shadow's. None under the ClickHouse authority, where a
    write lands before it answers, and where no target is one a labelled write moves a
    document out of (`judges_deleted_heads`): the deployment, the names and the org's label
    state decide it, never a row. A Postgres authority that does not answer, here or first
    elsewhere in the request (`authority_unanswered`), fails the read with an error of its
    class, as it fails every read of the request that takes the term. More owed heads than
    `MAX_SHADOW_OWED` fail it with a 503 (`shadow_owed_too_many`), since a part of them
    could leave a moved document's tombstone listed; parked deliveries count, and hold
    until an operator retries or removes them, as the Postgres operations page describes
    (`postgres.parked_knowledge_deliveries`)."""
    from server.core import pg

    if not pg.enabled():
        return None
    judged = [
        t for t in sorted({target_of(n) for n in namespaces}) if await judges_deleted_heads(org, t)
    ]
    targets = tuple(judged)
    if not targets:
        return None
    key = (org, targets)
    memo, unanswered = request_work.memo(_MOVED_IN), request_work.memo(_UNANSWERED)
    if key in memo:
        if memo[key] is ShadowOwedTooMany:
            raise _owed_too_many()
        return {t: list(uris) for t, uris in memo[key].items()}
    for target in targets:
        if (org, target) in unanswered:
            raise unanswered[(org, target)]("Postgres did not answer")
    try:
        moved = await _moved_among(org, targets, label)
    except (pg.PostgresUnavailableError, pg.PgPoolBusyError) as e:
        for target in targets:
            authority_unanswered(org, target, e)
        raise
    except ShadowOwedTooMany as e:
        memo[key] = ShadowOwedTooMany
        raise _owed_too_many() from e
    memo[key] = moved
    return {t: list(uris) for t, uris in moved.items()}


async def _moved_among(
    org: str, targets: Sequence[str], label: label_scope.LabelScope
) -> dict[str, list[str]]:
    """`_moved_in`'s reads: at most `MAX_SHADOW_OWED` owed heads of the targets' shadows,
    then their judgement for each target that holds one; every target answers a list."""
    shadows = [shadow_of(t) for t in targets]
    moved: dict[str, list[str]] = {t: [] for t in targets}
    with uncounted_in_request():
        heads = await heads_owed_among(org, shadows, limit=MAX_SHADOW_OWED + 1)
        if len(heads) > MAX_SHADOW_OWED:
            raise ShadowOwedTooMany(", ".join(shadows))
        owed: dict[str, list[str]] = {}
        for shadow, uri, _, _ in heads:
            owed.setdefault(target_of(shadow), []).append(uri)
        for target, uris in owed.items():
            moved[target] = sorted(await moved_away(org, target, uris, label))
    return moved


def _owed_too_many() -> BackendUnavailableError:
    """The 503 a read that judges the moved addresses of `_moved_in` answers past
    `MAX_SHADOW_OWED` owed heads."""
    return BackendUnavailableError(
        f"More than {MAX_SHADOW_OWED:,} documents of the listed namespaces' derived shadows"
        " wait on their publication to ClickHouse, parked deliveries included, so the list"
        " cannot tell which deleted documents to leave out. Resend once they are published;"
        " parked deliveries (postgres.parked_knowledge_deliveries in the health report a"
        " platform admin reads) wait for an operator to retry or remove them, as the"
        " Postgres operations page describes.",
        reason="shadow_owed_too_many",
        retry_after_s=5,
    )


def _unkept_sql(
    params: dict[str, Any], label: label_scope.LabelScope, target: str, name: str
) -> str:
    """The `AND` term of `_judged_sql` that leaves out another person's own kept version in
    `target`'s shadow, of a set the request does not read, its values bound in `params`
    under names that start with `name` (`label_scope.unkept_and`)."""
    unkept = label_scope.unkept_and(label, target, params, name=name)
    if unkept:
        return unkept
    # The request reads no set of the shadow, so every kept set the loader found there is
    # another person's.
    shadow = shadow_of(target)
    kept = sorted(label.kept.get(shadow, frozenset()))
    sets, bound = ch_params.one_of_unfolded("label_set_id", kept, f"{name}_kept", of="UInt64")
    params |= bound
    params[f"{name}_shadow"] = shadow
    return f" AND NOT (namespace = {{{name}_shadow:String}} AND {sets})"


class DirectoryEntry(NamedTuple):
    """One entry of a folder listing."""

    namespace: str
    # A document's source_uri, or a prefix ending in '/'.
    entry: str
    is_prefix: bool
    # 1 for a document entry; the documents under a prefix entry, at any depth.
    documents: int


async def directory_entries(
    org: str,
    namespaces: list[str],
    *,
    prefix: str,
    limit: int,
    after: PathBound | None = None,
    include_superseded: bool = False,
    tag_filter: TagFilter | None = None,
    tags_none: Sequence[str] = (),
    dated: DateRange | None = None,
    exclude_replaced: bool = False,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[DirectoryEntry]:
    """The folder `prefix` of `namespaces` ('' = the top): each entry in path order,
    at most `limit`, after `after`. A document whose address holds no '/' after `prefix`
    is a document entry; the others are counted under the prefix entry that ends at their
    next '/'. The '/' is looked for after the address's scheme and the slashes that
    follow it (`list_order.SCHEME_START`) when `prefix` ends before them, so
    `doc://kb/a.md` is under `doc://kb/` from the top. Its filter terms are
    `list_with_chunk_counts`'s, so both keep the same documents: with `include_superseded`,
    a deleted one only where its address is judged by it (`_judged_sql`), under the same
    condition. Reads the key columns and the filtered ones, never a document's text or
    listing columns.

    `substring`, `position` and `length` count bytes: `plen` is the prefix's UTF-8
    length, a scheme and its slashes are ASCII, and a cut at '/' (ASCII, never inside a
    multi-byte sequence) is on a character boundary.

    Like `list_with_chunk_counts`, it decides the request's store figures by the scope and
    the org before its statement (`request_work.decided_scope`)."""
    params: dict[str, Any] = {
        "org": org,
        "plen": len(prefix.encode()),
        "scheme": list_order.SCHEME_START,
        "lim": int(limit),
    }
    scope = await request_work.decided_scope(org, namespaces)
    names = label_scope.namespaces_sql(scope, params)
    prefixes = prefixes_sql(params, [prefix])
    where = prefixes
    where += path_after_sql(params, after)
    where += list_filters_sql(
        params,
        include_superseded=include_superseded,
        tag_filter=tag_filter,
        tags_none=tags_none,
        dated=dated,
    )
    where += not_replaced_sql(params, org, scope, exclude_replaced)
    where += excluded_sql(params, exclude)
    if include_superseded:
        where += await judged_and(params, org, namespaces, scope, prefixes=prefixes)
    # The group key is computed, so every document after `after` is aggregated before
    # the LIMIT: key columns only, about 90 bytes a document.
    rows = await (ch or _default_client()).query_all(
        f"""
        WITH greatest({{plen:UInt64}}, length(extract(source_uri, {{scheme:String}}))) AS skip,
             position(substring(source_uri, skip + 1), '/') AS cut
        SELECT namespace,
               if(cut = 0, source_uri, substring(source_uri, 1, skip + cut)) AS entry,
               cut > 0 AS is_prefix,
               count() AS documents
        FROM loom.documents FINAL
        WHERE org = {{org:String}} AND {names}{where}
        GROUP BY namespace, entry, is_prefix
        ORDER BY namespace, entry
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return [
        DirectoryEntry(
            str(r["namespace"]), str(r["entry"]), bool(r["is_prefix"]), int(r["documents"])
        )
        for r in rows
    ]


async def list_rows_at(
    org: str,
    addresses: Sequence[tuple[str, str]],
    *,
    include_superseded: bool = False,
    ch: _CHClient | None = None,
) -> list[DocumentListRow]:
    """The list rows, with chunk counts, of the documents at these `(namespace,
    source_uri)` addresses in keyed reads (`_rows_at`); an address with no row (no live
    row unless `include_superseded`) is absent. No address, no read."""
    ch = ch or _default_client()
    page = await _rows_at(ch, _LIST_COLUMNS, org, addresses, live=not include_superseded)
    return await _with_chunk_counts(org, page, ch)


async def owner_rows_at(
    org: str, addresses: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[DocumentOwnerRow]:
    """What decides where the text of each live document at these `(namespace,
    source_uri)` addresses is changed, in keyed reads of the owner columns alone
    (`_rows_at`): no preview, no chunk count. No address, no read."""
    rows = await _rows_at(ch or _default_client(), _OWNER_COLUMNS, org, addresses, live=True)
    return cast(list[DocumentOwnerRow], rows)


async def admitted_at(
    org: str, addresses: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> set[tuple[str, str]]:
    """The `(namespace, source_uri)` addresses among `addresses` that hold a document, live
    or deleted, the request's label condition admits, each judged as `known_uris` judges
    it: in an org that may hold a labelled row, by its newest rows under its namespace and
    the derived shadow, so a tombstone a labelled write left under the namespace when it
    moved the document into the shadow, under a set the request does not read, admits
    nothing there; a derived shadow's address under its target's scope. Per namespace, one
    call for each slice of its addresses that fits a form field (`ch_params.chunks`), made
    together: the names read follow the namespaces and the org's label state, never what
    the addresses hold. Decision statements, since callers decide access from them. No
    address, no read."""
    by_namespace: dict[str, set[str]] = {}
    for namespace, uri in addresses:
        by_namespace.setdefault(namespace, set()).add(uri)
    parts = [
        (namespace, part)
        for namespace, uris in sorted(by_namespace.items())
        for part in ch_params.chunks(sorted(uris))
    ]
    with decision_reads():
        found = await asyncio.gather(
            *(known_uris(org, namespace, part, ch=ch) for namespace, part in parts)
        )
    return {
        (namespace, uri)
        for (namespace, _), known in zip(parts, found, strict=True)
        for uri in known
    }


async def served_live_at(
    org: str, targets: Collection[tuple[str, str]], *, ch: _CHClient | None = None
) -> set[tuple[str, str]]:
    """The `(namespace, source_uri)` targets among `targets`, each under a namespace's own
    name, that hold a live document the request's label scope serves, as a read of live
    documents serves one: the row at the address under the namespace's name, or under its
    derived shadow where the scope reads a set there, that the condition admits. A
    document carrying a removal the caller does not hold, one of a shadow set it does not
    read, and the tombstone a labelled write left under the namespace when it moved the
    document into the shadow serve nothing; a document moved into a set the caller reads
    is served from the shadow. A derived shadow's own address serves nothing, as the gate
    refuses every caller a shadow. No permission and no withhold is checked: the document
    check judges a link target or a built-from source in a namespace the caller reads
    (`link_targets.in_reach`) and leaves a withheld document out after
    (`link_targets.not_withheld`), and a checked text's links into its repository's trunk,
    which the caller reads, are judged as they are. One statement per piece of the
    namespaces whose names one form field carries (`label_scope.pieces`) and per form
    field's worth of addresses, bound only at the names the piece's scope reads, its store
    figures decided by that scope first (`request_work.decided_scope`), whatever the
    addresses hold. No target, no read."""
    by_namespace = _by_own_name(targets)
    client = ch or _default_client()
    found: set[tuple[str, str]] = set()
    for piece in label_scope.pieces(by_namespace):
        scope = await request_work.decided_scope(org, piece)
        params: dict[str, Any] = {"org": org}
        admitted = label_scope.namespaces_sql(scope, params)
        read = set(label_scope.read_names(scope))
        params["keys"] = [
            (name, uri)
            for namespace in piece
            for name in (namespace, shadow_of(namespace))
            if name in read
            for uri in by_namespace[namespace]
        ]
        params["n"] = len(params["keys"])
        rows = await query_all_sliced(
            client,
            "SELECT namespace, source_uri FROM loom.documents FINAL WHERE org = {org:String}"
            " AND (namespace, source_uri) IN {keys:Array(Tuple(String, String))}"
            f" AND {admitted} AND superseded_at IS NULL LIMIT {{n:UInt32}}",
            params,
            "keys",
        )
        found |= {(target_of(str(r["namespace"])), str(r["source_uri"])) for r in rows}
    return found


async def served_deleted_at(
    org: str, targets: Collection[tuple[str, str]], *, ch: _CHClient | None = None
) -> set[tuple[str, str]]:
    """The `(namespace, source_uri)` targets among `targets`, each under a namespace's own
    name, that hold a deleted document the request's label scope serves, judged as
    `served_live_at` judges a live one, its answer taken from ClickHouse's rows: a deleted
    row at the address, under the namespace's name or under its derived shadow where the
    scope reads a set there, that the condition admits. The tombstone a labelled write left
    under the namespace when it moved the document into the shadow serves nothing where the
    scope does not read the row that outranks it there (`moved_and`), so a document hidden
    from the caller reads as none, never as deleted. Under the Postgres authority that
    term also reads the shadow's owed heads at the addresses and leaves out a tombstone
    whose moved row waits on its publication; no other head is read, so a document
    ClickHouse does not hold yet is judged by the row ClickHouse holds, none or an older
    one, until its delivery. A live document at the address is the caller's to judge first
    (`served_live_at`). One statement per namespace and per form field's worth of
    addresses, bound only at the names the scope reads, its store figures decided by that
    scope first (`request_work.decided_scope`), whatever the addresses hold. No target, no
    read."""
    client = ch or _default_client()
    found: set[tuple[str, str]] = set()
    for namespace, uris in _by_own_name(targets).items():
        scope = await request_work.decided_scope(org, [namespace])
        read = set(label_scope.read_names(scope))
        names = [n for n in (namespace, shadow_of(namespace)) if n in read]
        for part in ch_params.chunks(uris):
            params: dict[str, Any] = {"org": org, "at": part, "n": len(names) * len(part)}
            admitted = label_scope.namespaces_sql(scope, params)
            at = " AND source_uri IN {at:Array(String)}"
            moved = await moved_and(params, org, namespace, where=at, at=part)
            rows = await client.query_all(
                "SELECT namespace, source_uri FROM loom.documents FINAL WHERE org = {org:String}"
                f" AND {admitted}{at} AND superseded_at IS NOT NULL{moved} LIMIT {{n:UInt32}}",
                params,
            )
            found |= {(target_of(str(r["namespace"])), str(r["source_uri"])) for r in rows}
    return found


def _by_own_name(targets: Collection[tuple[str, str]]) -> dict[str, list[str]]:
    """`targets` by namespace, sorted, without the addresses under a derived shadow's own
    name, which serve nothing."""
    by_namespace: dict[str, list[str]] = {}
    for namespace, uri in sorted(set(targets)):
        if not is_shadow(namespace):
            by_namespace.setdefault(namespace, []).append(uri)
    return by_namespace


async def _rows_at(
    ch: _CHClient, columns: str, org: str, addresses: Sequence[tuple[str, str]], *, live: bool
) -> list[dict[str, Any]]:
    """`columns` of the rows at `addresses` (the live ones when `live`), keyed reads of a
    form field's worth of addresses each."""
    wanted = sorted(set(addresses))
    if not wanted:
        return []
    current = " AND superseded_at IS NULL" if live else ""
    params: dict[str, Any] = {"org": org, "addresses": wanted}
    names = await label_scope.where_stored(params, org=org, stored=[ns for ns, _ in wanted])
    # No LIMIT: the addresses bound the answer at one row each, and with a LIMIT
    # ClickHouse reads the wide columns in a second pass over the same granules.
    return await query_all_sliced(
        ch,
        f"""
        SELECT {columns}
        FROM loom.documents FINAL
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{addresses:Array(Tuple(String, String))}}
          AND {names}{current}
        """,
        params,
        "addresses",
    )


async def _with_chunk_counts(
    org: str, page: list[dict[str, Any]], ch: _CHClient
) -> list[DocumentListRow]:
    """`page`'s rows, each with its live chunk count."""
    counts = await _live_chunk_counts(org, [(r["namespace"], r["source_uri"]) for r in page], ch)
    return cast(
        list[DocumentListRow],
        [{**r, "chunk_count": counts.get((r["namespace"], r["source_uri"]), 0)} for r in page],
    )


async def _live_chunk_counts(
    org: str, keys: list[tuple[str, str]], ch: _CHClient
) -> dict[tuple[str, str], int]:
    """Live chunk count per (namespace, source_uri) of the page, reading only those sources."""
    if not keys:
        return {}
    nss = sorted({namespace for namespace, _ in keys})
    params: dict[str, Any] = {"org": org, "keys": keys, "nss": nss, "n": len(keys)}
    names = await label_scope.where_stored(params, org=org, stored=nss)
    rows = await ch.query_all(
        f"""
        SELECT namespace, source_uri, count() AS chunk_count
        FROM loom.chunks
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{keys:Array(Tuple(String, String))}}
          AND {names}
          AND {live_chunk_sql(namespaces="nss")}
        GROUP BY namespace, source_uri
        LIMIT {{n:UInt32}}
        """,
        params=params,
    )
    return {(r["namespace"], r["source_uri"]): int(r["chunk_count"]) for r in rows}


# Every column a writer carries, in schema.sql order (`content_preview` is
# MATERIALIZED, so no writer sends it). A unit test pins this to schema.sql.
DOCUMENT_COLUMNS: tuple[str, ...] = (
    "org",
    "namespace",
    "source_uri",
    "doc_id",
    "title",
    "content",
    "tags",
    "metadata",
    "version",
    "superseded_at",
    "ingested_at",
    "content_sha256",
    "blob_path",
    "blob_size",
    "blob_content_type",
    "original_filename",
    "description",
    "blob_erased_at",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "revision",
    "format",
    "artifact_sha256",
    "parser",
    "coverage",
    "ingestion_id",
    "access_json",
    "auto_anchors_off",
    "hidden_checked",
    "hidden_json",
    "hidden_visible",
    "hidden_visible_by",
    "hidden_visible_at",
    "hidden_reviewed",
    "check_off",
    "protected_by",
    "protected_at",
    "protected_channel",
    "change_note",
    "published_by",
    "author_kind",
    "evidence_class",
    *label_scope.HEAD_COLUMNS,
    "unfurl_json",
)

_REQUIRED_DOCUMENT_COLUMNS = ("org", "namespace", "source_uri", "content", "version")
# What a rewrite takes from the row it read: not the hash, which is recomputed, nor the
# permission list, which only the owning source's turn writes.
_CARRIED = tuple(c for c in DOCUMENT_COLUMNS if c not in ("content_sha256", "access_json"))
# Columns a person or an agent set on purpose, which no text write, mirror pass or sync
# resets: every write takes them from the row it replaces.
STICKY_COLUMNS: tuple[str, ...] = (
    "auto_anchors_off",
    "hidden_visible",
    "hidden_visible_by",
    "hidden_visible_at",
    "hidden_reviewed",
    "check_off",
    "protected_by",
    "protected_at",
    "protected_channel",
    # The row's label: `knowledge.upsert` sets the one it computed, and every other write
    # (a sync, a mirror pass, a metadata edit, a delete) computes none, so it keeps the
    # one of the row it replaces.
    *label_scope.HEAD_COLUMNS,
)
# Columns of one revision's text write: a rewrite of the same text (a metadata edit, a
# delete, a move) keeps them, a write of new text that sets none stores ''.
PER_REVISION_COLUMNS: tuple[str, ...] = ("change_note", "published_by", "unfurl_json")

# A version row carries any column of the live table this build does not write
# (server/core/rmt_carry.py): a later build's columns survive this build's
# metadata edits and deletes. The key is the table's ORDER BY.
register("loom.documents", key=("org", "namespace", "source_uri"), columns=DOCUMENT_COLUMNS)


class DocumentInsertRow(TypedDict):
    """A full loom.documents row, every column of DOCUMENT_COLUMNS."""

    org: str
    namespace: str
    source_uri: str
    doc_id: str
    title: str
    content: str
    tags: list[str]
    metadata: str
    version: int
    superseded_at: datetime | None
    ingested_at: datetime
    content_sha256: str
    blob_path: str
    blob_size: int
    blob_content_type: str
    original_filename: str
    description: str
    blob_erased_at: datetime | None
    agent: str
    user_id: str
    session_id: str
    actor: str
    source_class: str
    revision: int
    format: str
    artifact_sha256: str
    parser: str
    coverage: str
    ingestion_id: str
    access_json: str
    auto_anchors_off: int
    hidden_checked: int
    hidden_json: str
    hidden_visible: list[str]
    hidden_visible_by: str
    hidden_visible_at: datetime | None
    hidden_reviewed: list[str]
    check_off: int
    protected_by: str
    protected_at: datetime | None
    protected_channel: str
    change_note: str
    published_by: str
    author_kind: str
    evidence_class: str
    input_namespaces: list[str]
    label_set_id: int
    reach_removed: list[str]
    derived_from_run: str
    unfurl_json: str


def row_of(row: DocumentInsertRow) -> DocumentRow:
    """The document row an insert stores, as a read returns it."""
    return _hydrate(dict(row))


def new_source(prior: DocumentRow | None) -> int:
    """1 when a live version written over `prior`, the source's newest row a writer read
    (superseded ones included), adds a live source to its org: none, or a deleted one."""
    return 1 if prior is None or prior.superseded_at is not None else 0


def version_of(doc: DocumentRow | None) -> int:
    """The version a writer read: the document's, or 0 for none."""
    return doc.version if doc is not None else 0


def version_past(version: int = 0) -> int:
    """A new document version: the clock's, and past `version` (the one its writer read),
    so it wins under ReplacingMergeTree and a head commit even when the writer of
    `version` runs a clock ahead of this host."""
    return max(time.time_ns(), version + 1)


class _Unset:
    """`build_document_row`'s `prior` when the caller named none."""


_UNSET = _Unset()


def carry_sticky(prior: DocumentRow | None, row: dict[str, Any]) -> dict[str, Any]:
    """`row` with every sticky column taken from `prior`, the row it replaces (the
    defaults for a new address)."""
    if prior is not None:
        row.update({c: getattr(prior, c) for c in STICKY_COLUMNS})
    return row


def build_document_row(
    existing: DocumentRow | None = None,
    /,
    *,
    prior: DocumentRow | None | _Unset = _UNSET,
    **fields: Any,
) -> DocumentInsertRow:
    """The one way to build a loom.documents row for insert.

    loom.documents is ReplacingMergeTree(version): a version row that omits a
    column resets it for every FINAL reader. The row starts from the schema
    defaults, then takes the columns of `existing` in `_CARRIED` (carry-forward; new text
    leaves the PER_REVISION_COLUMNS unset), then `fields`. A row built without `existing`
    is a text write over `prior`, the row it replaces (None for a new address), whose
    sticky columns it keeps. A row built from `existing` with other text and no spans of
    its own stores none (`hidden_json`, `hidden_checked`): they describe `existing`'s text.
    `content_sha256` is not settable: it is recomputed from the row's final title +
    content, the hash knowledge.add / upsert dedup on. A tombstone takes no permission
    list: one passed `access_json` is refused. A permission list is stored only in a
    mirror, where each reader's own access decides: a row that holds one in any other
    namespace, whose every reader would read it, is refused (422
    `access_list_not_in_mirror`) before either authority's store is written.
    """
    unknown = set(fields) - (set(DOCUMENT_COLUMNS) - {"content_sha256"})
    if unknown:
        raise ValueError(f"build_document_row: not settable: {sorted(unknown)}")
    row: dict[str, Any] = {
        "doc_id": str(uuid.uuid4()),
        "title": "",
        "tags": [],
        "metadata": "{}",
        "superseded_at": None,
        "ingested_at": datetime.now(UTC).replace(tzinfo=None),
        "blob_path": "",
        "blob_size": 0,
        "blob_content_type": "",
        "original_filename": "",
        "description": "",
        "blob_erased_at": None,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": "",
        "source_class": "",
        "revision": 0,
        "format": "",
        "artifact_sha256": "",
        "parser": "",
        "coverage": "",
        "ingestion_id": "",
        "access_json": "",
        "auto_anchors_off": 0,
        "hidden_checked": 0,
        "hidden_json": "",
        "hidden_visible": [],
        "hidden_visible_by": "",
        "hidden_visible_at": None,
        "hidden_reviewed": [],
        "check_off": 0,
        "protected_by": "",
        "protected_at": None,
        "protected_channel": "",
        "change_note": "",
        "published_by": "",
        "author_kind": "",
        "evidence_class": "",
        **label_scope.head_defaults(),
        "unfurl_json": "",
    }
    if existing is not None:
        row.update({c: getattr(existing, c) for c in _CARRIED})
        if fields.get("content", existing.content) != existing.content:
            row.update({c: "" for c in PER_REVISION_COLUMNS})
    elif isinstance(prior, _Unset):
        raise TypeError("a text write names the row it replaces; prior=None for a new address")
    else:
        carry_sticky(prior, row)
    row.update(fields)
    # Hidden-text spans belong to the text they were cut over: other text drops them.
    if existing is not None and row["content"] != existing.content and "hidden_json" not in fields:
        row["hidden_json"], row["hidden_checked"] = "", 0
    if row["superseded_at"] is not None and row["access_json"]:
        raise ValueError("build_document_row: a tombstone carries no permission list")
    missing = [c for c in _REQUIRED_DOCUMENT_COLUMNS if c not in row]
    if missing:
        raise ValueError(f"build_document_row: missing {missing}")
    if row["access_json"] and not is_mirror_name(row["namespace"]):
        raise ValidationError(
            f"a document with an access list is stored only in a mirror; {row['namespace']!r} "
            "is an ordinary namespace, whose every reader would read it",
            reason="access_list_not_in_mirror",
        )
    row["content_sha256"] = sha256_document_text(f"{row['title']}\n{row['content']}")
    # The request's audit rows name a labelled document it writes only to its readers.
    audit_label.note(row)
    return cast(DocumentInsertRow, {c: row[c] for c in DOCUMENT_COLUMNS})


async def insert_one(
    row: DocumentInsertRow,
    *,
    admission: DocumentAdmission,
    over: int,
    retire_older: bool = False,
    built_from: str = "",
    chunked: bool = False,
    ch: _CHClient | None = None,
) -> None:
    """Insert one document row, written over the source's version `over` (0: none),
    the one its writer read. `admission`: the read of the required regression suites
    that names the row's text (`insert_many`). `built_from`: the `doc_id` of the live
    document the row carries columns from (its original, its author), refused once an
    erasure removed it.
    `chunked`: the write inserted the source's chunks at the row's version, which its
    head serves from now on under the Postgres authority (`pg_serving`).

    async_insert=0 so the row is visible to the next FINAL read — callers
    depend on the search-visibility contract. Under the Postgres authority the row
    is first committed as the source's head (`pg_documents.HeadMoved` when the head
    is no longer `over`), then published here. `retire_older`: the source's chunk
    versions older than this row's are retired too, after a new version's row and
    before a tombstone's (`publish`).
    """
    await insert_many(
        [row],
        admission=admission,
        over={row["source_uri"]: over},
        retire_older={row["source_uri"]} if retire_older else frozenset(),
        built_from=[built_from] if built_from else [],
        chunked=chunked,
        ch=ch,
    )


async def insert_many(
    rows: list[DocumentInsertRow],
    *,
    admission: DocumentAdmission,
    over: Mapping[str, int],
    retire_older: Set[str] = frozenset(),
    built_from: Sequence[str] = (),
    chunked: bool = False,
    ch: _CHClient | None = None,
) -> int:
    """Bulk insert of one namespace's rows, each written over the version
    `over[source_uri]` its writer read — returns the number written. Empty → 0, no
    CH call. For the sources in `retire_older`, the chunk versions older than the
    row's are retired: after a new version's row, so the old text stops serving only
    when the new one is published, and before a tombstone's (`publish`). Under the
    Postgres authority the rows are committed as heads first, and a publication cut off
    here (the row or the retirement) is finished by the delivery worker. `built_from` and
    `chunked`: as `insert_one`'s, for every row.

    `admission`: what the required regression suites said of the texts the writer
    stores (`server.knowledge.app.document_gate`). A live row it does not name is
    refused (503) before anything is written, under either authority; a tombstone and
    a retired row store no text and need no name. The argument has no default, so no
    writer reaches the store unchecked. Rows a Postgres commit admitted are published
    by the delivery worker without a second admission.

    Inside a removal its store records (`governance_journal.removal` with
    `at_store_write`), the removal's governance record goes once the refusals above
    passed: under the ClickHouse authority right before the first write, under the
    Postgres authority in the heads' commit. A refused tombstone leaves no record."""
    from server.core import pg

    if not rows:
        return 0
    if tombstones := [r for r in rows if r["superseded_at"] is not None]:
        await _refuse_held(tombstones)
    if any(r["superseded_at"] is None and not admission.admits(r) for r in rows):
        raise BackendUnavailableError("the document was not checked against the regression suites")
    if not pg.enabled():
        # Right before the insert: a row an unfinished erasure may reach could land after
        # its documents step (`erasure_hold`). Under the Postgres authority the commit
        # reads it on its transaction. A removal's records go once this passed.
        for org, ns in dict.fromkeys((str(r["org"]), str(r["namespace"])) for r in rows):
            await erasure_hold.hold(org, ns, what=erasure_hold.DOCUMENT_WRITE, ch=ch)
        await governance_journal.record_pending()
        try:
            await publish(rows, ch=ch, retire_older=retire_older)
        except asyncio.CancelledError as e:  # its row may land: the writer keeps its chunks
            pg.mark_commit_in_flight(e)
            raise
        return len(rows)
    from server.knowledge.store import pg_documents

    targets = {
        r["source_uri"]: pg_documents.DOCUMENT_ROW
        | (pg_documents.RETIRE_OLDER if r["source_uri"] in retire_older else 0)
        for r in rows
    }
    deadline = await pg_documents.commit(
        rows,
        over=over,
        targets=targets,
        built_from=built_from,
        chunked={str(r["source_uri"]) for r in rows} if chunked else frozenset(),
    )
    try:
        return await _publish_committed(rows, deadline, retire_older, ch)
    except asyncio.CancelledError as e:  # committed: the worker publishes it
        pg.mark_commit_in_flight(e)
        raise


async def _refuse_held(rows: Sequence[DocumentInsertRow]) -> None:
    """No tombstone of a held document is written, by any path (fail closed): every
    deleting caller checks first and words its own refusal, and this answers one that a
    hold placed since, or a caller that never checked, would write. Each namespace of
    `rows` is checked against its own holds before anything is written."""
    by_ns: dict[tuple[str, str], list[DocumentInsertRow]] = {}
    for r in rows:
        by_ns.setdefault((str(r["org"]), str(r["namespace"])), []).append(r)
    for (org, ns), ns_rows in by_ns.items():
        await _refuse_held_in(org, ns, ns_rows)


async def _refuse_held_in(org: str, ns: str, rows: Sequence[DocumentInsertRow]) -> None:
    """`_refuse_held` over the tombstones of one namespace, under the holds of its target:
    a derived shadow has none of its own, and its target's cover it. A row is covered by
    the source names of its own tags or of the address's head in ClickHouse (under the
    Postgres authority the row's head may not be there yet), by its address, or by the
    repository its address names; in a mirror, by the source targets of its namespace's
    holds alone. It runs below authorization, so the refusal names no hold; it names the
    target, the namespace a caller addresses."""
    target = target_of(ns)
    uris = list(dict.fromkeys(str(r["source_uri"]) for r in rows))
    try:
        with sequential_reads():
            held = await holds_store.active_held_set(org, target)
            stored = await holds_store.source_tags_of(org, ns, uris) if held.has_sources() else {}
    except Exception as e:  # an unread hold state means every document is held
        raise HoldsUnreadableError(unreadable_message("delete")) from e
    hit = [
        uri
        for uri, r in {str(r["source_uri"]): r for r in rows}.items()
        if held.covers(source_names_of(r["tags"]) | stored.get(uri, (frozenset(), ""))[0], uri)
    ]
    if hit:
        raise LegalHoldError(
            PRESERVED["delete"],
            namespace=target,
            source_uri=hit[0],
            held=hit,
            held_count=len(hit),
        )


async def _publish_committed(
    rows: list[DocumentInsertRow],
    deadline: float,
    retire_older: Set[str],
    ch: _CHClient | None,
) -> int:
    """A commit's own publication under its lease, then its deliveries cleared; any
    failure answers PUBLICATION_PENDING (the worker publishes the rows)."""
    from server.core import pg_lease
    from server.knowledge.store import pg_documents

    try:
        # Under the commit's lease: past it the delivery worker publishes the rows, and an
        # erasure that removed the delivery waits out the lease, not this request.
        with pg_lease.leased(deadline):
            await publish(rows, ch=ch, retire_older=retire_older)
    except Exception as e:  # any failure: the write is committed, and the worker publishes it
        raise pg_lease.PublicationPending.after(OlderNotRetired.unwrap(e)) from e
    try:
        await pg_documents.complete_own(rows)
    except Exception as e:  # published: the delivery stays, and the worker finishes it
        raise pg_lease.PublicationPending.after(e) from e
    return len(rows)


async def drop_committed(org: str, namespace: str, source_uri: str, version: int) -> None:
    """Under the Postgres authority, take back a commit at `version`: its head, while it
    is still that version, and its delivery (a restore's purge undo), then wait out
    that delivery's lease, so no publisher of it lands the row after the caller deletes
    it from ClickHouse."""
    from server.core import pg

    if pg.enabled():
        from server.knowledge.store import pg_documents

        await pg.wait_out(await pg_documents.drop_version(org, namespace, source_uri, version))


async def publication_may_land(org: str, namespace: str, source_uri: str) -> bool:
    """Under the Postgres authority, whether a publication of the source may still land
    in ClickHouse (its row, and its retirement of older chunks): one owed, or one the
    worker finished whose replaced request may still be sending
    (`pg_documents.publication_may_land`)."""
    from server.core import pg

    if not pg.enabled():
        return False
    from server.knowledge.store import pg_documents

    return await pg_documents.publication_may_land(org, namespace, source_uri)


def check_storable(rows: Sequence[Mapping[str, Any]]) -> None:
    """Under the Postgres authority, refuse (422 VALIDATION_FAILED) a row whose key
    columns (its source URI, its user id) hold text Postgres cannot store, before its
    writer writes anything for it; the commit would refuse it after its chunks. Other
    text is kept exactly (`pg_documents.encode_row`)."""
    from server.core import pg

    if pg.enabled():
        from server.knowledge.store import pg_documents

        for r in rows:
            pg_documents.refuse_unstorable_keys(r)


def _versions(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Each row's version by its source: a batch holds one row per source."""
    return {str(r["source_uri"]): int(r["version"]) for r in rows}


class OlderNotRetired(BackendUnavailableError):
    """503 — the document rows are in loom.documents, and a retirement of chunks at
    their sources did not finish. Of the sources' older versions: the new version is
    published, and the old one serves beside it until the retirement runs again (a
    repeat of the write, or the delivery worker under the Postgres authority). Or of
    the write's own, which it retires where it finds a newer tombstone once its row is
    in. `cause` is the error."""

    def __init__(self, cause: Exception) -> None:
        super().__init__(
            "the document is written; a retirement of chunks at its source did not finish"
        )
        self.cause = cause

    @staticmethod
    def unwrap(e: Exception) -> Exception:
        """`e`, or for a retirement that failed with the row in, the retirement's own
        error (its cause chain kept)."""
        return e.cause if isinstance(e, OlderNotRetired) else e


async def publish(
    rows: Sequence[Mapping[str, Any]],
    *,
    retire_older: Set[str] = frozenset(),
    ch: _CHClient | None = None,
) -> None:
    """The rows into loom.documents, visible to the next FINAL read, and for the sources
    in `retire_older` their chunk versions older than the row's retired: a writer's own
    rows, or a committed delivery the Postgres authority's worker publishes again
    (ReplacingMergeTree(version): a second copy of a version collapses into the first,
    and a retirement repeated retires nothing more).

    A new version's older chunks are retired once its row is in, so the old text serves
    until the new one does. A tombstone's are retired before its row: once a delete is
    visible, a restore (which reads it under the source's claim) finds its chunks
    already retired and brings them back, and no retirement lands after it."""
    from server.knowledge.store import chunks as chunks_repo

    ch = ch or _default_client()
    retiring = [r for r in rows if r["source_uri"] in retire_older]
    deletes = [r for r in retiring if r.get("superseded_at") is not None]
    versions = [r for r in retiring if r.get("superseded_at") is None]
    if deletes:
        await chunks_repo.mark_docs_superseded(
            str(deletes[0]["org"]),
            str(deletes[0]["namespace"]),
            _versions(deletes),
            # A batch's rows come from one write: a tombstone retires them as of its delete.
            when=deletes[0]["superseded_at"],
            ch=ch,
        )
    await ch.insert(
        "loom.documents",
        [dict(r) for r in rows],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )
    if not versions:
        return
    try:
        await chunks_repo.mark_docs_superseded(
            str(versions[0]["org"]),
            str(versions[0]["namespace"]),
            _versions(versions),
            ch=ch,
        )
    except Exception as e:  # any failure: the rows are in, and the caller must know
        raise OlderNotRetired(e) from e


async def agent_opens(
    org: str,
    namespace: str,
    *,
    days: int,
    skip_consumers: Sequence[str],
    source_uris: list[str],
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Per document, the successful `knowledge.get` calls in the last `days`
    (the `agent_events` rows whose `args['source_uri']` names it): count,
    distinct agents, last read. Rows from `skip_consumers` and bench traffic are
    left out, and so is a call that continues a cut reply (its `reply_offset`
    recorded past 0: `knowledge.get` continues by no other position), a later page
    of a read already counted, and a read whose address an erasure rewrote, so a document
    stored at the marker itself is not counted; `source_uris` (when not empty) narrows to
    those documents. A primary-key range on (org, namespace) and the window."""
    ch = ch or _default_client()
    scope = {"org": org, "ns": namespace, "days": days}
    # A call filed here through a row the caller may not read counts only for a caller that
    # row is served to (`event_reads.served_labels`).
    labels = await served_labels(
        org,
        "org = {org:String} AND namespace = {ns:String}"
        " AND ts >= now64(3) - toIntervalDay({days:UInt8}) AND operation = 'knowledge.get'",
        scope,
        ch=ch,
    )
    return await ch.query_all(
        """
        SELECT args['source_uri'] AS source_uri, count() AS reads,
               uniqExact(agent) AS agents, max(ts) AS last_read_at
        FROM {masked_events}
        WHERE org = {org:String} AND namespace = {ns:String}
          AND ts >= now64(3) - toIntervalDay({days:UInt8})
          AND operation = 'knowledge.get' AND success
          AND args['source_uri'] NOT IN ('', {erased:String}) AND args['reply_offset'] IN ('', '0')
          AND consumer NOT IN {skip:Array(String)} AND traffic_class != 'bench'
          AND (empty({uris:Array(String)}) OR has({uris:Array(String)}, args['source_uri']))
        GROUP BY source_uri
        ORDER BY reads DESC
        LIMIT 200
        """.replace("{masked_events}", MASKED_EVENTS),
        params={
            **scope,
            **labels,
            "skip": list(skip_consumers),
            "uris": source_uris,
            "erased": ERASED,
        },
    )


async def document_orgs(*, ch: _CHClient | None = None) -> list[str]:
    """Every org with a row in loom.documents, tombstones included: the LowCardinality
    org column only, no FINAL."""
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT org FROM loom.documents ORDER BY org LIMIT 100000", {}
    )
    return [str(r["org"]) for r in rows]


class ReconcileRow(TypedDict):
    """A document as the anchor reconcile pages it: no text, the text's size."""

    namespace: str
    source_uri: str
    version: int
    revision: int
    content_sha256: str
    tags: list[str]
    actor: str
    superseded_at: datetime | None
    auto_anchors_off: int
    hidden_json: str  # a parse input (`anchor_grammar.row_inputs`)
    content_bytes: int


_RECONCILE_COLUMNS = (
    "namespace, source_uri, version, revision, content_sha256, tags, actor, superseded_at,"
    " auto_anchors_off, hidden_json, content.size AS content_bytes"
)


async def reconcile_page(
    org: str,
    after: tuple[str, str] | None,
    *,
    batch: int,
    namespaces: Sequence[str] | None = None,
    ch: _CHClient | None = None,
) -> list[ReconcileRow]:
    """Up to `batch` of the org's documents (of `namespaces` only, when given),
    tombstones included, in (namespace, source_uri) order after `after`. `content.size`
    reads the text's size stream, never the text: under FINAL `length(content)` would
    read every document's text."""
    since = (
        f" AND {after_key_sql(('namespace', 'source_uri'), ('String', 'String'))}" if after else ""
    )
    if namespaces is not None:
        since += " AND namespace IN {nss:Array(String)}"
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_RECONCILE_COLUMNS} FROM loom.documents FINAL WHERE org = {{org:String}}{since}"
        " ORDER BY namespace, source_uri LIMIT {batch:UInt32}",
        {
            "org": org,
            "batch": int(batch),
            "nss": list(namespaces or ()),
            **after_key_params(after or ()),
        },
    )
    return [cast(ReconcileRow, r) for r in rows]


async def reconcile_rows(
    org: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[ReconcileRow]:
    """`reconcile_page`'s rows of the documents `keys`, tombstones included, in key order:
    the keys are bound a slice at a time (a probe's are wider than one form field)."""
    wanted = sorted(set(keys))
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT {_RECONCILE_COLUMNS} FROM loom.documents FINAL WHERE org = {{org:String}}"
        " AND (namespace, source_uri) IN {keys:Array(Tuple(String, String))}"
        " ORDER BY namespace, source_uri LIMIT {n:UInt32}",
        {"org": org, "keys": wanted, "n": len(wanted)},
        "keys",
    )
    return [cast(ReconcileRow, r) for r in rows]


async def written_since(
    org: str,
    version: int,
    *,
    limit: int,
    namespaces: Sequence[str] | None = None,
    ch: _CHClient | None = None,
) -> list[tuple[str, str, int]]:
    """(namespace, source_uri, version) of the org's rows written past `version`, oldest
    first, at most `limit`: candidate keys (no FINAL). With `namespaces`, only theirs: the
    read covers those namespaces' ranges of the sort key alone."""
    within = "" if namespaces is None else " AND namespace IN {nss:Array(String)}"
    rows = await (ch or _default_client()).query_all(
        f"SELECT namespace, source_uri, version FROM loom.documents WHERE org = {{org:String}}"
        f"{within} AND version > {{v:UInt64}} ORDER BY version LIMIT {{lim:UInt32}}",
        {"org": org, "v": int(version), "lim": int(limit), "nss": sorted(set(namespaces or ()))},
    )
    return [(str(r["namespace"]), str(r["source_uri"]), int(r["version"])) for r in rows]


class MiningHead(TypedDict):
    """What decision mining reads of a document's newest row (`mining_heads`)."""

    source_uri: str
    version: int
    revision: int  # the row's revision, which its turn map is keyed by
    tags: list[str]
    actor: str
    author_kind: str
    ingested_at: datetime
    gone: bool  # the newest row is a tombstone
    content_sha256: str  # the hash of its title and text, '' on a row stored without one
    # Whether its chunks are live; False when the read did not ask.
    searchable: bool
    # From its metadata, '' when absent.
    source_revision: str
    text_sha256: str
    source_item_type: str
    ingested_format: str
    source_kind: str
    source_created_at: str
    source_modified_at: str


_MINING_META = ", ".join(
    f"JSONExtractString(metadata, '{key}') AS {key}"
    for key in (
        "source_revision",
        "text_sha256",
        "source_item_type",
        "ingested_format",
        "source_kind",
        "source_created_at",
        "source_modified_at",
    )
)


async def mining_heads(
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    searchable: bool = False,
    ch: _CHClient | None = None,
) -> list[MiningHead]:
    """The newest row of each of `uris` in `namespace` that has one, tombstones included,
    with what decision mining reads of it; with `searchable`, whether its chunks are live
    (`has_live_chunks_sql`). Keyed reads of a form field's worth of addresses each."""
    live = (
        has_live_chunks_sql(
            "org = {org:String} AND namespace = {ns:String} AND source_uri IN {uris:Array(String)}",
            live_chunk_sql(namespace="ns"),
        )
        if searchable
        else "0"
    )
    rows = await query_all_sliced(
        ch or _default_client(),
        "SELECT source_uri, version, revision, tags, actor, "
        "toString(author_kind) AS author_kind, content_sha256, "
        f"ingested_at, superseded_at IS NOT NULL AS gone, {live} AS searchable, "
        f"{_MINING_META} FROM loom.documents FINAL WHERE org = {{org:String}} "
        "AND namespace = {ns:String} AND source_uri IN {uris:Array(String)}",
        {"org": org, "ns": namespace, "uris": sorted(set(uris))},
        "uris",
    )
    return [
        cast(
            MiningHead,
            {
                **r,
                "version": int(r["version"]),
                "revision": int(r["revision"]),
                "tags": [str(t) for t in r["tags"]],
                "gone": bool(r["gone"]),
                "content_sha256": hash_text(r["content_sha256"]),
                "searchable": bool(r["searchable"]),
            },
        )
        for r in rows
    ]

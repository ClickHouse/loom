"""A content namespace's reads by address on its shards
(docs/architecture/content-shards.md#get-list-and-grep): `get`, `outline`, `list_page`,
`grep` and `live`. Postgres mode only, and reached by no op until the content tier's cutover
routes `knowledge.get`, `knowledge.outline`, `knowledge.list` and `knowledge.grep` here;
ClickHouse-only and Loom Lite keep main's reads.

Each read resolves its namespaces and the caller's access scope once, then sends one
statement to each shard it reads (`store.shard_reads`), hedged as a search's are.
"""

from __future__ import annotations

import base64
import time
from collections.abc import AsyncGenerator, Awaitable, Collection, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, NamedTuple

from server.core import ch, ch_errors, content_directory, naming, pg
from server.core.content_directory import Entry, Resolution
from server.core.datetimes import utc_now
from server.core.label_scope import LabelScope
from server.core.naming import is_mirror_name
from server.core.read_envelope import LegCoverage
from server.core.tag_sql import list_tag_filter
from server.knowledge.app import access_scope, anchor_views, document_rules, hidden_reads
from server.knowledge.app.content_search import hedged
from server.knowledge.app.grep import GREP_DEADLINE_S, passage_lines
from server.knowledge.app.restore import RESTORE_WINDOW
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain import content_postings, content_seal, grep_match, segments
from server.knowledge.domain import shard_reads as domain
from server.knowledge.domain.access_groups import AccessScope, HeadTerms, MirroredCopy
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_seal import DocumentKey, SourceKey, doc_address
from server.knowledge.domain.date_range import date_range
from server.knowledge.domain.grep_match import DocText, Found, Mode
from server.knowledge.domain.hidden_text import ServedPassage
from server.knowledge.domain.segments import Segment
from server.knowledge.domain.shard_reads import Window
from server.knowledge.domain.sources import json_object
from server.knowledge.store import (
    documents,
    shard_heads,
    shard_holds,
    shard_parses,
    shard_tables,
    source_keys,
)
from server.knowledge.store import shard_reads as store
from server.knowledge.store.content_search import HeadCheck
from server.knowledge.store.document_parses import PageParses
from server.knowledge.store.shard_reads import ListFilter, Pick, ShardRows
from server.memory.domain.provenance import fenced_class
from server.observability.budget_shape import note_budget_shape
from server.settings import settings

if TYPE_CHECKING:
    from server.knowledge.app.list_living import StaleBound

# The hedging kinds of these reads' statements (`content_search.answer_times`).
GET_KIND: Final = "get"
LIST_KIND: Final = "list"
GREP_TERMS_KIND: Final = "grep_terms"
GREP_SIZES_KIND: Final = "grep_sizes"
GREP_KIND: Final = "grep"
# `knowledge.get`'s budget shape for a content namespace (`OP_SHAPE_BUDGETS_P99_MS`).
GET_SHAPE: Final = "content"


@dataclass(frozen=True)
class ContentDocument:
    """A document as a get serves it: its head's plain columns and its served text, the
    hidden passages it lists and how many it left out."""

    namespace: str
    source_uri: str
    title: str
    tags: tuple[str, ...]
    revision: int
    content_version: int
    content_sha256: str
    state: str  # live, or superseded or deleted for a history read
    source_link: str
    source_class: str
    author_kind: str
    actor: str
    user_id: str
    agent: str
    session_id: str
    ins_time: datetime
    text: str
    passages: tuple[ServedPassage, ...]
    omitted: int


@dataclass(frozen=True)
class ContentGet:
    document: ContentDocument | None
    coverage: list[LegCoverage]


@dataclass(frozen=True)
class ListedDocument:
    """A document as a list serves it: its newest head's plain columns, its version's chunk
    count, what a live document's parse record adds as main's list reads it
    (`document_reads.list_parses`: its frontmatter properties, None until its text is
    parsed, and its anchor and decision warning counts), when a deleted one's deleting head
    landed and, for a list of deleted documents, the fields its head seals that main's list
    of them reads (`_deleted_fields`)."""

    source_uri: str
    source_link: str
    title: str
    tags: tuple[str, ...]
    revision: int
    content_version: int
    chunk_count: int
    deleted: bool
    user_id: str
    agent: str
    source_class: str
    ins_time: datetime
    ingested_at: datetime
    dated_at: datetime
    deleted_at: datetime | None = None
    fields: Mapping[str, Any] = field(default_factory=dict)
    properties: dict[str, str] | None = None
    anchor_warnings: int = 0
    decision_warnings: int = 0


@dataclass(frozen=True)
class ListPlace:
    """Where a list newest first resumes: past the document at `source_uri` at `at`, its
    time in the list's order. A later place in the list is the greater, as
    `domain.merged` compares keys."""

    at: datetime
    source_uri: str

    def __lt__(self, other: ListPlace) -> bool:
        return (other.at, other.source_uri) < (self.at, self.source_uri)


@dataclass(frozen=True)
class ContentListing:
    """A list's page, and where the next one starts (None: the namespace's last head was
    read): past a document key in key order, past a `ListPlace` newest first, or past
    main's stale list keyset in the `stale_since` order. A page the caller's access, a
    property or a marked document with no listed head thinned is short with a next
    place."""

    documents: list[ListedDocument]
    after: bytes | ListPlace | StaleBound | None
    coverage: list[LegCoverage]


async def _scope(
    org: str,
    namespaces: Sequence[str],
    principals: frozenset[bytes],
    *,
    audience: Collection[str],
    strict: bool,
    fetched: Mapping[str, Sequence[str]] | None = None,
) -> tuple[Resolution, AccessScope]:
    """The namespaces the caller reads, with those the directory leaves out, and the
    request's access scope, which refuses a strict caller whose withhold state was not
    read (`access_scope.shard_scope`)."""
    resolution = await content_directory.resolve(org, namespaces)
    asked = {name: e.ns_id for name, e in resolution.placed.items()}
    scope = await access_scope.shard_scope(
        org, asked, principals, audience=audience, strict=strict, fetched=fetched
    )
    readable = {n: e for n, e in resolution.placed.items() if e.ns_id in scope.terms}
    return replace(resolution, placed=readable), scope


def _coverage(left_out: Collection[str]) -> list[LegCoverage]:
    left = content_directory.left_out_coverage(sorted(left_out))
    return [left] if left is not None else []


def _segment_row(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "chunk": row["chunk"],
        "chunk_count": row["chunk_count"],
        "window_start": row["window_start"],
        "window_end": row["window_end"],
        "enc": base64.b64decode(str(row["enc"])),
        "hidden": row["hidden"],
        "hidden_reason": row["hidden_reason"],
        "hidden_passage": row["hidden_passage"],
    }


def _key_ref(namespace: str, head: Mapping[str, Any]) -> source_keys.SourceKeyRef:
    return (namespace, head["source_id"], int(head["key_no"]))


async def _source_keys(
    org: str, refs: Collection[source_keys.SourceKeyRef]
) -> dict[source_keys.SourceKeyRef, SourceKey]:
    """The source keys `refs` name, in one Postgres statement."""
    if not refs:
        return {}
    async with pg.connection() as conn:
        return await source_keys.read_keys(conn, org, refs)


def _version_of(head: Mapping[str, Any]) -> tuple[bytes, int]:
    return bytes.fromhex(str(head["doc_key_hex"])), int(head["content_version"])


def _document_key(
    head: Mapping[str, Any],
    source: SourceKey | None,
    held: Mapping[tuple[bytes, int], DocumentKey],
) -> DocumentKey | None:
    """A version's document key: unwrapped under its source key, stored or kept by a legal
    hold, else the key a hold's `held_keys` row keeps (`held`); None when its head holds no
    key or neither opens it (erased)."""
    if not head["wrapped_key"]:
        return None
    if source is None:
        return held.get(_version_of(head))
    wrap_key, _ = content_seal.subkeys(source)
    return content_seal.unwrap(wrap_key, bytes.fromhex(str(head["wrapped_key"])))


async def _held_keys(
    entry: Entry, heads: Sequence[Mapping[str, Any]], keys: Mapping[Any, SourceKey]
) -> dict[tuple[bytes, int], DocumentKey]:
    """The document keys `held_keys` rows keep for each of `heads` of `entry` that holds a
    key whose source key was not read, by its shard: a version a document hold keeps."""
    missing: dict[int, set[tuple[bytes, int]]] = {}
    for h in heads:
        if h["wrapped_key"] and _key_ref(entry.namespace, h) not in keys:
            version = _version_of(h)
            missing.setdefault(entry.shard_of(version[0]), set()).add(version)
    found: dict[tuple[bytes, int], DocumentKey] = {}
    for shard_id, versions in missing.items():
        c = await content_directory.search_client(shard_id)
        found |= await shard_holds.held_document_keys(entry, c, versions)
    return found


def _opened(
    entry: Entry,
    head: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    document_key: DocumentKey | None,
) -> list[Segment] | None:
    """A version's segments, opened under its document key: None when it has none (erased),
    or its rows are not each of its chunks once from 0, so the version reads as missing."""
    found = [r for r in rows if r["chunk_count"]]
    if document_key is None or not found:
        return None
    doc_key = bytes.fromhex(str(head["doc_key_hex"]))
    opened = segments.opened(
        [_segment_row(r) for r in found],
        document_key,
        entry.org_id,
        entry.ns_id,
        doc_key,
        int(head["content_version"]),
    )
    return opened if segments.whole(opened, len(opened)) else None


async def _mirror_kept(
    entry: Entry, shard: int, row: Mapping[str, Any], plan: ReadPlan | None
) -> bool:
    """Whether a mirrored copy's stored list, its newest head's group as that head's source
    last read it, admits the plan's reader now (`access_scope.mirror_admitted`, as a read
    by address); none without a plan."""
    if plan is None:
        return False
    client = await content_directory.search_client(shard)
    group = bytes(row["newest_group"])
    with ch.namespaces_tag([entry.ns_id]):
        lists = await access_scope.group_lists(client, entry.org_id, entry.ns_id, [group])
    copy = {b"": MirroredCopy(group, str(row["newest_checked_at"]))}
    admitted = await access_scope.mirror_admitted(plan, entry.namespace, copy, lists, shown=False)
    return b"" in admitted


# -- knowledge.get ------------------------------------------------------------------------


@dataclass(frozen=True)
class _Served:
    """A document's served version as a get reads it: its head row, with the newest head's
    `visible` passages, and its opened segments; None for both when nothing is served."""

    head: Mapping[str, Any] | None
    segments: list[Segment] | None
    coverage: list[LegCoverage]


async def _served(
    org: str,
    namespace: str,
    source_uri: str,
    principals: frozenset[bytes],
    pick: Pick,
    *,
    include_hidden: bool,
    shared_only: bool,
    strict: bool,
    audience: Collection[str],
    labels: LabelScope | None,
    mirror: ReadPlan | None,
) -> _Served:
    """The version of the document at `source_uri` that `pick` names, as a caller of
    `principals` reads it, with access decided by its newest head: one statement on the
    document's shard (`store.get_sql`); its document key opens with its source key or, once
    that is gone, through `shard_holds.held_document_keys`. A mirrored copy is served only
    when the mirror leg's plan `mirror` admits it."""
    doc_key = doc_address(source_uri)
    resolution, scope = await _scope(
        org,
        [namespace],
        principals,
        audience=audience,
        strict=strict,
        fetched={namespace: [source_uri]},
    )
    if namespace not in resolution.placed:
        return _Served(None, None, _coverage(resolution.left_out))
    check = HeadCheck(labels, include_hidden, shared_only)

    async def statement(shard: int, held: Sequence[Entry]) -> ShardRows:
        [entry] = held
        sql, params = store.get_sql(entry.org_id, entry.ns_id, doc_key, scope, check, pick)
        return await hedged(
            shard,
            GET_KIND,
            lambda client, qid: store.run(client, sql, params, store.keyed(qid)),
            [e.ns_id for e in held],
        )

    read = await store.read_shards(
        org, resolution, statement, shards=lambda e: {e.shard_of(doc_key)}
    )
    coverage = _coverage(read.left_out)
    rows = read.all_rows()
    entry = read.entries.get(namespace)
    if entry is None or not rows:
        return _Served(None, None, coverage)
    head = rows[0]
    if is_mirror_name(namespace) and not await _mirror_kept(
        entry, entry.shard_of(doc_key), head, mirror
    ):
        return _Served(None, None, coverage)
    ref = _key_ref(namespace, head)
    keys = await _source_keys(org, {ref} if head["wrapped_key"] else set())
    held = await _held_keys(entry, [head], keys)
    opened = _opened(entry, head, rows, _document_key(head, keys.get(ref), held))
    if opened is None:
        return _Served(None, None, coverage)
    return _Served(head, opened, coverage)


async def get(
    org: str,
    namespace: str,
    source_uri: str,
    principals: frozenset[bytes],
    *,
    revision: int | None = None,
    known_as_of: datetime | None = None,
    include_superseded: bool = False,
    include_hidden: bool = False,
    shared_only: bool = False,
    strict: bool = False,
    audience: Collection[str] = (),
    labels: LabelScope | None = None,
    mirror: ReadPlan | None = None,
) -> ContentGet:
    """The document at `source_uri` of `namespace`, as a caller of `principals` reads it:
    the current version (a deleted one too, `include_superseded`), the newest of
    `revision`, or the one live at `known_as_of`, with access decided by its newest head.
    `include_hidden` is refused before any read unless a person asks over HTTP; a mirrored
    copy is served only when the mirror leg's plan `mirror` admits it (`_served`)."""
    if include_hidden:
        document_rules.require_person("include_hidden")
    note_budget_shape(GET_SHAPE)
    served = await _served(
        org,
        namespace,
        source_uri,
        principals,
        Pick(revision, known_as_of, include_superseded),
        include_hidden=include_hidden,
        shared_only=shared_only,
        strict=strict,
        audience=audience,
        labels=labels,
        mirror=mirror,
    )
    head, opened = served.head, served.segments
    if head is None or opened is None:
        return ContentGet(None, served.coverage)
    text = hidden_reads.counted(
        domain.served(opened, head["visible"], include_hidden=include_hidden),
        op="knowledge.get",
        include=include_hidden,
    )
    document = ContentDocument(
        namespace=namespace,
        source_uri=str(head["source_uri"]),
        title=str(head["title"]),
        tags=tuple(head["tags"] or ()),
        revision=int(head["revision"]),
        content_version=int(head["content_version"]),
        content_sha256=str(head["content_sha256"]),
        state=str(head["state"]),
        source_link=str(head["source_link"]),
        source_class=fenced_class(str(head["source_class"])),
        author_kind=str(head["author_kind"]),
        actor=str(head["actor"]),
        user_id=str(head["user_id"]),
        agent=str(head["agent"]),
        session_id=str(head["session_id"]),
        ins_time=head["ins_time"],
        text=text.text,
        passages=text.passages,
        omitted=text.omitted,
    )
    return ContentGet(document, served.coverage)


# -- knowledge.outline --------------------------------------------------------------------


@dataclass(frozen=True)
class ContentOutline:
    """A document's chunks as `knowledge.outline` reads them, in main's shape
    (`document_reads._outline_output` takes them): its title and class, the chunks it shows
    in order, each with its window's text, heading path, level and index and start, why the
    original hid each hidden one it shows, by chunk, and how many it left out."""

    title: str
    source_class: str
    chunks: list[Chunk]
    labels: dict[int, str]
    hidden_omitted: int


@dataclass(frozen=True)
class ContentOutlineRead:
    outline: ContentOutline | None
    coverage: list[LegCoverage]


async def outline(
    org: str,
    namespace: str,
    source_uri: str,
    principals: frozenset[bytes],
    *,
    include_hidden: bool = False,
    shared_only: bool = False,
    strict: bool = False,
    audience: Collection[str] = (),
    labels: LabelScope | None = None,
    mirror: ReadPlan | None = None,
) -> ContentOutlineRead:
    """The chunks of the current version of the document at `source_uri`, as a caller of
    `principals` reads it, read as a get reads the version (`_served`), its head check
    included: each chunk's window rebuilt from its segments (`segments.window_text`), with
    the heading path, level and index its segment holds, so main's outline groups them into
    the same sections (`chunking.outline`). A chunk the original hid is shown when the
    newest head shows its passage, as a search's head check serves it, or with
    `include_hidden`, which is refused before any read unless a person asks over HTTP; it
    is counted otherwise."""
    if include_hidden:
        document_rules.require_person("include_hidden")
    served = await _served(
        org,
        namespace,
        source_uri,
        principals,
        Pick(),
        include_hidden=include_hidden,
        shared_only=shared_only,
        strict=strict,
        audience=audience,
        labels=labels,
        mirror=mirror,
    )
    head, opened = served.head, served.segments
    if head is None or opened is None:
        return ContentOutlineRead(None, served.coverage)
    visible = set(head["visible"])
    shown = [
        (i, s)
        for i, s in enumerate(opened)
        if include_hidden or not s.hidden or s.hidden_passage in visible
    ]
    chunks = [
        Chunk(
            idx=s.chunk,
            text=segments.window_text(opened, i),
            section_path=s.path,
            section_depth=s.depth,
            section_idx=s.section_idx,
            char_start=s.window_start,
        )
        for i, s in shown
    ]
    reasons = {s.chunk: s.hidden_reason for _, s in shown if s.hidden_reason}
    found = ContentOutline(
        str(head["title"]),
        fenced_class(str(head["source_class"])),
        chunks,
        reasons,
        len(opened) - len(chunks),
    )
    return ContentOutlineRead(found, served.coverage)


async def live(org: str, namespace: str, uris: Sequence[str]) -> set[str]:
    """Which of `uris` have a live head in the namespace (`shard_heads.heads`), judged for
    no caller, as a plane outside knowledge asks whether its own documents are served: the
    learnings' check of a rule's `learning://` documents."""
    found = await shard_heads.heads(org, namespace, uris, columns=("deleted",))
    return {uri for uri, head in found.items() if not head.row["deleted"]}


# -- knowledge.list -----------------------------------------------------------------------


# The metadata values main's list of deleted documents reads with `JSONExtractString`.
DELETED_METADATA: Final = (
    "source_modified_at",
    "source_item_type",
    "ingested_format",
    "source_kind",
    "source_created_at",
)


def _deleted_fields(sealed: Mapping[str, Any]) -> dict[str, Any]:
    """A deleted head's fields main's list of deleted documents reads, from its sealed row:
    its own and its metadata's text values (`DELETED_METADATA`, '' for none)."""
    out: dict[str, Any] = {
        "description": str(sealed.get("description") or ""),
        "doc_id": str(sealed.get("doc_id") or ""),
        "blob_size": int(sealed.get("blob_size") or 0),
        "blob_content_type": str(sealed.get("blob_content_type") or ""),
        "has_blob": bool(sealed.get("blob_path")),
        "original_filename": str(sealed.get("original_filename") or ""),
    }
    meta = json_object(str(sealed.get("metadata") or ""))
    for key in DELETED_METADATA:
        value = meta.get(key)
        out[key] = value if isinstance(value, str) else ""
    return out


def _listed(
    row: Mapping[str, Any], parsed: PageParses, fields: Mapping[str, Any] | None = None
) -> ListedDocument:
    deleted = row["state"] != "live"
    key = (str(row["namespace"]), str(row["source_uri"]))
    return ListedDocument(
        source_uri=str(row["source_uri"]),
        source_link=str(row["source_link"]),
        title=str(row["title"]),
        tags=tuple(row["tags"] or ()),
        revision=int(row["revision"]),
        content_version=int(row["content_version"]),
        chunk_count=int(row["chunk_count"] or 0),
        deleted=deleted,
        user_id=str(row["user_id"]),
        agent=str(row["agent"]),
        source_class=fenced_class(str(row["source_class"])),
        ins_time=row["ins_time"],
        ingested_at=row["ingested_at"],
        dated_at=row["dated_at"],
        deleted_at=row["deleted_at"] if deleted else None,
        fields=fields or {},
        properties=parsed.properties.get(key),
        anchor_warnings=parsed.anchor_warnings.get(key, 0),
        decision_warnings=parsed.decision_warnings.get(key, 0),
    )


async def _parsed(org: str, rows: Sequence[Mapping[str, Any]]) -> PageParses:
    """What the parse records of the live documents of `rows` add to them, as main's list
    reads it (`document_reads.list_parses`): the properties of a record current for the
    document's text and the warning counts of its live record, of the warnings its outline
    serves the caller (`anchor_views.warning_counts`)."""
    heads = {
        (str(r["namespace"]), str(r["source_uri"])): (
            str(r["content_sha256"]),
            int(r["content_version"]),
        )
        for r in rows
        if r["state"] == "live"
    }
    parsed = await shard_parses.page_parses(org, heads, warnings=True)
    return await anchor_views.warning_counts(org, parsed)


def _window(
    rows: Sequence[dict[str, Any]], window: int, *, limit: int
) -> Window[bytes, dict[str, Any]]:
    """A shard's list window: its passing rows within `limit`, its last key read, and
    whether it read all `window` heads it could."""
    last = next((r for r in rows if r["last"]), None)
    return Window(
        [r for r in rows if r["passed"] and int(r["rank"]) <= limit],
        bytes.fromhex(str(last["doc_key_hex"])) if last is not None else None,
        last is not None and int(last["scanned"]) >= window,
    )


def _doc_key(row: Mapping[str, Any]) -> bytes:
    return bytes.fromhex(str(row["doc_key_hex"]))


def _place(row: Mapping[str, Any]) -> ListPlace:
    return ListPlace(row["listed_at"], str(row["source_uri"]))


def _newest_window(
    rows: Sequence[dict[str, Any]], window: int
) -> Window[ListPlace, dict[str, Any]]:
    """A shard's window newest first: its listed rows, the place of the window's last row,
    which every row carries, and whether it read all `window` rows it could."""
    if not rows:
        return Window([], None, False)
    edge = rows[0]
    listed = sorted((r for r in rows if r["listed"]), key=_place)
    last = ListPlace(edge["edge_at"], str(edge["edge_uri"]))
    return Window(listed, last, int(edge["scanned"]) >= window)


# The orders a content list serves. A list of deleted documents is newest deletion first.
LIST_ORDERS: Final = ("key", "ingested", "recent", "stale_since")
# The windows a list reads at most to fill a page that `property_equals` or a labelled
# move's tombstone thinned; past them it answers short, with a next place.
PROPERTY_WINDOWS: Final = 8  # not a setting: bounds one call's reads


async def _kept(
    org: str,
    namespace: str,
    rows: list[dict[str, Any]],
    property_equals: Mapping[str, str] | None,
) -> list[dict[str, Any]]:
    """Those of a round's `rows` its list keeps: not a labelled move's tombstone
    (`_moved_tombstones`), and with `property_equals`, holding every pair."""
    if moved := await _moved_tombstones(org, namespace, rows):
        rows = [r for r in rows if str(r["source_uri"]) not in moved]
    if not property_equals:
        return rows
    return await _with_properties(org, namespace, rows, property_equals)


async def _with_properties(
    org: str, namespace: str, rows: Sequence[dict[str, Any]], pairs: Mapping[str, str]
) -> list[dict[str, Any]]:
    """Those of `rows`, live heads of `namespace`, whose current parse record holds every
    pair of `pairs` exactly (a key it lacks never matching), as `property_equals` keeps
    them: records are sealed on a shard, so they are read for these documents in one read
    and judged here (`shard_parses.records_of`)."""
    live = [r for r in rows if r["state"] == "live"]
    if not live:
        return []
    found = await shard_parses.records_of(
        org, namespace, [_doc_key(r) for r in live], ("properties_enc",)
    )
    held = {
        uri
        for uri, record in found.items()
        if all((record.row["properties"] or {}).get(k) == v for k, v in pairs.items())
    }
    return [r for r in live if r["source_uri"] in held]


# One read of a list's windows, one statement a shard: the read, its rows in the list's
# order up to the cut, and the cut (`domain.merged`).
type _Round = tuple[store.Read, list[dict[str, Any]], bytes | ListPlace | StaleBound | None]


async def _key_round(
    org: str,
    resolution: Resolution,
    scope: AccessScope,
    check: HeadCheck,
    keep: ListFilter,
    *,
    after: bytes | None,
    size: int,
) -> _Round:
    """A list's windows in key order past the document key `after`, each shard passing up
    to `size` heads of `knowledge_content_list_scan_heads` it reads."""
    window = settings.knowledge_content_list_scan_heads

    async def statement(shard: int, held: Sequence[Entry]) -> ShardRows:
        [entry] = held
        sql, params = store.list_sql(
            entry.org_id,
            [entry.ns_id],
            scope,
            check,
            keep,
            after=(entry.ns_id, after) if after is not None else None,
            limit=size,
            window=window,
            owned=content_directory.owned_keys(held, shard),
        )
        return await _listed_on(shard, held, sql, params, store.keyed(in_order=True))

    read = await store.read_shards(org, resolution, statement)
    windows = [_window(rows, window, limit=size) for rows in read.answers.values()]
    rows, cut = domain.merged(windows, _doc_key)
    return read, rows, cut


async def _newest_round(
    org: str,
    resolution: Resolution,
    scope: AccessScope,
    check: HeadCheck,
    keep: ListFilter,
    *,
    order: str,
    after: ListPlace | None,
    size: int,
    sealed: bool,
) -> _Round:
    """A list's windows newest first by `order`'s time past `after`, each shard passing up
    to `size` of the documents its window of `knowledge_content_list_scan_heads` head rows
    names (`store.list_ordered_sql`), with their sealed rows when `sealed`."""
    window = settings.knowledge_content_list_scan_heads

    async def statement(shard: int, held: Sequence[Entry]) -> ShardRows:
        [entry] = held
        sql, params = store.list_ordered_sql(
            entry.org_id,
            [entry.ns_id],
            scope,
            check,
            keep,
            order=order,
            after=(after.at, after.source_uri) if after is not None else None,
            limit=size,
            window=window,
            owned=content_directory.owned_keys(held, shard),
            sealed=sealed,
        )
        return await _listed_on(shard, held, sql, params, store.keyed())

    read = await store.read_shards(org, resolution, statement)
    windows = [_newest_window(rows, window) for rows in read.answers.values()]
    rows, cut = domain.merged(windows, _place)
    return read, rows, cut


def _stale_bound(row: Mapping[str, Any]) -> StaleBound:
    """A stale list row's place: main's keyset (`list_living.StaleBound`)."""
    return (bool(row["sorts_last"]), row["since"], str(row["namespace"]), str(row["source_uri"]))


async def _stale_round(
    org: str,
    resolution: Resolution,
    scope: AccessScope,
    check: HeadCheck,
    keep: ListFilter,
    *,
    after: StaleBound | None,
    size: int,
    cause: str,
    places: store.StalePlaces,
    shadow: tuple[str, LabelScope] | None,
) -> _Round:
    """A stale list's places past `after`, the oldest open mark first, each shard sending up
    to `size` (`store.list_stale_sql`). The statement's rows come in no order, so each
    shard's are sorted here before its last place is taken."""

    async def statement(shard: int, held: Sequence[Entry]) -> ShardRows:
        [entry] = held
        sql, params = store.list_stale_sql(
            entry.org_id,
            [entry.ns_id],
            scope,
            check,
            keep,
            after=after,
            limit=size,
            cause=cause,
            places=places,
            shadow=shadow,
            owned=content_directory.owned_keys(held, shard),
        )
        return await _listed_on(shard, held, sql, params, store.keyed())

    read = await store.read_shards(org, resolution, statement)
    windows = []
    for shard in read.answers:
        rows = sorted(read.rows(shard), key=_stale_bound)
        last = _stale_bound(rows[-1]) if rows else None
        windows.append(Window(rows, last, len(rows) >= size))
    rows, cut = domain.merged(windows, _stale_bound)
    return read, rows, cut


def _stale_places(
    terms: HeadTerms, keep: ListFilter, *, properties: bool, labels: LabelScope | None
) -> store.StalePlaces:
    """Which marked documents take a stale list's places, as main's page decides
    (`list_living.Selection.documents_term`, `document_marks.stale_page`): only listed ones
    under a filter of the documents or the namespace's withhold `terms`; otherwise, under
    the plain label condition, a marked address with no document too."""
    if keep.narrows or properties or terms != HeadTerms():
        return store.StalePlaces.LISTED
    if labels is None or labels.plain:
        return store.StalePlaces.UNFOUND
    return store.StalePlaces.FOUND


async def _moved_tombstones(
    org: str, namespace: str, rows: Sequence[Mapping[str, Any]]
) -> set[str]:
    """The addresses of `rows` whose deleted head is the tombstone a labelled write left
    when it moved the document into the namespace's derived shadow: the shadow's newest
    head there is live, or deleted at the same version or past it. Main's lists leave such
    a tombstone out for every caller (`documents.judged_and`, `outranked_and`). None where
    the namespace may hold no such tombstone (`documents.judges_deleted_heads`)."""
    deleted = {
        str(r["source_uri"]): int(r["content_version"]) for r in rows if r["state"] == "deleted"
    }
    if not deleted or not await documents.judges_deleted_heads(org, namespace):
        return set()
    moved = await shard_heads.heads(
        org, naming.shadow_of(namespace), sorted(deleted), columns=("version", "deleted")
    )
    return {
        uri
        for uri, head in moved.items()
        if not head.row["deleted"] or head.row["version"] >= deleted[uri]
    }


def _listed_on(
    shard: int, held: Sequence[Entry], sql: str, params: Mapping[str, Any], sent: dict[str, Any]
) -> Awaitable[ShardRows]:
    """A list's statement on `shard`, hedged, with the read settings `sent`."""

    def run(client: ch.ContentShardClient, qid: str) -> Awaitable[ShardRows]:
        return store.run(client, sql, params, {**sent, "query_id": qid})

    return hedged(shard, LIST_KIND, run, [e.ns_id for e in held])


async def list_page(
    org: str,
    namespace: str,
    principals: frozenset[bytes],
    *,
    limit: int = 50,
    after: bytes | ListPlace | StaleBound | None = None,
    prefixes: Sequence[str] = (),
    tags: Sequence[str] = (),
    tags_every: bool = False,
    tags_none: Sequence[str] = (),
    since: datetime | None = None,
    until: datetime | None = None,
    order: str = "key",
    property_equals: Mapping[str, str] | None = None,
    protected: Sequence[str] | None = None,
    deleted_only: bool = False,
    include_superseded: bool = False,
    shared_only: bool = False,
    strict: bool = False,
    audience: Collection[str] = (),
    labels: LabelScope | None = None,
    cause: str = "",
) -> ContentListing:
    """A page of `namespace`'s documents as a caller of `principals` reads them, filtered as
    main's list filters them, in one of `LIST_ORDERS`
    (docs/architecture/content-shards.md#filters-and-orders); `cause` is the `stale_since`
    order's filter of the open marks. `until` before `since` raises `DateRangeEmptyError`,
    another order ValueError, as does a derived shadow's `stale_since` list without
    `labels`, the request's label scope, which judges the shadow's open marks."""
    if order not in LIST_ORDERS:
        raise ValueError(f"a content list serves no {order!r} order")
    if order == "stale_since" and labels is None and naming.is_shadow(namespace):
        raise ValueError("a derived shadow's stale list reads under the request's label scope")
    dated = date_range(since, until)  # refuses an `until` before `since`
    if deleted_only:
        keep = ListFilter(prefixes=tuple(prefixes), deleted_since=utc_now() - RESTORE_WINDOW)
        order = "deleted"
    else:
        keep = ListFilter(
            deleted=include_superseded,
            prefixes=tuple(prefixes),
            tags=list_tag_filter(tags, every=tags_every),
            tags_none=tuple(tags_none),
            dated=dated,
            protected=tuple(protected) if protected is not None else None,
        )
    resolution, scope = await _scope(org, [namespace], principals, audience=audience, strict=strict)
    if namespace not in resolution.placed:
        return ContentListing([], None, _coverage(resolution.left_out))
    check = HeadCheck(labels, False, shared_only)
    # A property is judged here, so each shard passes every head its window reads.
    size = settings.knowledge_content_list_scan_heads if property_equals else limit
    stale = order == "stale_since"
    # A stale page reads one place past the page, which says whether a cursor follows, as
    # main's does.
    wanted = limit + 1 if stale else limit
    places = None
    if stale:
        terms = scope.terms[resolution.placed[namespace].ns_id]
        places = _stale_places(terms, keep, properties=bool(property_equals), labels=labels)
    shadow = (namespace, labels) if labels is not None and naming.is_shadow(namespace) else None

    async def read_round(place: bytes | ListPlace | StaleBound | None) -> _Round:
        if places is not None:
            return await _stale_round(
                org,
                resolution,
                scope,
                check,
                keep,
                after=place if isinstance(place, tuple) else None,
                size=max(size, wanted),
                cause=cause,
                places=places,
                shadow=shadow,
            )
        if order == "key":
            key = place if isinstance(place, bytes) else None
            return await _key_round(org, resolution, scope, check, keep, after=key, size=size)
        at = place if isinstance(place, ListPlace) else None
        return await _newest_round(
            org,
            resolution,
            scope,
            check,
            keep,
            order=order,
            after=at,
            size=size,
            sealed=deleted_only,
        )

    read, rows, cut = await read_round(after)
    coverage = _coverage(read.left_out)
    if namespace not in read.entries:
        return ContentListing([], None, coverage)
    entry = read.entries[namespace]
    page = await _kept(org, namespace, rows, property_equals)
    thinned = bool(property_equals) or len(page) < len(rows)
    windows = 1
    while thinned and len(page) < wanted and cut is not None and windows < PROPERTY_WINDOWS:
        read, rows, further = await read_round(cut)
        if namespace not in read.entries:
            break
        page += await _kept(org, namespace, rows, property_equals)
        cut, windows = further, windows + 1
    page, cut = _page_end(page, cut, limit=limit, order=order)
    parsed = await _parsed(org, page)
    if not deleted_only:
        return ContentListing([_listed(r, parsed) for r in page], cut, coverage)
    opened = await _sealed_rows(org, entry, page)
    return ContentListing(
        [_listed(r, parsed, _deleted_fields(opened.get(str(r["doc_key_hex"]), {}))) for r in page],
        cut,
        coverage,
    )


def _page_end(
    rows: list[dict[str, Any]],
    cut: bytes | ListPlace | StaleBound | None,
    *,
    limit: int,
    order: str,
) -> tuple[list[dict[str, Any]], bytes | ListPlace | StaleBound | None]:
    """The page a list's `rows`, read up to `cut`, serve, and where the next page starts:
    past its last row when it is full. A marked document a stale list does not list keeps
    its place and serves no row."""
    if order == "stale_since":
        if len(rows) > limit:
            cut = _stale_bound(rows[limit - 1])
        return [r for r in rows[:limit] if r["listed"]], cut
    page = rows[:limit]
    if len(page) == limit:
        cut = _doc_key(page[-1]) if order == "key" else _place(page[-1])
    return page, cut


async def _sealed_rows(
    org: str, entry: Entry, rows: Sequence[Mapping[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Each of `rows`' sealed head row (`enc`), opened under its version's document key
    (`shard_tables.version_keys`), by its document key's hex; none for a head whose key
    neither its source nor a hold opens, or that seals nothing."""
    keys = await shard_tables.version_keys(org, {entry.ns_id: entry}, rows)
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        doc_key, version = _version_of(r)
        key = keys.get((entry.ns_id, doc_key, version))
        if key is None or not r["enc"]:
            continue
        at = content_seal.place("heads", "enc", entry.org_id, entry.ns_id, doc_key, version)
        out[str(r["doc_key_hex"])] = dict(content_seal.unseal(str(r["enc"]), key, at))
    return out


# -- knowledge.grep -----------------------------------------------------------------------

# A place's line past every line of its document: the next page starts after it.
PAST: Final = -1

# A document's place in grep's key order: its namespace's id and its document key.
_Key = tuple[int, bytes]


@dataclass(frozen=True)
class GrepPlace:
    """Where a grep resumes, in key order: the document `doc_key` of the namespace `ns_id`,
    after its line `line` (0: from its first line; `PAST`: from the document after it). It
    names the namespace by id, so a grep resumes there though the namespace is not read
    now."""

    ns_id: int
    doc_key: bytes
    line: int


@dataclass(frozen=True)
class ContentGrep:
    """A grep's matching lines in key order, at most its limit, where the next page starts
    (None: no document is left), and how many documents it scanned."""

    lines: list[Found]
    after: GrepPlace | None
    scanned: int
    coverage: list[LegCoverage]


@dataclass
class _Grep:
    """A grep's request: its namespaces, access scope and head check, its deadline, the
    namespaces its reads left out so far, and `first`, which `grep` alone clears once it
    has scanned the first page."""

    org: str
    resolution: Resolution
    scope: AccessScope
    check: HeadCheck
    deadline: float
    left_out: set[str]
    first: bool = True

    def seconds(self) -> float | None:
        """A page statement's time limit: none on the first page, which a call reads
        whatever the clock says so it moves past its cursor; then the time left."""
        return None if self.first else self.deadline - time.monotonic()


class _Doc(NamedTuple):
    """A document a grep page read: its namespace's row, its key and its rows, one a
    segment, each beside its head's columns."""

    entry: Entry
    doc_key: bytes
    rows: list[dict[str, Any]]

    @property
    def key(self) -> _Key:
        return (self.entry.ns_id, self.doc_key)

    @property
    def head(self) -> dict[str, Any]:
        return self.rows[0]

    @property
    def uri(self) -> str:
        return str(self.rows[0]["source_uri"])


class _Candidate(NamedTuple):
    """A document grep's narrowing found: its namespace's id and its posting key."""

    ns_id: int
    key8: int


def _posting_shard(e: Entry, key8: int) -> int:
    """The shard of `e` holding the documents whose posting key is `key8`."""
    return e.shard_of(content_postings.full_keys(key8)[0])


# A page of a grep: its passing documents in key order, and the key the page after it starts
# past (None: the last page).
_Page = tuple[list[_Doc], _Key | None]


async def _in_time[T](read: Awaitable[T]) -> T | None:
    """`read`'s answer, or None when one of its statements ran past its time limit."""
    try:
        return await read
    except Exception as e:  # narrowed to a statement's time limit, re-raised otherwise
        if not ch_errors.timed_out(e):
            raise
        return None


async def _narrow(
    g: _Grep, branches: Sequence[frozenset[int]], start: tuple[int, int] | None, inclusive: bool
) -> tuple[list[_Candidate], tuple[int, int] | None]:
    """One narrowing statement a shard, by the time left: the documents from `start` whose
    postings hold a branch's terms, in key order up to the least last key of a shard that
    found `knowledge_content_grep_candidates` of them, and that cut (None: none did)."""
    limit = settings.knowledge_content_grep_candidates
    seconds = g.deadline - time.monotonic()

    async def statement(shard: int, held: Sequence[Entry]) -> ShardRows:
        sql, params = store.grep_terms_sql(
            held[0].org_id,
            [e.ns_id for e in held],
            g.scope,
            branches,
            start=start,
            inclusive=inclusive,
            limit=limit,
            owned=content_directory.owned_keys(held, shard),
        )
        return await hedged(
            shard,
            GREP_TERMS_KIND,
            lambda client, qid: store.run(client, sql, params, store.keyed(qid, seconds=seconds)),
            [e.ns_id for e in held],
        )

    read = await store.read_shards(g.org, g.resolution, statement)
    g.left_out |= set(read.left_out)
    windows = []
    for shard, answered in read.answers.items():
        # A window is full by every row its LIMIT counted, a namespace's not read among them.
        keys = sorted({(int(r["ns_id"]), int(r["doc_key8"])) for r in answered})
        kept = {(int(r["ns_id"]), int(r["doc_key8"])) for r in read.rows(shard)}
        found = [_Candidate(ns, key8) for ns, key8 in keys if (ns, key8) in kept]
        windows.append(Window(found, keys[-1] if keys else None, len(answered) >= limit))
    return domain.merged(windows, lambda c: c)


def _row_key(row: Mapping[str, Any]) -> _Key:
    return (int(row["ns_id"]), bytes.fromhex(str(row["doc_key_hex"])))


class _Sized(NamedTuple):
    """A passing document a page's sizes statement found: its key and its text's size."""

    key: _Key
    size: int


async def _sizes(
    g: _Grep, start: _Key | None, inclusive: bool, candidates: Sequence[_Candidate]
) -> tuple[list[_Sized], _Key | None]:
    """One sizes statement a shard: of the shards holding `candidates`, their documents;
    with none, the next `knowledge_content_grep_page_documents` documents from `start` on
    every shard. The passing documents in key order up to the least last key of a full
    window, and that cut (None: each shard's were read)."""
    window = settings.knowledge_content_grep_page_documents
    seconds = g.seconds()
    # Routed by the entry the read passes: a retry after a move reads the new shards.
    wanted: dict[int, list[int]] = {}
    for c in candidates:
        wanted.setdefault(c.ns_id, []).append(c.key8)

    async def statement(shard: int, held: Sequence[Entry]) -> ShardRows:
        sql, params = store.grep_sizes_sql(
            held[0].org_id,
            [e.ns_id for e in held],
            g.scope,
            g.check,
            docs=[
                (e.ns_id, k)
                for e in held
                for k in wanted.get(e.ns_id, ())
                if _posting_shard(e, k) == shard
            ],
            start=start,
            inclusive=inclusive,
            window=window,
        )
        return await hedged(
            shard,
            GREP_SIZES_KIND,
            lambda client, qid: store.run(
                client, sql, params, store.keyed(qid, in_order=True, seconds=seconds)
            ),
            [e.ns_id for e in held],
        )

    def shards(e: Entry) -> set[int]:
        return {_posting_shard(e, k) for k in wanted.get(e.ns_id, ())}

    read = await store.read_shards(
        g.org, g.resolution, statement, shards=shards if candidates else None
    )
    g.left_out |= set(read.left_out)
    windows: list[Window[_Key, _Sized]] = []
    for shard, answered in read.answers.items():
        # The window's end is the statement's, a namespace's not read among its rows.
        last = next((r for r in answered if r["last"]), None)
        full = not candidates and last is not None and int(last["read"]) >= window
        found = [_Sized(_row_key(r), int(r["size"])) for r in read.rows(shard) if r["passed"]]
        windows.append(Window(found, None if last is None else _row_key(last), full))
    return domain.merged(windows, lambda d: d.key)


async def _texts(g: _Grep, kept: Sequence[_Key]) -> list[_Doc]:
    """One text statement a shard holding a document of `kept`: the passing ones in key
    order, each with its rows."""
    if not kept:
        return []
    seconds = g.seconds()
    # Routed by the entry the read passes: a retry after a move reads the new shards.
    by_ns: dict[int, list[bytes]] = {}
    for ns, doc_key in kept:
        by_ns.setdefault(ns, []).append(doc_key)

    async def statement(shard: int, held: Sequence[Entry]) -> ShardRows:
        keys = [
            (e.ns_id, k) for e in held for k in by_ns.get(e.ns_id, ()) if e.shard_of(k) == shard
        ]
        sql, params = store.grep_sql(
            held[0].org_id, [e.ns_id for e in held], g.scope, g.check, keys
        )
        return await hedged(
            shard,
            GREP_KIND,
            lambda client, qid: store.run(client, sql, params, store.keyed(qid, seconds=seconds)),
            [e.ns_id for e in held],
        )

    def shards(e: Entry) -> set[int]:
        return {e.shard_of(k) for k in by_ns.get(e.ns_id, ())}

    read = await store.read_shards(g.org, g.resolution, statement, shards=shards)
    g.left_out |= set(read.left_out)
    by_id = {e.ns_id: e for e in read.entries.values()}
    docs: dict[_Key, _Doc] = {}
    for r in read.all_rows():
        key = _row_key(r)
        docs.setdefault(key, _Doc(by_id[key[0]], key[1], [])).rows.append(r)
    return [docs[key] for key in sorted(docs)]


async def _page(
    g: _Grep, start: _Key | None, inclusive: bool, candidates: Sequence[_Candidate] = ()
) -> _Page:
    """A page from `start` (past it unless `inclusive`), of `candidates` when given: the
    documents its sizes statements found, in key order while their text fits
    `knowledge_content_grep_page_chars`, all shards together, and at least the first, read
    by the text statements. The page ends at the sizes' cut, or at its last document when
    the next did not fit."""
    sized, cut = await _sizes(g, start, inclusive, candidates)
    kept = domain.fitted(sized, lambda d: d.size, settings.knowledge_content_grep_page_chars)
    if len(kept) < len(sized):
        cut = kept[-1].key
    return await _texts(g, [d.key for d in kept]), cut


async def _doc_texts(g: _Grep, docs: Sequence[_Doc]) -> list[DocText]:
    """The page's documents' served text: one Postgres statement reads their source keys,
    a version whose source key is gone opens through `shard_holds.held_document_keys`, and
    each is opened and cut as a get cuts it. A document that neither opens, or whose rows
    are not all there, is passed over and not counted."""
    refs = {_key_ref(d.entry.namespace, d.head) for d in docs if d.head["wrapped_key"]}
    keys = await _source_keys(g.org, refs)
    by_ns: dict[str, list[_Doc]] = {}
    for d in docs:
        by_ns.setdefault(d.entry.namespace, []).append(d)
    held = {
        ns: await _held_keys(named[0].entry, [d.head for d in named], keys)
        for ns, named in by_ns.items()
    }
    include = g.check.include_hidden
    out = []
    for d in docs:
        source = keys.get(_key_ref(d.entry.namespace, d.head))
        document_key = _document_key(d.head, source, held[d.entry.namespace])
        opened = _opened(d.entry, d.head, d.rows, document_key)
        if opened is None:
            out.append(DocText(d.entry.namespace, d.uri, b"", hit=False, counted=False))
            continue
        s = hidden_reads.counted(
            domain.served(opened, d.head["hidden_visible"], include_hidden=include),
            op="knowledge.grep",
            include=include,
        )
        out.append(
            DocText(
                d.entry.namespace,
                d.uri,
                s.text.encode(),
                hit=True,
                hidden=passage_lines(s.text, s.passages),
                source_class=fenced_class(str(d.head["source_class"])),
            )
        )
    return out


async def _scan(g: _Grep, start: _Key | None, inclusive: bool) -> AsyncGenerator[_Page]:
    """Pages of every document in key order from `start` (past it unless `inclusive`). Ends
    without its last page when a statement ran out of time."""
    while True:
        page = await _in_time(_page(g, start, inclusive))
        if page is None:
            return
        yield page
        _, cut = page
        if cut is None:
            return
        start, inclusive = cut, False


async def _narrowed(
    g: _Grep, branches: Sequence[frozenset[int]], start: _Key | None, inclusive: bool
) -> AsyncGenerator[_Page]:
    """Pages of the documents whose postings hold a branch's terms, from `start` (past it
    unless `inclusive`), a page of the narrowed ones at a time, narrowing again once they
    run out while a shard had more. A first narrowing past its time pages every document
    instead; a later statement's ends the pages without their last."""
    size = settings.knowledge_content_grep_page_documents
    while True:
        at, with_key = None, inclusive
        if start is not None:
            at = (start[0], content_postings.doc_key8(start[1]))
            # Two documents may share a posting key: narrow from `start`'s own posting key
            # unless no document key of it lies past `start`.
            with_key = inclusive or start[1] != content_postings.full_keys(at[1])[1]
        found = await _in_time(_narrow(g, branches, at, with_key))
        if found is None:
            if g.first:
                async for scanned in _scan(g, start, inclusive):
                    yield scanned
            return
        candidates, narrowed = found
        while candidates:
            batch = candidates[:size]
            page = await _in_time(_page(g, start, inclusive, batch))
            if page is None:
                return
            docs, cut = page
            if cut is None:
                # The next page starts past every key the batch's last posting key names.
                cut = (batch[-1].ns_id, content_postings.full_keys(batch[-1].key8)[1])
                candidates = candidates[size:]
            else:
                # The batch's text did not fit the page: the candidates from the posting key
                # of the page's last document on.
                last = (cut[0], content_postings.doc_key8(cut[1]))
                candidates = [c for c in candidates if c >= last]
            done = not candidates and narrowed is None
            yield docs, None if done else cut
            if done:
                return
            start, inclusive = cut, False
        if narrowed is None:
            yield [], None
            return
        # Every shard's candidates up to the narrowing's cut were read: narrow again past it.
        start, inclusive = (narrowed[0], content_postings.full_keys(narrowed[1])[1]), False


async def grep(
    org: str,
    namespaces: Sequence[str],
    principals: frozenset[bytes],
    pattern: str,
    *,
    mode: Mode = "literal",
    ignore_case: bool = False,
    limit: int = 100,
    context: int = 0,
    after: GrepPlace | None = None,
    include_hidden: bool = False,
    shared_only: bool = False,
    strict: bool = False,
    audience: Collection[str] = (),
    labels: LabelScope | None = None,
) -> ContentGrep:
    """The lines of `namespaces`' live documents matching `pattern`, in key order from
    `after`, at most `limit`, each with `context` lines either side, numbered in each
    document's served text, as a caller of `principals` reads them. A pattern that requires
    whole words pages through the documents its narrowing finds; any other pages through
    every document. No page starts after `GREP_DEADLINE_S`. The first page's statements and
    scan run whatever the clock says, so a call moves past its cursor, and every other
    statement, a first narrowing too, stops at that deadline. `include_hidden` is refused
    before any read unless a person asks over HTTP."""
    if include_hidden:
        document_rules.require_person("include_hidden")
    matcher = grep_match.build(pattern, mode, ignore_case)
    branches = domain.grep_terms(pattern, mode, ignore_case)
    deadline = time.monotonic() + GREP_DEADLINE_S
    resolution, scope = await _scope(org, namespaces, principals, audience=audience, strict=strict)
    if not resolution.placed:
        return ContentGrep([], None, 0, _coverage(resolution.left_out))
    check = HeadCheck(labels, include_hidden, shared_only)
    g = _Grep(org, resolution, scope, check, deadline, set(resolution.left_out))
    start = None if after is None else (after.ns_id, after.doc_key)
    inclusive = after is None or after.line != PAST
    line = after.line if after is not None and after.line > 0 else 0
    resume = start if line else None
    pages = (
        _scan(g, start, inclusive) if branches is None else _narrowed(g, branches, start, inclusive)
    )
    found: list[Found] = []
    scanned = 0
    place = after

    def answer(at: GrepPlace | None) -> ContentGrep:
        return ContentGrep(found[:limit], at, scanned, _coverage(g.left_out))

    async with aclosing(pages):
        async for docs, cut in pages:
            held = next((d for d in docs if d.key == resume), None)
            resumed = None if held is None else (held.entry.namespace, held.uri, line)
            result = grep_match.scan_rows(
                await _doc_texts(g, docs),
                matcher,
                context=context,
                resume=resumed,
                room=limit + 1 - len(found),
                # The first page scans whatever the clock says, so a call moves on.
                deadline=None if g.first else deadline,
            )
            g.first = False
            found += result.found
            scanned += result.counted
            if result.stopped_by == "room":
                last = found[limit]
                where = (last.namespace, last.source_uri)
                doc = next(d for d in docs if (d.entry.namespace, d.uri) == where)
                return answer(GrepPlace(doc.entry.ns_id, doc.doc_key, last.line - 1))
            if result.stopped_by == "deadline":
                doc = docs[result.documents]
                return answer(GrepPlace(doc.entry.ns_id, doc.doc_key, line if doc is held else 0))
            if cut is None:
                return answer(None)
            place = GrepPlace(*cut, PAST)
            if time.monotonic() >= deadline:
                return answer(place)
            resume = None
    return answer(place)


__all__ = [
    "GET_SHAPE",
    "PAST",
    "ContentDocument",
    "ContentGet",
    "ContentGrep",
    "ContentListing",
    "ContentOutline",
    "ContentOutlineRead",
    "GrepPlace",
    "ListedDocument",
    "get",
    "grep",
    "list_page",
    "live",
    "outline",
]

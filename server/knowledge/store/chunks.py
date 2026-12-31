"""Repository for the loom.chunks table family.

Knowledge ingestion writes one row per chunk into `loom.chunks`. Each
chunk inherits identity from its parent document (source_uri,
embedding_model). This module exposes the byte-level chunk operations;
the vector-search SQL lives in the search service.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby, pairwise
from typing import Any, TypedDict, cast
from uuid import UUID

from clickhouse_connect.driver.external import ExternalData
from pydantic import BaseModel, ConfigDict

from server.core import ch_params, label_scope, request_work, rmt_carry
from server.core.ch import (
    class_timeout_s,
    decision_settings,
    late_send,
    mutate_org,
    start_guard,
    statement_timeout,
    write_limit_s,
)
from server.core.ch_writes import mirrored_insert_settings
from server.core.hashing import sha256_document_text
from server.core.repo_base import _CHClient, _default_client
from server.core.vectors import codes_state
from server.core.vectors.placeholders import no_vector_sql
from server.knowledge.domain import hidden_text
from server.knowledge.domain.chunk_metadata import read_structure
from server.knowledge.domain.chunking import Chunk, embed_input_digest, embedding_text
from server.knowledge.domain.discussion import loom_titled
from server.knowledge.domain.entry_links import without_entries
from server.knowledge.domain.extract.structural import StructuralChunk
from server.knowledge.domain.live_chunks import (
    SUPERSESSIONS_TABLE,
    live_chunk_sql,
    of_revision_sql,
)
from server.knowledge.domain.screen import HELD_UNEMBEDDED
from server.knowledge.domain.section_value import is_noise
from server.knowledge.domain.sources import json_object
from server.knowledge.domain.unfurl import UnfurlMark, time_text
from server.knowledge.store import chunk_terms, vector_recentre
from server.settings import settings

# Liveness for a statement of this module, which reads the one namespace it binds as
# `ns`; the second form is for a statement that also fixes the model it binds as `em`.
_LIVE_SQL = live_chunk_sql(namespace="ns")
_LIVE_OF_MODEL_SQL = live_chunk_sql(namespace="ns", model="em")

# The write's own addresses, sent as the external table `listed`.
LISTED = "source_uri IN (SELECT source_uri FROM listed)"
# `live_inputs`: the embedding-input digests of the live chunks at the addresses of the
# external table `listed` that hold a vector of the model's size, in chunk order. Two rows
# of one chunk (a re-sent insert) count once.
_LIVE_INPUTS_SQL = (
    "SELECT source_uri, arrayMap(c -> c.2, arraySort(groupUniqArray((chunk_idx,"
    " embed_input_sha256)))) AS inputs FROM loom.chunks"
    " WHERE org = {org:String} AND namespace = {ns:String} AND embedding_model = {em:String}"
    f" AND {LISTED}"
    " AND (embedding_dim = {dim:UInt16} OR startsWith(embed_last_error, {held:String}))"
    f" AND {live_chunk_sql(namespace='ns', model='em', addresses=LISTED)}"
    " GROUP BY source_uri LIMIT {n:UInt32}"
)


class ChunkRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    org: str
    namespace: str
    source_uri: str
    chunk_idx: int
    content: str
    tags: list[str] = []
    doc_metadata: str = "{}"
    chunk_metadata: str = "{}"
    ingested_at: datetime
    doc_superseded_at: datetime | None = None
    embedding_model: str
    embedding_dim: int = 0
    created_at: datetime
    embed_attempts: int = 0
    embed_last_error: str = ""
    embed_failed_at: datetime | None = None
    doc_version: int = 0
    # Why the original hid the chunk's text ('' none); 1 when default reads leave it out.
    hidden_reason: str = ""
    hidden: int = 0
    # Its label columns (`label_scope`), a dependent row's: a read that selects none
    # reads a chunk of its target that carries no removal.
    label_set_id: int = 0
    reach_removed: list[str] = []

    @property
    def revision(self) -> int:
        """The document revision the chunk was written as (0: none recorded)."""
        return read_structure(self.chunk_metadata).revision


class ChunkInsertRow(TypedDict):
    """One loom.chunks row as the ingest paths write it (`build_chunk_rows`)."""

    org: str
    namespace: str
    source_uri: str
    chunk_idx: int
    content: str
    context: str
    tags: list[str]
    doc_metadata: str
    chunk_metadata: str
    ingested_at: datetime
    doc_superseded_at: datetime | None
    doc_version: int
    embedding_model: str
    embedding_dim: int
    embedding: list[float]
    created_at: datetime
    content_sha256: str
    agent: str
    user_id: str
    session_id: str
    source_class: str
    # Who wrote the chunk's text ('' unknown, person, bot or agent; `provenance`).
    author_kind: str
    keys: list[str]
    embed_input_sha256: str
    hidden_reason: str
    hidden_passage: str
    hidden: int
    # `screen.HELD_UNEMBEDDED` for a chunk that holds a held value's placeholder, else ''.
    embed_last_error: str
    # The document head's label set and removals (`label_scope.DEPENDENT_COLUMNS`).
    label_set_id: int
    reach_removed: list[str]


def build_chunk_rows(
    *,
    org: str,
    namespace: str,
    source_uri: str,
    title: str,
    chunks: Sequence[Chunk | StructuralChunk],
    contexts: Sequence[str],
    embeddings: Sequence[list[float]],
    tags: list[str],
    metadata: str,
    doc_version: int,
    revision: int,
    doc_format: str,
    embedding_model: str,
    embedding_dim: int,
    now: datetime,
    author: Mapping[str, str],
    hidden: Sequence[hidden_text.ChunkMark] | None = None,
    hidden_spans: int = 0,
    author_kinds: Sequence[str] | None = None,
    written_at: datetime | None = None,
    head: Any = None,
    unfurl: Sequence[UnfurlMark | None] | None = None,
) -> list[ChunkInsertRow]:
    """One ingestion's loom.chunks rows, every column set: each chunk with its
    context (`chunk_context`) and vector, the sha256 of the text the vector was
    computed from (`embedding_text`), the document's tags and metadata (JSON) but
    the keys its row alone keeps (`entry_links.DOCUMENT_ONLY_KEYS`), its own section
    metadata with the document revision and format it is written
    as (what a search hit and a citation name), exact keys and content hash (what
    upsert's duplicate count and the dedup report match on), and the document's
    provenance (`author`: agent, user_id, session_id, source_class) that search
    returns and filters on. A noise section's `chunk_metadata` also carries its
    `section_value` label, judged by the sections alone for a document whose title Loom
    wrote (`discussion.loom_titled`). `hidden`: each chunk's hidden-text mark, aligned
    with `chunks` (None: every chunk visible). A chunk marked as holding a held value's
    placeholder is stored with no vector, no keys and no content hash, its
    `embed_last_error` saying why (`screen.HELD_UNEMBEDDED`), so no rebuild embeds it and
    no duplicate count matches it. `hidden_spans`: the passages of the document default
    reads leave out, which each chunk's metadata records when there are any.
    `author_kinds`: who wrote each chunk's text, aligned with `chunks` (None: '' for
    every chunk, unknown). `written_at`: when the document's text was written, each row's
    `ingested_at`, for a write that keeps the time of its document's text (None: `now`);
    `created_at` is `now`, when the rows are stored. `head`: the document row the chunks
    are written for (a row or its insert dict), whose label set and removals each chunk
    carries (none: the defaults). `unfurl`: each chunk's quoted section, aligned with
    `chunks` (None: none): a chunk cut from one is external text, whatever its writer's
    class, and its metadata names the page and when it was read."""
    marks = hidden if hidden is not None else [hidden_text.VISIBLE] * len(chunks)
    kinds = author_kinds if author_kinds is not None else [""] * len(chunks)
    meta = json_object(metadata)
    labels = _noise_labels(title, chunks, loom_titled=loom_titled(meta))
    # The links and facets a worker's row declares are its document row's alone.
    if (kept := without_entries(meta)) is not None:
        metadata = json.dumps(kept, sort_keys=True)
    counted: dict[str, object] = {"hidden_spans": hidden_spans} if hidden_spans > 0 else {}
    head_label = label_scope.carried(head or {}, label_scope.DEPENDENT_COLUMNS)
    quoted = unfurl if unfurl is not None else [None] * len(chunks)
    return [
        {
            "org": org,
            "namespace": namespace,
            "source_uri": source_uri,
            "chunk_idx": chunk.idx,
            "content": chunk.text,
            "context": context,
            "tags": tags,
            "doc_metadata": metadata,
            "chunk_metadata": json.dumps(
                {
                    **chunk.meta,
                    "revision": revision,
                    "format": doc_format,
                    **label,
                    **counted,
                    **_unfurl_meta(section),
                },
                sort_keys=True,
            ),
            "ingested_at": written_at or now,
            "doc_superseded_at": None,
            "doc_version": doc_version,
            "embedding_model": embedding_model,
            "embedding_dim": 0 if held else embedding_dim,
            "embedding": [] if held else embedding,
            "created_at": now,
            "content_sha256": "" if held else sha256_document_text(chunk.text),
            "agent": author["agent"],
            "user_id": author["user_id"],
            "session_id": author["session_id"],
            "source_class": author["source_class"] if section is None else "external",
            "author_kind": kind,
            "keys": [] if held else list(chunk.keys),
            "embed_input_sha256": embed_input_digest(embedding_text(context, chunk.text)),
            "hidden_reason": mark.reason,
            "hidden_passage": mark.passage,
            "hidden": mark.hidden,
            "embed_last_error": HELD_UNEMBEDDED if held else "",
            "label_set_id": head_label["label_set_id"],
            "reach_removed": list(head_label["reach_removed"]),
        }
        for chunk, context, embedding, label, mark, kind, section in zip(
            chunks, contexts, embeddings, labels, marks, kinds, quoted, strict=True
        )
        for held in (mark.reason == hidden_text.HELD,)
    ]


def _unfurl_meta(section: UnfurlMark | None) -> dict[str, object]:
    """A quoted section's chunk metadata: the page it was read from and when."""
    if section is None:
        return {}
    return {"unfurl": {"url": section.url, "fetched_at": time_text(section.fetched_at)}}


def _noise_labels(
    title: str, chunks: Sequence[Chunk | StructuralChunk], *, loom_titled: bool
) -> list[dict[str, object]]:
    """Per chunk, the `chunk_metadata` fields that label a noise section; none for
    content. A section is judged whole: the windows of one section share its verdict,
    read as the section's text once (`_section_text`)."""
    out: list[dict[str, object]] = []
    for _, run in groupby(chunks, key=_section_key):
        part = list(run)
        noise = is_noise(title, part[0].section_path, _section_text(part), loom_titled=loom_titled)
        label: dict[str, object] = {"noise": True} if noise else {}
        out += [label] * len(part)
    return out


def _section_key(chunk: Chunk | StructuralChunk) -> tuple[tuple[str, ...], int]:
    # Text chunks of a repeated heading differ by their section index; an extracted
    # file's adjacent repeated headings share one verdict, read as one text.
    return chunk.section_path, chunk.section_idx if isinstance(chunk, Chunk) else 0


def _section_text(part: list[Chunk | StructuralChunk]) -> str:
    """The text of one section's windows: a text window continues the one before it
    (`window` cuts slices of the document, overlapping or touching), with the part they
    share left out; a file's packed blocks are joined whole, one per line."""
    text = part[0].text
    for prev, cur in pairwise(part):
        overlap = -1
        if isinstance(prev, Chunk) and isinstance(cur, Chunk) and prev.char_start < cur.char_start:
            overlap = prev.char_start + len(prev.text) - cur.char_start
        text += cur.text[overlap:] if overlap >= 0 else "\n" + cur.text
    return text


class DocDuplicateCluster(TypedDict):
    content_sha256: str
    doc_count: int
    # (doc_id, source_uri, title, ingested_at) per document, at most 50
    docs: list[tuple[UUID, str, str, datetime]]


class ChunkDuplicateCluster(TypedDict):
    content_sha256: str
    chunk_count: int
    uri_count: int
    # (source_uri, chunk_idx) per chunk, at most 20
    samples: list[tuple[str, int]]


class DocHashMatch(TypedDict):
    source_uri: str
    doc_id: UUID
    title: str
    ingested_at: datetime


def _hydrate(row: dict[str, Any]) -> ChunkRow:
    return ChunkRow(
        org=row["org"],
        namespace=row["namespace"],
        source_uri=row["source_uri"],
        chunk_idx=int(row["chunk_idx"]),
        content=row["content"],
        tags=list(row.get("tags") or []),
        doc_metadata=row.get("doc_metadata") or "{}",
        chunk_metadata=row.get("chunk_metadata") or "{}",
        ingested_at=row["ingested_at"],
        doc_superseded_at=row.get("doc_superseded_at"),
        embedding_model=row["embedding_model"],
        embedding_dim=int(row.get("embedding_dim", 0) or 0),
        created_at=row["created_at"],
        embed_attempts=int(row.get("embed_attempts", 0) or 0),
        embed_last_error=row.get("embed_last_error", "") or "",
        embed_failed_at=row.get("embed_failed_at"),
        doc_version=int(row.get("doc_version", 0) or 0),
        hidden_reason=str(row.get("hidden_reason") or ""),
        hidden=int(row.get("hidden") or 0),
        label_set_id=int(row.get("label_set_id") or 0),
        reach_removed=list(row.get("reach_removed") or []),
    )


async def list_for_doc(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    embedding_model: str,
    ch: _CHClient | None = None,
) -> list[ChunkRow]:
    """All active (non-superseded) chunks at one address, ordered by chunk_idx, hidden
    ones included: each reader filters by `hidden`. With their label columns, which name a
    labelled document a reader serves to the audit rows that name it. The retirements are
    read in every namespace the label condition reads, the readable shadow included
    (`label_scope.read_names`). A person's kept document in the derived shadow beside
    the shared one in the target is another document at the address: a caller keeps the
    chunks of the one it serves, by their `namespace`."""
    ch = ch or _default_client()
    scope = await label_scope.scope(org, [namespace])
    params: dict[str, Any] = {
        "org": org,
        "nss": label_scope.read_names(scope),
        "em": embedding_model,
        "uri": source_uri,
    }
    names = label_scope.namespaces_sql(scope, params)
    rows = await ch.query_all(
        f"""
        SELECT org, namespace, source_uri, chunk_idx, content, tags,
               doc_metadata, chunk_metadata, ingested_at, doc_superseded_at,
               embedding_model, embedding_dim, created_at,
               embed_attempts, embed_last_error, embed_failed_at, doc_version,
               toString(hidden_reason) AS hidden_reason, hidden, label_set_id, reach_removed
        FROM loom.chunks
        WHERE org = {{org:String}}
          AND {names}
          AND embedding_model = {{em:String}}
          AND source_uri = {{uri:String}}
          AND {live_chunk_sql(namespaces="nss", model="em")}
        ORDER BY chunk_idx ASC
        """,
        params=params,
    )
    return [_hydrate(r) for r in rows]


async def mark_doc_superseded(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    embedding_model: str | None = None,
    before_version: int | None = None,
    only_version: int | None = None,
    when: datetime | None = None,
    ch: _CHClient | None = None,
) -> None:
    """Mark every chunk of a document as superseded, or with `before_version`
    every chunk of an older ingestion (a publish retires what it replaced), or
    with `only_version` the chunks of one ingestion (a publish that stopped
    before its document row).

    Omit `embedding_model` to supersede across every embedding model for
    this doc (the knowledge.delete wire semantics). `when` defaults to
    CH's now().
    """
    ch = ch or _default_client()
    where = ["source_uri = {uri:String}"]
    params: dict[str, Any] = {"org": org, "ns": namespace, "uri": source_uri}
    if before_version is not None:
        where.append("doc_version < {before:UInt64}")
        params["before"] = before_version
    if only_version is not None:
        where.append("doc_version = {only:UInt64}")
        params["only"] = only_version
    if embedding_model is not None:
        where.append("embedding_model = {em:String}")
        params["em"] = embedding_model
    await _record_supersessions(ch, where, params, when)


async def _record_supersessions(
    ch: _CHClient,
    where: list[str],
    params: dict[str, Any],
    when: datetime | None,
) -> None:
    """Retire every live ingestion matching `where` by listing it in
    loom.chunk_supersessions — one row per (model, uri, doc_version) —
    instead of a lightweight UPDATE of loom.chunks, which leaves a patch part
    (cleared only once the base parts it covers merge away) that turns the
    codes-first vector read off (ClickHouse issue #119885). An ingestion
    written after this statement carries a newer doc_version and stays live,
    even in the same second. `params` must carry `org` and `ns`.

    Sent under a publication's lease (`pg_lease.leased`), it starts by the lease's end
    and runs no longer than the write limit, as the lease's inserts do
    (`rmt_carry.send_deadline`, `ch.write_limit_s`), so an erasure or a restore that
    waited the lease out (`pg.insert_bound_s`) finds no retirement landing after it. Its
    deadline is drawn once: the client's reconnect retry keeps it, so one that would
    start later is refused as a late send even while the lease has time left."""
    if when is not None:
        at_sql = "{when:DateTime}"
        params = {**params, "when": when}
    else:
        at_sql = "now()"
    guard, limit = "", None
    if rmt_carry.sent_under_lease():
        deadline = await rmt_carry.measured_send_deadline(ch)
        params = {**params, "send_by_ms": round(deadline * 1000)}
        guard = f" AND {start_guard('{send_by_ms:Int64}')}"
        limit = {"max_execution_time": write_limit_s()}
    try:
        await ch.execute(
            f"""
            INSERT INTO {SUPERSESSIONS_TABLE}
                (org, namespace, embedding_model, source_uri, doc_version, superseded_at)
            SELECT DISTINCT org, namespace, embedding_model, source_uri, doc_version, {at_sql}
            FROM loom.chunks
            WHERE org = {{org:String}}
              AND namespace = {{ns:String}}
              AND {" AND ".join(where)}
              AND {_LIVE_SQL}{guard}
            """,
            params=params,
            settings=limit,
        )
    except Exception as e:
        late = late_send(e, "a chunk retirement")
        if late is not None:
            raise late from None  # a fresh send, under a fresh lease, may go
        raise


async def count_active_for_doc(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """Count non-superseded chunks for one document."""
    ch = ch or _default_client()
    row = await ch.query_one(
        """
        SELECT count() AS n
        FROM loom.chunks
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND source_uri = {uri:String}
          AND """
        + _LIVE_SQL
        + """
        """,
        params={"org": org, "ns": namespace, "uri": source_uri},
    )
    return int(row["n"]) if row else 0


def _with_revision_sql(revision: str) -> str:
    """`chunk_metadata` with its `revision` set to `revision` (an SQL expression), its
    other keys kept. Every reader parses it (`read_structure`), so the key order and
    spacing need not match `build_chunk_rows`."""
    return (
        "jsonMergePatch(if(chunk_metadata = '', '{}', chunk_metadata),"
        f" concat('{{\"revision\":', toString({revision}), '}}'))"
    )


def _served_sql(version: str, revision: str, live: str) -> str:
    """The live chunks (`live`, a `live_chunk_sql` predicate) of a source's revision
    `revision`, of any version up to `version` (SQL expressions): what a document row at
    that version serves."""
    return f"doc_version <= {version} AND {of_revision_sql(revision)} AND {live}"


async def embedding_models(
    org: str, namespace: str, source_uri: str, *, ch: _CHClient | None = None
) -> list[str]:
    """The embedding models the source's chunks are stored under, live or not."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        "SELECT DISTINCT embedding_model AS m FROM loom.chunks WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {uri:String} LIMIT 100",
        params={"org": org, "ns": namespace, "uri": source_uri},
    )
    return [str(r["m"]) for r in rows]


# The live chunks of a source's revision `{rev:UInt64}`, of any version up to
# `{v:UInt64}` (`_served_sql`), and their metadata at revision `{to_rev:UInt64}`.
SERVED_SQL = _served_sql("{v:UInt64}", "{rev:UInt64}", _LIVE_SQL)
_WITH_REVISION_SQL = _with_revision_sql("{to_rev:UInt64}")


async def count_revision(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    revision: int,
    upto_version: int,
    ch: _CHClient | None = None,
) -> int:
    """The live chunks of the source's `revision` of any version up to `upto_version`:
    those `copy_revision` copies, counted alike."""
    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT count() AS n FROM loom.chunks WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {uri:String}"
        f" AND {SERVED_SQL}",
        params={"org": org, "ns": namespace, "uri": source_uri, "rev": revision, "v": upto_version},
    )
    return int(row["n"]) if row else 0


async def first_written_s(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    revision: int,
    upto_version: int,
    ch: _CHClient | None = None,
) -> int | None:
    """The earliest `created_at` (Unix seconds) of the chunks `count_revision` counts;
    None when there is none."""
    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT count() AS n, toUnixTimestamp(min(created_at)) AS s FROM loom.chunks"
        " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
        f" AND {SERVED_SQL}",
        params={"org": org, "ns": namespace, "uri": source_uri, "rev": revision, "v": upto_version},
    )
    return int(row["s"]) if row and int(row["n"]) else None


@dataclass(frozen=True)
class RevisionChunk:
    """A served chunk's hidden-text columns, its text when asked for, and whether it
    holds an exact key."""

    chunk_idx: int
    reason: str
    passage: str
    hidden: int
    content: str = ""
    keyed: bool = False


@dataclass(frozen=True)
class ChunkFlags:
    """The hidden-text columns a re-flagged copy writes: one entry per `chunk_idx`."""

    idx: tuple[int, ...]
    reason: tuple[str, ...]
    passage: tuple[str, ...]
    hidden: tuple[int, ...]


async def revision_chunks(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    revision: int,
    upto_version: int,
    content: bool,
    ch: _CHClient | None = None,
) -> list[RevisionChunk]:
    """The chunks `copy_revision` copies, one per `chunk_idx` in order (of two live
    ingestions of the revision, the newer), with their text when `content` is set."""
    ch = ch or _default_client()
    text = ", content" if content else ""
    rows = await ch.query_all(
        "SELECT chunk_idx, toString(hidden_reason) AS reason, hidden_passage AS passage,"
        f" hidden, notEmpty(keys) AS keyed{text} FROM loom.chunks"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        f" AND source_uri = {{uri:String}} AND {SERVED_SQL}"
        " ORDER BY chunk_idx, doc_version DESC LIMIT 1 BY chunk_idx LIMIT {cap:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "rev": revision,
            "v": upto_version,
            "cap": settings.knowledge_ingest_max_chunks + 1,
        },
    )
    return [
        RevisionChunk(
            int(r["chunk_idx"]),
            str(r["reason"]),
            str(r["passage"]),
            int(r["hidden"]),
            str(r.get("content", "")),
            bool(r["keyed"]),
        )
        for r in rows
    ]


# A re-flagged copy's hidden-text columns, read from the flag arrays by `chunk_idx`; a
# chunk the arrays do not name is written hidden (fail closed). The copy of its vector
# (`vector_copy`) takes the same flag.
FLAGGED_HIDDEN = (
    "if(indexOf({f_idx:Array(UInt32)}, chunk_idx) = 0, toUInt8(1),"
    " {f_hidden:Array(UInt8)}[indexOf({f_idx:Array(UInt32)}, chunk_idx)])"
)
_FLAGGED_SQL = (
    ", if(indexOf({f_idx:Array(UInt32)}, chunk_idx) = 0, '',"
    " {f_reason:Array(String)}[indexOf({f_idx:Array(UInt32)}, chunk_idx)]) AS hidden_reason,"
    " if(indexOf({f_idx:Array(UInt32)}, chunk_idx) = 0, '',"
    " {f_passage:Array(String)}[indexOf({f_idx:Array(UInt32)}, chunk_idx)]) AS hidden_passage,"
    f" {FLAGGED_HIDDEN} AS hidden"
)
# The chunk rows of a source `copy_revision` copies, beside its `source_uri` condition;
# the copy of their vectors (`vector_copy`) picks the same rows.
REVISION_PICK = f"namespace = {{ns:String}} AND {SERVED_SQL}"


def revision_params(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    revision: int,
    upto_version: int,
    to_namespace: str,
    to_version: int,
    stamp: tuple[int, int, int],
    created_at: datetime,
    flags: ChunkFlags | None,
) -> dict[str, Any]:
    """The parameters `copy_revision` and the copy of its vectors
    (`vector_copy.copy_revision_rows`) both bind: those of `REVISION_PICK` and its
    `source_uri`, the target `to_namespace` and `to_version`, the target's retention
    `stamp`, the copies' `created_at` and, for a re-flag, the flags `FLAGGED_HIDDEN`
    reads."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "uri": source_uri,
        "rev": revision,
        "v": upto_version,
        "to_ns": to_namespace,
        "to_v": to_version,
        "created_at": created_at,
        "rd": stamp[0],
        "ord": stamp[1],
        "wd": stamp[2],
    }
    if flags is not None:
        params |= {"f_idx": list(flags.idx), "f_hidden": list(flags.hidden)}
    return params


def _no_vector_sql() -> str | None:
    """What a chunk copy writes in place of a vector its copy rows hold
    (`vector_copy.drops_vector`): an empty array in a plain column, the zeros of its width
    in a coded one, which refuses an empty array. None while the column is not probed, or
    its coded width is unknown: the copy then keeps the vector, as a copy before the
    clear pass empties it."""
    coded = codes_state.is_coded("loom.chunks", "embedding")
    if coded is False:
        return no_vector_sql(None)
    width = codes_state.stored_width("loom.chunks", "embedding")
    if coded and width:
        return no_vector_sql(width)
    return None


def _dropped(drop_vector: bool) -> str:
    """The `REPLACE` item of a chunk copy that stores no vector (`drop_vector`), with its
    leading comma; '' for one that copies it. The inner query's `SELECT *` then reads no
    stored vector: ClickHouse reads only the columns the outer query takes."""
    empty = _no_vector_sql() if drop_vector else None
    return f", {empty} AS embedding" if empty else ""


async def copy_revision(
    org: str,
    namespace: str,
    source_uri: str,
    *,
    revision: int,
    upto_version: int,
    to_namespace: str,
    to_version: int,
    to_revision: int,
    stamp: tuple[int, int, int],
    created_at: datetime,
    flags: ChunkFlags | None = None,
    labels: tuple[int, Sequence[str]] | None = None,
    drop_vector: bool = False,
    ch: _CHClient | None = None,
) -> bool:
    """Copy the live chunks of the source's `revision`, of any version up to
    `upto_version` (a metadata edit writes a new row version and leaves the chunks at
    theirs), into `to_namespace` at `to_version` and `to_revision`, every column and
    vector with them, inside ClickHouse: a moved document's chunks, or a revision's
    chunks re-flagged in place with `flags`. `labels` (a label set id and removal
    entries) replaces the chunks' label columns: a declassified document's.
    `created_at` is the copies' time, which their copy rows and index rows take too.
    With `drop_vector` the copies store no vector (`_no_vector_sql`): their copy rows,
    written first, hold it. Whether every one landed."""
    ch = ch or _default_client()
    params = revision_params(
        org,
        namespace,
        source_uri,
        revision=revision,
        upto_version=upto_version,
        to_namespace=to_namespace,
        to_version=to_version,
        stamp=stamp,
        created_at=created_at,
        flags=flags,
    ) | {"to_rev": to_revision}
    if flags is not None:
        params |= {"f_reason": list(flags.reason), "f_passage": list(flags.passage)}
    relabelled = ""
    if labels is not None:
        params |= {"l_set": labels[0], "l_removed": list(labels[1])}
        relabelled = ", {l_set:UInt64} AS label_set_id, {l_removed:Array(String)} AS reach_removed"
    # The rows are picked in an inner query: an outer WHERE would read the replaced
    # columns, not the stored ones. `SELECT *` keeps a column a newer build added.
    # `created_at` is when they were written there: what the erasure ledger is read
    # against for a later move of them, and what their TTL and the TTL of their copy
    # and index rows read.
    # `stamp` is the target's retention stamps (`retention_days`, `org_retention_days`,
    # `warm_days`), never the source's.
    # The copies' postings are written by the view (`mirrored_insert_settings`).
    await ch.execute(
        "INSERT INTO loom.chunks SELECT * REPLACE ({to_ns:String} AS namespace,"
        f" {{to_v:UInt64}} AS doc_version, {_WITH_REVISION_SQL} AS chunk_metadata,"
        " {created_at:DateTime} AS created_at, {rd:UInt16} AS retention_days,"
        " {ord:UInt16} AS org_retention_days, {wd:UInt16} AS warm_days"
        f"{_FLAGGED_SQL if flags is not None else ''}{relabelled}{_dropped(drop_vector)})"
        " FROM (SELECT * FROM loom.chunks WHERE org = {org:String}"
        f" AND source_uri = {{uri:String}} AND {REVISION_PICK})",
        params=params,
        settings=mirrored_insert_settings(),
    )
    # Counted by version too, so a copy into its own namespace is not counted twice.
    row = await ch.query_one(
        "SELECT countIf(namespace = {ns:String} AND doc_version <= {v:UInt64}) AS here,"
        " countIf(namespace = {to_ns:String} AND doc_version = {to_v:UInt64}) AS there"
        " FROM loom.chunks"
        " WHERE org = {org:String} AND namespace IN ({ns:String}, {to_ns:String})"
        f" AND source_uri = {{uri:String}} AND (({REVISION_PICK})"
        " OR (namespace = {to_ns:String} AND doc_version = {to_v:UInt64}))",
        params=params,
    )
    return row is not None and int(row["here"]) == int(row["there"])


@dataclass(frozen=True, slots=True)
class RevisionMove:
    """One document's chunks moved to its new version with its new tags: the live chunks
    of `revision` of any version up to `upto_version`, copied at `to_version`."""

    source_uri: str
    revision: int
    upto_version: int
    to_version: int
    tags: list[str]


def _moved(param: str, of: str = "UInt64") -> str:
    """A moved document's value of the parameter array `param`, by its address's place in
    `uris`."""
    return f"{{{param}:Array({of})}}[indexOf({{uris:Array(String)}}, source_uri)]"


_MOVED_URIS = "source_uri IN {uris:Array(String)}"
# The stored chunks `copy_revisions` copies: for each address bound in `uris`, what its
# document row serves (`_served_sql`) at its own version and revision. The liveness
# subquery reads those addresses' retired ingestions alone.
MOVED_SQL = f"{_MOVED_URIS} AND " + _served_sql(
    _moved("vs"), _moved("revs"), live_chunk_sql(namespace="ns", addresses=_MOVED_URIS)
)


def moves_params(moves: Sequence[RevisionMove]) -> dict[str, Any]:
    """The parameters `MOVED_SQL` binds for `moves`."""
    return {
        "uris": [m.source_uri for m in moves],
        "vs": [m.upto_version for m in moves],
        "revs": [m.revision for m in moves],
        "to_vs": [m.to_version for m in moves],
    }


def moves_revision_params(
    org: str,
    namespace: str,
    moves: Sequence[RevisionMove],
    stamp: tuple[int, int, int],
    created_at: datetime,
) -> dict[str, Any]:
    """The parameters `copy_revisions` and the copy of its vectors
    (`vector_copy.copy_revisions_rows`) both bind for one list of `moves`: those of
    `MOVED_SQL`, the namespace, its retention `stamp` and the copies' `created_at`."""
    return moves_params(moves) | {
        "org": org,
        "ns": namespace,
        "created_at": created_at,
        "rd": stamp[0],
        "ord": stamp[1],
        "wd": stamp[2],
    }


def moves_parts(moves: Sequence[RevisionMove]) -> Iterator[list[RevisionMove]]:
    """`moves` in lists whose every parameter one statement binds fits a field."""
    return ch_params.chunks_multi(
        moves,
        widths=lambda m: (
            ch_params.rendered_width(m.source_uri),
            ch_params.rendered_width(m.upto_version),
            ch_params.rendered_width(m.revision),
            ch_params.rendered_width(m.to_version),
            ch_params.rendered_width(m.tags),
        ),
    )


async def copy_revisions(
    org: str,
    namespace: str,
    moves: Sequence[RevisionMove],
    *,
    stamp: tuple[int, int, int],
    created_at: datetime,
    drop_vector: bool = False,
    ch: _CHClient | None = None,
) -> bool:
    """Copy the live chunks of each move's revision to its `to_version` with its `tags`,
    in the namespace, every other column and vector with them, inside ClickHouse: one
    statement for every list of moves one set of parameters carries. A tag rewrite of
    many documents, with nothing embedded. `stamp`, `created_at` and `drop_vector` are the
    namespace's retention stamps, the copies' time and whether they store no vector, as
    `copy_revision` takes them. Whether every chunk landed."""
    ch = ch or _default_client()
    landed = True
    for part in moves_parts(moves):
        params = moves_revision_params(org, namespace, part, stamp, created_at) | {
            "tags": [m.tags for m in part]
        }
        # Picked in an inner query, as `copy_revision` picks one document's: an outer
        # WHERE would read the replaced columns.
        to_v = _moved("to_vs")
        await ch.execute(
            f"INSERT INTO loom.chunks SELECT * REPLACE ({to_v} AS doc_version,"
            f" {_moved('tags', 'Array(String)')} AS tags,"
            f" {_with_revision_sql(_moved('revs'))} AS chunk_metadata,"
            " {created_at:DateTime} AS created_at,"
            " {rd:UInt16} AS retention_days, {ord:UInt16} AS org_retention_days,"
            f" {{wd:UInt16}} AS warm_days{_dropped(drop_vector)})"
            " FROM (SELECT * FROM loom.chunks WHERE org = {org:String}"
            f" AND namespace = {{ns:String}} AND {MOVED_SQL})",
            params=params,
            settings=mirrored_insert_settings(),
        )
        row = await ch.query_one(
            f"SELECT countIf(doc_version != {to_v}) AS here,"
            f" countIf(doc_version = {to_v}) AS there"
            " FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String}"
            f" AND (({MOVED_SQL}) OR ({_MOVED_URIS} AND doc_version = {to_v}))",
            params=params,
        )
        landed = landed and row is not None and int(row["here"]) == int(row["there"])
    return landed


async def count_version(
    org: str, namespace: str, source_uri: str, doc_version: int, *, ch: _CHClient | None = None
) -> int:
    """Live chunks of one ingestion of a document (`doc_version`)."""
    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT count() AS n FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String}"
        f" AND source_uri = {{uri:String}} AND doc_version = {{v:UInt64}} AND {_LIVE_SQL}",
        params={"org": org, "ns": namespace, "uri": source_uri, "v": doc_version},
    )
    return int(row["n"]) if row else 0


async def count_active_by_uri(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    before_version: int | None = None,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """Per-uri active chunk counts in one CH query, with `before_version` only those of
    older versions.

    URIs with no active chunks are omitted from the result — callers
    should default-zero on miss.
    """
    if not source_uris:
        return {}
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "uris": source_uris}
    older = ""
    if before_version is not None:
        older = " AND doc_version < {before:UInt64}"
        params["before"] = before_version
    rows = await ch.query_all(
        """
        SELECT source_uri, count() AS n
        FROM loom.chunks
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND source_uri IN {uris:Array(String)}
          AND """
        + _LIVE_SQL
        + older
        + """
        GROUP BY source_uri
        """,
        params=params,
    )
    return {r["source_uri"]: int(r["n"]) for r in rows}


async def live_versions_by_uri(
    org: str,
    namespace: str,
    source_uris: list[str],
    *,
    embedding_model: str,
    ch: _CHClient | None = None,
) -> dict[str, set[int]]:
    """The versions of each source that hold live chunks under `embedding_model`, in one
    query; a source with none is absent."""
    found = await _of_live_chunks(
        "groupUniqArray(doc_version)", org, namespace, source_uris, embedding_model, ch
    )
    return {uri: {int(v) for v in versions} for uri, versions in found.items()}


async def live_keys_by_uri(
    org: str,
    namespace: str,
    source_uris: Sequence[str],
    *,
    embedding_model: str,
    ch: _CHClient | None = None,
) -> dict[str, frozenset[str]]:
    """The exact keys each source's live chunks under `embedding_model` hold, in one
    query that reads keys and no text; a source with no live chunk is absent."""
    found = await _of_live_chunks(
        "groupUniqArrayArray(keys)", org, namespace, source_uris, embedding_model, ch
    )
    return {uri: frozenset(str(k) for k in keys) for uri, keys in found.items()}


async def _of_live_chunks(
    aggregate: str,
    org: str,
    namespace: str,
    source_uris: Sequence[str],
    embedding_model: str,
    ch: _CHClient | None,
) -> dict[str, list[Any]]:
    """`aggregate`, a constant of this module's callers, over each source's live chunks
    under `embedding_model`, in one query; a source with none is absent."""
    if not source_uris:
        return {}
    rows = await (ch or _default_client()).query_all(
        f"SELECT source_uri, {aggregate} AS found FROM loom.chunks"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND source_uri IN {uris:Array(String)} AND embedding_model = {em:String}"
        f" AND {_LIVE_OF_MODEL_SQL} GROUP BY source_uri LIMIT {{n:UInt32}}",
        params={
            "org": org,
            "ns": namespace,
            "uris": list(source_uris),
            "em": embedding_model,
            "n": len(source_uris),
        },
    )
    return {str(r["source_uri"]): list(r["found"]) for r in rows}


async def live_inputs(
    org: str,
    namespace: str,
    embedding_model: str,
    embedding_dim: int,
    source_uris: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, list[str]]:
    """source_uri -> the embedding-input digests (`embed_input_sha256`) of its live chunks
    under `embedding_model`, in chunk order, in one statement that reads digests and no
    text; an address with none is absent. A chunk without an `embedding_dim` vector is
    left out, so a document with one does not read as embedded, unless it holds a held
    value's placeholder (`screen.HELD_UNEMBEDDED`), which no write embeds: its digest is
    the one a cut of the same text plans. Keyed by address, not by
    document version: a metadata edit stores a new version and keeps serving the chunks
    of the one before. The addresses travel as an external table, so none is written
    into the query log."""
    if not source_uris:
        return {}
    ch = ch or _default_client()
    params = {
        "org": org,
        "ns": namespace,
        "em": embedding_model,
        "dim": embedding_dim,
        "held": HELD_UNEMBEDDED,
    }
    rows = await ch.query_all(
        _LIVE_INPUTS_SQL,
        params={**params, "n": len(source_uris)},
        external_data=ExternalData(**column_file("listed", "source_uri", source_uris)),
    )
    return {str(r["source_uri"]): [str(d) for d in r["inputs"]] for r in rows}


# The rows of the (source, version) pairs `{rows}` binds, in one namespace, of any model,
# in each table a version's chunk rows leave: `loom.chunks`, then the coded copy of their
# vectors. The retired-version purge names the model too (`retired_purge._OF_VERSIONS`).
_DOC_VERSIONS = "(source_uri, doc_version) IN {rows:Array(Tuple(String, UInt64))}"
_OF_DOC_VERSIONS = f"WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {_DOC_VERSIONS}"


async def delete_versions(
    org: str,
    namespace: str,
    versions: Sequence[tuple[str, int]],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Delete the chunk rows of these (source, version) pairs: a write's own chunks of a
    document an erasure removed since it was read, so its text and author do not outlive
    the erasure as retired rows. The copies of their vectors (`loom.chunk_ivf`), with the
    clusters that hold one recorded for a re-centre (`vector_recentre.delete_recorded`),
    and their postings (`chunk_terms.delete_versions`) follow them."""
    if not versions:
        return
    client = ch or _default_client()
    rows = {"rows": [(u, int(v)) for u, v in versions]}
    params = {"org": org, "ns": namespace, **rows}
    await mutate_org(
        [org],
        f"DELETE FROM loom.chunks {_OF_DOC_VERSIONS} SETTINGS lightweight_deletes_sync = 2",
        params=params,
        client=client,
    )
    await vector_recentre.delete_recorded(
        org,
        namespace,
        lambda: mutate_org(
            [org],
            f"DELETE FROM loom.chunk_ivf {_OF_DOC_VERSIONS} SETTINGS lightweight_deletes_sync = 2",
            params=params,
            client=client,
        ),
        where=_DOC_VERSIONS,
        params=rows,
        ch=client,
    )
    await chunk_terms.delete_versions(org, namespace, versions, ch=client)


async def retire_versions(
    org: str,
    namespace: str,
    versions: Sequence[tuple[str, int]],
    *,
    embedding_models: Sequence[str],
    when: datetime,
    ch: _CHClient | None = None,
) -> None:
    """Retire these (source, version) pairs' chunks under each of `embedding_models`, in
    one statement: a write's own chunks of versions it did not publish, or a moved copy
    taken back. The supersession rows are written from the pairs, not read off
    loom.chunks, so they also retire rows of an insert that timed out and lands after
    them."""
    if not versions or not embedding_models:
        return
    ch = ch or _default_client()
    await ch.insert(
        SUPERSESSIONS_TABLE,
        [  # supersession rows, not chunk rows (which `build_chunk_rows` alone writes)
            dict(
                org=org,
                namespace=namespace,
                embedding_model=model,
                source_uri=uri,
                doc_version=int(version),
                superseded_at=when,
            )
            for model in embedding_models
            for uri, version in versions
        ],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def carry_retirements(embedding_model: str, *, ch: _CHClient | None = None) -> None:
    """Write every retirement another label holds again under `embedding_model`, one row
    a retired version, at the earliest time any label retired it: an embedding rebuild
    publishes the chunk rows of every label under its target's label, and a reader
    matches a retirement by the label of the chunk rows it reads. It names no org: the
    rebuild is the deployment's, and publishes every org's chunk rows at once. It reads
    the retirement table alone, which replaces on its key, so a second send leaves one
    row a version and label; it is sent with no deduplication token, since a retry
    groups the rows again and may cut its blocks elsewhere. A decision statement: a
    retirement it missed would be a version served."""
    ch = ch or _default_client()
    # The statement groups every row of the table: it takes the DDL class's deadline, where
    # the write deadline would stop the publication at the same statement on every retry
    # once the table is large. With `ch_timeout_ddl_s` 0 the scope sets nothing and the
    # write deadline stands.
    with statement_timeout(class_timeout_s("ddl")):
        await ch.execute(
            f"""
            INSERT INTO {SUPERSESSIONS_TABLE}
                (org, namespace, embedding_model, source_uri, doc_version, superseded_at)
            SELECT org, namespace, {{label:String}}, source_uri, doc_version, min(superseded_at)
            FROM {SUPERSESSIONS_TABLE}
            GROUP BY org, namespace, source_uri, doc_version
            HAVING countIf(embedding_model != {{label:String}}) > 0
            """,
            params={"label": embedding_model},
            settings=decision_settings(),
            dedup=False,
        )


async def mark_docs_superseded(
    org: str,
    namespace: str,
    before: Mapping[str, int],
    *,
    when: datetime | None = None,
    ch: _CHClient | None = None,
) -> None:
    """Bulk variant of `mark_doc_superseded(before_version=...)`: for each source in
    `before`, retire its chunk versions older than `before[source_uri]`, in one
    statement."""
    if not before:
        return
    ch = ch or _default_client()
    uris = sorted(before)
    await _record_supersessions(
        ch,
        [
            "source_uri IN {uris:Array(String)}",
            "doc_version < arrayElement({befores:Array(UInt64)},"
            " indexOf({uris:Array(String)}, source_uri))",
        ],
        {"org": org, "ns": namespace, "uris": uris, "befores": [int(before[u]) for u in uris]},
        when,
    )


def _excluded(exclude: Callable[[dict[str, Any]], str] | None, params: dict[str, Any]) -> str:
    """` AND <term>` for the rows a scan leaves out, its values set in `params`; ''
    when it leaves out none."""
    term = exclude(params) if exclude is not None else ""
    return f" AND {term}" if term else ""


async def find_doc_duplicate_clusters(
    org: str,
    namespace: str,
    *,
    limit: int = 50,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[DocDuplicateCluster]:
    """List live docs grouped by `content_sha256` where the cluster
    has more than one distinct `source_uri`. Excludes empty hashes.
    Ordered by cluster size desc. `exclude` sets its values in the statement's
    parameters and returns a term over `namespace` and `source_uri` for the rows the
    scan leaves out; '' leaves out none. The scan reads the namespace by its names, so it
    holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`).
    """
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "lim": int(limit)}
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    names = label_scope.namespaces_sql(label, params)
    rows = await ch.query_all(
        f"""
        SELECT
            content_sha256,
            count() AS doc_count,
            groupArray(50)((doc_id, source_uri, title, ingested_at)) AS docs
        FROM loom.documents FINAL
        WHERE org = {{org:String}}
          AND {names}
          AND superseded_at IS NULL
          AND content_sha256 != ''{_excluded(exclude, params)}
        GROUP BY content_sha256
        HAVING uniqExact(source_uri) > 1
        ORDER BY doc_count DESC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return cast(list[DocDuplicateCluster], rows)


async def find_chunk_duplicate_clusters(
    org: str,
    namespace: str,
    *,
    limit: int = 50,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[ChunkDuplicateCluster]:
    """List chunks grouped by `content_sha256` where the cluster spans
    more than one `source_uri` — the boilerplate-overlap signal. Higher
    cardinality than doc clustering, so callers opt in. `exclude` is
    `find_doc_duplicate_clusters`'s. The retirements are read in every namespace the label
    condition reads (`label_scope.read_names`). The scan reads the namespace by its names,
    so it holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`).
    """
    ch = ch or _default_client()
    scope = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, scope)
    params: dict[str, Any] = {
        "org": org,
        "nss": label_scope.read_names(scope),
        "lim": int(limit),
    }
    names = label_scope.namespaces_sql(scope, params)
    rows = await ch.query_all(
        f"""
        SELECT
            content_sha256,
            count() AS chunk_count,
            uniqExact(source_uri) AS uri_count,
            groupArray(20)((source_uri, chunk_idx)) AS samples
        FROM loom.chunks
        WHERE org = {{org:String}}
          AND {names}
          AND {live_chunk_sql(namespaces="nss")}
          AND content_sha256 != ''"""
        + _excluded(exclude, params)
        + """
        GROUP BY content_sha256
        HAVING uri_count > 1
        ORDER BY chunk_count DESC
        LIMIT {lim:UInt32}
        """,
        params=params,
    )
    return cast(list[ChunkDuplicateCluster], rows)


async def find_doc_by_content_sha256(
    org: str,
    namespace: str,
    content_sha256: str,
    *,
    excluding_source_uri: str = "",
    ch: _CHClient | None = None,
) -> DocHashMatch | None:
    """Find a live document matching this content hash under a
    *different* source_uri (cross-URI duplication detection).

    Excludes the current upsert's own source_uri (no self-match) and
    empty `content_sha256` (a row without a hash must not match a non-empty
    hash). Returns first match by ingested_at DESC, or None. The read scans the namespace
    by its names, so it holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`).
    """
    if not content_sha256:
        return None
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "sha": content_sha256, "ex": excluding_source_uri}
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    names = label_scope.namespaces_sql(label, params)
    row = await ch.query_one(
        f"""
        SELECT source_uri, doc_id, title, ingested_at
        FROM loom.documents FINAL
        WHERE org = {{org:String}}
          AND {names}
          AND content_sha256 = {{sha:String}}
          AND content_sha256 != ''
          AND source_uri != {{ex:String}}
          AND superseded_at IS NULL
        ORDER BY ingested_at DESC
        LIMIT 1
        """,
        params=params,
    )
    return cast(DocHashMatch | None, row)


async def count_matching_chunk_hashes(
    org: str,
    namespace: str,
    chunk_hashes: list[str],
    *,
    excluding_source_uri: str = "",
    ch: _CHClient | None = None,
) -> int:
    """Count live chunks whose `content_sha256` is in `chunk_hashes` and
    that live under a *different* source_uri than the current upsert —
    the boilerplate-overlap signal. Pure metadata; storage stays
    per-document. Only the chunks the request's label condition admits count, as
    `find_doc_by_content_sha256` finds a document, with the retirements of every name the
    condition reads (`label_scope.read_names`). The count scans the namespace by its
    names, so it holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`).
    """
    non_empty = [h for h in chunk_hashes if h]
    if not non_empty:
        return 0
    ch = ch or _default_client()
    scope = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, scope)
    params: dict[str, Any] = {
        "org": org,
        "nss": label_scope.read_names(scope),
        "hashes": non_empty,
        "ex": excluding_source_uri,
    }
    names = label_scope.namespaces_sql(scope, params)
    row = await ch.query_one(
        f"""
        SELECT count() AS n
        FROM loom.chunks
        WHERE org = {{org:String}}
          AND {names}
          AND content_sha256 IN {{hashes:Array(String)}}
          AND source_uri != {{ex:String}}
          AND {live_chunk_sql(namespaces="nss")}
        """,
        params=params,
    )
    return int(row["n"]) if row else 0


async def insert_chunks(
    rows: list[ChunkInsertRow],
    *,
    ch: _CHClient | None = None,
) -> int:
    """Bulk insert, committed before it returns, so chunks are immediately visible to
    the next search. The view `loom.chunk_terms_mv` writes each chunk's postings inside
    the insert, so it is sent with `mirrored_insert_settings`: a retry of the batch is
    dropped on loom.chunks and still completes a view write that failed.
    """
    ch = ch or _default_client()
    if not rows:
        return 0
    await ch.insert(
        "loom.chunks",
        cast(list[dict[str, Any]], rows),
        settings=mirrored_insert_settings(),
    )
    return len(rows)


def column_file(name: str, column: str, values: Iterable[str]) -> dict[str, Any]:
    """`ExternalData` file arguments for the table `name` of one String `column`, as JSON
    lines, so a value of any bytes travels whole."""
    return {
        "file_name": name,
        "data": "\n".join(json.dumps({column: v}) for v in values).encode(),
        "fmt": "JSONEachRow",
        "structure": [f"{column} String"],
    }

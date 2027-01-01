"""Knowledge writes as batches of their namespace's content writers, under the Postgres
authority (docs/architecture/content-writers.md#knowledge-writes). Postgres mode only:
ClickHouse-only and Loom Lite never import this module, and no op calls it yet: the switch
to content shards routes each knowledge write here.

`commit` takes what the Postgres commit (`pg_documents.commit`) takes, one namespace's
document rows (`documents.build_document_row`), each over the content version its writer
read, with the chunker's cut of each row that stores new text, and submits one entry a row
(`content_writer.submit`):

- a row with a cut writes a new version (`Op.WRITE`): its segments from the chunker's
  windows, with their contexts and the row's hidden spans, under the access group its list
  names, which the writer interns; with the per-document rows it carries, sealed by the
  writer under the version's document key, and an upload's original, sealed under the
  namespace's source-0 sealing subkey (`document_blobs`);
- a row that keeps its text changes the head (`Op.METADATA`): its plain columns, its sealed
  metadata and its group;
- a tombstone deletes the head's version (`Op.DELETE`).

`restore` makes a deleted version live again, indexing its segments again, and the writer
codes its kept vectors again (`Op.RESTORE`). `move` writes a document to another namespace,
then deletes it from its own, two batches, so a crash between them leaves two copies and
never none; a delete that finds the source erased takes the copy back. `carry` writes the
per-document rows of a stored version alone (`Op.CARRY`).

A refusal answers as the Postgres commit does: 409 `HeadMoved` for a head past the one read,
404 `DocumentErased`, 423 `LEGAL_HOLD` for a held tombstone or a held document's dropped
`source:<name>` tag, 503 `HOLDS_UNREADABLE` when the holds could not be read or more are
active than a build takes (the writer's step 2), and 409 `QUOTA_EXCEEDED`. Each row is its
own entry of the batch, so a refusal of one leaves the other rows of the call written.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, Final

from server.core import content_directory, naming, pg
from server.core.errors import HoldsUnreadableError, LegalHoldError
from server.knowledge.app import content_quotas, content_writer
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain import content_seal, segments
from server.knowledge.domain.access_list import from_json
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_batch import Entry, Op, Read, Refusal, StoredHead
from server.knowledge.domain.content_seal import DIRECT, SealingKey, doc_address
from server.knowledge.domain.extract.structural import StructuralChunk
from server.knowledge.domain.hidden_text import ChunkMark, spans_of
from server.knowledge.domain.legal_holds import unreadable_message
from server.knowledge.domain.segments import Segment
from server.knowledge.store import access_groups as group_store
from server.knowledge.store import content_cutover as cutover_store
from server.knowledge.store import shard_segments, shard_writes, source_keys
from server.knowledge.store.pg_documents import DocumentErased, HeadMoved

# not a setting: the largest part of an original a `document_blobs` row holds
ORIGINAL_PART_BYTES: Final = 64 << 20
_QUOTAS: Final = frozenset(
    {Refusal.QUOTA_DOCUMENTS, Refusal.QUOTA_STORED_BYTES, Refusal.QUOTA_WRITTEN_BYTES}
)
_NONE: Final[Mapping[str, Any]] = MappingProxyType({})
# The wording of the store's own hold refusal, below authorization: it names no hold.
_HELD: Final = "A namespace admin has preserved this document, so it can't be deleted or moved now."

# A turn's per-document rows, by table (`content_batch.PER_DOCUMENT`), each row as its shard
# stores it less its namespace's ids and names and its version's columns, which the writer
# fills in, with each sealed column plain.
Carried = Mapping[str, Sequence[Mapping[str, Any]]]


@dataclass(frozen=True)
class Text:
    """A new version's text as its chunker cut it: the text chunker's chunks or an extracted
    file's block chunks, and each chunk's hidden-text mark (None: all visible). Each chunk's
    embedding context is its own (`context`)."""

    chunks: Sequence[Chunk] | Sequence[StructuralChunk]
    marks: Sequence[ChunkMark] | None = None


def text_segments(row: Mapping[str, Any], text: Text) -> list[Segment]:
    """The segments of `row`'s text cut by `text`'s windows, with the hidden passages its
    `hidden_json` holds, as the cutover copy cuts a head's."""
    content = str(row["content"])
    hidden = spans_of(str(row.get("hidden_json") or ""))
    blocks = [c for c in text.chunks if isinstance(c, StructuralChunk)]
    if blocks:
        return segments.of_blocks(content, blocks, text.marks, hidden)
    chunks = [c for c in text.chunks if isinstance(c, Chunk)]
    return segments.of_chunks(content, chunks, text.marks, hidden)


def original_rows(
    data: bytes,
    key: SealingKey,
    org_id: int,
    ns_id: int,
    row: Mapping[str, Any],
    hold_no: int = 0,
) -> tuple[dict[str, Any], ...]:
    """The `document_blobs` rows of an original `data`, written by `row`'s writer: its parts
    of at most `ORIGINAL_PART_BYTES`, each sealed at its place under `key`, the namespace's
    source-0 sealing subkey, or with `hold_no` that hold's (`content_seal.hold_sealing_key`),
    and the size of the whole original on each, so a read knows when it holds every part."""
    sha = hashlib.sha256(data).hexdigest()
    parts = [data[i : i + ORIGINAL_PART_BYTES] for i in range(0, len(data), ORIGINAL_PART_BYTES)]
    who = {c: str(row.get(c) or "-") for c in ("agent", "user_id", "session_id")}
    return tuple(
        {
            **who,
            "sha256": sha,
            "hold_no": hold_no,
            "part": n,
            "data": content_seal.seal_original(
                part, key, content_seal.original_place(org_id, ns_id, sha, hold_no, n)
            ),
            "size": len(data),
        }
        for n, part in enumerate(parts or [b""])
    )


async def commit(
    rows: Sequence[Mapping[str, Any]],
    *,
    over: Mapping[str, int],
    texts: Mapping[str, Text] = _NONE,
    built_from: Sequence[tuple[str, int]] = (),
    carried: Mapping[str, Carried] = _NONE,
    originals: Mapping[str, bytes] = _NONE,
    sync: Sequence[Mapping[str, Any]] = (),
) -> None:
    """Write `rows`, document rows of one namespace, one a source, each over the content
    version `over[source_uri]` its writer read (0: none), as one batch of entries (the
    module's kinds). `texts`: the cut of each source whose row stores new text.
    `built_from`: the (source_uri, content_version) of each document of the namespace the
    rows carry columns from, refused once an erasure removed it. `carried`: each written
    source's per-document rows, and `originals` its upload's bytes. `sync`: a source turn's
    `sync_entries` rows (`shard_sync.entry_rows`), which the batch inserts once its heads
    landed. HeadMoved before anything is sent for a source whose head is not the version its
    writer read."""
    if not rows:
        return
    org, namespace = str(rows[0]["org"]), str(rows[0]["namespace"])
    if any((r["org"], r["namespace"]) != (org, namespace) for r in rows):
        raise ValueError("one commit holds one namespace's rows")
    by_uri = {str(r["source_uri"]): r for r in rows}
    if len(by_uri) != len(rows):
        raise ValueError("one commit holds one row per source")
    if set(carried) - set(texts) or set(originals) - set(texts):
        raise ValueError("a row carries per-document rows and an original with its new text")
    entry = await _entry(org, namespace)
    heads = await _heads(entry, list(by_uri))
    changed = [u for u, r in by_uri.items() if r.get("superseded_at") is None]
    sources = await cutover_store.sources(org, namespace) if changed else cc.Sources()
    key = await _sealing_key(entry) if originals else None
    pairs = tuple((doc_address(u), int(v)) for u, v in built_from)
    entries: list[Entry] = []
    for uri, row in by_uri.items():
        read = _read(uri, heads.get(uri), int(over.get(uri, 0)))
        if row.get("superseded_at") is not None:
            entries.append(Entry(uri, Op.DELETE, over=read, content_version=_acted_on(uri, over)))
            continue
        source_id, classified = cc.source_of(row.get("tags") or (), uri, sources)
        group = cc.document_group(entry.ns_id, source_id, row, classified)
        head = {
            **cc.head_columns(row),
            "revision": int(row.get("revision") or 0),
            "content_sha256": str(row.get("content_sha256") or ""),
            "access_checked_at": _checked_at(row) if group.access_json else "",
        }
        common: dict[str, Any] = {
            "over": read,
            "built_from": pairs,
            "revision": head["revision"],
            "content_sha256": head["content_sha256"],
            "head": head,
            "sealed": cc.sealed_fields(row),
            "group": group,
            "source_id": source_id,
        }
        text = texts.get(uri)
        if text is None:
            entries.append(Entry(uri, Op.METADATA, content_version=_acted_on(uri, over), **common))
            continue
        found = text_segments(row, text)
        kept = {t: tuple(r) for t, r in carried.get(uri, {}).items()}
        if uri in originals:
            assert key is not None
            kept["document_blobs"] = original_rows(
                originals[uri], key, entry.org_id, entry.ns_id, row
            )
        entries.append(
            Entry(
                uri,
                Op.WRITE,
                segments=tuple(found),
                contexts=tuple(c.context for c in text.chunks),
                rows=kept,
                **common,
            )
        )
    if sync:
        entries[0] = replace(entries[0], sync=tuple(sync))
    await _submit(entry, entries)


async def restore(org: str, namespace: str, source_uri: str, content_version: int) -> None:
    """Make version `content_version` of `source_uri`, its deleted head, live again, under
    the group its head names: the batch indexes its segments again, and codes its kept
    vectors. HeadMoved when the document's head is not that deleted version; DocumentErased
    when its text no longer opens."""
    entry = await _entry(org, namespace)
    head = (await _heads(entry, [source_uri])).get(source_uri)
    if head is None or head.content_version != content_version or head.state != "deleted":
        raise HeadMoved(source_uri)
    found = await shard_segments.versions_at(org, namespace, {source_uri: (content_version, False)})
    version = found.get(source_uri)
    if version is None:
        raise DocumentErased()
    shard = await content_directory.writer_client(entry.shard_of(head.doc_key))
    gid = bytes(head.row["access_group"])
    group = (await group_store.stored_groups(shard, entry.org_id, entry.ns_id, {gid})).get(gid)
    if group is None:
        raise RuntimeError("a stored version's access group is not on its shard")
    restored = Entry(
        source_uri,
        Op.RESTORE,
        over=Read(head.content_version, head.head_version),
        content_version=content_version,
        segments=tuple(version.segments),
        contexts=tuple(s.context for s in version.segments),
        group=group,
    )
    await _submit(entry, [restored])


async def move(
    copy: Mapping[str, Any],
    tombstone: Mapping[str, Any],
    *,
    copy_over: int,
    source_over: int,
    text: Text,
    carried: Carried | None = None,
    original: bytes | None = None,
) -> None:
    """Move a document to another namespace: write `copy`, its row in the target namespace
    with its cut `text`, over the version `copy_over` read there, then `tombstone`, its
    tombstone in its own, over `source_over`. A crash between the two batches leaves both
    copies. When the delete finds the source erased, the copy is taken back, and the move
    answers DocumentErased; any other refusal of the delete leaves both copies."""
    uri = str(copy["source_uri"])
    await commit(
        [copy],
        over={uri: copy_over},
        texts={uri: text},
        carried={uri: carried} if carried else {},
        originals={uri: original} if original is not None else {},
    )
    try:
        await commit([tombstone], over={str(tombstone["source_uri"]): source_over})
    except DocumentErased:
        await _take_back(copy)
        raise


async def carry(
    org: str, namespace: str, source_uri: str, content_version: int, rows: Carried
) -> None:
    """Write the per-document `rows` of version `content_version` of `source_uri` alone,
    sealed under that version's document key, so they reach the batch log. HeadMoved for a
    version with no head; DocumentErased once its key is gone."""
    entry = await _entry(org, namespace)
    kept = {t: tuple(r) for t, r in rows.items()}
    await _submit(entry, [Entry(source_uri, Op.CARRY, content_version=content_version, rows=kept)])


# -- reads
# -----------------------------------------------------------------------------------


async def _entry(org: str, namespace: str) -> content_directory.Entry:
    """The namespace's directory row: from the cache, or read again to refuse a `dropping`
    or `restoring` namespace, or one with no row, as a writer's take refuses it."""
    placed = (await content_directory.resolve(org, [namespace])).placed.get(namespace)
    return placed if placed is not None else await content_directory.read_for_write(org, namespace)


async def _heads(
    entry: content_directory.Entry, uris: Sequence[str]
) -> dict[str, StoredHead | None]:
    """Each source's head as the writer's step 1 reads it, on the writer service of its
    shard: None for a document with none (never written, erased or taken back)."""
    by_shard: dict[int, list[bytes]] = defaultdict(list)
    for uri in uris:
        key = doc_address(uri)
        by_shard[entry.shard_of(key)].append(key)
    found: list[StoredHead] = []
    for shard, keys in sorted(by_shard.items()):
        client = await content_directory.writer_client(shard)
        found += await shard_writes.heads_of(client, entry.org_id, entry.ns_id, keys)
    docs = cb.by_document(found)
    return {uri: cb.current(docs.get(doc_address(uri), [])) for uri in uris}


def _read(uri: str, head: StoredHead | None, over: int) -> Read | None:
    """The head an entry of `uri` is built on: its head, when that is the version its writer
    read, or none when it has none. HeadMoved for any other head: a write of the source
    landed since the read."""
    if head is None:
        return None
    if head.content_version != over:
        raise HeadMoved(uri)
    return Read(head.content_version, head.head_version)


def _acted_on(uri: str, over: Mapping[str, int]) -> int:
    """The version a head change or a delete of `uri` acts on: the one its writer read.
    HeadMoved when it read none, as the document is not the one it read."""
    version = int(over.get(uri, 0))
    if version <= 0:
        raise HeadMoved(uri)
    return version


def _checked_at(row: Mapping[str, Any]) -> str:
    """When the row's list was read, which the head keeps beside its group."""
    return from_json(str(row.get("access_json") or "")).checked_at


async def _sealing_key(entry: content_directory.Entry) -> SealingKey:
    """The namespace's source-0 sealing subkey, made by Postgres where it has none, under
    the org's key lock, which an erasure that deletes keys takes too: one that deletes it
    after leaves the original sealed under a key nothing opens. DocumentErased when the
    namespace takes no writes, as the writer refuses a write whose key it cannot read."""
    address = (entry.namespace, DIRECT)
    async with pg.transaction() as conn:
        found = (await source_keys.writer_keys(conn, entry.org, [address])).get(address)
    if found is None:
        raise DocumentErased()
    _, sealing = content_seal.subkeys(found[1])
    return sealing


# -- the batch
# -------------------------------------------------------------------------------


async def _submit(entry: content_directory.Entry, entries: Sequence[Entry]) -> None:
    """Write `entries` in one synchronous batch, and raise for what it refused."""
    _raise_refused(entry, entries, await content_writer.submit(entry, entries))


def _raise_refused(
    entry: content_directory.Entry, entries: Sequence[Entry], refusals: Sequence[Refusal | None]
) -> None:
    """The error the batch's refusals answer, as the Postgres commit words each: a hold's
    first, naming every held document, then unread holds, then the first other refusal."""
    refused = [(e, r) for e, r in zip(entries, refusals, strict=True) if r is not None]
    if not refused:
        return
    held = [e.source_uri for e, r in refused if r is Refusal.HELD]
    if held:
        raise LegalHoldError(
            _HELD,
            namespace=naming.target_of(entry.namespace),
            source_uri=held[0],
            held=held,
            held_count=len(held),
        )
    unread = [e for e, r in refused if r is Refusal.HOLDS_UNREADABLE]
    if unread:
        verb = "delete" if any(e.op is Op.DELETE for e in unread) else "retag"
        raise HoldsUnreadableError(unreadable_message(verb))
    e, r = refused[0]
    if r is Refusal.ERASED:
        raise DocumentErased()
    if r in _QUOTAS:
        raise content_quotas.exceeded(entry.org, r, e)
    raise HeadMoved(e.source_uri)


async def _take_back(copy: Mapping[str, Any]) -> None:
    """Take back the version `move` wrote of `copy`, while it is still the document's head:
    a later write of the address keeps its own."""
    org, namespace, uri = str(copy["org"]), str(copy["namespace"]), str(copy["source_uri"])
    entry = await _entry(org, namespace)
    head = (await _heads(entry, [uri])).get(uri)
    if head is None or head.state != "live":
        return
    if (head.revision, head.content_sha256) != (
        int(copy.get("revision") or 0),
        str(copy.get("content_sha256") or ""),
    ):
        return
    back = Entry(
        uri,
        Op.TAKE_BACK,
        over=Read(head.content_version, head.head_version),
        content_version=head.content_version,
    )
    await content_writer.submit(entry, [back])


__all__ = [
    "ORIGINAL_PART_BYTES",
    "Carried",
    "Text",
    "carry",
    "commit",
    "move",
    "original_rows",
    "restore",
    "text_segments",
]

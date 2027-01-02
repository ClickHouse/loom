"""Knowledge writes as batches of their namespace's content writers, under the Postgres
authority (docs/architecture/content-writers.md#knowledge-writes). Postgres mode only:
ClickHouse-only and Loom Lite never import this module, and no op calls it yet.

Each row of a call is its own entry of the batch, so a refusal of one row leaves the call's
other rows written: `commit` answers the refusals by row, and the caller answers each.
`insert_many` and `insert_one` are the shard writes of `documents.insert_many` and
`insert_one`: main's checks before the store's, then `commit`.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final

from server.core import content_directory, naming, pg
from server.core.datetimes import to_naive_utc_second
from server.core.errors import (
    BackendUnavailableError,
    ErasureRunningError,
    HoldsUnreadableError,
    LegalHoldError,
)
from server.core.shielded import to_its_end
from server.knowledge.app import content_quotas, content_writer
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain import content_seal, segments
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_batch import Entry, Op, Read, Refusal, StoredHead
from server.knowledge.domain.content_seal import DIRECT, SealingKey, doc_address
from server.knowledge.domain.document_gate import DocumentAdmission
from server.knowledge.domain.extract.structural import StructuralChunk
from server.knowledge.domain.hidden_text import ChunkMark, spans_of
from server.knowledge.domain.legal_holds import PRESERVED, unreadable_message
from server.knowledge.domain.segments import Segment
from server.knowledge.store import access_groups as group_store
from server.knowledge.store import chunks as chunks_store
from server.knowledge.store import content_cutover as cutover_store
from server.knowledge.store import erasure_hold, shard_segments, shard_writes, source_keys
from server.knowledge.store.pg_documents import DocumentErased, HeadMoved

# not a setting: the largest part of an original a `document_blobs` row holds
ORIGINAL_PART_BYTES: Final = 64 << 20
_QUOTAS: Final = frozenset(
    {Refusal.QUOTA_DOCUMENTS, Refusal.QUOTA_STORED_BYTES, Refusal.QUOTA_WRITTEN_BYTES}
)
_NONE: Final[Mapping[str, Any]] = MappingProxyType({})
# A move's tombstone refused with nothing of it sent: the move takes its copy back, as
# main's move does on the store's refusals (`writes.STORE_REFUSALS`). An erasure of the
# source's namespace refuses it as an unfinished erasure refuses main's, and erases the copy
# as an erased source does (`_take_back`).
MOVE_REFUSALS: Final = (
    HeadMoved,
    DocumentErased,
    LegalHoldError,
    HoldsUnreadableError,
    ErasureRunningError,
)

# A turn's per-document rows, by table (`content_batch.PER_DOCUMENT`), each row as its shard
# stores it less its namespace's ids and names and its version's columns, which the writer
# fills in, with each sealed column plain.
Carried = Mapping[str, Sequence[Mapping[str, Any]]]


@dataclass(frozen=True)
class Text:
    """A new version's text as its chunker cut it: the text chunker's `chunks`, or an
    extracted file's `blocks`, and each chunk's hidden-text mark (None: all visible). Each
    chunk's embedding context is its own (`context`). ValueError unless it holds one of
    the two."""

    chunks: Sequence[Chunk] = ()
    blocks: Sequence[StructuralChunk] = ()
    marks: Sequence[ChunkMark] | None = None

    def __post_init__(self) -> None:
        if bool(self.chunks) == bool(self.blocks):
            raise ValueError("a text is cut into chunks or into blocks")

    @property
    def contexts(self) -> tuple[str, ...]:
        return tuple(c.context for c in (self.blocks or self.chunks))


def text_segments(row: Mapping[str, Any], text: Text) -> list[Segment]:
    """The segments of `row`'s text cut by `text`'s windows, with the hidden passages its
    `hidden_json` holds and each section's noise label, as main's chunk rows label it."""
    content = str(row["content"])
    hidden = spans_of(str(row.get("hidden_json") or ""))
    title, metadata = str(row.get("title") or ""), str(row.get("metadata") or "")
    if text.blocks:
        noise = chunks_store.noise_flags(title, text.blocks, metadata)
        return segments.of_blocks(content, text.blocks, text.marks, hidden, noise)
    noise = chunks_store.noise_flags(title, text.chunks, metadata)
    return segments.of_chunks(content, text.chunks, text.marks, hidden, noise)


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
    originals: Mapping[str, Sequence[bytes]] = _NONE,
    sync: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Exception]:
    """Write `rows`, the document rows of one namespace that the Postgres commit
    (`pg_documents.commit`) takes, one a source, each over the content version
    `over[source_uri]` its writer read (0: none), as one batch. A row with a cut in `texts`
    writes a new version (`Op.WRITE`) with the per-document rows `carried` names for it and
    the originals it serves in `originals` (an upload's file and its extraction artifact);
    a tombstone deletes the version read (`Op.DELETE`); any other row changes its head
    (`Op.METADATA`). Each row's times are kept to the second, as main's head keeps them.
    `built_from`: the (source_uri, content_version) of each document of the namespace the
    rows carry columns from. `sync`: a source turn's `sync_entries` rows
    (`shard_sync.entry_rows`), which the batch inserts after its heads whatever its rows'
    refusals; a turn with no rows passes them to `sync_turn`.

    The error of each row refused, by source address, as the Postgres commit words it, {}
    when every row was written. Raises HeadMoved, having sent nothing, for a source whose
    head is not the version its writer read."""
    if not rows:
        if sync:
            raise ValueError("a turn's sync entries with no document row go by sync_turn")
        return {}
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
        row = _as_stored(row)
        source_id, classified = cc.source_of(row.get("tags") or (), uri, sources)
        group = cc.document_group(entry.ns_id, source_id, row, classified)
        head = {
            **cc.head_columns(row),
            "revision": int(row.get("revision") or 0),
            "content_sha256": str(row.get("content_sha256") or ""),
            "access_checked_at": cc.checked_at(group, row),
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
        kept = {t: tuple(r) for t, r in carried.get(uri, {}).items()}
        if uri in originals:
            assert key is not None
            kept["document_blobs"] = tuple(
                r
                for data in originals[uri]
                for r in original_rows(data, key, entry.org_id, entry.ns_id, row)
            )
        found = text_segments(row, text)
        entries.append(
            Entry(uri, Op.WRITE, segments=tuple(found), contexts=text.contexts, rows=kept, **common)
        )
    if sync:
        # Beside the first row, in its batch: after that batch's heads.
        entries.append(Entry(entries[0].source_uri, Op.SYNC, sync=tuple(sync)))
    return await _submit(entry, entries)


async def insert_many(
    rows: Sequence[Mapping[str, Any]],
    *,
    admission: DocumentAdmission,
    over: Mapping[str, int],
    texts: Mapping[str, Text] = _NONE,
    built_from: Sequence[tuple[str, int]] = (),
    carried: Mapping[str, Carried] = _NONE,
    originals: Mapping[str, Sequence[bytes]] = _NONE,
) -> dict[str, Exception]:
    """`documents.insert_many` on the rows' content shard: main's checks, then `commit`.
    A live row `admission` does not name refuses the call (503) and an unfinished erasure
    that may reach the namespace refuses it (ErasureUnfinished), both before anything is
    sent, as main refuses them. Main reads the erasure in its commit's transaction; here
    the writer's batch follows the read. The rest are refused by row: a held tombstone in
    the writer's hold check and an org past a limit in its quota check, where main's one
    transaction refuses the whole call. The error of each row refused, by source address."""
    if not rows:
        return {}
    if any(r.get("superseded_at") is None and not admission.admits(r) for r in rows):
        raise BackendUnavailableError("the document was not checked against the regression suites")
    org, namespace = str(rows[0]["org"]), str(rows[0]["namespace"])
    await erasure_hold.hold(org, namespace, what=erasure_hold.DOCUMENT_WRITE)
    return await commit(
        rows,
        over=over,
        texts=texts,
        built_from=built_from,
        carried=carried,
        originals=originals,
    )


async def insert_one(
    row: Mapping[str, Any],
    *,
    admission: DocumentAdmission,
    over: int,
    text: Text | None = None,
    built_from: Sequence[tuple[str, int]] = (),
    carried: Carried | None = None,
    originals: Sequence[bytes] = (),
) -> None:
    """`documents.insert_one` on the row's content shard: `insert_many` of one row over
    version `over`, its refusal raised."""
    uri = str(row["source_uri"])
    _raise_any(
        await insert_many(
            [row],
            admission=admission,
            over={uri: over},
            texts={uri: text} if text is not None else _NONE,
            built_from=built_from,
            carried={uri: carried} if carried else _NONE,
            originals={uri: originals} if originals else _NONE,
        )
    )


async def sync_turn(org: str, namespace: str, sync: Sequence[Mapping[str, Any]]) -> None:
    """Insert a source turn's `sync_entries` rows (`shard_sync.entry_rows`) that no document
    row goes with, one turn's source, in a batch of their own: a turn that changed only its
    maps. The turn's `shard_sync.put` follows once this returns."""
    if not sync:
        return
    entry = await _entry(org, namespace)
    # Any bucket may take them, since a read takes each key's newest row over all of the
    # namespace's shards; keying the address by source keeps one source's map-only turns in
    # one bucket.
    address = f"sync:{sync[0]['source_id']}"
    await content_writer.submit(entry, [Entry(address, Op.SYNC, sync=tuple(sync))])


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
    _raise_any(await _submit(entry, [restored]))


async def move(
    copy: Mapping[str, Any],
    tombstone: Mapping[str, Any],
    *,
    copy_over: int,
    source_over: int,
    text: Text,
    carried: Carried | None = None,
    originals: Sequence[bytes] = (),
) -> None:
    """Move a document to another namespace: write `copy`, its row in the target namespace
    with its cut `text`, over the version `copy_over` read there (none, a deleted document
    or an earlier move's copy: the op refuses a move over another live document, as main's
    does), then `tombstone`, its tombstone in its own, over `source_over`. A crash between
    the two batches leaves both copies. A refusal of the tombstone (`MOVE_REFUSALS`) takes
    the copy back and is raised; the delete and its take-back run to their end however the
    caller ends meanwhile."""
    uri = str(copy["source_uri"])
    _raise_any(
        await commit(
            [copy],
            over={uri: copy_over},
            texts={uri: text},
            carried={uri: carried} if carried else {},
            originals={uri: originals} if originals else {},
        )
    )
    await to_its_end(
        _delete_source(copy, tombstone, copy_over, source_over), name=f"content move {uri}"
    )


async def carry(
    org: str, namespace: str, source_uri: str, content_version: int, rows: Carried
) -> None:
    """Write the per-document `rows` of version `content_version` of `source_uri` alone,
    sealed under that version's document key, so they reach the batch log. HeadMoved for a
    version with no head row, or a withdrawn or taken-back one; DocumentErased for an
    erased one, or once its key is gone."""
    entry = await _entry(org, namespace)
    kept = {t: tuple(r) for t, r in rows.items()}
    carried = Entry(source_uri, Op.CARRY, content_version=content_version, rows=kept)
    _raise_any(await _submit(entry, [carried]))


# -- reads
# -----------------------------------------------------------------------------------


async def _entry(org: str, namespace: str) -> content_directory.Entry:
    """The namespace's directory row: from the cache, or read again to refuse a `dropping`
    or `restoring` namespace, or one with no row, as a writer's take refuses it."""
    placed = (await content_directory.resolve(org, [namespace])).placed.get(namespace)
    return placed if placed is not None else await content_directory.read_for_write(org, namespace)


async def _stored(
    entry: content_directory.Entry, uris: Sequence[str]
) -> dict[bytes, list[StoredHead]]:
    """The newest head row of each stored version of each source, by document, as the
    writer's step 1 reads them, on the writer service of its shard."""
    by_shard: dict[int, list[bytes]] = defaultdict(list)
    for uri in uris:
        key = doc_address(uri)
        by_shard[entry.shard_of(key)].append(key)
    found: list[StoredHead] = []
    for shard, keys in sorted(by_shard.items()):
        client = await content_directory.writer_client(shard)
        found += await shard_writes.heads_of(client, entry.org_id, entry.ns_id, keys)
    return cb.by_document(found)


async def _heads(
    entry: content_directory.Entry, uris: Sequence[str]
) -> dict[str, StoredHead | None]:
    """Each source's head, None for a document with none (never written, erased or taken
    back)."""
    docs = await _stored(entry, uris)
    return {uri: cb.current(docs.get(doc_address(uri), [])) for uri in uris}


def _as_stored(row: Mapping[str, Any]) -> dict[str, Any]:
    """`row` with each time to the second, as main's head keeps it (`pg_documents.encode_row`)
    and the cutover copies it: a shard head serves what a read of main's row would."""
    return {k: to_naive_utc_second(v) if isinstance(v, datetime) else v for k, v in row.items()}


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


async def _submit(entry: content_directory.Entry, entries: Sequence[Entry]) -> dict[str, Exception]:
    """Write `entries` in one synchronous batch: the error of each entry refused, by its
    source address."""
    refusals = await content_writer.submit(entry, entries)
    return {
        e.source_uri: _error(entry, e, r)
        for e, r in zip(entries, refusals, strict=True)
        if r is not None
    }


def _error(entry: content_directory.Entry, e: Entry, r: Refusal) -> Exception:
    """The error refusal `r` of `e` answers, as the Postgres commit words it."""
    # A held entry would have deleted its document or dropped its source tags.
    verb = "delete" if e.op is Op.DELETE else "retag"
    if r is Refusal.HELD:
        return LegalHoldError(
            PRESERVED[verb],
            namespace=naming.target_of(entry.namespace),
            source_uri=e.source_uri,
            held=[e.source_uri],
            held_count=1,
        )
    if r is Refusal.HOLDS_UNREADABLE:
        return HoldsUnreadableError(unreadable_message(verb))
    if r is Refusal.ERASED:
        return DocumentErased()
    if r in _QUOTAS:
        return content_quotas.exceeded(entry.org, r, e)
    return HeadMoved(e.source_uri)


def _raise_any(refused: Mapping[str, Exception]) -> None:
    """Raise the error of an entry refused, if any: for a call of one document."""
    if refused:
        raise next(iter(refused.values()))


async def _delete_source(
    copy: Mapping[str, Any], tombstone: Mapping[str, Any], copy_over: int, source_over: int
) -> None:
    """A move's tombstone, whose refusal takes the copy back and is raised."""
    try:
        _raise_any(await commit([tombstone], over={str(tombstone["source_uri"]): source_over}))
    except MOVE_REFUSALS as e:
        await _take_back(
            copy, copy_over, erased=isinstance(e, (DocumentErased, ErasureRunningError))
        )
        raise


async def _take_back(copy: Mapping[str, Any], copy_over: int, *, erased: bool) -> None:
    """Take back the versions `move` wrote of `copy` past `copy_over`, those of the copy's
    revision and text. When `erased` (the source was erased, or its namespace is being
    erased), each such version is erased, so the masking pass deletes its rows, which hold
    that text. Otherwise the copy is taken back while it is still the document's head, and
    its rows stay on the shard unserved; a later write of the address keeps its own."""
    org, namespace, uri = str(copy["org"]), str(copy["namespace"]), str(copy["source_uri"])
    entry = await _entry(org, namespace)
    own = (await _stored(entry, [uri])).get(doc_address(uri), [])
    copied = (int(copy.get("revision") or 0), str(copy.get("content_sha256") or ""))
    written = [
        h for h in own if h.content_version > copy_over and (h.revision, h.content_sha256) == copied
    ]
    if erased:
        back = [
            Entry(uri, Op.ERASE, content_version=h.content_version, erasure=True)
            for h in written
            if h.state != "erased"
        ]
    else:
        head = cb.current(own)
        current = None if head is None else head.content_version
        back = [
            Entry(
                uri,
                Op.TAKE_BACK,
                over=Read(h.content_version, h.head_version),
                content_version=h.content_version,
            )
            for h in written
            if h.content_version == current and h.state == "live"
        ]
    if back:
        await content_writer.submit(entry, back)


__all__ = [
    "MOVE_REFUSALS",
    "ORIGINAL_PART_BYTES",
    "Carried",
    "Text",
    "carry",
    "commit",
    "insert_many",
    "insert_one",
    "move",
    "original_rows",
    "restore",
    "sync_turn",
    "text_segments",
]

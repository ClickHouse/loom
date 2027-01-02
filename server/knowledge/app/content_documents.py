"""Knowledge writes as batches of their namespace's content writers, under the Postgres
authority (docs/architecture/content-writers.md#knowledge-writes). Postgres mode only:
ClickHouse-only and Loom Lite never import this module, and no op calls it yet.

Each row of a call is its own entry of the batch, so a refusal of one row leaves the call's
other rows written: `commit` answers the refusals by row, and the caller answers each.
`insert_many` and `insert_one` are the shard writes of `documents.insert_many` and
`insert_one`: before their batch they refuse a whole call where main refuses one. `copy`
and `take_back` are a move's copy and its take-back, `restore` and `drop_restored` a
restore's write-back and its undo under an erasure, and `put_sync` a source's sync state
with its members (docs/architecture/content-writers.md#shard-writes). `carry_many`,
`versions`, `readable` and `stored_rows` serve the effects' shard writes
(`content_effects`).
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final

from server.core import ch, content_directory, governance_journal, naming, pg, pg_cursors
from server.core.datetimes import to_naive_utc_second
from server.core.errors import (
    BackendUnavailableError,
    ErasureRunningError,
    ErasureUnfinished,
    HoldsUnreadableError,
    LegalHoldError,
)
from server.knowledge.app import content_holds, content_quotas, content_writer
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain import content_metering as cm
from server.knowledge.domain import content_seal, segments
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_batch import Entry, Op, Read, Refusal, StoredHead
from server.knowledge.domain.content_seal import DIRECT, SealingKey, doc_address
from server.knowledge.domain.document_gate import DocumentAdmission
from server.knowledge.domain.extract.structural import StructuralChunk
from server.knowledge.domain.hidden_text import VISIBLE, ChunkMark, spans_of
from server.knowledge.domain.legal_holds import PRESERVED, HeldSet, unreadable_message
from server.knowledge.domain.segments import Segment
from server.knowledge.store import access_groups as group_store
from server.knowledge.store import chunks as chunks_store
from server.knowledge.store import content_cutover as cutover_store
from server.knowledge.store import (
    erasure_hold,
    shard_carried,
    shard_originals,
    shard_segments,
    shard_sync,
    shard_writes,
    source_keys,
)
from server.knowledge.store.documents import NO_ORIGINAL
from server.knowledge.store.pg_documents import DocumentErased, HeadMoved

# not a setting: the largest part of an original a `document_blobs` row holds
ORIGINAL_PART_BYTES: Final = 64 << 20
_QUOTAS: Final = frozenset(
    {Refusal.QUOTA_DOCUMENTS, Refusal.QUOTA_STORED_BYTES, Refusal.QUOTA_WRITTEN_BYTES}
)
_NONE: Final[Mapping[str, Any]] = MappingProxyType({})
# A move's tombstone refused with nothing of it sent takes the copy back (`take_back`), as
# main's move does on `writes.STORE_REFUSALS`; one of `MOVE_ERASED` erases it. A namespace
# an erasure is dropping refuses it with ErasureRunningError, which main's store never raises.
MOVE_ERASED: Final = (DocumentErased, ErasureUnfinished, ErasureRunningError)
MOVE_REFUSALS: Final = (*MOVE_ERASED, HeadMoved, LegalHoldError, HoldsUnreadableError)

# A turn's per-document rows, by table (`content_batch.PER_DOCUMENT`), each row as its shard
# stores it less its namespace's ids and names and its version's columns, which the writer
# fills in, with each sealed column plain.
Carried = Mapping[str, Sequence[Mapping[str, Any]]]


@dataclass(frozen=True)
class Text:
    """A new version's text as its chunker cut it: the text chunker's `chunks`, or an
    extracted file's `blocks`, or a stored version's `segments` cut again as they are (a
    hidden-text recheck's copy of them), and each chunk's hidden-text mark (None: all
    visible). Each chunk's embedding context is its own (`context`). ValueError unless it
    holds one of the three."""

    chunks: Sequence[Chunk] = ()
    blocks: Sequence[StructuralChunk] = ()
    marks: Sequence[ChunkMark] | None = None
    segments: Sequence[Segment] = ()

    def __post_init__(self) -> None:
        if [bool(self.chunks), bool(self.blocks), bool(self.segments)].count(True) != 1:
            raise ValueError("a text is cut into chunks, into blocks or as stored segments")

    @property
    def contexts(self) -> tuple[str, ...]:
        return tuple(c.context for c in (self.blocks or self.chunks or self.segments))


def text_segments(row: Mapping[str, Any], text: Text) -> list[Segment]:
    """The segments of `row`'s text cut by `text`'s windows, with the hidden passages its
    `hidden_json` holds and each section's noise label, as main's chunk rows label it."""
    content = str(row["content"])
    hidden = spans_of(str(row.get("hidden_json") or ""))
    if text.segments:
        marks = text.marks or [VISIBLE] * len(text.segments)
        return segments.remarked(content, text.segments, marks, hidden)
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
    the originals it serves in `originals` (an upload's file and its extraction artifact); a
    tombstone deletes the version read (`Op.DELETE`), its sealed metadata the tombstone's;
    any other row changes its head (`Op.METADATA`). Each row's times are kept to the second,
    as main's head keeps them. `built_from`: the (source_uri, content_version) of each
    document of the namespace the rows carry columns from. `sync`: a source turn's
    `sync_entries` rows (`shard_sync.entry_rows`), which the batch inserts after its heads
    whatever its rows' refusals; a turn with no rows passes them to `sync_turn`.

    The error of each row refused, by source address, as the Postgres commit words it, {}
    when every row was written. Raises HeadMoved, having sent nothing, for a source whose
    head is not the version its writer read."""
    if not rows:
        if sync:
            raise ValueError("a turn's sync entries with no document row go by sync_turn")
        return {}
    if set(originals) - set(texts):
        raise ValueError("a row carries its originals with its new text")
    entry, docs = await _placed(rows, texts, carried)
    entries = await _entries(entry, docs, rows, over, texts, built_from, carried)
    entries = await _with_originals(entry, entries, rows, originals)
    if sync:
        # Beside the first row, in its batch: after that batch's heads.
        entries.append(Entry(entries[0].source_uri, Op.SYNC, sync=tuple(sync)))
    return await _submit(entry, entries)


async def _placed(
    rows: Sequence[Mapping[str, Any]], texts: Mapping[str, Text], carried: Mapping[str, Carried]
) -> tuple[content_directory.Entry, dict[bytes, list[StoredHead]]]:
    """The directory row of the namespace of `rows` and the stored heads of their documents.
    ValueError unless the rows are one namespace's, one a source, and a row carries
    per-document rows only with its new text."""
    org, namespace = str(rows[0]["org"]), str(rows[0]["namespace"])
    if any((r["org"], r["namespace"]) != (org, namespace) for r in rows):
        raise ValueError("one commit holds one namespace's rows")
    uris = [str(r["source_uri"]) for r in rows]
    if len(set(uris)) != len(uris):
        raise ValueError("one commit holds one row per source")
    if set(carried) - set(texts):
        raise ValueError("a row carries per-document rows with its new text")
    entry = await entry_of(org, namespace)
    return entry, await _stored(entry, uris)


async def _entries(
    entry: content_directory.Entry,
    docs: Mapping[bytes, Sequence[StoredHead]],
    rows: Sequence[Mapping[str, Any]],
    over: Mapping[str, int],
    texts: Mapping[str, Text],
    built_from: Sequence[tuple[str, int]],
    carried: Mapping[str, Carried],
) -> list[Entry]:
    """The batch entries of `rows` (`commit`) of namespace `entry`, built on their
    documents' stored heads `docs`, none with its originals yet. HeadMoved for a source
    whose head is not the version its writer read."""
    by_uri = {str(r["source_uri"]): r for r in rows}
    changed = [u for u, r in by_uri.items() if r.get("superseded_at") is None]
    sources = await cutover_store.sources(entry.org, entry.namespace) if changed else cc.Sources()
    pairs = tuple((doc_address(u), int(v)) for u, v in built_from)
    entries: list[Entry] = []
    for uri, row in by_uri.items():
        read = _read(uri, cb.current(docs.get(doc_address(uri), [])), int(over.get(uri, 0)))
        row = _as_stored(row)
        if row.get("superseded_at") is not None:
            # Its metadata, the delete's time among it, as main's tombstone head keeps it.
            acted_on = _acted_on(uri, over)
            sealed = cc.sealed_fields(row)
            entries.append(
                Entry(uri, Op.DELETE, over=read, content_version=acted_on, sealed=sealed)
            )
            continue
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
        found = text_segments(row, text)
        entries.append(
            Entry(uri, Op.WRITE, segments=tuple(found), contexts=text.contexts, rows=kept, **common)
        )
    return entries


async def _with_originals(
    entry: content_directory.Entry,
    entries: list[Entry],
    rows: Sequence[Mapping[str, Any]],
    originals: Mapping[str, Sequence[bytes]],
) -> list[Entry]:
    """`entries` with the originals each new version serves (`originals`, by source address)
    as its `document_blobs` rows, sealed under the namespace's source-0 sealing subkey."""
    if not originals:
        return entries
    key = await _sealing_key(entry)
    by_uri = {str(r["source_uri"]): r for r in rows}
    return [
        replace(
            e,
            rows={
                **e.rows,
                "document_blobs": tuple(
                    r
                    for data in originals[e.source_uri]
                    for r in original_rows(
                        data, key, entry.org_id, entry.ns_id, by_uri[e.source_uri]
                    )
                ),
            },
        )
        if e.op is Op.WRITE and e.source_uri in originals
        else e
        for e in entries
    ]


async def insert_many(
    rows: Sequence[Mapping[str, Any]],
    *,
    admission: DocumentAdmission,
    over: Mapping[str, int],
    texts: Mapping[str, Text] = _NONE,
    built_from: Sequence[tuple[str, int]] = (),
    carried: Mapping[str, Carried] = _NONE,
    originals_of: Callable[[Mapping[str, Any]], Awaitable[Sequence[bytes]]] | None = None,
) -> dict[str, Exception]:
    """`documents.insert_many` on the rows' content shard. Main's refusals of the whole call
    come first, in main's order, before anything is sent: a document a legal hold keeps
    that a tombstone deletes (`_refuse_held`), main's checks (`_checked`), a head that is
    not the version its writer read (HeadMoved), a source tag a hold keeps that a row drops,
    and a call that takes the org past a quota by what it adds in all
    (`content_quotas.refuse_call`). Then `originals_of` reads the originals each new version
    serves, a removal's governance records are written
    (`governance_journal.record_pending`), and `commit`'s batch is sent.

    Main reads the erasure, the heads, the holds and the count in one transaction; here the
    writer checks them again in its batch, so a head, a hold or a quota that changes after
    these reads refuses its own row alone, and the others are written. Each writer bucket
    checks its own part of the call, so an addition a deletion in another bucket makes room
    for carries it as `retiring` (`_freed_elsewhere`). A deletion its writer refuses leaves
    that addition written, and one whose batch commits before the addition is checked is
    counted twice, so another addition can take the org past its documents limit where main
    refuses it. The error of each row a writer refuses in its batch, by source address."""
    if not rows:
        return {}
    entry, docs = await _placed(rows, texts, carried)
    # Main refuses a held tombstone before it checks anything else (`documents._refuse_held`).
    await _refuse_held(entry, _deletions(rows, docs), docs)
    await _checked(rows, admission)
    entries = await _entries(entry, docs, rows, over, texts, built_from, carried)
    await _refuse_held(entry, [e for e in entries if e.op is not Op.DELETE], docs)
    await content_quotas.refuse_call(entry.org, entries, docs)
    entries = _freed_elsewhere(entry, entries, docs)
    originals: dict[str, Sequence[bytes]] = {}
    if originals_of is not None:
        for e, row in zip(entries, rows, strict=True):
            if e.op is Op.WRITE:
                originals[e.source_uri] = await originals_of(row)
    entries = await _with_originals(entry, entries, rows, originals)
    await governance_journal.record_pending()
    return await _submit(entry, entries)


async def insert_one(
    row: Mapping[str, Any],
    *,
    admission: DocumentAdmission,
    over: int,
    text: Text | None = None,
    built_from: Sequence[tuple[str, int]] = (),
    carried: Carried | None = None,
    originals_of: Callable[[Mapping[str, Any]], Awaitable[Sequence[bytes]]] | None = None,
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
            originals_of=originals_of,
        )
    )


def _freed_elsewhere(
    entry: content_directory.Entry,
    entries: Sequence[Entry],
    docs: Mapping[bytes, Sequence[StoredHead]],
) -> list[Entry]:
    """`entries` with an addition marked `retiring` for each document the call deletes in
    another writer bucket, so the org's documents limit counts the call in all, as main
    does: each bucket's writer counts its own part's deletions, and no other bucket's."""
    buckets = [content_directory.doc_bucket(e.doc_key, entry.writer_buckets) for e in entries]
    adds = [cm.entry_documents(e, docs.get(e.doc_key, [])) for e in entries]
    net: dict[int, int] = defaultdict(int)
    for bucket, n in zip(buckets, adds, strict=True):
        net[bucket] += n
    freed = -sum(n for n in net.values() if n < 0)
    marked = list(entries)
    for i, (bucket, n) in enumerate(zip(buckets, adds, strict=True)):
        if freed > 0 and n > 0 and net[bucket] > 0:
            marked[i] = replace(entries[i], retiring=1)
            net[bucket] -= 1
            freed -= 1
    return marked


def _deletions(
    rows: Sequence[Mapping[str, Any]], docs: Mapping[bytes, Sequence[StoredHead]]
) -> list[Entry]:
    """The deletion of the head of each document a tombstone of `rows` deletes, for the hold
    check (`cb.held`), before the rows' heads are checked against the versions their writers
    read. A delete entry must name a content version, so each names its head's; a tombstone
    of a document with no head deletes nothing, so it has no entry."""
    found = []
    for r in rows:
        uri = str(r["source_uri"])
        head = cb.current(docs.get(doc_address(uri), []))
        if r.get("superseded_at") is not None and head is not None:
            found.append(Entry(uri, Op.DELETE, content_version=head.content_version))
    return found


async def _refuse_held(
    entry: content_directory.Entry,
    entries: Sequence[Entry],
    docs: Mapping[bytes, Sequence[StoredHead]],
) -> None:
    """Refuse the whole call when a legal hold keeps a document one of `entries` would
    delete or strip of a source tag, by the rule the writer's batch checks (`cb.held`), as
    main refuses a held tombstone (`documents._refuse_held`): LegalHoldError naming every
    held document, or HoldsUnreadableError when the holds cannot be read. The holds are
    read only when an entry's answer depends on them."""
    own = {e.source_uri: docs.get(e.doc_key, []) for e in entries}
    if all(cb.held(e, own[e.source_uri], None) is None for e in entries):
        return
    holds = await _holds(entry)
    refused = [(e, r) for e in entries if (r := cb.held(e, own[e.source_uri], holds)) is not None]
    if refused:
        first, refusal = refused[0]
        raise _error(entry, first, refusal, held=[e.source_uri for e, _ in refused])


async def _holds(entry: content_directory.Entry) -> HeldSet | None:
    """The namespace's active holds as the writer's batch reads them (`content_holds.read`).
    None when they cannot be read, one does not parse or more are active than a build
    takes: every document is held."""
    try:
        return (await content_holds.read(entry)).held
    except Exception:  # noqa: BLE001 — an unread hold state holds every document, as on main
        return None


async def sync_turn(org: str, namespace: str, sync: Sequence[Mapping[str, Any]]) -> None:
    """Insert a source turn's `sync_entries` rows (`shard_sync.entry_rows`) that no document
    row goes with, one turn's source, in a batch of their own: a turn that changed only its
    maps. The turn's `shard_sync.put` follows once this returns."""
    if not sync:
        return
    entry = await entry_of(org, namespace)
    # Any bucket may take them, since a read takes each key's newest row over all of the
    # namespace's shards; keying the address by source keeps one source's map-only turns in
    # one bucket.
    address = f"sync:{sync[0]['source_id']}"
    await content_writer.submit(entry, [Entry(address, Op.SYNC, sync=tuple(sync))])


async def put_sync(
    org: str, consumer: str, namespace: str, scope: str, row: pg_cursors.Row
) -> None:
    """`pg_cursors.put` of a source's sync state (`sources.write_state`) on the namespace's
    shards: the members that changed, and an empty one for each gone, in a batch of their
    own (`sync_turn`), then the head alone. The batch raises when its entries did not land,
    so the head never passes them; an unchanged member is not sent, as main skips it."""
    held = await shard_sync.held_members(consumer, org, namespace, scope, row.source_id)
    changed = {
        name: {e: text for e, text in members.items() if held.get((name, e)) != text}
        for name, members in row.members.items()
    }
    gone: dict[str, list[str]] = defaultdict(list)
    for name, entry in sorted(held):
        if entry not in row.members.get(name, {}):
            gone[name].append(entry)
    await sync_turn(
        org, namespace, shard_sync.entry_rows(row.source_id, consumer, scope, changed, gone)
    )
    await shard_sync.put(org, consumer, namespace, scope, replace(row, members={}))


async def restore(row: Mapping[str, Any], *, admission: DocumentAdmission, over: int) -> None:
    """knowledge.restore's write-back (`restore._write_back`) on the document's shard: the
    deleted version `over` of `row`'s source live again, with its stored segments and group
    and with `row`'s head columns and sealed metadata. Taking the row main writes back
    keeps what main's restore clears, such as an original the sweep took.

    Raises main's checks (`_checked`); HeadMoved when the head is not that deleted version;
    DocumentErased when the version was erased or its text no longer opens; and
    QuotaExceededError for an org at its documents limit."""
    await _checked([row], admission)
    org, namespace, uri = str(row["org"]), str(row["namespace"]), str(row["source_uri"])
    entry = await entry_of(org, namespace)
    own = (await _stored(entry, [uri])).get(doc_address(uri), [])
    if any(h.content_version == over and h.state == "erased" for h in own):
        raise DocumentErased()
    head = cb.current(own)
    if head is None or head.content_version != over or head.state != "deleted":
        raise HeadMoved(uri)
    found = await shard_segments.versions_at(org, namespace, {uri: (over, False)})
    version = found.get(uri)
    if version is None:
        raise DocumentErased()
    shard = await content_directory.writer_client(entry.shard_of(head.doc_key))
    gid = bytes(head.row["access_group"])
    group = (await group_store.stored_groups(shard, entry.org_id, entry.ns_id, {gid})).get(gid)
    if group is None:
        raise RuntimeError("a stored version's access group is not on its shard")
    back = _as_stored(row)
    restored = Entry(
        uri,
        Op.RESTORE,
        over=Read(head.content_version, head.head_version),
        content_version=over,
        head={
            **cc.head_columns(back),
            "revision": int(back.get("revision") or 0),
            "content_sha256": str(back.get("content_sha256") or ""),
        },
        sealed=cc.sealed_fields(back),
        segments=tuple(version.segments),
        contexts=tuple(s.context for s in version.segments),
        group=group,
    )
    _raise_any(await _submit(entry, [restored]))


@dataclass(frozen=True)
class Originals:
    """The originals a move's copy stores where it goes, each opened whole, and the columns
    its row clears for one the source's shards do not hold."""

    data: tuple[bytes, ...] = ()
    cleared: Mapping[str, Any] = _NONE


async def source_originals(row: Mapping[str, Any]) -> Originals:
    """`move._store_originals` on the source's shards: the upload (`blob_path`) and the
    extraction artifact (`artifact_sha256`) the document row `row` names, for its `copy`.
    An upload an erasure took (`blob_erased_at`) is cleared unread, as main clears it."""
    erased = row.get("blob_erased_at") is not None
    upload = "" if erased else str(row.get("blob_path") or "")
    artifact = str(row.get("artifact_sha256") or "")
    wanted = [sha for sha in (upload, artifact) if sha]
    held = await _originals(str(row["org"]), str(row["namespace"]), wanted)
    cleared: dict[str, Any] = {}
    if erased or (upload and upload not in held):
        cleared.update(NO_ORIGINAL)
    if artifact and artifact not in held:
        cleared["artifact_sha256"] = ""
    return Originals(tuple(held.values()), cleared)


async def copy(
    row: Mapping[str, Any],
    *,
    admission: DocumentAdmission,
    over: int,
    source: str,
    source_over: int,
    originals: Sequence[bytes] = (),
    carried: Carried | None = None,
) -> None:
    """A move's copy (`move._copy`): `row` written in its namespace over version `over`
    (0: none), cut as the shard of namespace `source` stores version `source_over`, with the
    `originals` of `source_originals` and the per-document rows `carried`. Raises as
    `insert_one` does, and DocumentErased when the source's version no longer opens. The
    move deletes the source next, so the copy adds no document (`Entry.retiring`)."""
    await _checked([row], admission)
    uri = str(row["source_uri"])
    at = {uri: (source_over, False)}
    version = (await shard_segments.versions_at(str(row["org"]), source, at)).get(uri)
    if version is None:
        raise DocumentErased()
    text = Text(segments=version.segments, marks=segments.marks(version.segments))
    kept = {uri: carried} if carried else _NONE
    entry, docs = await _placed([row], {uri: text}, kept)
    entries = await _entries(entry, docs, [row], {uri: over}, {uri: text}, (), kept)
    entries = await _with_originals(entry, entries, [row], {uri: originals} if originals else _NONE)
    _raise_any(await _submit(entry, [replace(e, retiring=1) for e in entries]))


async def carry(
    org: str, namespace: str, source_uri: str, content_version: int, rows: Carried
) -> None:
    """Write the per-document `rows` of version `content_version` of `source_uri` alone,
    sealed under that version's document key, so they reach the batch log. HeadMoved for a
    version with no head row, or a withdrawn or taken-back one; DocumentErased for an
    erased one, or once its key is gone."""
    _raise_any(await carry_many(org, namespace, {(source_uri, content_version): rows}))


async def carry_many(
    org: str, namespace: str, rows: Mapping[tuple[str, int], Carried]
) -> dict[str, Exception]:
    """`carry` of the per-document rows of several versions of one namespace's documents,
    by (source_uri, content_version), in one batch, a carry each. The error of each
    document refused, by source address, as `carry` raises it; the other documents' rows
    are written."""
    if not rows:
        return {}
    entry = await entry_of(org, namespace)
    entries = [
        Entry(uri, Op.CARRY, content_version=version, rows={t: tuple(r) for t, r in kept.items()})
        for (uri, version), kept in rows.items()
    ]
    return await _submit(entry, entries)


# The head states that end a version for a carry (`content_batch.check`): an erased one is
# refused as erased, a withdrawn or taken-back one as one with no head.
_ENDED: Final = frozenset({"erased", cb.WITHDRAWN, cb.TAKEN_BACK})
# The identity columns of a version's writer, which a decision carried onto it takes.
WRITER: Final = ("agent", "user_id", "session_id")


@dataclass(frozen=True)
class Versions:
    """The stored versions of some of a namespace's documents, for a carry to place rows on:
    each document's versions with a head row, each (content_version, revision), the state of
    each ended one (`_ENDED`), and each version's writer (`WRITER`), by (source_uri,
    content_version)."""

    placed: Mapping[str, list[tuple[int, int]]]
    ended: Mapping[tuple[str, int], str]
    writers: Mapping[tuple[str, int], Mapping[str, Any]] = field(default_factory=dict)

    def place(self, uri: str, row: Mapping[str, Any]) -> int:
        """The version `row` of `uri`'s document goes onto: the one it names
        (`doc_version`), else the one `content_cutover.carried_version` picks among those no
        erasure, withdrawal or take-back ended. As the writer refuses the carry: HeadMoved
        for a named version the shard does not hold, a withdrawn or taken-back one, or a
        document with none to pick; DocumentErased for an erased one."""
        named = row.get("doc_version")
        if named is not None:
            version = int(named)
            if all(v != version for v, _ in self.placed.get(uri, [])):
                raise HeadMoved(uri)
        else:
            live = [(v, r) for v, r in self.placed.get(uri, []) if (uri, v) not in self.ended]
            picked = cc.carried_version(row, live)
            if picked is None:
                raise HeadMoved(uri)
            version = picked
        state = self.ended.get((uri, version))
        if state is not None:
            raise DocumentErased() if state == "erased" else HeadMoved(uri)
        return version


async def versions(org: str, namespace: str, uris: Sequence[str]) -> Versions:
    """The stored versions of `uris`' documents in the namespace (`Versions`)."""
    docs = await _stored(await entry_of(org, namespace), uris) if uris else {}
    heads = {uri: docs.get(doc_address(uri), []) for uri in uris}
    return Versions(
        placed={uri: [(h.content_version, h.revision) for h in hs] for uri, hs in heads.items()},
        ended={
            (uri, h.content_version): h.state
            for uri, hs in heads.items()
            for h in hs
            if h.state in _ENDED
        },
        writers={
            (uri, h.content_version): {c: h.row[c] for c in WRITER}
            for uri, hs in heads.items()
            for h in hs
        },
    )


@dataclass(frozen=True)
class Stored:
    """A per-document row as its document's shard holds it, sealed columns opened: the
    version it is carried under, and its columns less those the writer fills in."""

    source_uri: str
    content_version: int
    row: Mapping[str, Any]

    @classmethod
    def of(cls, row: Mapping[str, Any]) -> Stored:
        kept = {c: v for c, v in row.items() if c not in _FILLED}
        return cls(str(row["source_uri"]), int(row["content_version"]), kept)


# The ids, names and version columns the writer fills in, and `ins_time`, the server's.
_FILLED: Final = frozenset(
    {"org_id", "ns_id", "org", "namespace", "doc_key", "content_version", "ins_time"}
)


@dataclass(frozen=True)
class Readable:
    """A namespace's directory row and the document key of each stored version of some of
    its documents whose rows a shard write may carry again: one no erasure, withdrawal or
    take-back ended, whose source keys are kept. A row of any other version is left out: a
    carry onto it is refused, and the masking pass deletes it."""

    entry: content_directory.Entry
    keys: Mapping[tuple[bytes, int], content_seal.DocumentKey]

    def opened(self, table: str, rows: Sequence[Mapping[str, Any]]) -> list[Stored]:
        """`rows` of `table` as their shard stores them, those of a readable version
        opened under its key."""
        out = []
        for r in rows:
            key = self.keys.get((bytes(r["doc_key"]), int(r["content_version"])))
            if key is not None:
                opened = cb.unseal_carried(table, r, key, self.entry.org_id, self.entry.ns_id)
                out.append(Stored.of(opened))
        return out

    async def read(
        self,
        table: str,
        uris: Sequence[str],
        read: Callable[[ch.ContentShardClient, list[bytes]], Awaitable[list[dict[str, Any]]]],
    ) -> list[Stored]:
        """The rows of `table` that `read` reads of `uris`' documents on each of their
        shards, given its client and the documents' keys there, opened (`opened`)."""
        by_shard: dict[int, list[bytes]] = defaultdict(list)
        for uri in uris:
            by_shard[self.entry.shard_of(doc_address(uri))].append(doc_address(uri))
        out = []
        for shard, doc_keys in sorted(by_shard.items()):
            client = await content_directory.writer_client(shard)
            out += self.opened(table, await read(client, doc_keys))
        return out

    async def rows(self, table: str, uris: Sequence[str]) -> list[Stored]:
        """The rows `table`, a per-document table, holds of `uris`' documents, its newest
        version of each key, opened (`opened`)."""
        org_id, ns_id = self.entry.org_id, self.entry.ns_id
        return await self.read(
            table, uris, lambda c, keys: shard_carried.document_rows(c, table, org_id, ns_id, keys)
        )


async def readable(org: str, namespace: str, uris: Sequence[str]) -> Readable:
    """The readable versions of `uris`' documents in the namespace (`Readable`)."""
    entry = await entry_of(org, namespace)
    docs = await _stored(entry, uris) if uris else {}
    heads = [
        h for hs in docs.values() for h in hs if h.state not in _ENDED and h.row["wrapped_key"]
    ]
    refs = {(entry.namespace, h.row["source_id"], int(h.row["key_no"])) for h in heads}
    async with pg.connection() as conn:
        keys = await source_keys.read_keys(conn, org, refs) if refs else {}
    opened = {}
    for h in heads:
        source = keys.get((entry.namespace, h.row["source_id"], int(h.row["key_no"])))
        if source is not None:
            wrap_key, _ = content_seal.subkeys(source)
            opened[h.doc_key, h.content_version] = content_seal.unwrap(
                wrap_key, bytes(h.row["wrapped_key"])
            )
    return Readable(entry, opened)


async def stored_rows(org: str, namespace: str, table: str, uris: Sequence[str]) -> list[Stored]:
    """`Readable.rows` of `uris`' documents in the namespace."""
    if not uris:
        return []
    return await (await readable(org, namespace, uris)).rows(table, uris)


# -- reads
# -----------------------------------------------------------------------------------


async def _checked(rows: Sequence[Mapping[str, Any]], admission: DocumentAdmission) -> None:
    """Main's checks before its commit (`documents.insert_many`), both before anything is
    sent: a live row `admission` does not name refuses the write (503), and so does an
    unfinished erasure that may reach the rows' namespace (ErasureUnfinished). Main reads
    the erasure in its commit's transaction; here the writer's batch follows the read."""
    if any(r.get("superseded_at") is None and not admission.admits(r) for r in rows):
        raise BackendUnavailableError("the document was not checked against the regression suites")
    org, namespace = str(rows[0]["org"]), str(rows[0]["namespace"])
    await erasure_hold.hold(org, namespace, what=erasure_hold.DOCUMENT_WRITE)


async def _originals(org: str, namespace: str, shas: Sequence[str]) -> dict[str, bytes]:
    """The originals of `shas` the namespace's shards hold whole, each opened under its
    source-0 sealing subkey, by sha256; one with a part missing, or whose bytes do not hash
    to its sha, is left out."""
    if not shas:
        return {}
    entry = await entry_of(org, namespace)
    key = await _sealing_key(entry)
    clients = [await content_directory.writer_client(s) for s in entry.shard_ids()]
    read = [shard_originals.parts(c, entry.org_id, entry.ns_id, shas) for c in clients]
    parts: dict[str, dict[int, bytes]] = defaultdict(dict)
    sizes: dict[str, int] = {}
    for p in itertools.chain.from_iterable(await asyncio.gather(*read)):
        at = content_seal.original_place(entry.org_id, entry.ns_id, p.sha256, 0, p.part)
        parts[p.sha256][p.part] = content_seal.open_original(p.sealed, key, at)
        sizes[p.sha256] = p.size
    found = {}
    for sha in dict.fromkeys(shas):
        held = parts.get(sha, {})
        data = b"".join(held[n] for n in sorted(held))
        if held and len(data) == sizes[sha] and hashlib.sha256(data).hexdigest() == sha:
            found[sha] = data
    return found


async def entry_of(org: str, namespace: str) -> content_directory.Entry:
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


def _error(
    entry: content_directory.Entry, e: Entry, r: Refusal, held: Sequence[str] = ()
) -> Exception:
    """The error refusal `r` of `e` answers, as the Postgres commit words it. A held
    refusal names `held`, every held document of the call, or `e`'s alone."""
    # A held entry would have deleted its document or dropped its source tags.
    verb = "delete" if e.op is Op.DELETE else "retag"
    if r is Refusal.HELD:
        named = list(held) or [e.source_uri]
        return LegalHoldError(
            PRESERVED[verb],
            namespace=naming.target_of(entry.namespace),
            source_uri=named[0],
            held=named,
            held_count=len(named),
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


async def take_back(row: Mapping[str, Any], over: int, *, erased: bool) -> None:
    """A move's take-back of its copy (`move._remove_copy`): the versions of `row`'s
    revision and text written past version `over`, taken back while one is the document's
    head, its rows left on the shard unserved. With `erased` (a tombstone refused with one
    of `MOVE_ERASED`) each is erased instead, so the masking pass deletes its rows."""
    org, namespace, uri = str(row["org"]), str(row["namespace"]), str(row["source_uri"])
    entry = await entry_of(org, namespace)
    own = (await _stored(entry, [uri])).get(doc_address(uri), [])
    copied = (int(row.get("revision") or 0), str(row.get("content_sha256") or ""))
    written = [
        h for h in own if h.content_version > over and (h.revision, h.content_sha256) == copied
    ]
    if erased:
        await _erase(entry, uri, written)
        return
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


async def drop_restored(org: str, namespace: str, source_uri: str, content_version: int) -> None:
    """A restore's undo when an erasure may reach the document (`restore._drop_restored`):
    version `content_version`, which `restore` made live again, erased, as the erasure
    erases every version it reaches."""
    entry = await entry_of(org, namespace)
    own = (await _stored(entry, [source_uri])).get(doc_address(source_uri), [])
    await _erase(entry, source_uri, [h for h in own if h.content_version == content_version])


async def _erase(entry: content_directory.Entry, uri: str, heads: Sequence[StoredHead]) -> None:
    """Each version of `heads` not erased yet erased, so the masking pass deletes its rows."""
    erased = [
        Entry(uri, Op.ERASE, content_version=h.content_version, erasure=True)
        for h in heads
        if h.state != "erased"
    ]
    if erased:
        await content_writer.submit(entry, erased)


__all__ = [
    "MOVE_ERASED",
    "MOVE_REFUSALS",
    "ORIGINAL_PART_BYTES",
    "Carried",
    "Originals",
    "Readable",
    "Stored",
    "Text",
    "Versions",
    "WRITER",
    "carry",
    "carry_many",
    "commit",
    "copy",
    "drop_restored",
    "entry_of",
    "insert_many",
    "insert_one",
    "original_rows",
    "put_sync",
    "readable",
    "restore",
    "source_originals",
    "stored_rows",
    "sync_turn",
    "take_back",
    "text_segments",
    "versions",
]

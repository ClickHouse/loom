"""The content tier's cutover (docs/architecture/content-shards.md#the-cutover-copy): each
namespace of a Postgres-mode org copied from main's document tables onto a content shard,
sealed and verified, one namespace at a time; a base backup of every shard that holds the
copies; then the drop of what the cell kept of them. The boot and `loom migrate` run steps
1-7 before anything serves (`copy_all`), and every serving process then tries steps 8 and 9
until one finishes them (`finish_while_serving`).

For a namespace it:

1. makes its directory row, naming the served embedder's vectors cut to the content width
   (`settings.content_provider_model()`), or sets a row a stopped copy made to that model
   alone when it names anything else (another model, a switch, or a retired model), and
   inserts its `placement` row;
2. copies its documents a page of `content_cutover_page_documents` at a time, each head at
   its own version and every version main keeps below the one it serves as heads at epoch
   0 (`content_cutover.copied_versions`), with their segments, vectors, postings, pairs and
   access groups, each version sealed under a new document key (`writer_keys`). A document
   whose head's segments would not hold main's text is left out, and once every page is
   copied `CutoverMismatch` names those documents. It counts, apart from those reads, what
   main holds of the page (`Expected`). Then the rows of each per-document table the guard
   names (`CARRIED_TABLES`), a page of `content_cutover_page_members` at a time, each under
   the copied version it belongs to (`content_cutover.carried_version`) with its text sealed
   under that version's document key; a row of a document with no copied head is left out;
3. copies the source sync consumer's members into `sync_entries`, the heads staying in
   `loom.cursors`;
4. trains each slice above `content_exhaustive_rows` and codes every live vector
   (`vector_training.cover`), recomputes the trained centres, then rebuilds the bitmaps
   with their counts;
5. recounts `term_df` and writes its rollup;
6. makes the key of each hold active on main, writes the `held_keys` row of each copied
   version a document target names and wraps each source key a source or repository target
   keeps under its hold's key (`content_holds`); copies every original main's catalog holds
   of the namespace into `document_blobs`, sealed under the namespace's source-0 sealing
   subkey, or, for one no stored version or head names while a hold is active, under the
   lowest active hold's key with that hold's number; and carries each `waiting` row of
   `loom.erasure_hold_waits` as a `hold_waits` row per (hold, erasure, document);
7. verifies what the shard holds against what main holds, and records the namespace done.

A namespace whose directory row a stopped copy made is copied again from the start: its rows
on the shard are deleted first, and a row that names anything but the run's model alone
(another model, a switch, or a retired model) is set to the run's model alone, so a
namespace refused under one served model copies under the next. A verified one is skipped. A
namespace that does not verify does not stop the org's others: its refusal is logged as it
is found, and once every namespace is tried, one `CutoverMismatch` counts the namespaces
that did not verify and names the leading ones, within the bound on listed names.

Once every org's namespaces verified, step 8 waits for a base backup of each shard that
holds a copied namespace and verifies it: on ClickHouse Cloud the service's next scheduled
backup, by its record in the Cloud API, done and started after the copy ended; elsewhere a
backup this run starts under the shard's backup lease (`content_backups.back_up`), by its
listing at the destination. Each verified backup is recorded. A shard lost before its backup
verified is rebuilt from main's tables (`rebuild`). Step 9 then refuses while an org has a
namespace that did not verify or a shard lacks a verified backup; else it writes main's
carried waits done, deletes the migrated namespaces' originals from main's store and their
documents-class rows from every census table that keeps other classes beside them, empties
the guard's tables, deletes the documents' content keys and drops the Postgres tables
content shards replace (`DROPPED_PG`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID

from server.clients import clickhouse_cloud
from server.core import (
    ch,
    ch_names,
    content_directory,
    content_placement,
    leases,
    pg,
    pg_cursors,
    shard_replaced_tables,
)
from server.core import content_backups as backups
from server.core.content_directory import Entry, Shard
from server.core.listed_names import leading_names, quoted_name, quoted_scope
from server.core.vectors.prefix import parse_prefix_label
from server.erasure.app import content_masking, ledger_reads
from server.knowledge.app import (
    content_backups,
    content_holds,
    content_recount,
    content_restore,
    content_term_stats,
    vector_training,
)
from server.knowledge.app.content_documents import original_rows
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain import content_seal, segments
from server.knowledge.domain.access_groups import (
    Group,
    bitmap_rows,
    intern,
)
from server.knowledge.domain.access_list import from_json
from server.knowledge.domain.chunking import embedding_text
from server.knowledge.domain.content_cutover import CHECKED_STATES
from server.knowledge.domain.content_seal import DocumentKey, SourceKey
from server.knowledge.domain.hidden_text import spans_of
from server.knowledge.domain.sources import SYNC_STATE_CONSUMER
from server.knowledge.store import access_groups as group_store
from server.knowledge.store import (
    blobs,
    content_restores,
    document_text,
    hold_keys,
    pg_blobs,
    shard_sync,
    shard_writes,
    source_keys,
)
from server.knowledge.store import content_cutover as store
from server.knowledge.store import content_vectors as vector_store
from server.knowledge.store import vector_codes as code_store
from server.settings import settings

log = logging.getLogger(__name__)

# The run holds `content-cutover` from its first org's copy to its last drop, so a second
# process waits; step 8 takes each shard's backup lease, `content-backup:<shard>`, as the
# backups worker's look does.
LEASE_KINDS: Final = ("content-cutover", "content-backup")
_LEASE: Final = "content-cutover"
_LEASE_TTL_S: Final = 60.0  # not a setting: renewed every sixth of it while held
# not a setting: the pace of step 8's reads while it waits, which changes no outcome
POLL_S: Final = 30.0
# not a setting: how long a serving process waits before it tries steps 8 and 9 again
RETRY_S: Final = 600.0
# The cell's per-document tables the guard names, which the copy carries to the shard; the
# link and alias tables stay on the cell.
CARRIED_TABLES: Final = tuple(
    t for t in cb.PER_DOCUMENT if f"{ch_names.SCHEMA}.{t}" in shard_replaced_tables.GUARDED
)
# The one writer bucket a namespace's directory row starts with.
_BUCKET = 0
# The order a page's rows go in: the heads last, so a head never names rows that did not land.
_TABLES = (
    "segments",
    "vectors",
    "embed_queue",
    "postings",
    "pair_postings",
    "chunk_terms",
    "access_groups",
    "access_members",
    "access_principal_groups",
    "heads",
)
_TEXT = ("content", "hidden_json", "hidden_visible", "hidden_reviewed", *cc.SEALED_TEXT)
# The head columns that name a version's writer, which its segments carry too.
_WHO = ("agent", "user_id", "session_id")
# The most addresses a refusal names.
_NAMED = 5


class CutoverMismatch(RuntimeError):
    """A namespace's copy did not verify: its shard holds other rows than main holds, or
    main holds a head whose text the copy would not hold."""


class CutoverRefused(RuntimeError):
    """A step the cutover cannot take yet: step 9 before every org verified and every shard
    holds a verified backup, or a rebuild of a shard whose copy cannot be made again."""


class ShardLost(RuntimeError):
    """A shard holds no longer the copies its backup would keep: step 8 stops, and the shard
    is rebuilt from main's tables (`rebuild`)."""


@dataclass
class Expected:
    """What main holds of a namespace, which its verify compares with the shard, counted on
    main apart from the rows the copy builds: the heads by state, the checksum of the live
    and deleted heads under main's content hashes, the documents, the segments (a chunk of
    each version copied), the vectors by model (the chunks of the live and deleted versions
    that hold one), a code row for each live one, the sync entries, each per-document
    table's rows less those left out, the originals with their bytes, and the waits."""

    heads: Counter[str] = field(default_factory=Counter)
    checksum: int = 0
    documents: int = 0
    segments: int = 0
    vectors: Counter[str] = field(default_factory=Counter)
    coded: Counter[str] = field(default_factory=Counter)
    sync_entries: int = 0
    carried: dict[str, int] = field(default_factory=dict)
    originals: tuple[int, int] = (0, 0)
    hold_waits: int = 0


@dataclass
class _Groups:
    """The namespace's interned access groups: each one's index, and the largest issued."""

    indexes: dict[bytes, int] = field(default_factory=dict)
    largest: int | None = None


async def cutover_org(org: str) -> list[str]:
    """Copy and verify each namespace of `org` not verified yet; the namespaces copied. A
    namespace that does not verify does not stop the others: its refusal is logged as it is
    found, and once every namespace is tried, one CutoverMismatch counts the namespaces that
    did not and names the leading ones (`leading_names`). Any other failure ends the run at
    once."""
    ch.set_query_tag("content_cutover")
    synced = await pg_cursors.namespaces(SYNC_STATE_CONSUMER, org)
    copied = []
    refused = []
    for namespace in sorted({*await store.namespaces(org), *synced}):
        try:
            if await cutover_namespace(org, namespace):
                copied.append(namespace)
        except CutoverMismatch as e:
            # Logged now, so a later failure that ends the run does not lose it.
            log.warning("content cutover: %s", e)
            refused.append(quoted_scope(org, namespace))
    if refused:
        listed, unlisted = leading_names(refused)
        more = ", ..." if unlisted else ""
        raise CutoverMismatch(
            f"namespaces that did not verify, {len(refused)} in all, each refusal logged: "
            f"{listed}{more}"
        )
    return copied


async def cutover_namespace(org: str, namespace: str) -> bool:
    """Copy one namespace to its shard and verify it; False for one already verified.
    CutoverMismatch when a head's segments would not hold main's text, or when the shard
    holds other rows than main holds. Its reads of main's document tables pass the guard
    on them (`shard_replaced_tables.migrating`)."""
    with shard_replaced_tables.migrating():
        return await _cutover_namespace(org, namespace)


async def _cutover_namespace(org: str, namespace: str) -> bool:
    if await store.done(org, namespace):
        return False
    entry, fresh = await _place(org, namespace)
    [shard] = entry.shard_ids()
    c = await content_directory.writer_client(shard)
    if not fresh:
        log.info("content cutover: copying %s again from the start", entry.quoted())
        await content_restores.delete_pairs(
            c,
            content_masking.DROPPED_TABLES,
            {(entry.org_id, entry.ns_id)},
            content_masking.PATCHED_TABLES,
        )
    await _copy(c, entry, shard)
    await store.set_done(org, namespace)
    return True


async def _copy(c: ch.ContentShardClient, entry: Entry, shard: int) -> None:
    """Steps 2-7 of one namespace onto `shard`, behind `c`."""
    expected = Expected()
    await _copy_documents(c, entry, expected)
    await _carry(c, entry, expected)
    expected.sync_entries = await _copy_sync_state(c, entry)
    await _code(c, entry, expected)
    await content_recount.recount_now(c, entry.org_id, entry.ns_id, "cutover")
    await content_term_stats.refresh_namespace(c, entry, shard)
    holds = await _holds(c, entry)
    await _originals(c, entry, holds, expected)
    await _waits(c, entry, expected)
    await verify(c, entry, expected)
    await _verify_holds(entry, holds)


async def _place(org: str, namespace: str) -> tuple[Entry, bool]:
    """The namespace's directory row, and whether this call made it; its `placement` row
    inserted either way, as a stopped copy may have made the row without it. A row a stopped
    copy made is set to the run's model (`content_provider_model`) alone when it names
    anything else (another model, a switch, or a retired model): the copy starts again from
    nothing, so it copies what main holds under the model served now."""
    model = settings.content_provider_model()
    async with pg.transaction() as conn:
        made = await content_directory.place(conn, org, [namespace], models=(model,))
    entry = made[0] if made else await content_directory.read_for_write(org, namespace)
    if not made and (entry.models != (model,) or entry.retired):
        async with content_directory.writing() as w:
            written = await content_directory.set_models(w, entry, [model], [])
        if written is None:
            raise RuntimeError(
                f"{entry.quoted()}: its directory row changed since the cutover read it"
            )
        entry = written
    await content_placement.insert_placement([entry])
    return entry, bool(made)


async def _copy_documents(c: ch.ContentShardClient, entry: Entry, expected: Expected) -> None:
    """Copy the namespace's documents a page at a time, in address order. CutoverMismatch,
    once every page is copied, when a head's segments would not hold main's text."""
    sources = await store.sources(entry.org, entry.namespace)
    groups = _Groups()
    count = 0
    named: list[str] = []
    after = ""
    while True:
        limit = settings.content_cutover_page_documents
        page = await store.head_page(entry.org, entry.namespace, after, limit)
        if page:
            left_out = await _copy_page(c, entry, page, sources, groups, expected)
            count += len(left_out)
            named += [quoted_name(uri) for uri in left_out[: _NAMED - len(named)]]
            after = page[-1].source_uri
        if len(page) < limit:
            break
    if count:
        listed, unlisted = leading_names(named)
        more = ", ..." if unlisted or count > len(named) else ""
        raise CutoverMismatch(
            f"{entry.quoted()}: heads whose chunks under the served model do not hold their text, "
            f"{count} in all: {listed}{more}"
        )
    expected.documents = await store.head_count(entry.org, entry.namespace)


@dataclass
class _Page:
    """A page's or one document's rows by table, and the namespace's identity they carry."""

    entry: Entry
    model: str
    dims: int
    rows: defaultdict[str, list[dict[str, Any]]] = field(default_factory=lambda: defaultdict(list))

    def ids(self) -> dict[str, Any]:
        return {"org_id": self.entry.org_id, "ns_id": self.entry.ns_id}

    def names(self) -> dict[str, Any]:
        return {"org": self.entry.org, "namespace": self.entry.namespace}


def _models(entry: Entry) -> tuple[str, int, str]:
    """The namespace's content model, its width and the served model whose vectors it cuts.
    CutoverMismatch for a model that is no cut of a served one."""
    model = entry.models[0]
    parsed = parse_prefix_label(model)
    if parsed is None:
        raise CutoverMismatch(f"{entry.quoted()}: {model} is no cut of a model")
    return model, parsed[0], parsed[1]


async def _copy_page(
    c: ch.ContentShardClient,
    entry: Entry,
    page: Sequence[store.PageHead],
    sources: cc.Sources,
    groups: _Groups,
    expected: Expected,
) -> list[str]:
    """Copy one page of documents: their text, kept chunks and the live and deleted heads'
    vectors read from main, their sources' keys made or read, and each table's rows
    inserted, the heads last; then count what main holds of the page (`_expect`). The
    documents left out, whose heads' segments would not hold main's text, by address."""
    org, namespace = entry.org, entry.namespace
    model, dims, served = _models(entry)
    uris = [h.source_uri for h in page]
    at = {h.source_uri: (h.version, h.owed) for h in page}
    # not served: the copy writes main's text to the namespace's own shard
    texts = await document_text.text_at(org, namespace, at, columns=_TEXT)
    kept = await store.chunks(org, namespace, served, uris)
    plans = {h.source_uri: _plan(h, kept.get(h.source_uri, {})) for h in page}
    vectors = await store.vectors(org, namespace, served, _vectored(plans), dims)
    addressed = {
        h.source_uri: cc.source_of(h.row.get("tags") or (), h.source_uri, sources) for h in page
    }
    async with pg.transaction() as conn:
        keys = await source_keys.writer_keys(
            conn, org, {(namespace, s) for s, _ in addressed.values()}, registered=True
        )
    out = _Page(entry, model, dims)
    doc_groups = {}
    for h in page:
        source_id, classified = addressed[h.source_uri]
        doc_groups[h.source_uri] = cc.document_group(entry.ns_id, source_id, h.row, classified)
    indexes = _intern(out, groups, list(doc_groups.values()))
    left_out = []
    for h in page:
        source_id = addressed[h.source_uri][0]
        key = keys.get((namespace, source_id))
        if key is None:
            raise CutoverMismatch(f"{entry.quoted()}: no sealing key for source {source_id}")
        group = doc_groups[h.source_uri]
        versions = kept.get(h.source_uri, {})
        row = {**h.row, **texts.get(h.source_uri, {}), "revision": h.revision}
        doc = _Document(h, row, source_id, key, group, indexes[group.id])
        built = _Page(entry, model, dims)
        held = True
        for cv, (state, holds) in sorted(plans[h.source_uri].items()):
            old = None if holds is None else versions.get(holds)
            if old is not None and state in CHECKED_STATES:
                old = _with_vectors(old, h.source_uri, vectors)
            held &= _version(built, doc, old, cv, state)
        if not held:
            left_out.append(h.source_uri)
            continue
        for table, rows in built.rows.items():
            out.rows[table] += rows
    out.rows["vectors"].sort(key=lambda r: r["content_version"])
    for table in _TABLES:
        await shard_writes.insert(c, table, out.rows.get(table, []))
    await _expect(entry, page, expected)
    return left_out


def _plan(head: store.PageHead, versions: Iterable[int]) -> dict[int, tuple[str, int | None]]:
    """The head rows the copy writes of `head`'s document, of the `versions` main keeps
    chunks of (`content_cutover.copied_versions`)."""
    return cc.copied_versions(versions, head.version, head.chunks_version, deleted=head.deleted)


def _vectored(plans: Mapping[str, Mapping[int, tuple[str, int | None]]]) -> list[tuple[str, int]]:
    """The versions whose chunks a page's live and deleted heads hold, `(source_uri,
    version)`: their vectors are copied, a superseded version's not."""
    return sorted(
        (uri, holds)
        for uri, plan in plans.items()
        for state, holds in plan.values()
        if state in CHECKED_STATES and holds is not None
    )


def _with_vectors(
    old: cc.OldVersion, uri: str, vectors: Mapping[tuple[str, int, int], Sequence[float]]
) -> cc.OldVersion:
    """`old` with each chunk's vector main keeps, empty for one it never embedded."""
    chunks = tuple(
        replace(c, embedding=vectors.get((uri, old.version, c.chunk), ())) for c in old.chunks
    )
    return replace(old, chunks=chunks)


async def _expect(entry: Entry, page: Sequence[store.PageHead], expected: Expected) -> None:
    """Count what main holds of a page's documents into `expected`, from reads of their own:
    each version's chunks, the head rows and their states by the rule the copy follows
    (`content_cutover.copied_versions`), the chunks the live and deleted heads hold that
    hold a vector, and main's content hash of each head."""
    org, namespace = entry.org, entry.namespace
    model, _, served = _models(entry)
    counted = await store.tally_versions(org, namespace, served, [h.source_uri for h in page])
    plans = {h.source_uri: _plan(h, counted.get(h.source_uri, {})) for h in page}
    embedded = await store.tally_embedded(org, namespace, served, _vectored(plans))
    checked = []
    for h in page:
        versions = counted.get(h.source_uri, {})
        plan = plans[h.source_uri]
        for state, holds in plan.values():
            expected.heads[state] += 1
            if holds is None:
                continue
            expected.segments += versions[holds]
            if state not in CHECKED_STATES:
                continue
            vectors = embedded.get((h.source_uri, holds), 0)
            expected.vectors[model] += vectors
            if state == "live":
                expected.coded[model] += vectors
        sha = str(h.row.get("content_sha256") or "")
        doc_key = content_seal.doc_address(h.source_uri)
        checked.append((doc_key, h.version, plan[h.version][0], sha))
    expected.checksum = (expected.checksum + cc.checksum(checked)) % 2**64


def _intern(out: _Page, groups: _Groups, found: Sequence[Group]) -> dict[bytes, int]:
    """The index of each group of `found`, interning those the namespace has not, with
    their `access_groups`, `access_members` and bitmap rows; the bitmaps' counts are
    rebuilt once the namespace is coded."""
    fresh = list({g.id: g for g in found if g.id not in groups.indexes}.values())
    interned = intern(fresh, bucket=_BUCKET, stored={}, largest=groups.largest)
    groups.indexes.update(interned.indexes)
    groups.largest = interned.largest
    org_id, ns_id = out.entry.org_id, out.entry.ns_id
    out.rows["access_groups"] += group_store.group_rows(
        org_id, ns_id, _BUCKET, interned, **out.names()
    )
    out.rows["access_members"] += group_store.member_rows(org_id, ns_id, interned, **out.names())
    out.rows["access_principal_groups"] += [
        code_store.bitmap_row(org_id, ns_id, r) for r in bitmap_rows(interned.entries(), {})
    ]
    return groups.indexes


@dataclass(frozen=True)
class _Document:
    """A document as its page copies it: its head as paged, main's head row with its text,
    the source it is sealed under, that source's key and number, its group and the group's
    index."""

    head: store.PageHead
    row: Mapping[str, Any]
    source_id: UUID
    key: tuple[int, SourceKey]
    group: Group
    index: int


def _version(out: _Page, doc: _Document, old: cc.OldVersion | None, cv: int, state: str) -> bool:
    """The rows of version `cv` of `doc` in `state`, `old` the chunks main keeps that it
    holds: the head's cut from its text with its hidden passages, an earlier one's
    rebuilt. False, with no head row, for a head whose segments do not hold main's text."""
    serving = cv == doc.head.version
    doc_key = content_seal.doc_address(doc.head.source_uri)
    document = content_seal.new_document_key()
    ident = {**out.ids(), "doc_key": doc_key, "content_version": cv}
    found: list[segments.Segment] = []
    contexts: list[str] = []
    if old is not None:
        text = doc.row.get("content") if serving else None
        hidden = spans_of(str(doc.row.get("hidden_json") or "")) if serving else []
        found = cc.version_segments(old.chunks, text, hidden)
        contexts = [c.context for c in old.chunks]
    columns = doc.row if serving or old is None else old.columns
    who = {c: str(columns.get(c) or "-") for c in _WHO}
    sealed = segments.seal(
        found, document, out.entry.org_id, out.entry.ns_id, doc_key, cv, contexts
    )
    out.rows["segments"] += [{**ident, **out.names(), **who, **r} for r in sealed]
    if old is not None and state in CHECKED_STATES:
        _vectors(out, ident, who, document, old, found, contexts, live=state == "live")
    if old is not None and state == "live":
        _index(out, doc_key, cv, found, contexts, doc.index)
    head = _head(out, doc, old, cv, state, document, found)
    if head is not None:
        out.rows["heads"].append(head)
    return head is not None


def _vectors(
    out: _Page,
    ident: Mapping[str, Any],
    who: Mapping[str, str],
    document: DocumentKey,
    old: cc.OldVersion,
    found: Sequence[segments.Segment],
    contexts: Sequence[str],
    *,
    live: bool,
) -> None:
    """A version's vectors of record, and for a live one the queue rows of the chunks main
    never embedded."""
    for i, (chunk, s) in enumerate(zip(old.chunks, found, strict=True)):
        vector = cc.vector_of_record(chunk.embedding, out.dims)
        if vector is None:
            if live:
                out.rows["embed_queue"].append(
                    {**ident, **out.names(), **who, "chunk": s.chunk, "model": out.model}
                )
            continue
        digest = content_seal.input_digest(
            document, embedding_text(contexts[i], segments.window_text(found, i))
        )
        out.rows["vectors"].append(
            vector_store.vector_row(
                ident["org_id"],
                ident["ns_id"],
                ident["doc_key"],
                ident["content_version"],
                s.chunk,
                out.model,
                vector.values.tolist(),
                vector.scale,
                digest,
                hidden=bool(s.hidden),
                hidden_passage=s.hidden_passage,
            )
        )


def _index(
    out: _Page,
    doc_key: bytes,
    cv: int,
    found: Sequence[segments.Segment],
    contexts: Sequence[str],
    index: int,
) -> None:
    """A live version's postings, pairs and `chunk_terms` rows; `term_df` is recounted whole
    once the namespace is copied."""
    postings, pairs = cb.postings_and_pairs(
        org_id=out.entry.org_id,
        ns_id=out.entry.ns_id,
        doc_key=doc_key,
        content_version=cv,
        group_index=index,
        segments=found,
        contexts=contexts,
    )
    out.rows["postings"] += [p._asdict() for p in postings]
    out.rows["pair_postings"] += [p._asdict() for p in pairs]
    out.rows["chunk_terms"] += cb.chunk_terms(doc_key, postings)


def _head(
    out: _Page,
    doc: _Document,
    old: cc.OldVersion | None,
    cv: int,
    state: str,
    document: DocumentKey,
    found: Sequence[segments.Segment],
) -> dict[str, Any] | None:
    """A version's head row at epoch 0: the head's own version keeps its revision, its hash
    (`content_cutover.head_hash`) and its commit's time; an earlier one takes its chunks'
    writer, class, revision and time, the head's title in its hash and no change note.
    None for a head whose segments do not hold main's text."""
    key_no, source_key = doc.key
    wrap_key, _ = content_seal.subkeys(source_key)
    doc_key = content_seal.doc_address(doc.head.source_uri)
    text = segments.join(found)
    plain = cc.head_columns(doc.row)
    metadata = cc.sealed_fields(doc.row)
    if cv == doc.head.version:
        revision, written = doc.head.revision, doc.head.committed_at
        sha = cc.head_hash(doc.row, text, purged=state == "deleted" and old is None)
        if sha is None:
            return None
    else:
        assert old is not None
        plain |= old.columns
        revision, sha, written = old.revision, cc.text_hash(doc.row, text), old.at
        metadata.pop("change_note", None)
    enc = ""
    if metadata:
        at = content_seal.place("heads", "enc", out.entry.org_id, out.entry.ns_id, doc_key, cv)
        enc = content_seal.seal(metadata, document, at)
    checked = ""
    if doc.group.access_json:
        checked = from_json(str(doc.row.get("access_json") or "")).checked_at
    head = cb.head_row(
        {
            **plain,
            **out.ids(),
            **out.names(),
            "doc_key": doc_key,
            "content_version": cv,
            "head_version": 0,
            "state": state,
            "writer_bucket": _BUCKET,
            "source_uri": doc.head.source_uri,
            "source_id": doc.source_id,
            "access_group": doc.group.id,
            "revision": revision,
            "content_sha256": sha,
            "wrapped_key": content_seal.wrap(wrap_key, document),
            "key_no": key_no,
            "enc": enc,
            "access_checked_at": checked,
        }
    )
    head["ins_time"] = written
    return head


async def _copy_sync_state(c: ch.ContentShardClient, entry: Entry) -> int:
    """The source sync consumer's members of the namespace as `sync_entries` rows, a page
    of `content_cutover_page_members` at a time; its heads stay in `loom.cursors`. A head
    whose source id is no UUID keys no entry (`shard_sync.source_uuid`) and is left out.
    The members with text main holds of the heads copied, counted apart from the copy."""
    org, namespace = entry.org, entry.namespace
    ids = {"org_id": entry.org_id, "ns_id": entry.ns_id, "org": org, "namespace": namespace}
    limit = settings.content_cutover_page_members
    held = 0
    for scope, source_id in await pg_cursors.scopes(SYNC_STATE_CONSUMER, org, namespace):
        try:
            source = shard_sync.source_uuid(source_id)
        except ValueError:
            continue
        held += await pg_cursors.member_count(SYNC_STATE_CONSUMER, org, namespace, scope)
        after = ("", "")
        while page := await pg_cursors.member_page(
            SYNC_STATE_CONSUMER, org, namespace, scope, after, limit
        ):
            members: dict[str, dict[str, str]] = defaultdict(dict)
            for name, entry_key, text in page:
                if text:
                    members[name][entry_key] = text
            rows = shard_sync.entry_rows(source, SYNC_STATE_CONSUMER, scope, members)
            await shard_writes.insert(c, "sync_entries", [{**ids, **r} for r in rows])
            after = page[-1][:2]
    return held


async def _code(c: ch.ContentShardClient, entry: Entry, expected: Expected) -> None:
    """Train each slice above `content_exhaustive_rows`, code every live vector, recompute
    the trained centres from their lists' rows, as a training's step 4 does, and rebuild
    the bitmaps with their counts."""
    trained = []
    for model, rows in expected.coded.items():
        if rows > settings.content_exhaustive_rows:
            generation = await vector_training.train_uncoded(c, entry, model, rows)
            if generation is not None:
                trained.append((model, generation))
    await vector_training.cover(c, entry)
    for model, generation in trained:
        await vector_training.recompute(c, entry.org_id, entry.ns_id, model, generation)
    indexes = await content_restores.group_indexes(c, entry.org_id, entry.ns_id)
    await code_store.rebuild_bitmaps(c, entry.org_id, entry.ns_id, indexes)


# -- step 2: the per-document tables -------------------------------------------------------


async def _carry(c: ch.ContentShardClient, entry: Entry, expected: Expected) -> None:
    """Copy the namespace's rows of each table of `CARRIED_TABLES`, a page of
    `content_cutover_page_members` at a time in the table's sort key order, each under the
    copied version it belongs to (`content_cutover.carried_version`) with its text sealed
    under that version's document key (`content_batch.seal_carried`). A row of a document
    with no copied head is left out, and the count the verify expects leaves it out too."""
    tables = await store.cell_tables(CARRIED_TABLES)
    hmacs = await _hmacs(entry.org)
    limit = settings.content_cutover_page_members
    for name in CARRIED_TABLES:
        table = tables[name]
        left_out = 0
        after = None
        while True:
            page = await store.rows_page(entry.org, entry.namespace, table, after, limit)
            if page:
                left_out += await _carry_page(c, entry, name, page, hmacs)
                after = page[-1]
            if len(page) < limit:
                break
        main = await store.row_count(entry.org, entry.namespace, table)
        expected.carried[name] = main - left_out


async def _hmacs(org: str) -> Callable[[Sequence[str]], list[str]]:
    """The keyed HMAC a shard keeps of a turn's speaker keys and a text facet's value, under
    the org's speaker key."""
    async with pg.connection() as conn:
        key = await source_keys.speaker_key(conn, org)

    def hmacs(values: Sequence[str]) -> list[str]:
        if key is None:
            raise CutoverMismatch(f"the org {quoted_name(org)} has no speaker key")
        return content_seal.speaker_hmacs(key, values)

    return hmacs


async def _carry_page(
    c: ch.ContentShardClient,
    entry: Entry,
    table: str,
    page: Sequence[Mapping[str, Any]],
    hmacs: Callable[[Sequence[str]], list[str]],
) -> int:
    """Insert one page of `table`'s rows; the rows left out, whose document has no copied
    head."""
    doc_keys = {str(r["source_uri"]): content_seal.doc_address(str(r["source_uri"])) for r in page}
    versions = await store.version_keys(c, entry.org_id, entry.ns_id, list(doc_keys.values()))
    placed = []
    for r in page:
        doc_key = doc_keys[str(r["source_uri"])]
        found = versions.get(doc_key, [])
        cv = cc.carried_version(r, [(v.content_version, v.revision) for v in found])
        if cv is not None:
            placed.append((r, doc_key, next(v for v in found if v.content_version == cv)))
    keys = (
        await _document_keys(entry, [v for _, _, v in placed]) if table in cc.SEALED_COLUMNS else {}
    )
    ids = {
        "org_id": entry.org_id,
        "ns_id": entry.ns_id,
        "org": entry.org,
        "namespace": entry.namespace,
    }
    rows = []
    for r, doc_key, version in placed:
        row = {
            **cc.carried_row(table, r, hmacs),
            **ids,
            "doc_key": doc_key,
            "content_version": version.content_version,
        }
        key = keys.get((version.source_id, version.key_no, version.wrapped_key))
        rows.append(cb.seal_carried(table, row, key, entry.org_id, entry.ns_id))
    await shard_writes.insert(c, table, rows)
    return len(page) - len(placed)


async def _document_keys(
    entry: Entry, versions: Sequence[store.VersionKey]
) -> dict[tuple[UUID, int, bytes], content_seal.DocumentKey]:
    """The document key of each of `versions`, unwrapped under the source key it names, by
    (source, key number, wrap)."""
    refs = {(entry.namespace, v.source_id, v.key_no) for v in versions}
    async with pg.connection() as conn:
        found = await source_keys.read_keys(conn, entry.org, refs)
    out = {}
    for v in versions:
        source = found.get((entry.namespace, v.source_id, v.key_no))
        if source is None:
            raise CutoverMismatch(f"{entry.quoted()}: no key of source {v.source_id}")
        wrap_key, _ = content_seal.subkeys(source)
        out[(v.source_id, v.key_no, v.wrapped_key)] = content_seal.unwrap(wrap_key, v.wrapped_key)
    return out


# -- step 6: the holds, the originals and the waits ----------------------------------------


async def _holds(c: ch.ContentShardClient, entry: Entry) -> content_holds.Holds:
    """Make the key of each hold active on main, write the `held_keys` row of each copied
    version a document target names, and wrap each source key a source or repository target
    keeps under its hold's key. The holds read."""
    holds = await content_holds.read(entry)
    if not holds.numbers:
        return holds
    async with pg.transaction() as conn:
        await hold_keys.make(conn, entry.org, [(holds.owner, n) for n in holds.numbers])
    lacking = await content_holds.lacking_rows(entry, holds)
    await shard_writes.insert(c, "held_keys", [r for rows in lacking.values() for r in rows])
    kept = await content_holds.kept_source_keys(entry, holds)
    async with pg.transaction() as conn:
        await content_holds.rewrap(conn, entry, holds, kept)
    return holds


async def _verify_holds(entry: Entry, holds: content_holds.Holds) -> None:
    """CutoverMismatch for a copied version a document target names that has no `held_keys`
    row, or a source key a target keeps that its hold has no wrap of."""
    if not holds.numbers:
        return
    lacking = await content_holds.lacking_rows(entry, holds)
    kept = await content_holds.kept_source_keys(entry, holds)
    async with pg.connection() as conn:
        wrapped = await hold_keys.kept_keys(
            conn, entry.org, entry.namespace, holds.owner, holds.numbers
        )
    unwrapped = {(k[1], k[3], k[4]) for k in kept} - set(wrapped)
    if lacking or unwrapped:
        raise CutoverMismatch(
            f"{entry.quoted()} did not verify: {len(lacking)} held versions with no held key, "
            f"{len(unwrapped)} kept source keys with no hold wrap"
        )


async def _originals(
    c: ch.ContentShardClient, entry: Entry, holds: content_holds.Holds, expected: Expected
) -> None:
    """Copy every original main's catalog holds of the namespace into `document_blobs`, a
    page of `content_cutover_page_documents` at a time, each read whole from main's store:
    sealed under the namespace's source-0 sealing subkey, or, for one no stored version or
    head names while a hold of the namespace is active, under the lowest active hold's key
    with that hold's number. CutoverMismatch, once every page is copied, names the originals
    whose bytes main's store does not hold whole."""
    org, namespace = entry.org, entry.namespace
    sealing, held = await _original_keys(entry, holds)
    named = await store.named_originals(org, namespace)
    ids = {"org_id": entry.org_id, "ns_id": entry.ns_id, "org": org, "namespace": namespace}
    missing: list[str] = []
    after = ""
    limit = settings.content_cutover_page_documents
    while page := await pg_blobs.page(org, namespace, after, limit):
        users = await store.uploaders(org, namespace, [e.sha for e in page])
        for e in page:
            data = await blobs.read(org, namespace, e.sha, stored=blobs.Stored(e.size, e.location))
            if data is None:
                missing.append(e.sha)
                continue
            hold_no, key = (0, sealing) if e.sha in named or held is None else held
            who = {"user_id": users.get(e.sha, "-")}
            rows = original_rows(data, key, entry.org_id, entry.ns_id, who, hold_no)
            await shard_writes.insert(c, "document_blobs", [{**ids, **r} for r in rows])
        after = page[-1].sha
    if missing:
        listed, unlisted = leading_names([quoted_name(m) for m in missing[:_NAMED]])
        more = ", ..." if unlisted or len(missing) > _NAMED else ""
        raise CutoverMismatch(
            f"{entry.quoted()}: originals main's store does not hold whole, {len(missing)} "
            f"in all: {listed}{more}"
        )
    expected.originals = await store.catalog_sums(org, namespace)


async def _original_keys(
    entry: Entry, holds: content_holds.Holds
) -> tuple[content_seal.SealingKey, tuple[int, content_seal.SealingKey] | None]:
    """The namespace's source-0 sealing subkey, and the lowest active hold's number with its
    sealing subkey (`hold_sealing_key`), None with no hold active."""
    address = (entry.namespace, content_seal.DIRECT)
    async with pg.transaction() as conn:
        found = await source_keys.writer_keys(conn, entry.org, [address], registered=True)
    if address not in found:
        raise CutoverMismatch(f"{entry.quoted()}: no sealing key for its originals")
    _, sealing = content_seal.subkeys(found[address][1])
    if not holds.numbers:
        return sealing, None
    hold_no = min(holds.numbers)
    async with pg.transaction() as conn:
        await hold_keys.make(conn, entry.org, [(holds.owner, hold_no)])
        keys = await hold_keys.unwrapped(conn, entry.org, holds.owner, [hold_no])
    return sealing, (hold_no, content_seal.hold_sealing_key(keys[hold_no]))


async def _waits(c: ch.ContentShardClient, entry: Entry, expected: Expected) -> None:
    """Carry each `waiting` row of main's erasure waits of the namespace as a `hold_waits`
    row per (hold, erasure, document), its document keyed by its address. Main's rows stay
    `waiting` until step 9, so a shard rebuilt before its backup verifies reads them again."""
    rows = []
    for r in await store.waiting(entry.org, entry.namespace):
        doc_key = content_seal.doc_address(str(r["source_uri"]))
        erasure = UUID(str(r["erasure_id"]))
        who = {"agent": str(r["agent"]), "session_id": str(r["session_id"])}
        for hold in sorted({int(h) for h in r["hold_ids"]}):
            row = content_holds.wait_row(
                entry, hold, erasure, doc_key, str(r["user_id"]), done=False
            )
            rows.append({**row, **who})
    await shard_writes.insert(c, "hold_waits", rows)
    expected.hold_waits = await store.waiting_count(entry.org, entry.namespace)


async def verify(c: ch.ContentShardClient, entry: Entry, expected: Expected) -> None:
    """Compare the namespace's rows on its shard with what main holds (`Expected`): the
    heads by state, the checksum of the live and deleted heads, the documents, the
    segments, the vectors by model, a code row for each live vector, the sync entries, each
    per-document table's rows, the originals with their bytes and the waits.
    CutoverMismatch names what differs."""
    found = await store.counts(c, entry.org_id, entry.ns_id, CARRIED_TABLES)
    wanted = {
        "heads": dict(+expected.heads),
        "checksum": expected.checksum,
        "documents": expected.documents,
        "segments": expected.segments,
        "vectors": dict(+expected.vectors),
        "vector_codes": dict(+expected.coded),
        "sync_entries": expected.sync_entries,
        "carried": {t: expected.carried.get(t, 0) for t in CARRIED_TABLES},
        "originals": expected.originals,
        "hold_waits": expected.hold_waits,
    }
    differs = {k: (v, found[k]) for k, v in wanted.items() if found[k] != v}
    if differs:
        raise CutoverMismatch(f"{entry.quoted()} did not verify: (main, shard) {differs}")


# -- the run -------------------------------------------------------------------------------


@dataclass
class Report:
    """What a run did: the namespaces it copied, the shards whose backup it verified, and
    whether step 9 ran to its end."""

    copied: list[str] = field(default_factory=list)
    backed_up: list[int] = field(default_factory=list)
    finished: bool = False


async def run() -> Report:
    """Take every Postgres-mode org through steps 1-7 (`cutover_org`), then steps 8 and 9,
    under the `content-cutover` lease; a run stopped anywhere starts again where it stopped,
    its verified namespaces and backups recorded. Nothing under ClickHouse alone, which has
    no content shards. CutoverMismatch, once every org is tried, when a namespace did not
    verify; steps 8 and 9 wait for a run in which every one does."""
    report = Report()
    if not pg.enabled():
        return report
    ch.set_query_tag("content_cutover")
    # Its statements name the tables the guard keeps every other reader from.
    with shard_replaced_tables.migrating():
        async with leases.cluster_lease(_LEASE, ttl_s=_LEASE_TTL_S):
            if await store.record(store.FINISHED) == pg_cursors.DONE:
                report.finished = True
                return report
            copied_at = await _copied_at(report)
            report.backed_up = await back_up_all(copied_at)
            await finish()
            report.finished = True
    return report


async def copy_all() -> None:
    """Steps 1-7 for every Postgres-mode org, before this process serves: the boot and
    `loom migrate` run it. Of processes that start together one copies, under the
    `content-cutover` lease, and the others wait until its copy is recorded.
    CutoverMismatch when a namespace did not verify, which stops the boot: the deployment
    serves nothing until every org verifies. Nothing under ClickHouse alone."""
    if not pg.enabled():
        return
    ch.set_query_tag("content_cutover")
    with shard_replaced_tables.migrating():
        while not await store.record(store.COPIED):
            try:
                async with leases.cluster_lease(_LEASE, ttl_s=_LEASE_TTL_S):
                    await _copied_at(Report())
            except leases.LeaseBusy:
                log.info("content cutover: another process copies; waiting for it")
                await asyncio.sleep(POLL_S)


async def finish_while_serving() -> None:
    """Steps 8 and 9 once the copy is recorded, while the deployment serves: every serving
    process runs it, one at a time under the lease, until a run finishes. A run that fails,
    or finds the lease held, tries again `RETRY_S` later. Nothing under ClickHouse alone."""
    if not pg.enabled():
        return
    while True:
        try:
            if (await run()).finished:
                return
        except leases.LeaseBusy:
            pass
        except Exception as e:  # noqa: BLE001 — a failed backup wait or drop is tried again; serving goes on
            log.warning("content cutover: steps 8 and 9 stopped, tried again later: %s", e)
        await asyncio.sleep(RETRY_S)


async def _copied_at(report: Report) -> datetime:
    """When steps 1-7 ended for every org, running them first where no run ended them."""
    recorded = await store.record(store.COPIED)
    if recorded:
        return datetime.fromisoformat(recorded)
    refused = 0
    for org in await store.orgs():
        try:
            report.copied += [quoted_scope(org, ns) for ns in await cutover_org(org)]
        except CutoverMismatch as e:
            log.warning("content cutover: org %s: %s", quoted_name(org), e)
            refused += 1
    if refused:
        raise CutoverMismatch(f"{refused} orgs did not verify, each refusal logged")
    copied_at = datetime.now(UTC)
    await store.set_record(store.COPIED, copied_at.isoformat())
    return copied_at


async def _migrated() -> dict[int, list[Entry]]:
    """The directory rows of the namespaces whose copy verified, by the shard that holds
    them."""
    found: dict[int, list[Entry]] = defaultdict(list)
    for org in await store.migrated_orgs():
        verified = await store.verified(org)
        async with pg.connection() as conn:
            rows = await content_directory.org_rows(conn, org)
        for e in rows:
            if e.namespace in verified:
                for shard_id in e.shard_ids():
                    found[shard_id].append(e)
    return dict(sorted(found.items()))


# -- step 8: a base backup of every shard that holds copies --------------------------------


async def back_up_all(copied_at: datetime) -> list[int]:
    """Wait for, or take, a backup of each shard that holds a copied namespace, started after
    the copy ended or after the last restore of the shard, and record it verified. ShardLost
    for a shard that holds no longer a copied namespace's `placement` row. The shards whose
    backup it verified."""
    registry = await content_directory.registry()
    ended = (await content_restores.restores()).ended
    verified = []
    for shard_id, entries in (await _migrated()).items():
        if await store.record(store.BACKED_UP, str(shard_id)) == pg_cursors.DONE:
            continue
        shard = registry.shards[shard_id]
        since = max(copied_at, ended.get(shard_id, copied_at))
        await _check_held(shard_id, entries)
        service = registry.warehouses[shard.warehouse].cloud_service
        if service:
            await _cloud_backup(service, shard_id, since)
        else:
            await _own_backup(shard, since)
        await store.set_record(store.BACKED_UP, pg_cursors.DONE, str(shard_id))
        verified.append(shard_id)
    return verified


async def _check_held(shard_id: int, entries: Sequence[Entry]) -> None:
    """ShardLost unless shard `shard_id` answers and holds the `placement` row of each of
    `entries`."""
    try:
        c = await content_directory.writer_client(shard_id)
        placed = {(p.org_id, p.ns_id) for p in await content_placement.every(c)}
    except Exception as e:  # a lost shard's service need not answer
        log.warning("content cutover: shard %s did not answer: %s", shard_id, e)
        raise ShardLost(_lost_text(shard_id, "its service did not answer")) from e
    gone = [e.quoted() for e in entries if (e.org_id, e.ns_id) not in placed]
    if gone:
        listed, unlisted = leading_names(gone)
        raise ShardLost(
            _lost_text(shard_id, f"it holds no copy of {listed}{', ...' if unlisted else ''}")
        )


def _lost_text(shard_id: int, why: str) -> str:
    return (
        f"content shard {shard_id} lost before its backup verified, {why}: rebuild it from "
        "main's tables (`content_cutover.rebuild`)"
    )


def _deadline() -> float:
    """When a wait for a shard's backup gives up: two backup intervals from now."""
    return time.monotonic() + 2 * settings.content_backup_hours * 3600


async def _cloud_backup(service: str, shard_id: int, since: datetime) -> None:
    """Wait for ClickHouse Cloud service `service` to complete a backup that started after
    `since`, by its record in the Cloud API."""
    deadline = _deadline()
    while True:
        found = await clickhouse_cloud.backups(service)
        if any(b.status == "done" and b.started_at > since for b in found):
            return
        if time.monotonic() > deadline:
            raise CutoverRefused(
                f"content shard {shard_id}: its service {service} completed no backup in two "
                f"backup intervals after {since.isoformat()}"
            )
        await asyncio.sleep(POLL_S)


async def _own_backup(shard: Shard, since: datetime) -> None:
    """Start a backup of `shard` at `content_backup_destination` under its backup lease, as
    the backups worker's look starts one, and wait until one that started after `since` is
    listed complete. A look the worker holds the lease for starts the same backup."""
    if not settings.content_backup_destination:
        raise CutoverRefused(content_backups.NO_DESTINATION)
    dest = backups.destination(settings.content_backup_destination)
    deadline = _deadline()
    while not await content_backups.backed_up_since(shard.shard, since):
        if time.monotonic() > deadline:
            raise CutoverRefused(
                f"content shard {shard.shard}: no backup completed in two backup intervals "
                f"after {since.isoformat()}"
            )
        try:
            name = f"content-backup:{shard.shard}"
            async with leases.cluster_lease(name, ttl_s=content_backups.LEASE_TTL_S):
                await content_backups.back_up(shard, dest, content_backups.Result(), since)
        except leases.LeaseBusy:
            pass
        await asyncio.sleep(POLL_S)


# -- the fault case: a shard lost before its backup verified -------------------------------


async def rebuild(
    shard_id: int, warehouse: str = "", *, database: str = ""
) -> content_restore.Report:
    """Shard `shard_id`, lost after step 7 and before its backup verified, rebuilt as a whole
    shard's restore whose base is main's tables (`content_restore.Base`): its namespaces go
    `restoring`, steps 2-7 copy them again into `database` of `warehouse` (by default
    `<database>_r<shard>` of the lost shard's), then the batch logs and the erasure ledger
    since step 7 replay and they serve again. CutoverRefused before step 7 ended for every
    org, once the shard's backup verified, or once step 9 dropped main's tables."""
    copied = await store.record(store.COPIED)
    if not copied:
        raise CutoverRefused("the cutover's copy has not ended: run it again")
    if await store.record(store.BACKED_UP, str(shard_id)) == pg_cursors.DONE:
        raise CutoverRefused(f"content shard {shard_id}'s backup verified: restore it from that")
    if await store.heads_dropped():
        raise CutoverRefused("step 9 dropped main's document tables: restore from a backup")
    base = content_restore.Base("cutover", datetime.fromisoformat(copied), _copy_onto)
    with shard_replaced_tables.migrating():
        return await content_restore.restore_shard(
            shard_id, warehouse, database=database, base=base
        )


async def _copy_onto(target: int, entries: Sequence[Entry]) -> None:
    """Steps 2-7 of each of `entries` again, onto shard `target`, its row pointed there."""
    c = await content_directory.writer_client(target)
    for entry in entries:
        if len(entry.shards) != 1:
            raise CutoverRefused(f"{entry.quoted()} spans shards since its copy")
        onto = replace(entry, shards=tuple(replace(r, shard=target) for r in entry.shards))
        await _copy(c, onto, target)


# -- step 9: what the cell kept of the copies goes -----------------------------------------


async def finish() -> None:
    """Step 9: CutoverRefused while an org has a namespace that did not verify or a shard
    that holds copies lacks a verified backup. Else, for each migrated namespace, main's
    waits its shard holds written done and its originals deleted from main's store; its
    documents-class rows deleted from each census table that keeps other classes beside
    them; every table of the guard emptied; then each org's document content keys deleted
    and the Postgres tables content shards replace dropped. A run stopped after the drop
    does the rest again, and the refusals it checked before it are not checked again."""
    dropped = await store.heads_dropped()
    if not dropped:
        await _check_finishable()
    classed = await store.class_tables(ledger_reads.namespace_census())
    classed = [t for t in classed if t not in shard_replaced_tables.GUARDED]
    orgs = await store.migrated_orgs()
    for org in orgs:
        namespaces = sorted(await store.verified(org))
        async with pg.connection() as conn:
            entries = {e.namespace: e for e in await content_directory.org_rows(conn, org)}
        for ns in namespaces:
            if ns in entries:
                await _settle_waits(entries[ns])
            await _drop_originals(org, ns)
        for table in classed:
            await store.delete_documents_class(table, org, namespaces)
    for table in sorted(shard_replaced_tables.GUARDED):
        await store.truncate(table)
    if not dropped:
        for org in orgs:
            await store.drop_document_keys(org)
        await store.drop_pg_tables()
    await store.set_record(store.FINISHED, pg_cursors.DONE)


async def _check_finishable() -> None:
    """CutoverRefused, naming the leading ones, for orgs with a namespace whose copy did not
    verify and shards that hold copies with no verified backup."""
    unverified = []
    for org in await store.orgs():
        synced = await pg_cursors.namespaces(SYNC_STATE_CONSUMER, org)
        if {*await store.namespaces(org), *synced} - await store.verified(org):
            unverified.append(quoted_name(org))
    if unverified:
        listed, unlisted = leading_names(unverified)
        raise CutoverRefused(
            f"orgs whose copy did not verify, {len(unverified)} in all: {listed}"
            f"{', ...' if unlisted else ''}"
        )
    lacking = [
        str(s)
        for s in await _migrated()
        if await store.record(store.BACKED_UP, str(s)) != pg_cursors.DONE
    ]
    if lacking:
        raise CutoverRefused(f"content shards with no verified backup: {', '.join(lacking)}")


async def _settle_waits(entry: Entry) -> None:
    """Write done each of main's waiting rows of `entry`'s namespace whose waits its shards
    hold; one they do not is left and logged."""
    rows = await store.waiting(entry.org, entry.namespace)
    if not rows:
        return
    held: set[tuple[int, str, bytes]] = set()
    for shard_id in entry.shard_ids():
        c = await content_directory.writer_client(shard_id)
        held |= await store.wait_keys(c, entry.org_id, entry.ns_id)
    done = []
    for r in rows:
        doc_key = content_seal.doc_address(str(r["source_uri"]))
        waits = {(int(h), str(r["erasure_id"]), doc_key) for h in r["hold_ids"]}
        if waits <= held:
            done.append(r)
    await store.write_done(done)
    if len(done) < len(rows):
        log.warning(
            "content cutover: %s: %d waiting erasure rows no shard holds, left waiting",
            entry.quoted(),
            len(rows) - len(done),
        )


async def _drop_originals(org: str, namespace: str) -> None:
    """Delete the namespace's originals from main's store, a page of the catalog at a time:
    their catalog rows, the bytes rows and the bucket objects their locations name."""
    limit = settings.content_cutover_page_documents
    after = ""
    while page := await pg_blobs.page(org, namespace, after, limit):
        deleted = await blobs.delete(org, namespace, [e.sha for e in page])
        if deleted.error is not None:
            raise deleted.error
        if deleted.kept:
            log.warning(
                "content cutover: %s: %d originals kept, their objects outside the bucket",
                quoted_scope(org, namespace),
                deleted.kept,
            )
        after = page[-1].sha


__all__ = [
    "CARRIED_TABLES",
    "CutoverMismatch",
    "CutoverRefused",
    "Expected",
    "Report",
    "ShardLost",
    "back_up_all",
    "copy_all",
    "cutover_namespace",
    "cutover_org",
    "finish",
    "finish_while_serving",
    "rebuild",
    "run",
    "verify",
]

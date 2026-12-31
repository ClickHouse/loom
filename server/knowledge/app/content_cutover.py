"""The content tier's cutover copy (docs/architecture/content-shards.md#the-cutover-copy):
each namespace of a Postgres-mode org copied from main's document tables onto a content
shard, sealed and verified, one namespace at a time. No path calls it yet; the full-stop
release runs it at boot, under the migration lock, while the deployment serves nothing.

For a namespace it:

1. makes its directory row, naming the served embedder's vectors cut to the content width
   (`settings.content_provider_model()`), or sets a row a stopped copy made that names
   anything but that model alone (another model, a switch, or a retired model) to that model
   alone, and inserts its `placement` row;
2. copies its documents a page of `content_cutover_page_documents` at a time, each head at
   its own version and every version main keeps below the one it serves as heads at epoch
   0 (`content_cutover.copied_versions`), with their segments, vectors, postings and access
   groups, each version sealed under a new document key (`writer_keys`). A document whose
   head's segments would not hold main's text is left out, and once every page is copied
   `CutoverMismatch` names those documents. It counts, apart from those reads, what main
   holds of the page (`Expected`);
3. copies the source sync consumer's members into `sync_entries`, the heads staying in
   `loom.cursors`;
4. trains each slice above `content_exhaustive_rows` and codes every live vector
   (`vector_training.cover`), recomputes the trained centres, then rebuilds the bitmaps
   with their counts;
5. recounts `term_df` and writes its rollup;
6. verifies what the shard holds against what main holds, and records the namespace done.

A namespace whose directory row a stopped copy made is copied again from the start: its rows
on the shard are deleted first, and a row that names anything but the run's model alone
(another model, a switch, or a retired model) is set to the run's model alone, so a
namespace refused under one served model copies under the next. A verified one is skipped. A
namespace that does not verify does not stop the org's others: its refusal is logged as it
is found, and once every namespace is tried, one `CutoverMismatch` counts the namespaces
that did not verify and names the leading ones, within the bound on listed names.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import UUID

from server.core import (
    ch,
    content_directory,
    content_placement,
    pg,
    pg_cursors,
    shard_replaced_tables,
)
from server.core.content_directory import Entry
from server.core.listed_names import leading_names, quoted_name, quoted_scope
from server.core.vectors.prefix import parse_prefix_label
from server.erasure.app import content_masking
from server.knowledge.app import content_recount, content_term_stats, vector_training
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain import content_postings, content_seal, segments
from server.knowledge.domain.access_groups import (
    Group,
    bitmap_rows,
    intern,
    list_group,
    namespace_group,
)
from server.knowledge.domain.access_list import from_json
from server.knowledge.domain.chunking import embedding_text
from server.knowledge.domain.content_cutover import CHECKED_STATES
from server.knowledge.domain.content_seal import DocumentKey, SourceKey
from server.knowledge.domain.hidden_text import ChunkMark, spans_of
from server.knowledge.domain.sources import SYNC_STATE_CONSUMER
from server.knowledge.store import access_groups as group_store
from server.knowledge.store import content_cutover as store
from server.knowledge.store import (
    content_restores,
    document_text,
    shard_sync,
    shard_writes,
    source_keys,
)
from server.knowledge.store import content_vectors as vector_store
from server.knowledge.store import vector_codes as code_store
from server.settings import settings

log = logging.getLogger(__name__)

# The one writer bucket a namespace's directory row starts with.
_BUCKET = 0
# The order a page's rows go in: the heads last, so a head never names rows that did not land.
_TABLES = (
    "segments",
    "vectors",
    "embed_queue",
    "postings",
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


@dataclass
class Expected:
    """What main holds of a namespace, which its verify compares with the shard, counted on
    main apart from the rows the copy builds: the heads by state, the checksum of the live
    and deleted heads under main's content hashes, the documents, the segments (a chunk of
    each version copied), the vectors by model (the chunks of the live and deleted versions
    that hold one), a code row for each live one, and the sync entries."""

    heads: Counter[str] = field(default_factory=Counter)
    checksum: int = 0
    documents: int = 0
    segments: int = 0
    vectors: Counter[str] = field(default_factory=Counter)
    coded: Counter[str] = field(default_factory=Counter)
    sync_entries: int = 0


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
    expected = Expected()
    await _copy_documents(c, entry, expected)
    expected.sync_entries = await _copy_sync_state(c, entry)
    await _code(c, entry, expected)
    await content_recount.recount_now(c, entry.org_id, entry.ns_id, "cutover")
    await content_term_stats.refresh_namespace(c, entry, shard)
    await verify(c, entry, expected)
    await store.set_done(org, namespace)
    return True


async def _place(org: str, namespace: str) -> tuple[Entry, bool]:
    """The namespace's directory row, and whether this call made it; its `placement` row
    inserted either way, as a stopped copy may have made the row without it. A row a stopped
    copy made that names anything but the run's model (`content_provider_model`) alone
    (another model, a switch, or a retired model) is set to the run's model alone: the copy
    starts again from nothing, so it copies what main holds under the model served now."""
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


def _group(ns_id: int, source_id: UUID, row: Mapping[str, Any], classified: bool) -> Group:
    """The access group of a document: its source's list's for a mirrored copy, else its
    source's namespace-wide group."""
    access = str(row.get("access_json") or "")
    if not access:
        return namespace_group(ns_id, source_id)
    return list_group(ns_id, source_id, from_json(access), classified=classified)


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
        doc_groups[h.source_uri] = _group(entry.ns_id, source_id, h.row, classified)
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
    """A live version's postings and `chunk_terms` rows; `term_df` is recounted whole once
    the namespace is copied."""
    chunks = [
        content_postings.Chunk(
            s.chunk,
            segments.window_text(found, i),
            contexts[i],
            ChunkMark(reason=s.hidden_reason, hidden=s.hidden),
        )
        for i, s in enumerate(found)
    ]
    passages = {s.chunk: s.hidden_passage for s in found}
    postings = [
        p._replace(hidden_passage=passages[p.chunk])
        for p in content_postings.postings(
            org_id=out.entry.org_id,
            ns_id=out.entry.ns_id,
            doc_key=doc_key,
            content_version=cv,
            group_index=index,
            chunks=chunks,
        )
    ]
    out.rows["postings"] += [p._asdict() for p in postings]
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


async def verify(c: ch.ContentShardClient, entry: Entry, expected: Expected) -> None:
    """Compare the namespace's rows on its shard with what main holds (`Expected`): the
    heads by state, the checksum of the live and deleted heads, the documents, the
    segments, the vectors by model, a code row for each live vector and the sync entries.
    CutoverMismatch names what differs."""
    found = await store.counts(c, entry.org_id, entry.ns_id)
    wanted = {
        "heads": dict(+expected.heads),
        "checksum": expected.checksum,
        "documents": expected.documents,
        "segments": expected.segments,
        "vectors": dict(+expected.vectors),
        "vector_codes": dict(+expected.coded),
        "sync_entries": expected.sync_entries,
    }
    differs = {k: (v, found[k]) for k, v in wanted.items() if found[k] != v}
    if differs:
        raise CutoverMismatch(f"{entry.quoted()} did not verify: (main, shard) {differs}")


__all__ = ["CutoverMismatch", "Expected", "cutover_namespace", "cutover_org", "verify"]

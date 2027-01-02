"""The content tier's cutover copy (docs/architecture/content-shards.md#the-cutover-copy):
each namespace of a Postgres-mode org copied from main's document tables onto a content
shard, sealed and verified, one namespace at a time. Its run, steps 8 and 9 and the rebuild
of a shard lost before its backup are `content_cutover_run`'s. No path calls it yet.

For a namespace it:

0. gives each live document main keeps in ClickHouse with no head in Postgres a head at its
   newest row (`pg_documents.first_heads`), its live addresses read `HEADLESS_PAGE` at a
   time and the rows of those with no head a page of `content_cutover_page_documents` at a
   time: a document written before its namespace had heads, which main's reads serve from
   ClickHouse, such as a decided assistant rule's (`pg_learnings.rule_promoted`), is copied
   as every other is, since step 9 drops main's rows. One whose address, keys or revision
   Postgres cannot store stays headless and is not copied, and one whose `doc_id` the
   erasure evidence names is left;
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
   names whose key starts with the namespace (`NAMESPACE_KEYED`), a page of
   `content_cutover_page_members` at a time, each under the copied version it belongs to
   (`content_cutover.carried_version`) with its text sealed under that version's document
   key; a row of a document with no copied head is left out;
3. copies the source sync consumer's members into `sync_entries`, the heads staying in
   `loom.cursors`;
4. trains each slice above `content_exhaustive_rows` and codes every live vector
   (`vector_training.cover`), recomputes the trained centres, then rebuilds the bitmaps
   with their counts;
5. recounts `term_df` and writes its rollup;
6. makes the key of each hold active on main, once, and wraps each source key a source or
   repository target keeps under its hold's key; writes the `held_keys` row of each copied
   version a document target names (`content_holds`); copies every original main's catalog
   holds of the namespace into `document_blobs`, sealed under the namespace's source-0
   sealing subkey, or, for one no stored version or head names while a hold is active, once
   under each active hold's key with that hold's number; and carries each `waiting` row in
   `loom.erasure_hold_waits` of a scope whose step a shard's release leg runs
   (`content_holds.SHARD_SCOPES`: a user's, a namespace's, a list's or a label reach's) as a
   `hold_waits` row per (hold, erasure, document) naming that scope and, but for a user's,
   the versions its release ends. A waiting row of any other scope, or one that names no
   hold, refuses the namespace before step 1 places it;
7. verifies what the shard holds against what main holds, the waits by scope, and records
   the namespace done.

A namespace whose directory row a stopped copy made is copied again from the start: its rows
on the shard are deleted first, and a row that names anything but the run's model alone
(another model, a switch, or a retired model) is set to the run's model alone, so a
namespace refused under one served model copies under the next. A verified one is skipped. A
namespace that does not verify does not stop the org's others: its refusal is logged as it
is found, and once every namespace is tried, one `CutoverMismatch` counts the namespaces
that did not verify and names the leading ones, within the bound on listed names.

Once every namespace of an org verified, the other carried tables (`ORG_KEYED`), whose key
puts other columns before the namespace, are read once for the org and each row carried to
its namespace's shard (`carry_org`), each table's pass verified and recorded on its own.
"""

from __future__ import annotations

import hashlib
import logging
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import batched
from typing import Any, Final
from uuid import UUID

from server.core import (
    ch,
    ch_names,
    content_directory,
    content_placement,
    pg,
    pg_cursors,
    shard_replaced_tables,
)
from server.core.content_directory import Entry
from server.core.listed_names import leading_names, quoted_name, quoted_scope
from server.core.vectors.prefix import parse_prefix_label
from server.erasure.app import content_masking, label_reach
from server.knowledge.app import (
    content_holds,
    content_recount,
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
from server.knowledge.domain.chunking import embedding_text
from server.knowledge.domain.content_cutover import CHECKED_STATES
from server.knowledge.domain.content_seal import DocumentKey, SourceKey, SpeakerKey
from server.knowledge.domain.hidden_text import spans_of
from server.knowledge.domain.sources import SYNC_STATE_CONSUMER
from server.knowledge.store import access_groups as group_store
from server.knowledge.store import (
    blobs,
    content_restores,
    document_text,
    hold_keys,
    pg_blobs,
    pg_documents,
    shard_sync,
    shard_writes,
    source_keys,
)
from server.knowledge.store import content_cutover as store
from server.knowledge.store import content_vectors as vector_store
from server.knowledge.store import vector_codes as code_store
from server.settings import settings

log = logging.getLogger(__name__)

# The cell's per-document tables the guard names, which the copy carries to the shard; the
# link and alias tables stay on the cell.
CARRIED_TABLES: Final = tuple(
    t for t in cb.PER_DOCUMENT if f"{ch_names.SCHEMA}.{t}" in shard_replaced_tables.GUARDED
)
# The carried tables whose sort key puts other columns between `org` and `namespace`: a
# namespace's rows lie across its org's key range, so a read of one namespace reads the
# org's. The copy reads each once an org (`carry_org`), the others a namespace at a time.
ORG_KEYED: Final = ("document_anchors", "document_link_targets", "document_mark_events")
NAMESPACE_KEYED: Final = tuple(t for t in CARRIED_TABLES if t not in ORG_KEYED)
# The dataset catalog, which Postgres holds beside ClickHouse's projection of it.
_DATASETS = "datasets"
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
# The erasure scopes whose carried wait ends every version the copy wrote of its document.
_WHOLE_SCOPES: Final = frozenset({"namespace", "namespace_list"})


class CutoverMismatch(RuntimeError):
    """The copy cannot carry a namespace onto its shard as main holds it; the message says
    why."""


@dataclass
class Expected:
    """What main holds of a namespace, which its verify compares with the shard, counted on
    main apart from the rows the copy builds: the heads by state, the checksum of the live
    and deleted heads under main's content hashes, the documents, the segments (a chunk of
    each version copied), the vectors by model (the chunks of the live and deleted versions
    that hold one), a code row for each live one, the sync entries, the rows of each table
    of `NAMESPACE_KEYED` less those left out, the originals with their bytes, and the waits
    by scope."""

    heads: Counter[str] = field(default_factory=Counter)
    checksum: int = 0
    documents: int = 0
    segments: int = 0
    vectors: Counter[str] = field(default_factory=Counter)
    coded: Counter[str] = field(default_factory=Counter)
    sync_entries: int = 0
    carried: dict[str, int] = field(default_factory=dict)
    originals: tuple[int, int] = (0, 0)
    hold_waits: dict[str, int] = field(default_factory=dict)


@dataclass
class _Groups:
    """The namespace's interned access groups: each one's index, and the largest issued."""

    indexes: dict[bytes, int] = field(default_factory=dict)
    largest: int | None = None


async def cutover_org(org: str) -> list[str]:
    """Copy and verify each namespace of `org` not verified yet, then, once every one has,
    the org's rows of the org-keyed tables (`carry_org`); the namespaces copied. A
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
    await carry_org(org)
    return copied


async def cutover_namespace(org: str, namespace: str) -> bool:
    """Copy one namespace to its shard and verify it; False for one already verified.
    CutoverMismatch when the copy cannot carry it as main holds it. Its reads of main's
    document tables pass the guard on them (`shard_replaced_tables.migrating`)."""
    with shard_replaced_tables.migrating():
        return await _cutover_namespace(org, namespace)


async def _cutover_namespace(org: str, namespace: str) -> bool:
    if await store.done(org, namespace):
        return False
    # Before the placement: a namespace its waits refuse is neither placed nor copied.
    waiting = await carried_waits(org, namespace)
    await adopt_headless(org, namespace)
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
    await copy_namespace(c, entry, shard, waiting)
    await store.set_done(org, namespace)
    return True


async def copy_namespace(
    c: ch.ContentShardClient, entry: Entry, shard: int, waiting: Sequence[Mapping[str, Any]]
) -> None:
    """Steps 2-7 of one namespace onto `shard`, behind `c`, with main's waiting erasures of
    it `waiting` (`carried_waits`). CutoverMismatch when its org has no speaker key."""
    expected = Expected()
    async with pg.connection() as conn:
        speaker = await source_keys.speaker_key(conn, entry.org)
    if speaker is None:
        raise CutoverMismatch(f"{entry.quoted()}: its org has no speaker key")
    await _copy_documents(c, entry, speaker, expected)
    await _carry(c, entry, speaker, expected)
    expected.sync_entries = await _copy_sync_state(c, entry)
    await _code(c, entry, expected)
    await content_recount.recount_now(c, entry.org_id, entry.ns_id, "cutover")
    await content_term_stats.refresh_namespace(c, entry, shard)
    holds = await _holds(c, entry)
    await _originals(c, entry, holds, expected)
    await _waits(c, entry, waiting, expected)
    await verify(c, entry, expected)
    await _verify_holds(entry, holds)


async def adopt_headless(org: str, namespace: str) -> int:
    """Step 0: a head for each live document main keeps of the namespace in ClickHouse with
    none in Postgres (`pg_documents.first_heads`), its addresses read a page of
    `store.HEADLESS_PAGE` at a time and the rows of those with no head a page of
    `content_cutover_page_documents`, as the copy reads texts. How many it gave one."""
    made = unstorable = erased = headed = 0
    after = ""
    while True:
        uris, after = await store.headless_page(org, namespace, after)
        for part in batched(uris, settings.content_cutover_page_documents):
            rows = await store.headless_rows(org, namespace, part)
            found = await pg_documents.first_heads(org, namespace, rows)
            made += len(found.made)
            unstorable += found.unstorable
            erased += found.erased
            headed += found.headed
        if not after:
            break
    if made or unstorable or erased or headed:
        log.info(
            "content cutover: %s: %d headless documents given a head; left headless: %d "
            "Postgres cannot store, %d erased, %d a writer gave a head first",
            quoted_scope(org, namespace),
            made,
            unstorable,
            erased,
            headed,
        )
    return made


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


async def _copy_documents(
    c: ch.ContentShardClient, entry: Entry, speaker: SpeakerKey, expected: Expected
) -> None:
    """Copy the namespace's documents a page at a time, in address order, their chunks' keys
    hashed under a subkey of the org's `speaker` key. CutoverMismatch, once every page is
    copied, when a head's segments would not hold main's text."""
    sources = await store.sources(entry.org, entry.namespace)
    groups = _Groups()
    count = 0
    named: list[str] = []
    after = ""
    while True:
        limit = settings.content_cutover_page_documents
        page = await store.head_page(entry.org, entry.namespace, after, limit)
        if page:
            left_out = await _copy_page(c, entry, page, sources, speaker, groups, expected)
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
    """A page's or one document's rows by table, the namespace's identity they carry, and
    the org's speaker key, a subkey of which its chunks' keys are hashed under."""

    entry: Entry
    model: str
    dims: int
    speaker: SpeakerKey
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
    speaker: SpeakerKey,
    groups: _Groups,
    expected: Expected,
) -> list[str]:
    """Copy one page of documents: their text, kept chunks and the live and deleted heads'
    vectors read from main, their sources' keys made or read, and each table's rows
    inserted, the heads last, the chunks' keys hashed under a subkey of `speaker`; then
    count what main holds of the page (`_expect`). The documents left out, whose heads'
    segments would not hold main's text, by address."""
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
    out = _Page(entry, model, dims, speaker)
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
        built = _Page(entry, model, dims, speaker)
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
    """A live version's postings, pairs and `chunk_terms` rows, the rows keeping its chunks'
    keys as main's chunk rows hold them; `term_df` is recounted whole once the namespace is
    copied."""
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
    ident = {**out.ids(), "doc_key": doc_key, "content_version": cv}
    out.rows["chunk_terms"] += cb.chunk_terms(ident, postings, found, out.speaker)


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
            "access_checked_at": cc.checked_at(doc.group, doc.row),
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


async def _carry(
    c: ch.ContentShardClient, entry: Entry, speaker: SpeakerKey, expected: Expected
) -> None:
    """Copy the namespace's rows of each table of `NAMESPACE_KEYED`, a page of
    `content_cutover_page_members` at a time in the table's sort key order, each under the
    copied version it belongs to (`content_cutover.carried_version`) with its text sealed
    under that version's document key (`content_batch.seal_carried`), and a turn's speaker
    keys and a text facet's value kept as their HMACs under the org's `speaker` key. A row
    of a document with no copied head is left out, and the count the verify expects leaves
    it out too."""
    tables = await store.cell_tables(NAMESPACE_KEYED)
    hmacs = partial(content_seal.speaker_hmacs, speaker)
    limit = settings.content_cutover_page_members
    org, namespace = entry.org, entry.namespace
    for name in NAMESPACE_KEYED:
        table = tables[name]
        left_out = 0
        if name == _DATASETS:
            pages = _dataset_pages(entry, table, limit)
            main = await store.dataset_count(org, namespace, table, limit)
        else:
            pages = _pages(org, namespace, table, limit)
            main = await store.row_count(org, namespace, table)
        async for page in pages:
            left_out += sum((await _carry_page(c, name, [(entry, page)], hmacs)).values())
        expected.carried[name] = main - left_out


async def _pages(
    org: str, namespace: str | None, table: store.CellTable, limit: int
) -> AsyncIterator[Sequence[Mapping[str, Any]]]:
    """The namespace's rows of `table`, or with `namespace` None the org's, a page of
    `limit` at a time in its key order."""
    after = None
    while True:
        page = await store.rows_page(org, namespace, table, after, limit)
        if page:
            yield page
        if len(page) < limit:
            return
        after = page[-1]


async def _dataset_pages(
    entry: Entry, table: store.CellTable, limit: int
) -> AsyncIterator[Sequence[Mapping[str, Any]]]:
    """The namespace's dataset catalog as `datasets.at_version` reads it, a page of `limit`
    at a time: the rows Postgres, its authority, holds, each replaced by ClickHouse's where
    that one's version is newer, then the rows only ClickHouse holds."""
    org, namespace = entry.org, entry.namespace
    key = ("", -1, "")
    while True:
        held = await store.pg_datasets_page(org, namespace, key, limit)
        if held:
            yield held
            last = held[-1]
            key = (str(last["source_uri"]), int(last["doc_version"]), str(last["dataset_id"]))
        if len(held) < limit:
            break
    async for page in _pages(org, namespace, table, limit):
        if rows := await store.clickhouse_only_datasets(org, namespace, page):
            yield rows


async def _carry_page(
    c: ch.ContentShardClient,
    table: str,
    pages: Sequence[tuple[Entry, Sequence[Mapping[str, Any]]]],
    hmacs: Callable[[Sequence[str]], list[str]],
) -> Counter[str]:
    """Insert `table`'s rows of each namespace `pages` pairs with them, namespaces of one
    org on the shard behind `c`, in one insert; the rows left out by namespace, whose
    document has no copied head."""
    if not pages:
        return Counter()
    org, org_id = pages[0][0].org, pages[0][0].org_id
    keyed = [
        (e, r, content_seal.doc_address(str(r["source_uri"]))) for e, rows in pages for r in rows
    ]
    versions = await store.org_version_keys(c, org_id, {(e.ns_id, k) for e, _, k in keyed})
    placed = []
    left_out: Counter[str] = Counter()
    for entry, r, doc_key in keyed:
        found = versions.get((entry.ns_id, doc_key), [])
        cv = cc.carried_version(r, [(v.content_version, v.revision) for v in found])
        if cv is None:
            left_out[entry.namespace] += 1
        else:
            placed.append((entry, r, doc_key, next(v for v in found if v.content_version == cv)))
    keys = (
        await _document_keys(org, [(e, v) for e, _, _, v in placed])
        if table in cc.SEALED_COLUMNS
        else {}
    )
    rows = []
    for entry, r, doc_key, version in placed:
        row = {
            **cc.carried_row(table, r, hmacs),
            "org_id": entry.org_id,
            "ns_id": entry.ns_id,
            "org": entry.org,
            "namespace": entry.namespace,
            "doc_key": doc_key,
            "content_version": version.content_version,
        }
        key = keys.get((entry.namespace, version.source_id, version.key_no, version.wrapped_key))
        rows.append(cb.seal_carried(table, row, key, entry.org_id, entry.ns_id))
    await shard_writes.insert(c, table, rows)
    return left_out


async def _document_keys(
    org: str, versions: Sequence[tuple[Entry, store.VersionKey]]
) -> dict[tuple[str, UUID, int, bytes], content_seal.DocumentKey]:
    """The document key of each of `versions`, each a version of a namespace of `org`,
    unwrapped under the source key it names, by (namespace, source, key number, wrap)."""
    refs = {(e.namespace, v.source_id, v.key_no) for e, v in versions}
    async with pg.connection() as conn:
        found = await source_keys.read_keys(conn, org, refs)
    out = {}
    for e, v in versions:
        source = found.get((e.namespace, v.source_id, v.key_no))
        if source is None:
            raise CutoverMismatch(f"{e.quoted()}: no key of source {v.source_id}")
        wrap_key, _ = content_seal.subkeys(source)
        key = content_seal.unwrap(wrap_key, v.wrapped_key)
        out[(e.namespace, v.source_id, v.key_no, v.wrapped_key)] = key
    return out


# -- step 2's org-keyed tables, once an org ------------------------------------------------


async def carry_org(org: str) -> None:
    """Carry `org`'s rows of each table of `ORG_KEYED`, once every namespace of the org
    verified: each table read once for the org (`_carry_org_table`), each row to the shard
    of its namespace, of those whose copy verified. A table's pass is recorded `COPYING`
    before it writes and `DONE` once it verified, in `loom.cursors`: a run skips a table
    done, and deletes what a stopped pass wrote before it copies the table again. Its reads
    of main's tables pass the guard on them (`shard_replaced_tables.migrating`)."""
    with shard_replaced_tables.migrating():
        placed = await _placed(org)
        tables = await store.cell_tables(ORG_KEYED)
        hmacs = await _org_hmacs(org)
        for name in ORG_KEYED:
            done = await store.record(store.ORG_TABLES, name, org=org)
            if done == pg_cursors.DONE:
                continue
            if done == store.COPYING:
                await _delete_carried(name, placed.values())
            else:
                await store.set_record(store.ORG_TABLES, store.COPYING, name, org=org)
            unplaced = await _carry_org_table(org, tables[name], placed, hmacs)
            if unplaced:
                log.info(
                    "content cutover: org %s: %s rows of namespaces not copied, left out: %d",
                    quoted_name(org),
                    name,
                    unplaced,
                )
            await store.set_record(store.ORG_TABLES, pg_cursors.DONE, name, org=org)


async def carry_rebuilt(org: str, entries: Sequence[Entry]) -> None:
    """A rebuild's rows of `entries`, namespaces of `org` copied again onto a new shard, of
    each table of `ORG_KEYED`, each read once for the org. Nothing is recorded: a stopped
    rebuild makes its shard again from nothing."""
    placed = {e.namespace: e for e in entries}
    tables = await store.cell_tables(ORG_KEYED)
    hmacs = await _org_hmacs(org)
    for name in ORG_KEYED:
        await _carry_org_table(org, tables[name], placed, hmacs)


async def _org_hmacs(org: str) -> Callable[[Sequence[str]], list[str]]:
    """The keyed HMAC a shard keeps of a turn's speaker keys and a text facet's value, under
    `org`'s speaker key, which the copy of each of its namespaces required. CutoverMismatch
    when the org has none."""
    async with pg.connection() as conn:
        speaker = await source_keys.speaker_key(conn, org)
    if speaker is None:
        raise CutoverMismatch(f"the org {quoted_name(org)} has no speaker key")
    return partial(content_seal.speaker_hmacs, speaker)


async def _placed(org: str) -> dict[str, Entry]:
    """The directory rows of `org`'s namespaces whose copy verified, by namespace."""
    verified = await store.verified(org)
    async with pg.connection() as conn:
        rows = await content_directory.org_rows(conn, org)
    return {e.namespace: e for e in rows if e.namespace in verified}


def _shard(entry: Entry) -> int:
    """The one shard the copy places a namespace on."""
    [shard] = entry.shard_ids()
    return shard


async def _clients(entries: Iterable[Entry]) -> dict[int, ch.ContentShardClient]:
    """The writer client of each shard that holds one of `entries`."""
    return {
        s: await content_directory.writer_client(s) for s in sorted({_shard(e) for e in entries})
    }


async def _delete_carried(table: str, entries: Collection[Entry]) -> None:
    """Delete every row of `table` of each of `entries` from its shard: what a stopped pass
    over the table wrote."""
    by_shard: defaultdict[int, set[tuple[int, int]]] = defaultdict(set)
    for e in entries:
        by_shard[_shard(e)].add((e.org_id, e.ns_id))
    clients = await _clients(entries)
    for shard, pairs in by_shard.items():
        await content_restores.delete_pairs(
            clients[shard], (table,), pairs, content_masking.PATCHED_TABLES
        )


async def _carry_org_table(
    org: str,
    table: store.CellTable,
    placed: Mapping[str, Entry],
    hmacs: Callable[[Sequence[str]], list[str]],
) -> int:
    """Carry `org`'s rows of `table`, read once for the org a page of
    `content_cutover_page_members` at a time in its key order, each page's rows of one shard
    in one insert (`_carry_page`), then verify that each namespace of `placed` holds what
    the pages gave it less what was left out (`_verify_org_table`). A row of a namespace not
    in `placed` is left out. How many were."""
    clients = await _clients(placed.values())
    expected: Counter[str] = Counter()
    unplaced = 0
    async for page in _pages(org, None, table, settings.content_cutover_page_members):
        rows: defaultdict[str, list[Mapping[str, Any]]] = defaultdict(list)
        for r in page:
            rows[str(r["namespace"])].append(r)
        unplaced += sum(len(found) for ns, found in rows.items() if ns not in placed)
        for shard, c in clients.items():
            pages = [(placed[ns], found) for ns, found in rows.items() if _on(placed, ns, shard)]
            expected.update({e.namespace: len(found) for e, found in pages})
            expected.subtract(await _carry_page(c, table.name, pages, hmacs))
    await _verify_org_table(table.name, placed, clients, expected)
    return unplaced


def _on(placed: Mapping[str, Entry], namespace: str, shard: int) -> bool:
    """Whether `placed` holds `namespace` on `shard`."""
    return namespace in placed and _shard(placed[namespace]) == shard


async def _verify_org_table(
    table: str,
    placed: Mapping[str, Entry],
    clients: Mapping[int, ch.ContentShardClient],
    expected: Mapping[str, int],
) -> None:
    """CutoverMismatch naming the namespaces of `placed` whose shard holds other than
    `expected` of their rows of `table`."""
    differs = []
    for shard, c in clients.items():
        on = [e for e in placed.values() if _shard(e) == shard]
        found = await store.namespace_counts(c, on[0].org_id, table, [e.ns_id for e in on])
        differs += [e.quoted() for e in on if found.get(e.ns_id, 0) != expected.get(e.namespace, 0)]
    if differs:
        listed, unlisted = leading_names(differs)
        more = ", ..." if unlisted else ""
        raise CutoverMismatch(
            f"namespaces whose rows of {table} did not verify, {len(differs)} in all: "
            f"{listed}{more}"
        )


# -- step 6: the holds, the originals and the waits ----------------------------------------


async def _holds(c: ch.ContentShardClient, entry: Entry) -> content_holds.Holds:
    """Make the key of each hold active on main where it has none, once, for these writes,
    `_originals` and `_verify_holds`, and in the same transaction wrap each source key a
    source or repository target keeps under its hold's key; then write the `held_keys` row
    of each copied version a document target names. The holds read."""
    holds = await content_holds.read(entry)
    if not holds.numbers:
        return holds
    kept = await content_holds.kept_source_keys(entry, holds)
    async with pg.transaction() as conn:
        await hold_keys.make(conn, entry.org, [(holds.owner, n) for n in holds.numbers])
        # A wrap joins its hold's key: made first, or it writes nothing.
        await hold_keys.rewrap(conn, entry.org, kept)
    lacking = await content_holds.lacking_rows(entry, holds)
    await shard_writes.insert(c, "held_keys", [r for rows in lacking.values() for r in rows])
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
    unwrapped = {(hold_no, source_id, key_no) for _, hold_no, _, source_id, key_no in kept}
    unwrapped -= set(wrapped)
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
    head names while a hold of the namespace is active, which main keeps while any hold is,
    once under each active hold's key with that hold's number. CutoverMismatch, once every
    page is copied, names the originals whose bytes main's store does not hold whole, or
    that no longer hash to their sha."""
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
            if data is None or hashlib.sha256(data).hexdigest() != e.sha:
                missing.append(e.sha)
                continue
            who = {"user_id": users.get(e.sha, "-")}
            targets = held if held and e.sha not in named else [(0, sealing)]
            for hold_no, key in targets:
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
    # An original no version or head names has a row under each active hold.
    (n, size), (unnamed, unnamed_size) = await store.catalog_sums(org, namespace, named)
    copies = len(held) or 1
    expected.originals = (n + (copies - 1) * unnamed, size + (copies - 1) * unnamed_size)


async def _original_keys(
    entry: Entry, holds: content_holds.Holds
) -> tuple[content_seal.SealingKey, list[tuple[int, content_seal.SealingKey]]]:
    """The namespace's source-0 sealing subkey, and each active hold's number with its
    sealing subkey (`hold_sealing_key`) of the key `_holds` made."""
    address = (entry.namespace, content_seal.DIRECT)
    async with pg.transaction() as conn:
        found = await source_keys.writer_keys(conn, entry.org, [address], registered=True)
    if address not in found:
        raise CutoverMismatch(f"{entry.quoted()}: no sealing key for its originals")
    _, sealing = content_seal.subkeys(found[address][1])
    if not holds.numbers:
        return sealing, []
    async with pg.connection() as conn:
        keys = await hold_keys.unwrapped(conn, entry.org, holds.owner, list(holds.numbers))
    return sealing, [(n, content_seal.hold_sealing_key(keys[n])) for n in sorted(holds.numbers)]


async def carried_waits(org: str, namespace: str) -> list[dict[str, Any]]:
    """Main's `waiting` rows of the namespace's erasures. CutoverMismatch for a row no
    shard's release leg would finish, which step 9 would write done with its erasure never
    run on the shard's copy: one that names no hold, which a restore's record writes for a
    document no active hold covers and the cell's release runs on its next pass; and one of
    a scope no shard runs a step of (`content_holds.SHARD_SCOPES`), such as a speaker
    erasure's, or a label reach's at an address with held drafts
    (`label_reach.DRAFT_WAIT_SCOPE`): the drafts stay in main, but the row also names the
    held versions, which move to the shard."""
    waiting = await store.waiting(org, namespace)
    unrun = Counter(
        str(r["scope_type"]) for r in waiting if r["scope_type"] not in content_holds.SHARD_SCOPES
    )
    if unrun:
        raise CutoverMismatch(
            f"{quoted_scope(org, namespace)}: erasures waiting on a legal hold whose step no "
            f"content shard runs at the release, by scope: {dict(sorted(unrun.items()))}"
        )
    unheld = Counter(str(r["scope_type"]) for r in waiting if not r["hold_ids"])
    if unheld:
        raise CutoverMismatch(
            f"{quoted_scope(org, namespace)}: erasures waiting on no legal hold, which the "
            f"cell's release runs on its next pass, by scope: {dict(sorted(unheld.items()))}"
        )
    return waiting


async def _waits(
    c: ch.ContentShardClient,
    entry: Entry,
    waiting: Sequence[Mapping[str, Any]],
    expected: Expected,
) -> None:
    """Carry each of main's waiting rows `waiting` of the namespace as a `hold_waits` row
    per (hold, erasure, document), its document keyed by its address, naming the row's scope
    and the versions the shard's release ends (`_carried_versions`), a page of
    `content_cutover_page_documents` documents at a time, each page's versions read from the
    heads the copy wrote. Main's rows stay `waiting` until step 9, so a shard rebuilt before
    its backup verifies reads them again."""
    by_doc: dict[bytes, list[Mapping[str, Any]]] = defaultdict(list)
    for r in waiting:
        by_doc[content_seal.doc_address(str(r["source_uri"]))].append(r)
    docs = sorted(by_doc)
    limit = settings.content_cutover_page_documents
    for start in range(0, len(docs), limit):
        page = docs[start : start + limit]
        whole = [k for k in page if any(r["scope_type"] in _WHOLE_SCOPES for r in by_doc[k])]
        copied = await store.version_keys(c, entry.org_id, entry.ns_id, whole)
        rows = []
        for doc_key in page:
            versions = [v.content_version for v in copied.get(doc_key, [])]
            for r in by_doc[doc_key]:
                rows += _wait_rows(entry, doc_key, r, versions)
        await shard_writes.insert(c, "hold_waits", rows)
    expected.hold_waits = await store.waiting_counts(entry.org, entry.namespace)


def _wait_rows(
    entry: Entry, doc_key: bytes, row: Mapping[str, Any], copied: Collection[int]
) -> list[dict[str, Any]]:
    """The `hold_waits` rows of main's waiting row `row` of the document `doc_key`, whose
    versions the copy wrote are `copied`: one per hold the row names."""
    who = {"agent": str(row["agent"]), "session_id": str(row["session_id"])}
    versions = _carried_versions(row, copied)
    rows = []
    for hold in sorted({int(h) for h in row["hold_ids"]}):
        wait = content_holds.wait_row(
            entry,
            hold,
            UUID(str(row["erasure_id"])),
            doc_key,
            str(row["user_id"]),
            done=False,
            scope_type=str(row["scope_type"]),
            versions=versions,
        )
        rows.append({**wait, **who})
    return rows


def _carried_versions(row: Mapping[str, Any], copied: Collection[int]) -> Collection[int]:
    """The versions the shard's release ends for main's waiting row `row`, whose document's
    versions the copy wrote are `copied`: every one copied for a namespace's or a list's
    (`_WHOLE_SCOPES`), which the cell's release takes whole; those a label reach's row names
    (`label_reach.named_versions`); and none for a user's, whose step reads the heads then.
    A version written on the shard after the copy is no erasure's and stays."""
    if row["scope_type"] in _WHOLE_SCOPES:
        return copied
    if row["scope_type"] == label_reach.WAIT_SCOPE:
        return label_reach.named_versions(row)
    return ()


async def verify(c: ch.ContentShardClient, entry: Entry, expected: Expected) -> None:
    """Compare the namespace's rows on its shard with what main holds (`Expected`): the
    heads by state, the checksum of the live and deleted heads, the documents, the
    segments, the vectors by model, a code row for each live vector, the sync entries, the
    rows of each table of `NAMESPACE_KEYED`, the originals with their bytes and the waits by
    scope. CutoverMismatch names what differs."""
    found = await store.counts(c, entry.org_id, entry.ns_id, NAMESPACE_KEYED)
    wanted = {
        "heads": dict(+expected.heads),
        "checksum": expected.checksum,
        "documents": expected.documents,
        "segments": expected.segments,
        "vectors": dict(+expected.vectors),
        "vector_codes": dict(+expected.coded),
        "sync_entries": expected.sync_entries,
        "carried": {t: expected.carried.get(t, 0) for t in NAMESPACE_KEYED},
        "originals": expected.originals,
        "hold_waits": expected.hold_waits,
    }
    differs = {k: (v, found[k]) for k, v in wanted.items() if found[k] != v}
    if differs:
        raise CutoverMismatch(f"{entry.quoted()} did not verify: (main, shard) {differs}")


__all__ = [
    "CARRIED_TABLES",
    "NAMESPACE_KEYED",
    "ORG_KEYED",
    "CutoverMismatch",
    "Expected",
    "carried_waits",
    "carry_org",
    "carry_rebuilt",
    "copy_namespace",
    "cutover_namespace",
    "cutover_org",
    "verify",
]

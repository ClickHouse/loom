"""The content scale ladder's loader and searches (`bench/content_scale.py`), under the
Postgres authority on a stack of the ladder's own.

The loader registers the stack's warehouse and its shards in the content directory, places
the ladder's namespaces of its own org on them, and writes the corpus through the namespace
writers' batch (`content_writer.write`, then each chunk's vector by `submit_vectors`). Each
write holds one namespace's next batch of documents, so the generator's vectors never sit in
memory whole, and a few writes are in flight at once, so their vectors wait out one writer
batch timer together. As the writer (`writing`), it trains each slice's lists when its
batches make a training due. Once it is done, it runs the term statistics refresh as the
hourly worker does, each hour of term changes once it has settled (`term_statistics`), and
waits for each slice's training to catch up (`trained`). A run that stopped part way is
resumed on the same stack: a document already written is not written again, and its vectors
are sent only where they did not all land; one whose version its last sections ended is
written again over its ended head, once the masking pass took that version's code rows,
postings and chunk terms (`content_scale_run.mask_ended`); the pass keeps its org list rows.
Rung H2 also places neighbour orgs of the ladder's own beside it (`neighbour`). It starts no
server and answers no op, and it refuses a directory that holds an org not the ladder's: no
caller's namespace is ever placed on a shard by it.

A search is measured in one of three cache states (`Cache`): warm, as the searches before it
left the caches; cold data, the shards' filesystem caches dropped and every process's caches
kept; and fully cold, every cache dropped, ClickHouse's in-memory caches and this process's
directory, plans and term statistics too, as a process just started finds them. The cold
states mean something only where the shards' parts live on an object store behind a
filesystem cache (`shard_storage`), and the fully cold p99s are judged only on a remote one
(`content_scale_gates.cold`). Each search runs under a query tag of its own, and its
statements' bytes read, the bytes the filesystem cache read from its object store and served
itself, CPU-seconds and S3 GETs are summed from `system.query_log` on every server it
reached. Its query's vector is the generator's, answered in this process
(`generator_embeds`): the embedder's own cost is the embedder gate's.

A search's keyed reads are counted around the functions that send its keyed statements, and
its rounds around those that run them (`counting`); each statement it sent is read back
with its round, the first table of `ROUNDS` it reads (`statements_under`). A version is
ended by a deletion through its bucket's writer, so a search's head check refuses it
(`end_versions`).

A masking delete is planned just before the pass sends it, while its run's keys are staged
(`planning`): whether its condition selects granules by the primary key, from its `EXPLAIN
indexes = 1`, and the rows its reads are priced at, a keyed read of each table it reads
(`planned`). The rows it read are its query log's and, for a delete a mutation applies, the
reads of the parts the mutation rewrote, which the query log does not count and
`system.part_log` does (`masking_deletes`).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import re
import time
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any
from unittest import mock

import numpy as np

from bench import content_scale_corpus as corpus
from bench import content_scale_rig as rig
from bench.content_scale_gates import NEIGHBOUR_COUNTS
from server.core import ch, content_directory, content_placement, pg
from server.core.errors import BackendUnavailableError, OverloadedError
from server.core.schema import content_migrate
from server.core.vectors.prefix import parse_prefix_label
from server.embedding import content as content_embedding
from server.erasure.store import content_passes
from server.knowledge.app import (
    access_scope,
    content_bm25,
    content_search,
    content_term_stats,
    vector_leg,
)
from server.knowledge.app import content_writer as cw
from server.knowledge.app.writer_client import WriterStarting
from server.knowledge.domain import content_search as search_domain
from server.knowledge.domain import vector_lists
from server.knowledge.domain.access_groups import Group, list_group, namespace_group, principals
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.content_batch import (
    Embedded,
    Entry,
    Op,
    Read,
    Refusal,
    StoredHead,
    by_document,
    current,
)
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.segments import Segment
from server.knowledge.store import content_search as search_store
from server.knowledge.store import shard_writes
from server.knowledge.store import vector_codes as code_store
from server.settings import settings

ORG = "scale-content"
ANSWERS_ORG = f"{ORG}-answers"  # the org content_scale_answers writes its sets under
NAMESPACES = tuple(f"ns{i}" for i in range(8))
# How documents are dealt over NAMESPACES, by index modulo its length: the first namespace
# takes 3 in 10, so the one-namespace class's slice (2.58 x 10^6 chunks at rung L) is past
# `content_exhaustive_rows` and searched through its lists, while each other one's 0.86 x
# 10^6 chunks are read whole.
DEAL = (0, 0, 0, 1, 2, 3, 4, 5, 6, 7)
WAREHOUSE = "ladder"
# A document's chunk ids: document d's chunk c is d * CHUNK_IDS + c.
CHUNK_IDS = 1024
# Not a digest of anything: a ladder never edits a document, so no vector is reused.
_NO_DIGEST = bytes(32)
WRITER_STARTS = 30  # tries of a writer bucket that is still starting
# The address the loader's writer leases name: a process takes a lease only with one.
LOADER_ADDRESS = "127.0.0.1:1"
# An hour of term changes settles once it has ended and its settle time has passed.
TERM_STATS_WAIT_S = 2 * 3600.0
TERM_STATS_POLL_S = 60.0
# A training check runs at most every `content_training_check_seconds` after a batch, and a
# training of a slice of millions of rows takes a while on a CPU.
TRAINING_WAIT_S = 4 * 3600.0
TRAINING_POLL_S = 60.0
# Tries of a query-log read that a busy server refused.
READ_TRIES = 5
# How long a writer's statement waits for one of the process's ClickHouse connections: a
# batch's inserts fan out past the pool, and no caller waits on them.
POOL_WAIT_MS = 600_000


class SharedStack(Exception):
    """The directory holds an org not the ladder's, or a run's org before its start: the
    ladder loads only a fresh stack of its own."""


def neighbour(k: int) -> str:
    """The ladder's `k`th neighbour org, which rung H2 places beside its own."""
    return f"{ORG}-neighbour-{k}"


def ladder_orgs() -> list[str]:
    return [ORG, *(neighbour(k) for k in range(1, max(NEIGHBOUR_COUNTS) + 1)), ANSWERS_ORG]


@dataclass(frozen=True)
class Stack:
    """The services a rung's shard lives on: its writer and search endpoints
    (`host:port`), the shard's database and the target size it is registered with."""

    writer: str
    search: str
    database: str
    target_bytes: int


@contextlib.asynccontextmanager
async def writing() -> AsyncIterator[None]:
    """This process as a writer of its stack: it takes the writer buckets' leases under
    `LOADER_ADDRESS`, which no process forwards to, as each writer of the stack writes
    namespaces of its own, and gives them up on the way out. Meanwhile its statements wait
    up to `POOL_WAIT_MS` for a ClickHouse connection, where a server's are refused after
    `ch_pool_wait_ms`."""
    cw.set_pod_address(LOADER_ADDRESS)
    wait_ms = settings.ch_pool_wait_ms
    settings.ch_pool_wait_ms = POOL_WAIT_MS
    try:
        yield
    finally:
        try:
            await cw.shut_down()
        finally:
            settings.ch_pool_wait_ms = wait_ms


async def refuse_shared(*, fresh: bool = False) -> None:
    """Refuse a directory that holds an org not the ladder's, or with `fresh` any org, an
    earlier ladder run's included."""
    row = await pg.fetchrow(
        "SELECT org FROM loom.content_orgs WHERE org <> ALL($1::text[]) OR $2 LIMIT 1",
        ladder_orgs(),
        fresh,
    )
    if row is not None:
        raise SharedStack(
            f"the directory holds org {row['org']!r}: use a fresh stack of the ladder's own"
        )


async def register(stack: Stack, count: int = 1, *, resume: bool = False) -> list[int]:
    """The stack's warehouse and `count` shards registered, with the content migrations
    applied, on a directory that holds no org yet: one shard is the stack's database, more
    are its database with a suffix each. With `resume`, the shards an earlier run
    registered, a shard of each of those databases, on a directory that holds the ladder's
    orgs alone."""
    databases = [stack.database] if count == 1 else [f"{stack.database}_{i}" for i in range(count)]
    if resume:
        await refuse_shared()
        registered = (await content_directory.registry()).shards.values()
        found = []
        for database in databases:
            of = [
                s.shard for s in registered if s.warehouse == WAREHOUSE and s.database == database
            ]
            if len(of) != 1:
                raise SharedStack(f"no one shard of database {database!r} to resume on")
            found += of
        return found
    await refuse_shared(fresh=True)
    async with content_directory.writing() as w:
        await content_directory.register_warehouse(w, WAREHOUSE, stack.writer, stack.search)
        shards = [
            await content_directory.register_shard(
                w, "pooled", "", WAREHOUSE, database, stack.target_bytes
            )
            for database in databases
        ]
    for shard in shards:
        await content_migrate.apply_shard(shard)
    return shards


async def place(
    shard: int, namespaces: Sequence[str] = NAMESPACES, org: str | None = None
) -> dict[str, content_directory.Entry]:
    """`namespaces` of the ladder's own org, or of `org`, placed on `shard`, with their
    `placement` rows; a namespace placed by an earlier run keeps its row."""
    await refuse_shared()
    org = org or ORG
    async with pg.transaction() as conn:
        made = await content_directory.place(conn, org, list(namespaces), shard=shard)
    await content_placement.insert_placement(made)
    return dict((await content_directory.resolve(org, list(namespaces))).placed)


def namespace_of(d: int) -> str:
    return NAMESPACES[DEAL[d % len(DEAL)]]


def group_email(g: int) -> str:
    return f"group-{g}@ladder.invalid"


def access_group(entry: content_directory.Entry, g: int | None) -> Group:
    """Access group `g` of a namespace, a list of one member, the group's reader; the
    namespace-wide group for None."""
    if g is None:
        return namespace_group(entry.ns_id, DIRECT)
    return list_group(entry.ns_id, DIRECT, AccessList(emails=(group_email(g),)))


def reader(groups: Iterable[int]) -> frozenset[bytes]:
    """The principals of a reader granted `groups`."""
    return principals(emails=[group_email(g) for g in groups])


def chunk_id(d: int, chunk: int) -> int:
    if not 0 <= chunk < CHUNK_IDS:
        raise ValueError(f"chunk {chunk} is past the {CHUNK_IDS} a document's ids hold")
    return d * CHUNK_IDS + chunk


def chunk_key(
    entry: content_directory.Entry, doc: corpus.Document, chunk: int
) -> search_domain.ChunkKey:
    """A ladder chunk's key, by which the legs order equal scores. A ladder document is
    written once, so its content version breaks no tie and stands at 0."""
    return (entry.ns_id, doc_address(doc.uri), 0, chunk)


def document_of(uri: str) -> int:
    """The document index a ladder address names."""
    return int(uri.rsplit("/", 1)[1])


def entry_of(doc: corpus.Document, group: Group, head: StoredHead | None = None) -> Entry:
    """A document's write: one segment a chunk, its windows laid end to end, each with its
    context; with `head`, the head at its address, a new version over it."""
    segments, start = [], 0
    for i, text in enumerate(doc.texts):
        segments.append(Segment(i, len(doc.texts), start, start + len(text), text))
        start += len(text) + 1
    whole = " ".join(doc.texts)
    return Entry(
        source_uri=doc.uri,
        op=Op.WRITE,
        over=None if head is None else Read(head.content_version, head.head_version),
        segments=tuple(segments),
        contexts=doc.contexts or ("",) * len(segments),
        group=group,
        revision=1 if head is None else head.revision + 1,
        content_sha256=hashlib.sha256(whole.encode()).hexdigest(),
    )


def width(entry: content_directory.Entry) -> int:
    parsed = parse_prefix_label(entry.models[0])
    if parsed is None:
        raise ValueError(f"the namespace's model {entry.models[0]!r} names no width")
    return parsed[0]


@dataclass
class Loaded:
    """What a load put in the store: documents and chunks, written now or by the run it
    resumed, documents refused, vectors dropped, its seconds, each document's chunks by
    index, and the documents it did not land whole, by address, each with its cause:
    `refused` by the writer, or a vector of it dropped (`vectors_dropped`)."""

    documents: int = 0
    chunks: int = 0
    refused: int = 0
    vectors_dropped: int = 0
    seconds: float = 0.0
    counts: list[int] = field(default_factory=list)
    unlanded: dict[bytes, str] = field(default_factory=dict)

    def add(self, other: Loaded) -> None:
        self.documents += other.documents
        self.chunks += other.chunks
        self.refused += other.refused
        self.vectors_dropped += other.vectors_dropped
        self.unlanded |= other.unlanded


def unlanded_of(docs: Iterable[corpus.Document], got: Loaded) -> dict[int, str]:
    """The documents of `docs` that `got`, their write, did not land whole, by index, each
    with its cause."""
    index = {doc_address(d.uri): d.index for d in docs}
    return {index[key]: cause for key, cause in got.unlanded.items()}


async def bounded(
    jobs: Iterable[Awaitable[None]] | AsyncIterator[Awaitable[None]], in_flight: int
) -> None:
    """`jobs` run with at most `in_flight` at once, each started as a slot frees, and taken
    from `jobs`, awaited where they come from an asynchronous iterator, only then; the first
    to fail cancels the others and raises."""
    running: set[asyncio.Future[None]] = set()

    async def settle() -> None:
        nonlocal running
        finished, running = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
        for f in finished:
            f.result()

    waiting = jobs if isinstance(jobs, AsyncIterator) else _each(jobs)
    try:
        while True:
            while len(running) >= in_flight:
                await settle()
            job = await anext(waiting, None)
            if job is None:
                break
            running.add(asyncio.ensure_future(job))
        while running:
            await settle()
    finally:
        for f in running:
            f.cancel()
        await asyncio.gather(*running, return_exceptions=True)


async def _each[T](items: Iterable[T]) -> AsyncIterator[T]:
    for item in items:
        yield item


async def past_start[T](send: Callable[[], Awaitable[T]]) -> T:
    """`send`'s answer, sent again while its writer bucket is still starting, up to
    `WRITER_STARTS` tries."""
    for _ in range(WRITER_STARTS - 1):
        try:
            return await send()
        except WriterStarting as e:
            await asyncio.sleep(float(e.extra.get("retry_after_s", 1)))
    return await send()


async def _write(
    entry: content_directory.Entry, bucket: int, entries: Sequence[Entry]
) -> list[Refusal | None]:
    """`entries` written by `bucket`'s writer on this process, waiting out its start."""
    return await past_start(lambda: cw.write(entry.org, entry.namespace, bucket, entries))


async def holding(entry: content_directory.Entry, bucket: int) -> cw.Bucket:
    """`bucket`'s writer on this process, started: taken when another process let it go,
    as a hosted rung's loader process does at each checkpoint and at its end."""
    return await past_start(lambda: cw.hold(entry.org, entry.namespace, bucket))


def embedded(
    entry: content_directory.Entry,
    key: bytes,
    version: int,
    vectors: np.ndarray,
    skip: Collection[int] = (),
) -> list[Embedded]:
    """A document's chunk vectors as the embedder returns them, but the chunks in `skip`."""
    values, scales = corpus.int8_rows(vectors)
    return [
        Embedded(key, version, c, entry.models[0], tuple(values[c].tolist()), float(scales[c]),
                 _NO_DIGEST, False, 0)
        for c in range(len(vectors))
        if c not in skip
    ]  # fmt: skip


# The tag the loader's own reads of the heads it writes run under, so a tag that counts a
# write's statements does not count them.
HARNESS_TAG = "content-ladder:harness"


async def _heads(
    shard: ch.ContentShardClient, entry: content_directory.Entry, docs: Sequence[corpus.Document]
) -> dict[bytes, StoredHead]:
    """The head at each of `docs`' addresses that has one, as the writer reads it
    (`content_batch.current`): a live one, or one a deletion ended."""
    keys = [doc_address(d.uri) for d in docs]
    with ch.query_tag(HARNESS_TAG):
        found = await shard_writes.heads_of(shard, entry.org_id, entry.ns_id, keys)
    heads = {bytes(k): current(hs) for k, hs in by_document(found).items()}
    return {k: h for k, h in heads.items() if h is not None}


async def write_batch(
    entry: content_directory.Entry,
    docs: Sequence[corpus.Document],
    layout: corpus.Layout,
    group_index: int | None = None,
    *,
    again: Sequence[Embedded] = (),
    upserts: bool = False,
) -> Loaded:
    """One batch of `docs` of `entry`'s namespace written, its writer buckets at once, then
    their vectors with `again`, vectors of documents written before; each document in its
    layout's group (namespace-wide where it has none), or all in `group_index`. With
    `upserts`, each one is a new version over the head at its address, read first.

    The documents' writes and vectors are built in threads, off the loop: rung L's writer
    times its writes on it (`content_scale_run.timed_chain`)."""
    by_bucket: dict[int, list[corpus.Document]] = {}
    for d in docs:
        bucket = content_directory.doc_bucket(doc_address(d.uri), entry.writer_buckets)
        by_bucket.setdefault(bucket, []).append(d)

    async def written(
        bucket: int, part: list[corpus.Document]
    ) -> tuple[list[corpus.Document], dict[bytes, int]]:
        shard = await content_directory.writer_client(entry.shard_of_bucket(bucket))
        over = await _heads(shard, entry, part) if upserts else {}
        groups = [
            layout.group_of(d.index, d.directory) if group_index is None else group_index
            for d in part
        ]

        def writes() -> list[Entry]:
            return [
                entry_of(d, access_group(entry, g), over.get(doc_address(d.uri)))
                for d, g in zip(part, groups, strict=True)
            ]

        refused = await _write(entry, bucket, await asyncio.to_thread(writes))
        landed = [d for d, r in zip(part, refused, strict=True) if r is None]
        heads = await _heads(shard, entry, landed)
        return landed, {k: h.content_version for k, h in heads.items()}

    found = await asyncio.gather(*(written(b, part) for b, part in sorted(by_bucket.items())))
    version = {k: v for _, versions in found for k, v in versions.items()}
    landed = [d for part, _ in found for d in part]

    def rows() -> list[Embedded]:
        out = list(again)
        for d in landed:
            key = doc_address(d.uri)
            out += embedded(entry, key, version[key], d.vectors)
        return out

    vectors = await asyncio.to_thread(rows)
    landed_vectors = await cw.submit_vectors(entry, vectors) if vectors else []
    wrote = {d.index for d in landed}
    unlanded = {doc_address(d.uri): "refused" for d in docs if d.index not in wrote}
    for v, ok in zip(vectors, landed_vectors, strict=True):
        if not ok:
            unlanded[v.doc_key] = "vectors_dropped"
    return Loaded(
        documents=len(landed),
        chunks=sum(len(d.texts) for d in landed),
        refused=len(docs) - len(landed),
        vectors_dropped=landed_vectors.count(False),
        unlanded=unlanded,
    )


# The chunks whose vectors landed of each live version a resumed batch read: keyed by the
# table's sort key, its content version first.
_LANDED = (
    "SELECT doc_key, groupUniqArray(chunk) AS chunks FROM vectors "
    "WHERE content_version IN {versions:Array(UInt64)} AND org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND doc_key IN {doc_keys:Array(FixedString(16))} "
    "AND model = {model:String} GROUP BY doc_key"
)
# A head row a deletion wrote in one of the namespaces given.
_ENDED = (
    "SELECT 1 AS ended FROM heads WHERE (org_id, ns_id) IN "
    "{namespaces:Array(Tuple(UInt64, UInt64))} AND state = 'deleted' LIMIT 1"
)


async def any_ended(shard: int, entries: Iterable[content_directory.Entry]) -> bool:
    """Whether a deletion ended a version in one of `entries`' namespaces on `shard`: a
    resumed load writes such a version's document again (`load_documents`), so the masking
    pass must take that version's code rows and postings first, or a search reads both."""
    client = await content_directory.writer_client(shard)
    namespaces = sorted((e.org_id, e.ns_id) for e in entries)
    return bool(await client.query_all(_ENDED, {"namespaces": namespaces}))


async def end_versions(entry: content_directory.Entry, uris: Collection[str]) -> int:
    """The live version at each of `uris` in `entry`'s namespace deleted by its bucket's
    writer on this process (`writing`): a search's head check refuses its chunks, whose
    codes are still scanned. How many were deleted."""
    by_bucket: dict[int, list[bytes]] = {}
    for uri in uris:
        key = doc_address(uri)
        by_bucket.setdefault(content_directory.doc_bucket(key, entry.writer_buckets), []).append(
            key
        )
    uri_of = {doc_address(u): u for u in uris}
    ended = 0
    for bucket, keys in sorted(by_bucket.items()):
        shard = await content_directory.writer_client(entry.shard_of_bucket(bucket))
        heads = await shard_writes.heads_of(shard, entry.org_id, entry.ns_id, keys)
        deletes = [
            Entry(
                source_uri=uri_of[bytes(h.doc_key)],
                op=Op.DELETE,
                over=Read(h.content_version, h.head_version),
                content_version=h.content_version,
            )
            for h in heads
            if h.state == "live"
        ]
        if deletes:
            ended += (await _write(entry, bucket, deletes)).count(None)
    return ended


async def _live_heads(
    entry: content_directory.Entry, keys: Iterable[bytes]
) -> AsyncIterator[tuple[ch.ContentShardClient, dict[bytes, int]]]:
    """Each shard `keys` fall on in `entry`'s namespace, with the live content version of
    each of its keys that has one (`shard_writes.heads_of`, which splits its keys)."""
    by_shard: dict[int, list[bytes]] = {}
    for k in keys:
        bucket = content_directory.doc_bucket(k, entry.writer_buckets)
        by_shard.setdefault(entry.shard_of_bucket(bucket), []).append(k)
    for shard_id, part in by_shard.items():
        shard = await content_directory.writer_client(shard_id)
        heads = await shard_writes.heads_of(shard, entry.org_id, entry.ns_id, part)
        yield shard, {bytes(h.doc_key): h.content_version for h in heads if h.state == "live"}


async def live_versions(entry: content_directory.Entry, indices: Iterable[int]) -> dict[int, int]:
    """The live content version of each of `indices`' documents in `entry`'s namespace that
    has one."""
    keys = {doc_address(corpus.uri_of(d)): d for d in indices}
    out: dict[int, int] = {}
    async for _, live in _live_heads(entry, keys):
        out |= {keys[k]: v for k, v in live.items()}
    return out


async def written_before(
    entry: content_directory.Entry, indices: Sequence[int]
) -> dict[int, tuple[int, set[int]]]:
    """The documents of `indices` an earlier run wrote: each one's live content version and
    the chunks whose vectors landed."""
    keys = {doc_address(corpus.uri_of(d)): d for d in indices}
    out: dict[int, tuple[int, set[int]]] = {}
    async for shard, live in _live_heads(entry, keys):
        if not live:
            continue
        rows = await shard.query_all(
            _LANDED,
            {
                "versions": sorted(set(live.values())),
                "org_id": entry.org_id,
                "ns_id": entry.ns_id,
                "doc_keys": sorted(live),
                "model": entry.models[0],
            },
        )
        chunks = {bytes(r["doc_key"]): {int(c) for c in r["chunks"]} for r in rows}
        out |= {keys[k]: (v, chunks.get(k, set())) for k, v in live.items()}
    return out


async def write_again(
    entry: content_directory.Entry, docs: Sequence[corpus.Document], layout: corpus.Layout
) -> Loaded:
    """`docs`, some of which an earlier run may have written, written into `entry`'s
    namespace as a resumed load writes them (`load_documents`): one it wrote is not written
    again, and only its vectors that did not land are sent."""
    before = await written_before(entry, [d.index for d in docs])
    again: list[Embedded] = []
    for d in docs:
        if d.index in before:
            version, landed = before[d.index]
            again += embedded(entry, doc_address(d.uri), version, d.vectors, landed)
    fresh = [d for d in docs if d.index not in before]
    got = await write_batch(entry, fresh, layout, again=again, upserts=True)
    got.documents += len(before)
    got.chunks += sum(len(d.texts) for d in docs if d.index in before)
    return got


# The documents a writer bucket wrote whose version is live.
_LIVE_HEADS = (
    "SELECT count(DISTINCT doc_key) AS n FROM heads FINAL WHERE org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND writer_bucket = {bucket:UInt16} AND state = 'live'"
)


async def live_heads(entry: content_directory.Entry, bucket: int) -> int:
    """How many of writer bucket `bucket`'s documents in `entry`'s namespace have a live
    version."""
    shard = await content_directory.writer_client(entry.shard_of_bucket(bucket))
    params = {"org_id": entry.org_id, "ns_id": entry.ns_id, "bucket": bucket}
    with ch.query_tag(HARNESS_TAG):
        [row] = await shard.query_all(_LIVE_HEADS, params)
    return int(row["n"])


async def load_documents(
    entry: content_directory.Entry,
    spec: corpus.Spec,
    layout: corpus.Layout,
    indices: Sequence[int],
    *,
    resume: bool = False,
) -> tuple[Loaded, dict[int, int]]:
    """Documents `indices` of the corpus written into `entry`'s namespace, and each one's
    chunks. With `resume`, one an earlier run wrote is not drawn again: only its vectors
    are, and only those that did not land are sent; one whose version that run's last
    sections ended is written again over its ended head, the masking pass having taken that
    version's code rows, postings and chunk terms first (`content_scale_run.mask_ended`)."""
    before = await written_before(entry, indices) if resume else {}
    again: list[Embedded] = []
    counts: dict[int, int] = {}
    for d, (version, landed) in before.items():
        vectors = corpus.document_vectors(spec, d)
        counts[d] = len(vectors)
        again += embedded(entry, doc_address(corpus.uri_of(d)), version, vectors, landed)
    docs = [corpus.document(spec, d) for d in indices if d not in before]
    counts |= {d.index: len(d.texts) for d in docs}
    got = await write_batch(entry, docs, layout, again=again, upserts=resume)
    got.documents += len(before)
    got.chunks += sum(counts[d] for d in before)
    return got, counts


async def load(
    entries: Mapping[str, content_directory.Entry],
    spec: corpus.Spec,
    layout: corpus.Layout,
    total: int,
    batch_documents: int,
    *,
    in_flight: int = 1,
    resume: bool = False,
    progress: Callable[[Loaded], None] = lambda _: None,
) -> Loaded:
    """The corpus's first `total` documents written, each into its namespace of `NAMESPACES`
    (`namespace_of`): each write holds the next `batch_documents` documents of one
    namespace, the last of each namespace fewer, and `in_flight` writes run at once
    (`load_documents`)."""
    done, started = Loaded(counts=[0] * total), time.monotonic()

    async def write(namespace: str, indices: list[int]) -> None:
        got, counts = await load_documents(entries[namespace], spec, layout, indices, resume=resume)
        done.add(got)
        for d, n in counts.items():
            done.counts[d] = n
        done.seconds = time.monotonic() - started
        progress(done)

    def writes() -> Iterator[Awaitable[None]]:
        pending: dict[str, list[int]] = {}
        for d in range(total):
            name = namespace_of(d)
            part = pending.setdefault(name, [])
            part.append(d)
            if len(part) == batch_documents:
                yield write(name, pending.pop(name))
        for namespace, part in pending.items():
            yield write(namespace, part)

    if batch_documents < 1:
        raise ValueError("a batch holds a document")
    await bounded(writes(), in_flight)
    return done


async def term_statistics(shard: int, *, wait_s: float = TERM_STATS_WAIT_S) -> None:
    """The cell's term statistics brought up to the load, as the hourly refresh brings
    them: the refresh run over the shard until its `term_changes` holds no hour, each hour
    taken once it has settled. RuntimeError when hours are left after `wait_s`."""
    client = await content_directory.writer_client(shard)
    deadline = time.monotonic() + wait_s
    while True:
        await content_term_stats.refresh([shard])
        [row] = await client.query_all("SELECT count() AS n FROM term_changes")
        if not int(row["n"]):
            return
        if time.monotonic() > deadline:
            raise RuntimeError(f"shard {shard}'s term changes did not settle in {wait_s:.0f} s")
        await asyncio.sleep(TERM_STATS_POLL_S)


async def trained(
    shard: int, entries: Mapping[str, content_directory.Entry], *, wait_s: float = TRAINING_WAIT_S
) -> dict[str, str]:
    """How a search reads each namespace's slice on `shard` once its training caught up with
    the load: `lists` for a slice past `content_exhaustive_rows` with a complete generation,
    else `exhaustive`, every code row read (`vector_lists.plan`). It waits while a slice is
    due a training, as the writer's training check decides (`vector_lists.due`), or one is
    running; RuntimeError when one still is after `wait_s`."""
    client = await content_directory.writer_client(shard)
    deadline = time.monotonic() + wait_s
    while True:
        paths, waiting = {}, []
        for name, e in entries.items():
            model = e.models[0]
            found = await code_store.generations(client, e.org_id, e.ns_id)
            coded = await code_store.slice_rows(client, e.org_id, e.ns_id)
            done = vector_lists.newest_complete(found, model)
            rows = coded.get(
                (model, vector_lists.UNTRAINED if done is None else done.generation), 0
            )
            due = vector_lists.due(
                rows,
                done,
                exhaustive_rows=settings.content_exhaustive_rows,
                growth=settings.content_retrain_growth,
            )
            if due or any(g.model == model and not g.complete for g in found):
                waiting.append(name)
            past = done is not None and rows > settings.content_exhaustive_rows
            paths[name] = "lists" if past else "exhaustive"
        if not waiting:
            return paths
        if time.monotonic() > deadline:
            raise RuntimeError(
                f"the slices of {', '.join(waiting)} still train after {wait_s:.0f} s"
            )
        await asyncio.sleep(TRAINING_POLL_S)


# The disks under each MergeTree table of a database, each with its object store: an object
# store, S3 or a local one, behind a filesystem cache shows as an object-storage disk with a
# cache path.
_DISKS = (
    "SELECT t.name AS table, d.name AS disk, d.type AS type, d.cache_path AS cache, "
    "d.object_storage_type AS store "
    "FROM system.tables AS t "
    "INNER JOIN (SELECT policy_name, arrayJoin(disks) AS disk FROM system.storage_policies) "
    "AS p ON p.policy_name = t.storage_policy "
    "INNER JOIN system.disks AS d ON d.name = p.disk "
    "WHERE t.database = {db:String} AND t.engine LIKE '%MergeTree'"
)


@dataclass(frozen=True)
class Storage:
    """Where a database's shard tables keep their parts: the object stores under their
    disks, as `system.disks` names them (`S3` on ClickHouse Cloud, `Local` on
    `dev/clickhouse-shard/`), and why no cache state can be measured there, None when one
    can."""

    stores: tuple[str, ...]
    refusal: str | None


async def shard_storage(client: Any, database: str) -> Storage:
    """Where the shard tables in `database` keep their parts. A table on a disk that is not
    an object store behind a filesystem cache is refused: no filesystem cache stands between
    a search and its parts, so a cold-data search drops nothing. A local object store is not
    refused, though its cold p99s are not judged (`content_scale_gates.cold`)."""
    rows = await client.query_all(_DISKS, {"db": database})
    if not rows:
        return Storage((), f"database {database!r} holds no MergeTree table")
    stores = tuple(sorted({str(r["store"]) for r in rows}))
    bare = sorted(
        {
            f"{r['table']} on {r['disk']}"
            for r in rows
            if not (r["type"] == "ObjectStorage" and r["cache"])
        }
    )
    if bare:
        return Storage(
            stores,
            f"{len(bare)} tables of {database!r} keep their parts on a disk that is not an "
            f"object store behind a filesystem cache, such as {bare[0]}",
        )
    return Storage(stores, None)


# --- searches -----------------------------------------------------------------------------
class Cache(StrEnum):
    WARM = "warm"
    COLD_DATA = "cold_data"
    COLD = "cold"


# The shards' caches: what a cold-data search finds empty.
DROP_DATA = ("SYSTEM DROP FILESYSTEM CACHE",)
# ClickHouse's in-memory caches, which a fully cold search finds empty too.
DROP_PROCESS = (
    "SYSTEM DROP MARK CACHE",
    "SYSTEM DROP UNCOMPRESSED CACHE",
    "SYSTEM DROP PRIMARY INDEX CACHE",
    "SYSTEM DROP INDEX MARK CACHE",
    "SYSTEM DROP INDEX UNCOMPRESSED CACHE",
    "SYSTEM DROP QUERY CONDITION CACHE",
    "SYSTEM DROP QUERY CACHE",
    "SYSTEM DROP PAGE CACHE",
)


def drops(cache: Cache) -> tuple[str, ...]:
    if cache is Cache.WARM:
        return ()
    return DROP_DATA if cache is Cache.COLD_DATA else (*DROP_DATA, *DROP_PROCESS)


def forget_process_caches() -> None:
    """This process's caches, as a process just started has none: the directory, the
    searches' answer and stage times and plans, the term statistics and the readers'
    principals."""
    content_directory.clear()
    content_search.reset()
    content_bm25.reset_cache()
    access_scope.reset()


async def drop_caches(servers: Sequence[Any], cache: Cache) -> None:
    for server in servers:
        for statement in drops(cache):
            await server.execute(statement)
    if cache is Cache.COLD:
        forget_process_caches()


# Every statement under the tag, a parallel replica's or a remote() shard's too, which
# carries its initial statement's comment: each logs only its own CPU and storage reads.
# Bytes read come from the initial statements alone, whose counts already hold what their
# secondary statements read. `read_bytes` is what the statements processed, uncompressed,
# whatever the caches held. The bytes the filesystem cache read from its object store, S3 or
# a local one, and the bytes it served itself are what a cold search pays; GETs are S3's, so
# 0 on a local object store.
_STATEMENTS = """
SELECT countIf(is_initial_query) AS statements,
       sumIf(read_bytes, is_initial_query) AS read_bytes,
       sum(ProfileEvents['CachedReadBufferReadFromSourceBytes']) AS fetched_bytes,
       sum(ProfileEvents['CachedReadBufferReadFromCacheBytes']) AS cached_bytes,
       sum(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds'])
           / 1e6 AS cpu_s,
       sum(ProfileEvents['DiskS3GetObject']) AS gets
FROM system.query_log
WHERE event_date >= yesterday() AND type IN ('QueryFinish', 'ExceptionWhileProcessing')
  AND position(log_comment, {tag:String}) > 0
"""


@dataclass(frozen=True)
class Reads:
    statements: int = 0
    read_bytes: int = 0
    fetched_bytes: int = 0
    cached_bytes: int = 0
    cpu_s: float = 0.0
    gets: int = 0

    def __add__(self, other: Reads) -> Reads:
        return Reads(
            self.statements + other.statements,
            self.read_bytes + other.read_bytes,
            self.fetched_bytes + other.fetched_bytes,
            self.cached_bytes + other.cached_bytes,
            self.cpu_s + other.cpu_s,
            self.gets + other.gets,
        )


async def _log_rows(server: Any, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
    """`sql`'s rows of `server`'s system logs, flushed first, tried again while the server
    is busy."""

    async def read() -> list[dict[str, Any]]:
        await server.execute("SYSTEM FLUSH LOGS")
        rows: list[dict[str, Any]] = await server.query_all(sql, dict(params))
        return rows

    for attempt in range(READ_TRIES - 1):
        try:
            return await read()
        except (OverloadedError, BackendUnavailableError):
            await asyncio.sleep(2.0**attempt)
    return await read()


async def _logged(server: Any, tag: str) -> Reads:
    """What `server` logged under `tag`."""
    [row] = await _log_rows(server, _STATEMENTS, {"tag": tag})
    return Reads(
        int(row["statements"]),
        int(row["read_bytes"]),
        int(row["fetched_bytes"]),
        int(row["cached_bytes"]),
        float(row["cpu_s"]),
        int(row["gets"]),
    )


async def reads(servers: Sequence[Any], tag: str) -> Reads:
    """What the statements under `tag` read, summed over `servers`."""
    total = Reads()
    for server in servers:
        total += await _logged(server, tag)
    return total


@dataclass(frozen=True)
class Searched:
    """One search: its page as chunk ids, its time, its coverage notes and its reads."""

    page: list[int]
    ms: float
    coverage: int
    reads: Reads


Search = Callable[[], Awaitable[content_search.ContentAnswer]]


def page_ids(answer: content_search.ContentAnswer) -> list[int]:
    return [chunk_id(document_of(h.source_uri), h.chunk) for h in answer.hits]


async def measured(search: Search, servers: Sequence[Any], cache: Cache) -> Searched:
    """`search` run in `cache`'s state under a tag of its own, with what it read."""
    await drop_caches(servers, cache)
    tag = f"content-ladder:{uuid.uuid4().hex}"
    started = time.monotonic()
    with ch.query_tag(tag):
        answer = await search()
    ms = (time.monotonic() - started) * 1000
    return Searched(page_ids(answer), ms, len(answer.coverage), await reads(servers, tag))


@contextlib.contextmanager
def generator_embeds(queries: Sequence[corpus.Query]) -> Iterator[None]:
    """A search's query embed answered, in this process, with the query's generator vector:
    the corpus's vectors are the generator's, so no embedder's vector of the text matches
    them. A text that is not a query's has none, and its search's vector leg is lost."""
    by_text = {q.text: [float(x) for x in q.vector] for q in queries}
    if len(by_text) != len(queries):
        raise ValueError("two queries share a text")
    with answered_embeds(by_text):
        yield


@contextlib.contextmanager
def answered_embeds(by_text: Mapping[str, list[float]]) -> Iterator[None]:
    """A search's query embed answered, in this process, with the vector `by_text` holds for
    its text; a text it holds none of loses its search's vector leg."""

    async def documents_vector(text: str, model: str, *, reads: Any) -> list[float] | None:
        return by_text.get(text)

    with mock.patch.object(content_embedding, "documents_vector", documents_vector):
        yield


def search_of(
    namespaces: Sequence[str],
    text: str,
    groups: Iterable[int],
    *,
    whole_org: bool,
    early: bool,
    limit: int = rig.TOP,
) -> Search:
    caller = reader(groups)

    async def run() -> content_search.ContentAnswer:
        return await content_search.search(
            ORG,
            list(namespaces),
            text,
            caller,
            limit=limit,
            lexical_weight=rig.LEXICAL_WEIGHT,
            whole_org=whole_org,
            early=early,
        )

    return run


# --- keyed reads and rounds ---------------------------------------------------------------
# Each statement's round, by the first table of these it reads.
ROUNDS = (
    ("vectors", "vectors"),
    ("heads", "heads"),
    ("chunk_terms", "completion"),
    ("segments", "segments"),
    ("postings", "candidates"),
    ("vector_codes", "candidates"),
    # The candidate statement reads `placement` beside its legs: one that reads neither leg,
    # as a search whose words all draw nothing sends, is known by it.
    ("placement", "candidates"),
)


@dataclass(frozen=True)
class Statement:
    """One statement a search sent: the replica that ran it, its round, its wall time, its
    object-store GETs, when it started, in microseconds, and its CPU-seconds; whether it
    ended in an exception, so its time is not its work's; and the rows it read."""

    host: str
    round: str | None
    ms: float
    gets: int
    start_us: int
    cpu_s: float = 0.0
    failed: bool = False
    rows: int = 0

    @property
    def end_us(self) -> int:
        return self.start_us + int(self.ms * 1000)


def round_of(tables: Sequence[str]) -> str | None:
    names = {t.rsplit(".", 1)[-1] for t in tables}
    return next((kind for table, kind in ROUNDS if table in names), None)


def statement_of(row: Mapping[str, Any]) -> Statement:
    """A statement from a query log row of the columns `Statement` holds, its round from
    the row's `tables`."""
    return Statement(
        str(row["host"]),
        round_of(row["tables"]),
        float(row["ms"]),
        int(row["gets"]),
        int(row["start_us"]),
        float(row["cpu_s"]),
        bool(row["failed"]),
        int(row["rows"]),
    )


# Each initial statement under a tag, with its round's tables.
_ROUND_STATEMENTS = """
SELECT hostName() AS host, tables, query_duration_ms AS ms,
       ProfileEvents['DiskS3GetObject'] AS gets,
       toUnixTimestamp64Micro(query_start_time_microseconds) AS start_us,
       (ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds'])
           / 1e6 AS cpu_s,
       type = 'ExceptionWhileProcessing' AS failed, read_rows AS rows
FROM system.query_log
WHERE event_date >= yesterday() AND type IN ('QueryFinish', 'ExceptionWhileProcessing')
  AND is_initial_query AND position(log_comment, {tag:String}) > 0
"""


async def statements_under(servers: Sequence[Any], tag: str) -> list[Statement]:
    """Each initial statement under `tag` on every one of `servers`."""
    found = [await _log_rows(s, _ROUND_STATEMENTS, {"tag": tag}) for s in servers]
    return [statement_of(r) for rows in found for r in rows]


def quantile(values: Sequence[float], q: float) -> float | None:
    return float(np.quantile(values, q)) if values else None


def of_round(statements: Iterable[Statement], name: str) -> list[Statement]:
    """The statements of round `name` that ran to their end: a failed one's time is not
    its work's."""
    return [s for s in statements if s.round == name and not s.failed]


def summary(name: str, cold: Sequence[Statement], warm: Sequence[Statement]) -> dict[str, Any]:
    """A round's statements, cold and warm: their mean GETs cold and p50 and p99 times."""
    out: dict[str, Any] = {"round": name, "gets": float(np.mean([s.gets for s in cold] or [0]))}
    for label, found in (("cold", cold), ("warm", warm)):
        out[f"{label}_p50_ms"] = quantile([s.ms for s in found], 0.5)
        out[f"{label}_p99_ms"] = quantile([s.ms for s in found], 0.99)
    return out


@dataclass
class Keyed:
    """What a search read by key, and its rounds: the vectors it rescored, the heads its
    page checked and the documents whose segments the page read, a head and a document
    being a document version; its rescoring rounds and its page's refill rounds."""

    vectors: int = 0
    heads: int = 0
    documents: int = 0
    rescore_rounds: int = 0
    refill_rounds: int = 0

    @property
    def reads(self) -> int:
        return self.vectors + self.heads + self.documents

    @property
    def extra_rounds(self) -> int:
        """The rescoring rounds past the first, each of `content_rescore_round` vectors."""
        return max(self.rescore_rounds - 1, 0)


def _versions(keys: Iterable[search_store.PageKey]) -> int:
    return len({k.key[:3] for k in keys})


@contextlib.contextmanager
def counting(found: Keyed) -> Iterator[None]:
    """The searches of this block, run one at a time, counted into `found` around the
    functions that build their keyed statements, once a statement, not once a hedge of it
    (`vector_leg.rescore_round`, `page_sql`, `segments_sql`), and the page's walk
    (`content_search._page`)."""
    rescore_round, page = vector_leg.rescore_round, content_search._page
    page_sql, segments_sql = search_store.page_sql, search_store.segments_sql

    async def rescored(batch: Sequence[Any], send: Any) -> Any:
        found.vectors += len(batch)
        found.rescore_rounds += 1
        return await rescore_round(batch, send)

    async def paged(*args: Any, **kwargs: Any) -> Any:
        walked = await page(*args, **kwargs)
        found.refill_rounds = max(found.refill_rounds, walked.rounds)
        return walked

    def checked(
        org_id: int, keys: Sequence[search_store.PageKey], *args: Any, **kwargs: Any
    ) -> Any:
        found.heads += _versions(keys)
        found.documents += _versions(k for k in keys if k.wanted)
        return page_sql(org_id, keys, *args, **kwargs)

    def segments(org_id: int, keys: Sequence[search_store.PageKey]) -> Any:
        found.documents += _versions(k for k in keys if k.wanted)
        return segments_sql(org_id, keys)

    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(vector_leg, "rescore_round", rescored))
        stack.enter_context(mock.patch.object(content_search, "_page", paged))
        stack.enter_context(mock.patch.object(search_store, "page_sql", checked))
        stack.enter_context(mock.patch.object(search_store, "segments_sql", segments))
        yield


async def keyed(
    search: Search, servers: Sequence[Any], cache: Cache
) -> tuple[Keyed, list[Statement]]:
    """`search` run in `cache`'s state under a tag of its own: what it read by key
    (`counting`), and each statement it sent, from every server it reached. RuntimeError
    for a search that answered with hits but was counted no head check or rescoring round:
    the server no longer sends them through the functions `counting` wraps."""
    await drop_caches(servers, cache)
    tag = f"content-ladder:{uuid.uuid4().hex}"
    found = Keyed()
    with counting(found), ch.query_tag(tag):
        answer = await search()
    if answer.hits and not (found.heads and found.rescore_rounds):
        raise RuntimeError(
            f"a search with {len(answer.hits)} hits was counted {found.heads} heads and "
            f"{found.rescore_rounds} rescoring rounds: `counting` no longer wraps what sends them"
        )
    return found, await statements_under(servers, tag)


# --- the masking pass's deletes -----------------------------------------------------------
# The tag the masking pass sends its statements under (`content_masking.mask_shard`).
MASKING_TAG = "content_masking"
# The key a restore check reads `heads` by (`content_passes.named_sql`).
_VERSION = "org_id, ns_id, doc_key, content_version"


@dataclass(frozen=True)
class Planned:
    """A masking delete's plan, read while its run's keys are staged: whether its key
    condition selects granules by the primary key, and the rows it is priced at."""

    by_primary_key: bool
    rows_priced: int


def primary_key_used(plan: Sequence[str]) -> bool:
    """Whether an `EXPLAIN indexes = 1` plan's primary key index names key columns, as it
    does when the condition selects granules by them (`Condition: true` otherwise)."""
    lines = [line.strip() for line in plan]
    return any(a == "PrimaryKey" and b == "Keys:" for a, b in itertools.pairwise(lines))


_GRANULE = (
    "/* content:ladder_granule */ SELECT toUInt64OrZero(extract(create_table_query, "
    "'index_granularity = ([0-9]+)')) AS granule FROM system.tables "
    "WHERE database = currentDatabase() AND name = {table:String}"
)
# A keyed read of the run's staged keys of `kinds` on a table: each key's bracketing parts,
# those whose key range holds it, and its own rows in each.
_PRICED = """/* content:ladder_priced */
SELECT count() AS pairs, sum(intDiv(n + {{granule:UInt64}} - 1, {{granule:UInt64}})) AS filled
FROM (
    SELECT staged.k AS k, ranges.part AS part
    FROM (SELECT DISTINCT ({read}) AS k FROM pass_sets WHERE {staged}) AS staged
    CROSS JOIN (
        SELECT _part AS part, min({key}) AS lo, max({key}) AS hi FROM {table} GROUP BY part
    ) AS ranges
    WHERE staged.k >= ranges.lo AND staged.k <= ranges.hi
) AS bracketing
LEFT JOIN (
    SELECT _part AS part, {key} AS k, count() AS n FROM {table}
    WHERE {key} IN (SELECT {read} FROM pass_sets WHERE {staged}) GROUP BY part, k
) AS held USING (part, k)
"""
_STAGED_KINDS = "run = {run:UInt64} AND kind IN {kinds:Array(String)}"
_STAGED = (
    "/* content:ladder_staged */ SELECT count() AS rows FROM pass_sets WHERE run = {run:UInt64}"
)


async def _priced(c: Any, table: str, key: str, read: str, run: int, kinds: Collection[str]) -> int:
    """The rows a keyed read of run `run`'s staged keys of `kinds` on `table` is priced at,
    as a keyed read is (docs/architecture/content-shards.md): a granule for each key in
    each part whose key range brackets it, and the granules its own rows fill there."""
    [row] = await c.query_all(_GRANULE, {"table": table})
    granule = int(row["granule"]) or 8192  # the MergeTree default
    sql = _PRICED.format(table=table, key=key, read=read, staged=_STAGED_KINDS)
    params = {"run": run, "kinds": sorted(kinds), "granule": granule}
    [row] = await c.query_all(sql, params)
    return (int(row["pairs"]) + int(row["filled"])) * granule


async def planned(
    c: Any, table: str, run: int, states: Collection[str], params: Mapping[str, Any]
) -> Planned:
    """Run `run`'s masking delete on `table` of the staged versions of `states`
    (`content_passes.mask_sql`, sent with `params`), planned before it is sent: its plan,
    and its reads priced as keyed reads of `table` and, of a deleted version, of `heads`
    (the restore check), plus the run's staged rows for each read of `pass_sets`."""
    named = content_passes.named_sql(table, states, False)
    plan = await c.query_all(
        f"EXPLAIN indexes = 1 SELECT count() FROM {table} WHERE {named}", params
    )
    key, read = content_passes.delete_key(table)
    rows = await _priced(c, table, key, read, run, states)
    if content_passes.DELETED in states:
        rows += await _priced(c, "heads", f"({_VERSION})", _VERSION, run, [content_passes.DELETED])
    [staged] = await c.query_all(_STAGED, {"run": run})
    rows += named.count("FROM pass_sets") * int(staged["rows"])
    return Planned(primary_key_used([str(r["explain"]) for r in plan]), rows)


@contextlib.contextmanager
def planning(found: dict[str, Planned]) -> Iterator[None]:
    """The masking passes of this block, each delete planned (`planned`) into `found` by
    table just before it is sent, while its run's keys are staged."""
    mask = content_passes.mask

    async def planned_mask(
        c: Any,
        table: str,
        run: int,
        states: Collection[str],
        dropping: bool,
        *,
        cutoff: datetime,
    ) -> None:
        params = content_passes.mask_params(states, cutoff, run=run)
        found[table] = await planned(c, table, run, states, params)
        await mask(c, table, run, states, dropping, cutoff=cutoff)

    with mock.patch.object(content_passes, "mask", planned_mask):
        yield


# Each delete logged under the masking pass's tag since a time, and the reads of the
# parts a delete's mutation rewrote while it ran: a delete that no patch part applies is a
# mutation, whose reads the query log does not count. The delete waits for its mutation
# (`lightweight_deletes_sync`, 2 by default, which the shard's client does not change).
_DELETES = """
SELECT query, tables, read_rows,
       toUnixTimestamp64Micro(query_start_time_microseconds) AS start_us,
       toUnixTimestamp64Micro(event_time_microseconds) AS end_us
FROM system.query_log
WHERE event_date >= yesterday() AND type = 'QueryFinish' AND is_initial_query
  AND query_kind = 'Delete' AND position(log_comment, {tag:String}) > 0
  AND toUnixTimestamp64Micro(query_start_time_microseconds) >= {since:Int64}
ORDER BY start_us
"""
_MUTATED = """
SELECT sum(read_rows) AS rows FROM system.part_log
WHERE event_date >= yesterday() AND event_type = 'MutatePart'
  AND database = {database:String} AND table = {table:String}
  AND toUnixTimestamp64Micro(event_time_microseconds) BETWEEN {start:Int64} AND {end:Int64}
"""
_DELETED_FROM = re.compile(r"\bDELETE FROM (\w+)")


def deleted_table(query: str) -> str | None:
    """The table a lightweight delete's text deletes from, None for a text that names none."""
    named = _DELETED_FROM.search(query)
    return None if named is None else named.group(1)


@dataclass(frozen=True)
class Deleted:
    """A masking delete's table, and the rows it read: its own and its mutation's."""

    table: str
    rows_read: int


async def server_now_us(server: Any) -> int:
    [row] = await server.query_all("SELECT toUnixTimestamp64Micro(now64(6)) AS now")
    return int(row["now"])


async def masking_deletes(server: Any, since_us: int) -> list[Deleted]:
    """Each masking delete `server` logged since `since_us`, with its mutation's reads."""
    out = []
    params = {"tag": MASKING_TAG, "since": since_us}
    for row in await _log_rows(server, _DELETES, params):
        table = deleted_table(str(row["query"]))
        if table is None:
            raise ValueError(f"a masking delete that names no table: {row['query']}")
        # The log holds a statement with parameters as the server formatted it, without its
        # comment: the pass's masking deletes are those of the tables it masks.
        if table not in content_passes.DROPPED:
            continue
        [database] = [t.rsplit(".", 1)[0] for t in row["tables"] if t.endswith(f".{table}")]
        span = {"start": int(row["start_us"]), "end": int(row["end_us"])}
        [mutated] = await _log_rows(
            server, _MUTATED, {"database": database, "table": table, **span}
        )
        out.append(Deleted(table, int(row["read_rows"]) + int(mutated["rows"] or 0)))
    return out

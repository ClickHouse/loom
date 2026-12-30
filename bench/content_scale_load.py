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
are sent only where they did not all land. Rung H2 also places neighbour orgs of the
ladder's own beside it (`neighbour`). It starts no server and answers no op, and it refuses
a directory that holds an org not the ladder's: no caller's namespace is ever placed on a
shard by it.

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
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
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
from server.knowledge.app import access_scope, content_bm25, content_search, content_term_stats
from server.knowledge.app import content_writer as cw
from server.knowledge.app.writer_client import WriterStarting
from server.knowledge.domain import content_search as search_domain
from server.knowledge.domain import vector_lists
from server.knowledge.domain.access_groups import Group, list_group, namespace_group, principals
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.content_batch import Embedded, Entry, Op, Read, Refusal, StoredHead
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.segments import Segment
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
    are its database with a suffix each. With `resume`, the one shard an earlier run
    registered on a directory that holds the ladder's orgs alone: only rung L resumes."""
    if resume:
        await refuse_shared()
        found = [
            s.shard
            for s in (await content_directory.registry()).shards.values()
            if s.warehouse == WAREHOUSE and s.database == stack.database
        ]
        if count != 1 or len(found) != 1:
            raise SharedStack(f"no one shard of database {stack.database!r} to resume on")
        return found
    databases = [stack.database] if count == 1 else [f"{stack.database}_{i}" for i in range(count)]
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


def entry_of(doc: corpus.Document, group: Group, live: StoredHead | None = None) -> Entry:
    """A document's write: one segment a chunk, its windows laid end to end, each with its
    context; with `live`, the head of the version at its address, a new version of it."""
    segments, start = [], 0
    for i, text in enumerate(doc.texts):
        segments.append(Segment(i, len(doc.texts), start, start + len(text), text))
        start += len(text) + 1
    whole = " ".join(doc.texts)
    return Entry(
        source_uri=doc.uri,
        op=Op.WRITE,
        over=None if live is None else Read(live.content_version, live.head_version),
        segments=tuple(segments),
        contexts=doc.contexts or ("",) * len(segments),
        group=group,
        revision=1 if live is None else live.revision + 1,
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
    resumed, documents refused, vectors dropped, its seconds, and each document's chunks
    by index."""

    documents: int = 0
    chunks: int = 0
    refused: int = 0
    vectors_dropped: int = 0
    seconds: float = 0.0
    counts: list[int] = field(default_factory=list)

    def add(self, other: Loaded) -> None:
        self.documents += other.documents
        self.chunks += other.chunks
        self.refused += other.refused
        self.vectors_dropped += other.vectors_dropped


async def bounded(jobs: Iterable[Awaitable[None]], in_flight: int) -> None:
    """`jobs` run with at most `in_flight` at once, each started as a slot frees, and taken
    from `jobs` only then; the first to fail cancels the others and raises."""
    running: set[asyncio.Future[None]] = set()

    async def settle() -> None:
        nonlocal running
        finished, running = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
        for f in finished:
            f.result()

    waiting = iter(jobs)
    try:
        while True:
            while len(running) >= in_flight:
                await settle()
            job = next(waiting, None)
            if job is None:
                break
            running.add(asyncio.ensure_future(job))
        while running:
            await settle()
    finally:
        for f in running:
            f.cancel()
        await asyncio.gather(*running, return_exceptions=True)


async def _write(
    entry: content_directory.Entry, bucket: int, entries: Sequence[Entry]
) -> list[Refusal | None]:
    """`entries` written by `bucket`'s writer on this process, waiting out its start."""
    for _ in range(WRITER_STARTS - 1):
        try:
            return await cw.write(entry.org, entry.namespace, bucket, entries)
        except WriterStarting as e:
            await asyncio.sleep(float(e.extra.get("retry_after_s", 1)))
    return await cw.write(entry.org, entry.namespace, bucket, entries)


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


async def _live_heads(
    shard: ch.ContentShardClient, entry: content_directory.Entry, docs: Sequence[corpus.Document]
) -> dict[bytes, StoredHead]:
    """The live head at each of `docs`' addresses that has one."""
    keys = [doc_address(d.uri) for d in docs]
    heads = await shard_writes.heads_of(shard, entry.org_id, entry.ns_id, keys)
    return {bytes(h.doc_key): h for h in heads if h.state == "live"}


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
    `upserts`, each one is a new version over the live head at its address, read first.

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
        live = await _live_heads(shard, entry, part) if upserts else {}
        groups = [
            layout.group_of(d.index, d.directory) if group_index is None else group_index
            for d in part
        ]

        def writes() -> list[Entry]:
            return [
                entry_of(d, access_group(entry, g), live.get(doc_address(d.uri)))
                for d, g in zip(part, groups, strict=True)
            ]

        refused = await _write(entry, bucket, await asyncio.to_thread(writes))
        landed = [d for d, r in zip(part, refused, strict=True) if r is None]
        heads = await _live_heads(shard, entry, landed)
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
    return Loaded(
        documents=len(landed),
        chunks=sum(len(d.texts) for d in landed),
        refused=len(docs) - len(landed),
        vectors_dropped=landed_vectors.count(False),
    )


# The chunks whose vectors landed of each live version a resumed batch read: keyed by the
# table's sort key, its content version first.
_LANDED = (
    "SELECT doc_key, groupUniqArray(chunk) AS chunks FROM vectors "
    "WHERE content_version IN {versions:Array(UInt64)} AND org_id = {org_id:UInt64} "
    "AND ns_id = {ns_id:UInt64} AND doc_key IN {doc_keys:Array(FixedString(16))} "
    "AND model = {model:String} GROUP BY doc_key"
)


async def written_before(
    entry: content_directory.Entry, indices: Sequence[int]
) -> dict[int, tuple[int, set[int]]]:
    """The documents of `indices` an earlier run wrote: each one's live content version and
    the chunks whose vectors landed."""
    keys = {doc_address(corpus.uri_of(d)): d for d in indices}
    by_shard: dict[int, list[bytes]] = {}
    for k in keys:
        bucket = content_directory.doc_bucket(k, entry.writer_buckets)
        by_shard.setdefault(entry.shard_of_bucket(bucket), []).append(k)
    out: dict[int, tuple[int, set[int]]] = {}
    for shard_id, part in by_shard.items():
        shard = await content_directory.writer_client(shard_id)
        heads = await shard_writes.heads_of(shard, entry.org_id, entry.ns_id, part)
        live = {bytes(h.doc_key): h.content_version for h in heads if h.state == "live"}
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
    are, and only those that did not land are sent."""
    before = await written_before(entry, indices) if resume else {}
    again: list[Embedded] = []
    counts: dict[int, int] = {}
    for d, (version, landed) in before.items():
        vectors = corpus.document_vectors(spec, d)
        counts[d] = len(vectors)
        again += embedded(entry, doc_address(corpus.uri_of(d)), version, vectors, landed)
    docs = [corpus.document(spec, d) for d in indices if d not in before]
    counts |= {d.index: len(d.texts) for d in docs}
    got = await write_batch(entry, docs, layout, again=again)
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


async def _logged(server: Any, tag: str) -> Reads:
    """What `server` logged under `tag`, tried again while the server is busy."""
    for attempt in range(READ_TRIES):
        try:
            await server.execute("SYSTEM FLUSH LOGS")
            [row] = await server.query_all(_STATEMENTS, {"tag": tag})
            break
        except (OverloadedError, BackendUnavailableError):
            if attempt == READ_TRIES - 1:
                raise
            await asyncio.sleep(2.0**attempt)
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
    namespaces: Sequence[str], text: str, groups: Iterable[int], *, whole_org: bool, early: bool
) -> Search:
    caller = reader(groups)

    async def run() -> content_search.ContentAnswer:
        return await content_search.search(
            ORG,
            list(namespaces),
            text,
            caller,
            limit=10,
            lexical_weight=rig.LEXICAL_WEIGHT,
            whole_org=whole_org,
            early=early,
        )

    return run

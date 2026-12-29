"""The content scale ladder's loader and searches (`bench/content_scale.py`), under the
Postgres authority on a stack of the ladder's own.

The loader registers the stack's warehouse and shard in the content directory, places the
ladder's namespaces of its own org on it, and writes the corpus through the namespace
writers' batch (`content_writer.write`, then each chunk's vector by `submit_vectors`), one
batch of documents at a time, so the generator's vectors never sit in memory whole. As the
writer, it trains each slice's lists when its batches make a training due. Once it is done,
it runs the term statistics refresh as the hourly worker does, each hour of term changes
once it has settled (`term_statistics`). It starts no server and answers no op, and it
refuses a directory that holds another org: no caller's namespace is ever placed on a
shard by it.

A search is measured in one of three cache states (`Cache`): warm, as the searches before
it left the caches; cold data, the shards' filesystem caches dropped and every process's
caches kept; and fully cold, every cache dropped, ClickHouse's in-memory caches and this
process's directory, plans and term statistics too, as a process just started finds them.
Each search runs under a query tag of its own, and its statements' bytes read, CPU-seconds
and object-store GETs are summed from `system.query_log` on every server it reached. Its
query's vector is the generator's, answered in this process (`generator_embeds`): the
embedder's own cost is the embedder gate's.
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
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from unittest import mock

from bench import content_scale_corpus as corpus
from server.core import ch, content_directory, content_placement, pg
from server.core.schema import content_migrate
from server.core.vectors.prefix import parse_prefix_label
from server.embedding import content as content_embedding
from server.knowledge.app import access_scope, content_bm25, content_search, content_term_stats
from server.knowledge.app import content_writer as cw
from server.knowledge.app.writer_client import WriterStarting
from server.knowledge.domain import content_search as search_domain
from server.knowledge.domain.access_groups import Group, list_group, principals
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.content_batch import Embedded, Entry, Op, Refusal
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.segments import Segment
from server.knowledge.store import shard_writes

ORG = "scale-content"
NAMESPACES = tuple(f"ns{i}" for i in range(8))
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


class SharedStack(Exception):
    """The directory holds another org, or a run's org before its start: the ladder loads
    only a fresh stack of its own."""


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
    """This process as its stack's one writer: it takes the writer buckets' leases under
    `LOADER_ADDRESS`, which no process forwards to as the stack has no other writer, and
    gives them up on the way out."""
    cw.set_pod_address(LOADER_ADDRESS)
    try:
        yield
    finally:
        await cw.shut_down()


async def refuse_shared(*, fresh: bool = False) -> None:
    """Refuse a directory that holds another org, or with `fresh` any org, an earlier
    ladder run's included."""
    row = await pg.fetchrow(
        "SELECT org FROM loom.content_orgs WHERE org <> $1 OR $2 LIMIT 1", ORG, fresh
    )
    if row is not None:
        raise SharedStack(
            f"the directory holds org {row['org']!r}: use a fresh stack of the ladder's own"
        )


async def register(stack: Stack) -> int:
    """The stack's warehouse and shard registered, with the content migrations applied, on
    a directory that holds no org yet."""
    await refuse_shared(fresh=True)
    async with content_directory.writing() as w:
        await content_directory.register_warehouse(w, WAREHOUSE, stack.writer, stack.search)
        shard = await content_directory.register_shard(
            w, "pooled", "", WAREHOUSE, stack.database, stack.target_bytes
        )
    await content_migrate.apply_shard(shard)
    return shard


async def place(
    shard: int, namespaces: Sequence[str] = NAMESPACES
) -> dict[str, content_directory.Entry]:
    """The ladder's namespaces of its own org placed on `shard`, with their `placement`
    rows; a namespace placed by an earlier run keeps its row."""
    await refuse_shared()
    async with pg.transaction() as conn:
        made = await content_directory.place(conn, ORG, list(namespaces), shard=shard)
    await content_placement.insert_placement(made)
    return dict((await content_directory.resolve(ORG, list(namespaces))).placed)


def namespace_of(d: int, namespaces: Sequence[str] = NAMESPACES) -> str:
    return namespaces[d % len(namespaces)]


def group_email(g: int) -> str:
    return f"group-{g}@ladder.invalid"


def access_group(entry: content_directory.Entry, g: int) -> Group:
    """Access group `g` of a namespace: a list of one member, the group's reader."""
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


def entry_of(doc: corpus.Document, group: Group) -> Entry:
    """A document's write: one segment a chunk, its windows laid end to end."""
    segments, start = [], 0
    for i, text in enumerate(doc.texts):
        segments.append(Segment(i, len(doc.texts), start, start + len(text), text))
        start += len(text) + 1
    whole = " ".join(doc.texts)
    return Entry(
        source_uri=doc.uri,
        op=Op.WRITE,
        segments=tuple(segments),
        contexts=("",) * len(segments),
        group=group,
        revision=1,
        content_sha256=hashlib.sha256(whole.encode()).hexdigest(),
    )


def width(entry: content_directory.Entry) -> int:
    parsed = parse_prefix_label(entry.models[0])
    if parsed is None:
        raise ValueError(f"the namespace's model {entry.models[0]!r} names no width")
    return parsed[0]


@dataclass
class Loaded:
    documents: int = 0
    chunks: int = 0
    refused: int = 0
    vectors_dropped: int = 0
    seconds: float = 0.0
    counts: list[int] = field(default_factory=list)  # each document's chunks, by index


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


async def write_batch(
    entry: content_directory.Entry,
    docs: Sequence[corpus.Document],
    layout: corpus.Layout,
    group_index: int | None = None,
) -> Loaded:
    """One batch of `docs` of `entry`'s namespace written, each by its writer bucket, then
    their vectors; each document in its layout's group, or all in `group_index`."""
    by_bucket: dict[int, list[corpus.Document]] = {}
    for d in docs:
        bucket = content_directory.doc_bucket(doc_address(d.uri), entry.writer_buckets)
        by_bucket.setdefault(bucket, []).append(d)
    written: list[corpus.Document] = []
    version: dict[bytes, int] = {}
    for bucket, part in sorted(by_bucket.items()):
        groups = [layout.group_of(d.index) if group_index is None else group_index for d in part]
        entries = [entry_of(d, access_group(entry, g)) for d, g in zip(part, groups, strict=True)]
        refused = await _write(entry, bucket, entries)
        landed = [d for d, r in zip(part, refused, strict=True) if r is None]
        shard = await content_directory.writer_client(entry.shard_of_bucket(bucket))
        heads = await shard_writes.heads_of(
            shard, entry.org_id, entry.ns_id, [doc_address(d.uri) for d in landed]
        )
        version.update((bytes(h.doc_key), h.content_version) for h in heads if h.state == "live")
        written += landed
    vectors = []
    for d in written:
        key = doc_address(d.uri)
        values, scales = corpus.int8_rows(d.vectors)
        vectors += [
            Embedded(key, version[key], c, entry.models[0], tuple(int(x) for x in values[c]),
                     float(scales[c]), _NO_DIGEST, False, 0)
            for c in range(len(d.texts))
        ]  # fmt: skip
    landed_vectors = await cw.submit_vectors(entry, vectors)
    return Loaded(
        documents=len(written),
        chunks=sum(len(d.texts) for d in written),
        refused=len(docs) - len(written),
        vectors_dropped=landed_vectors.count(False),
    )


async def load(
    entries: Mapping[str, content_directory.Entry],
    spec: corpus.Spec,
    layout: corpus.Layout,
    total: int,
    batch_documents: int,
    progress: Callable[[Loaded], None] = lambda _: None,
) -> Loaded:
    """The corpus's first `total` documents written, each into its namespace of
    `NAMESPACES` (`namespace_of`), a batch of `batch_documents` at a time."""
    done, started = Loaded(), time.monotonic()
    for batch in corpus.batches(spec, total, batch_documents):
        by: dict[str, list[corpus.Document]] = {}
        for d in batch:
            by.setdefault(namespace_of(d.index), []).append(d)
        done.counts += [len(d.texts) for d in batch]
        for name, docs in by.items():
            got = await write_batch(entries[name], docs, layout)
            done.documents += got.documents
            done.chunks += got.chunks
            done.refused += got.refused
            done.vectors_dropped += got.vectors_dropped
        done.seconds = time.monotonic() - started
        progress(done)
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
    searches' plans and stage times, the term statistics and the readers' principals."""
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


# Initial statements only: a parallel replica's statement carries its initial statement's
# comment, and the initial statement's counters already hold what it read.
_STATEMENTS = """
SELECT count() AS statements,
       sum(read_bytes) AS bytes,
       sum(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds'])
           / 1e6 AS cpu_s,
       sum(ProfileEvents['DiskS3GetObject']) AS gets
FROM system.query_log
WHERE event_date >= yesterday() AND type IN ('QueryFinish', 'ExceptionWhileProcessing')
  AND is_initial_query AND position(log_comment, {tag:String}) > 0
"""


@dataclass(frozen=True)
class Reads:
    statements: int
    bytes: int
    cpu_s: float
    gets: int

    def __add__(self, other: Reads) -> Reads:
        return Reads(
            self.statements + other.statements,
            self.bytes + other.bytes,
            self.cpu_s + other.cpu_s,
            self.gets + other.gets,
        )


async def reads(servers: Sequence[Any], tag: str) -> Reads:
    """What the statements under `tag` read, summed over `servers`."""
    total = Reads(0, 0, 0.0, 0)
    for server in servers:
        await server.execute("SYSTEM FLUSH LOGS")
        [row] = await server.query_all(_STATEMENTS, {"tag": tag})
        total += Reads(
            int(row["statements"]), int(row["bytes"]), float(row["cpu_s"]), int(row["gets"])
        )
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

    async def documents_vector(text: str, model: str) -> list[float] | None:
        return by_text.get(text)

    with mock.patch.object(content_embedding, "documents_vector", documents_vector):
        yield


def search_of(
    namespaces: Sequence[str], text: str, groups: Iterable[int], *, whole_org: bool, early: bool
) -> Search:
    caller = reader(groups)

    async def run() -> content_search.ContentAnswer:
        return await content_search.search(
            ORG, list(namespaces), text, caller, limit=10, whole_org=whole_org, early=early
        )

    return run

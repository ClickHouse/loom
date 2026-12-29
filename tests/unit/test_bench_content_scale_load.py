"""bench/content_scale_load.py: a document's write and its vectors as the writers' batch
takes them, each by its writer bucket, the load's namespaces, a chunk's key, the refusal of
a shared directory, the cache drops of each state, a search's reads summed from the query
log under its own tag, and the generator's query vectors served in place of an embed. No
server: the writers' batch, the shards and Postgres are fakes."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from bench import content_scale_corpus as corpus
from bench import content_scale_load as load
from server.core import ch, content_directory
from server.embedding import content as content_embedding
from server.knowledge.app.writer_client import WriterStarting
from server.knowledge.domain.content_batch import Refusal
from server.knowledge.domain.content_seal import doc_address

SPEC = corpus.Spec(seed=5, dims=16, topics=8, words=6)
MODEL = "prefix:16:test-model"


def _entry(namespace: str = "ns0", writer_buckets: int = 1) -> content_directory.Entry:
    return content_directory.Entry(
        org=load.ORG,
        namespace=namespace,
        org_id=7,
        ns_id=11,
        shards=(content_directory.ShardRange(0, writer_buckets - 1, 3),),
        state="live",
        generation=1,
        writer_buckets=writer_buckets,
        models=(MODEL,),
    )


class Writers:
    """The writers' batch and the shard's heads: each write recorded, each written
    document's head live at version 4, and every vector landed but the last."""

    def __init__(self, refuse: set[str] = frozenset(), starting: int = 0) -> None:
        self.refuse = refuse
        self.starting = starting
        self.writes: list[tuple[int, list[Any]]] = []
        self.vectors: list[Any] = []

    async def write(self, org: str, namespace: str, bucket: int, entries: list[Any]):
        if self.starting:
            self.starting -= 1
            raise WriterStarting(0)
        self.writes.append((bucket, entries))
        return [Refusal.MOVED if e.source_uri in self.refuse else None for e in entries]

    async def heads_of(self, shard: Any, org_id: int, ns_id: int, keys: list[bytes]):
        return [SimpleNamespace(doc_key=k, content_version=4, state="live") for k in keys]

    async def submit_vectors(self, entry: Any, vectors: list[Any]) -> list[bool]:
        self.vectors += vectors
        return [True] * (len(vectors) - 1) + [False]


@pytest.fixture
def writers(monkeypatch) -> Writers:
    fake = Writers()
    monkeypatch.setattr(load.cw, "write", fake.write)
    monkeypatch.setattr(load.cw, "submit_vectors", fake.submit_vectors)
    monkeypatch.setattr(load.shard_writes, "heads_of", fake.heads_of)

    async def writer_client(shard: int) -> str:
        return f"shard-{shard}"

    monkeypatch.setattr(load.content_directory, "writer_client", writer_client)
    return fake


def test_a_documents_write_lays_its_chunks_end_to_end() -> None:
    doc = corpus.document(SPEC, 3)
    group = load.access_group(_entry(), 2)

    entry = load.entry_of(doc, group)

    assert entry.source_uri == doc.uri
    assert [s.text for s in entry.segments] == list(doc.texts)
    for seg, nxt in zip(entry.segments, entry.segments[1:], strict=False):
        assert nxt.window_start == seg.window_end + 1
    assert entry.contexts == ("",) * len(doc.texts)
    assert entry.group == group
    assert load.width(_entry()) == 16


async def test_a_batch_writes_each_document_then_its_vectors_of_record(writers) -> None:
    docs = list(corpus.documents(SPEC, 0, 5))
    writers.refuse = {docs[1].uri}
    layout = corpus.Layout("fixed", 5, fixed_groups=3)

    got = await load.write_batch(_entry(), docs, layout)

    [(bucket, entries)] = writers.writes
    assert bucket == 0
    assert [e.source_uri for e in entries] == [d.uri for d in docs]
    want_groups = [load.access_group(_entry(), layout.group_of(d.index)) for d in docs]
    assert [e.group for e in entries] == want_groups
    written = [d for d in docs if d is not docs[1]]
    assert got == load.Loaded(
        documents=4, chunks=sum(len(d.texts) for d in written), refused=1, vectors_dropped=1
    )
    first = writers.vectors[0]
    values, scales = corpus.int8_rows(written[0].vectors)
    assert (first.doc_key, first.content_version, first.chunk, first.model) == (
        doc_address(written[0].uri),
        4,
        0,
        MODEL,
    )
    assert first.values == tuple(int(x) for x in values[0])
    assert first.scale == pytest.approx(float(scales[0]))
    assert [(v.doc_key, v.chunk) for v in writers.vectors] == [
        (doc_address(d.uri), c) for d in written for c in range(len(d.texts))
    ]


async def test_a_batch_writes_each_document_by_its_writer_bucket(writers) -> None:
    docs = list(corpus.documents(SPEC, 0, 40))
    entry = _entry(writer_buckets=4)

    await load.write_batch(entry, docs, corpus.Layout("fixed", 40), group_index=9)

    assert len({b for b, _ in writers.writes}) > 1
    for bucket, entries in writers.writes:
        for e in entries:
            assert content_directory.doc_bucket(doc_address(e.source_uri), 4) == bucket
            assert e.group == load.access_group(entry, 9)
    assert sorted(e.source_uri for _, es in writers.writes for e in es) == sorted(
        d.uri for d in docs
    )


async def test_a_batch_waits_out_a_starting_writer(writers, monkeypatch) -> None:
    writers.starting = 2
    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)

    monkeypatch.setattr(load.asyncio, "sleep", sleep)

    got = await load.write_batch(
        _entry(), list(corpus.documents(SPEC, 0, 2)), corpus.Layout("fixed", 2)
    )

    assert got.documents == 2
    assert slept == [1.0, 1.0]


async def test_the_load_writes_each_document_into_its_namespace(monkeypatch) -> None:
    calls: list[tuple[str, list[int]]] = []

    async def write_batch(entry, docs, layout, group_index=None) -> load.Loaded:
        calls.append((entry.namespace, [d.index for d in docs]))
        return load.Loaded(documents=len(docs), chunks=sum(len(d.texts) for d in docs))

    monkeypatch.setattr(load, "write_batch", write_batch)
    # The directory's entries in another order than NAMESPACES.
    entries = {n: _entry(n) for n in reversed(load.NAMESPACES)}

    done = await load.load(entries, SPEC, corpus.Layout("fixed", 30), 30, 12)

    for namespace, indexes in calls:
        assert all(load.namespace_of(d) == namespace for d in indexes)
    assert sorted(d for _, ds in calls for d in ds) == list(range(30))
    assert done.documents == 30
    assert done.counts == [len(d.texts) for d in corpus.documents(SPEC, 0, 30)]


async def test_the_loader_writes_under_its_own_address_and_lets_go_after(monkeypatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(load.cw, "set_pod_address", seen.append)

    async def shut_down() -> None:
        seen.append("shut down")

    monkeypatch.setattr(load.cw, "shut_down", shut_down)

    with pytest.raises(RuntimeError):
        async with load.writing():
            assert seen == [load.LOADER_ADDRESS]
            raise RuntimeError("a failed load")
    assert seen == [load.LOADER_ADDRESS, "shut down"]


def test_chunk_ids_name_their_document() -> None:
    assert load.chunk_id(3, 2) == 3 * load.CHUNK_IDS + 2
    assert load.document_of(corpus.document(SPEC, 12).uri) == 12
    with pytest.raises(ValueError):
        load.chunk_id(1, load.CHUNK_IDS)


def test_a_chunks_key_is_its_namespaces_id_its_documents_address_and_chunk() -> None:
    doc = corpus.document(SPEC, 12)

    ns_id, doc_key, _, chunk = load.chunk_key(_entry(), doc, 2)

    assert (ns_id, doc_key, chunk) == (11, doc_address(doc.uri), 2)


async def test_a_directory_holding_another_org_or_an_earlier_run_is_refused(monkeypatch) -> None:
    asked: list[tuple[Any, ...]] = []
    holds = {"org": "someone-else"}

    async def fetchrow(sql: str, *args: Any) -> dict[str, str] | None:
        asked.append(args)
        return holds

    monkeypatch.setattr(load.pg, "fetchrow", fetchrow)

    with pytest.raises(load.SharedStack, match="someone-else"):
        await load.refuse_shared()
    holds = {"org": load.ORG}  # an earlier run's: a new run starts on a fresh stack
    with pytest.raises(load.SharedStack, match=load.ORG):
        await load.register(load.Stack("w:1", "s:1", "db", 1 << 40))
    assert asked == [(load.ORG, False), (load.ORG, True)]


class Server:
    def __init__(self, row: dict[str, Any] | None = None) -> None:
        self.executed: list[str] = []
        self.queries: list[dict[str, Any]] = []
        self.row = row or {"statements": 2, "bytes": 100, "cpu_s": 0.25, "gets": 3}

    async def execute(self, statement: str) -> None:
        self.executed.append(statement)

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.queries.append(params)
        return [self.row]


def test_each_cache_state_drops_its_caches() -> None:
    assert load.drops(load.Cache.WARM) == ()
    assert load.drops(load.Cache.COLD_DATA) == load.DROP_DATA
    assert load.drops(load.Cache.COLD) == (*load.DROP_DATA, *load.DROP_PROCESS)


async def test_a_fully_cold_search_forgets_this_processs_caches(monkeypatch) -> None:
    forgot: list[str] = []
    for module, name in (
        (load.content_directory, "clear"),
        (load.content_search, "reset"),
        (load.content_bm25, "reset_cache"),
        (load.access_scope, "reset"),
    ):
        monkeypatch.setattr(module, name, lambda name=name: forgot.append(name))
    servers = [Server(), Server()]

    await load.drop_caches(servers, load.Cache.COLD_DATA)
    assert forgot == []
    assert [s.executed for s in servers] == [list(load.DROP_DATA)] * 2

    await load.drop_caches(servers, load.Cache.COLD)
    assert forgot == ["clear", "reset", "reset_cache", "reset"]


async def test_a_measured_search_runs_under_its_own_tag_and_sums_its_reads() -> None:
    servers = [Server(), Server({"statements": 1, "bytes": 50, "cpu_s": 0.5, "gets": 1})]
    seen: list[str] = []

    async def search() -> Any:
        seen.append(ch.current_query_tag())
        hit = SimpleNamespace(source_uri=corpus.document(SPEC, 3).uri, chunk=2)
        return SimpleNamespace(hits=[hit], coverage=["partial"])

    got = await load.measured(search, servers, load.Cache.WARM)

    [tag] = seen
    assert tag.startswith("content-ladder:")
    assert got.page == [load.chunk_id(3, 2)]
    assert got.coverage == 1
    assert got.reads == load.Reads(3, 150, 0.75, 4)
    for s in servers:
        assert s.executed == ["SYSTEM FLUSH LOGS"]
        assert s.queries == [{"tag": tag}]
    assert ch.current_query_tag() != tag


async def test_a_search_embeds_its_query_as_the_generators_vector() -> None:
    queries = corpus.queries(SPEC, 3)
    before = content_embedding.documents_vector

    with load.generator_embeds(queries):
        got = await content_embedding.documents_vector(queries[1].text, MODEL)
        unknown = await content_embedding.documents_vector("not a query", MODEL)

    assert np.allclose(got, queries[1].vector)
    assert unknown is None
    assert content_embedding.documents_vector is before
    with pytest.raises(ValueError, match="share a text"):
        with load.generator_embeds([queries[0], queries[0]]):
            pass


def test_a_reader_holds_its_groups_principals() -> None:
    assert load.reader([1, 2]) == load.reader([2, 1])
    assert load.reader([1]) != load.reader([2])
    assert load.reader([1]) <= load.reader([1, 2])

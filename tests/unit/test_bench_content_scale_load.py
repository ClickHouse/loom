"""bench/content_scale_load.py: a document's write and its vectors as the writers' batch
takes them, built off the loop, each by its writer bucket, a new version written over the
live head read before it, namespace-wide documents in the namespace's group, the load's
writes of one namespace each and no more of them in flight than it is given, a resumed load
writing only what did not land, the loader's leases and pool wait, the wait for each slice's
training and the path it leaves, the refusal of a shared directory and of a stack whose
tables are not on an object store behind a cache, a chunk's key, the cache drops of each
state, a search's reads summed from the query log under its own tag and tried again on a
busy server, the generator's query vectors served in place of an embed, and a directory's
documents in one group under the directory layout. No server: the writers' batch, the
shards and Postgres are fakes."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from bench import content_scale_corpus as corpus
from bench import content_scale_load as load
from server.core import ch, content_directory
from server.core.errors import OverloadedError
from server.embedding import content as content_embedding
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import content_search
from server.knowledge.app.writer_client import WriterStarting
from server.knowledge.domain import vector_lists
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.content_batch import Read, Refusal
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.llm.embedding_route import Reads
from server.settings import settings

SPEC = corpus.Spec(seed=5, dims=16, topics=8, words=6)
MODEL = "prefix:16:test-model"
NO_WIDE = 10**9  # a layout's wide_every that picks no document namespace-wide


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
        self.calls: list[str] = []

    async def write(self, org: str, namespace: str, bucket: int, entries: list[Any]):
        if self.starting:
            self.starting -= 1
            raise WriterStarting(0)
        self.writes.append((bucket, entries))
        self.calls.append("write")
        return [Refusal.MOVED if e.source_uri in self.refuse else None for e in entries]

    async def heads_of(self, shard: Any, org_id: int, ns_id: int, keys: list[bytes]):
        self.calls.append("heads")
        return [
            SimpleNamespace(doc_key=k, content_version=4, head_version=9, revision=2, state="live")
            for k in keys
        ]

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
    layout = corpus.Layout(5, fixed_groups=3, wide_every=NO_WIDE)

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


async def test_a_directory_layout_writes_a_directorys_documents_into_one_group(writers) -> None:
    docs = list(corpus.documents(SPEC, 0, 40))  # a generated document's directory: its topic
    layout = corpus.Layout(40, fixed_groups=4, wide_every=NO_WIDE, by_directory=True)

    await load.write_batch(_entry(), docs, layout)

    [(_, entries)] = writers.writes
    by_topic: dict[int, set[Any]] = {}
    for d, e in zip(docs, entries, strict=True):
        assert e.group == load.access_group(_entry(), layout.group_of(d.index, str(d.topic)))
        by_topic.setdefault(d.topic, set()).add(e.group)
    assert len(by_topic) > 1 and all(len(groups) == 1 for groups in by_topic.values())


def test_a_new_version_is_written_over_the_live_head_at_its_address() -> None:
    doc = corpus.document(SPEC, 3)
    group = load.access_group(_entry(), 2)
    live = SimpleNamespace(content_version=4, head_version=9, revision=2)

    entry = load.entry_of(doc, group, live)

    assert (entry.over, entry.revision) == (Read(4, 9), 3)
    assert entry.segments == load.entry_of(doc, group).segments
    first = load.entry_of(doc, group)
    assert (first.over, first.revision) == (None, 1)


async def test_an_upsert_batch_writes_over_the_heads_it_reads_first(writers) -> None:
    docs = list(corpus.documents(SPEC, 0, 3))
    layout = corpus.Layout(3, wide_every=NO_WIDE)

    got = await load.write_batch(_entry(), docs, layout, upserts=True)

    assert writers.calls == ["heads", "write", "heads"]
    [(_, entries)] = writers.writes
    assert {(e.over, e.revision) for e in entries} == {(Read(4, 9), 3)}
    assert got.documents == 3
    writers.calls.clear()
    await load.write_batch(_entry(), docs, layout)
    assert writers.calls == ["write", "heads"]
    assert {e.over for e in writers.writes[-1][1]} == {None}


async def test_a_batch_writes_each_document_by_its_writer_bucket(writers) -> None:
    docs = list(corpus.documents(SPEC, 0, 40))
    entry = _entry(writer_buckets=4)

    await load.write_batch(entry, docs, corpus.Layout(40), group_index=9)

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

    got = await load.write_batch(_entry(), list(corpus.documents(SPEC, 0, 2)), corpus.Layout(2))

    assert got.documents == 2
    assert slept == [1.0, 1.0]


async def test_a_namespace_wide_document_is_written_in_the_namespaces_group(writers) -> None:
    docs = list(corpus.documents(SPEC, 0, 3))

    await load.write_batch(_entry(), docs, corpus.Layout(3, wide_every=1))

    [(_, entries)] = writers.writes
    assert {e.group for e in entries} == {namespace_group(11, DIRECT)}
    assert load.access_group(_entry(), None) == namespace_group(11, DIRECT)


async def test_a_batch_builds_its_writes_and_vectors_off_the_loop(writers, monkeypatch) -> None:
    built: list[tuple[str, int]] = []

    def on_thread(name: str, build: Any) -> Any:
        def recorded(*args: Any, **kwargs: Any) -> Any:
            built.append((name, threading.get_ident()))
            return build(*args, **kwargs)

        return recorded

    monkeypatch.setattr(load, "entry_of", on_thread("write", load.entry_of))
    monkeypatch.setattr(load, "embedded", on_thread("vectors", load.embedded))

    await load.write_batch(_entry(), list(corpus.documents(SPEC, 0, 3)), corpus.Layout(3))

    # Rung L's writer times its writes on the loop (`content_scale_run.timed_chain`).
    assert sorted(name for name, _ in built) == ["vectors"] * 3 + ["write"] * 3
    assert threading.get_ident() not in {thread for _, thread in built}


def test_the_first_namespace_takes_three_documents_in_ten() -> None:
    dealt = [load.namespace_of(d) for d in range(1000)]

    assert dealt.count(load.NAMESPACES[0]) == 300
    assert all(dealt.count(n) == 100 for n in load.NAMESPACES[1:])


async def test_the_load_writes_each_namespaces_documents_a_batch_at_a_time(monkeypatch) -> None:
    calls: list[tuple[str, list[int]]] = []

    async def write_batch(entry, docs, layout, group_index=None, *, again=()) -> load.Loaded:
        assert again == []
        calls.append((entry.namespace, [d.index for d in docs]))
        return load.Loaded(documents=len(docs), chunks=sum(len(d.texts) for d in docs))

    monkeypatch.setattr(load, "write_batch", write_batch)
    # The directory's entries in another order than NAMESPACES.
    entries = {n: _entry(n) for n in reversed(load.NAMESPACES)}

    done = await load.load(entries, SPEC, corpus.Layout(100), 100, 12, in_flight=2)

    for namespace in load.NAMESPACES:
        writes = [ds for n, ds in calls if n == namespace]
        assert [d for ds in writes for d in ds] == [
            d for d in range(100) if load.namespace_of(d) == namespace
        ]
        # Each write is a full batch of its namespace's documents, but its last.
        assert all(len(ds) == 12 for ds in writes[:-1]) and 0 < len(writes[-1]) <= 12
    assert len([n for n, _ in calls if n == load.NAMESPACES[0]]) == 3  # 30 documents
    assert done.documents == 100
    assert done.counts == [len(d.texts) for d in corpus.documents(SPEC, 0, 100)]


@pytest.mark.parametrize("in_flight", [1, 3])
async def test_the_load_runs_as_many_writes_at_once_as_it_is_given(monkeypatch, in_flight) -> None:
    running, most = 0, 0

    async def write_batch(entry, docs, layout, group_index=None, *, again=()) -> load.Loaded:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await load.asyncio.sleep(0.01)  # as a write waiting out the writer's batch timer
        running -= 1
        return load.Loaded(documents=len(docs))

    monkeypatch.setattr(load, "write_batch", write_batch)
    entries = {n: _entry(n) for n in load.NAMESPACES}

    # Nine writes: the first namespace's 12 documents in two, every other one's 4 in one.
    done = await load.load(entries, SPEC, corpus.Layout(40), 40, 10, in_flight=in_flight)

    assert most == in_flight
    assert done.documents == 40


async def test_bounded_runs_its_jobs_a_few_at_a_time_and_stops_at_the_first_failure() -> None:
    started: list[int] = []
    cancelled: list[int] = []

    async def job(i: int) -> None:
        started.append(i)
        try:
            if i == 2:
                raise RuntimeError("a failed batch")
            await load.asyncio.sleep(10)
        except load.asyncio.CancelledError:
            cancelled.append(i)
            raise

    with pytest.raises(RuntimeError, match="a failed batch"):
        await load.bounded((job(i) for i in range(100)), 3)

    assert started == [0, 1, 2]
    assert sorted(cancelled) == [0, 1]


async def test_a_resumed_load_writes_only_what_did_not_land(writers, monkeypatch) -> None:
    entry = _entry()
    docs = list(corpus.documents(SPEC, 0, 3))
    # Document 0 landed whole, document 1 lost its last vector, document 2 never landed.
    landed = {
        doc_address(docs[0].uri): set(range(len(docs[0].texts))),
        doc_address(docs[1].uri): set(range(len(docs[1].texts) - 1)),
    }
    asked: list[dict[str, Any]] = []

    async def heads_of(shard: Any, org_id: int, ns_id: int, keys: list[bytes]):
        written = {doc_address(e.source_uri) for _, es in writers.writes for e in es}
        return [
            SimpleNamespace(doc_key=k, content_version=4, state="live")
            for k in keys
            if k in landed or k in written
        ]

    class Shard:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            asked.append(params)
            return [{"doc_key": k, "chunks": sorted(landed[k])} for k in params["doc_keys"]]

    async def writer_client(shard: int) -> Shard:
        return Shard()

    monkeypatch.setattr(load.shard_writes, "heads_of", heads_of)
    monkeypatch.setattr(load.content_directory, "writer_client", writer_client)

    got, counts = await load.load_documents(
        entry, SPEC, corpus.Layout(3, wide_every=NO_WIDE), [0, 1, 2], resume=True
    )

    [(_, entries)] = writers.writes
    assert [e.source_uri for e in entries] == [docs[2].uri]
    last = len(docs[1].texts) - 1
    assert [(v.doc_key, v.chunk) for v in writers.vectors] == [
        (doc_address(docs[1].uri), last),
        *((doc_address(docs[2].uri), c) for c in range(len(docs[2].texts))),
    ]
    values, _ = corpus.int8_rows(docs[1].vectors)
    assert writers.vectors[0].values == tuple(values[last].tolist())
    assert asked[0]["versions"] == [4] and asked[0]["model"] == MODEL
    assert counts == {d.index: len(d.texts) for d in docs}
    assert got.documents == 3
    assert got.chunks == sum(len(d.texts) for d in docs)


async def test_the_loader_writes_under_its_own_address_and_lets_go_after(monkeypatch) -> None:
    seen: list[str] = []
    monkeypatch.setattr(load.cw, "set_pod_address", seen.append)
    monkeypatch.setattr(settings, "ch_pool_wait_ms", 500)

    async def shut_down() -> None:
        seen.append("shut down")
        # The writers' last statements wait for a connection as long as the batches did.
        assert settings.ch_pool_wait_ms == load.POOL_WAIT_MS

    monkeypatch.setattr(load.cw, "shut_down", shut_down)

    with pytest.raises(RuntimeError):
        async with load.writing():
            assert seen == [load.LOADER_ADDRESS]
            assert settings.ch_pool_wait_ms == load.POOL_WAIT_MS
            raise RuntimeError("a failed load")
    assert seen == [load.LOADER_ADDRESS, "shut down"]
    assert settings.ch_pool_wait_ms == 500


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
    assert asked == [(load.ladder_orgs(), False), (load.ladder_orgs(), True)]
    neighbours = [load.neighbour(k) for k in range(1, 9)]
    assert load.ladder_orgs()[1:] == [*neighbours, load.ANSWERS_ORG]


@pytest.mark.parametrize(("count", "databases"), [(1, ["db"]), (3, ["db_0", "db_1", "db_2"])])
async def test_a_stack_registers_one_shard_on_its_database_or_one_a_suffix(
    monkeypatch, count, databases
) -> None:
    registered: list[tuple[Any, ...]] = []
    migrated: list[int] = []

    async def refuse_shared(*, fresh: bool = False) -> None:
        assert fresh

    class Writing:
        async def __aenter__(self) -> str:
            return "w"

        async def __aexit__(self, *exc: Any) -> None:
            return None

    async def register_warehouse(w: str, *args: Any) -> None:
        registered.append(("warehouse", *args))

    async def register_shard(w: str, *args: Any) -> int:
        registered.append(("shard", *args))
        return 40 + len(registered)

    async def apply_shard(shard: int) -> None:
        migrated.append(shard)

    monkeypatch.setattr(load, "refuse_shared", refuse_shared)
    monkeypatch.setattr(content_directory, "writing", Writing)
    monkeypatch.setattr(content_directory, "register_warehouse", register_warehouse)
    monkeypatch.setattr(content_directory, "register_shard", register_shard)
    monkeypatch.setattr(load.content_migrate, "apply_shard", apply_shard)

    shards = await load.register(load.Stack("w:1", "s:1", "db", 1 << 40), count)

    assert registered[0] == ("warehouse", load.WAREHOUSE, "w:1", "s:1")
    assert [r[4] for r in registered[1:]] == databases
    assert shards == migrated == list(range(42, 42 + count))


async def test_a_namespace_is_placed_for_the_ladders_org_or_a_neighbour(monkeypatch) -> None:
    placed: list[tuple[str, list[str], int]] = []

    async def refuse_shared(*, fresh: bool = False) -> None:
        assert not fresh

    class Transaction:
        async def __aenter__(self) -> str:
            return "conn"

        async def __aexit__(self, *exc: Any) -> None:
            return None

    async def place(conn: str, org: str, namespaces: list[str], *, shard: int) -> list[str]:
        placed.append((org, namespaces, shard))
        return namespaces

    async def insert_placement(made: list[str]) -> None:
        return None

    async def resolve(org: str, namespaces: list[str]) -> Any:
        return SimpleNamespace(placed={ns: (org, ns) for ns in namespaces})

    monkeypatch.setattr(load, "refuse_shared", refuse_shared)
    monkeypatch.setattr(load.pg, "transaction", Transaction)
    monkeypatch.setattr(content_directory, "place", place)
    monkeypatch.setattr(content_directory, "resolve", resolve)
    monkeypatch.setattr(load.content_placement, "insert_placement", insert_placement)

    assert await load.place(5, ["ns3"]) == {"ns3": (load.ORG, "ns3")}
    assert await load.place(6, ["ns3"], load.neighbour(4)) == {"ns3": (load.neighbour(4), "ns3")}
    assert placed == [(load.ORG, ["ns3"], 5), (load.neighbour(4), ["ns3"], 6)]


async def test_a_resumed_run_takes_the_shard_an_earlier_run_registered(monkeypatch) -> None:
    async def fetchrow(sql: str, *args: Any) -> None:
        return None  # the directory holds the ladder's org alone

    shards = {
        4: SimpleNamespace(shard=4, warehouse=load.WAREHOUSE, database="db"),
        5: SimpleNamespace(shard=5, warehouse="other", database="db"),
    }

    async def registry() -> Any:
        return SimpleNamespace(shards=shards)

    monkeypatch.setattr(load.pg, "fetchrow", fetchrow)
    monkeypatch.setattr(load.content_directory, "registry", registry)

    assert await load.register(load.Stack("w:1", "s:1", "db", 1 << 40), resume=True) == [4]
    with pytest.raises(load.SharedStack, match="no one shard"):
        await load.register(load.Stack("w:1", "s:1", "other_db", 1 << 40), resume=True)


async def test_trained_waits_for_each_slice_and_names_the_path_it_takes(monkeypatch) -> None:
    monkeypatch.setattr(settings, "content_exhaustive_rows", 1000)
    monkeypatch.setattr(settings, "content_retrain_growth", 2.0)
    when = vector_lists.Generation.__dataclass_fields__["completed"].default
    trained = vector_lists.Generation(MODEL, 1, True, when, rows=1200, lists=4)
    running = vector_lists.Generation(MODEL, 2, False, when)
    # ns0: due a training, then running one, then trained past the threshold; ns1 small.
    states = iter(
        [
            ([], {(MODEL, vector_lists.UNTRAINED): 1500}),
            ([running], {(MODEL, vector_lists.UNTRAINED): 1500}),
            ([trained], {(MODEL, 1): 1500}),
        ]
    )
    current: dict[int, Any] = {}

    async def generations(client: Any, org_id: int, ns_id: int):
        if ns_id == 11:
            current[11] = next(states)
            return current[11][0]
        return []

    async def slice_rows(client: Any, org_id: int, ns_id: int):
        return current[11][1] if ns_id == 11 else {(MODEL, vector_lists.UNTRAINED): 900}

    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)

    async def writer_client(shard: int) -> str:
        return "shard"

    monkeypatch.setattr(load.code_store, "generations", generations)
    monkeypatch.setattr(load.code_store, "slice_rows", slice_rows)
    monkeypatch.setattr(load.content_directory, "writer_client", writer_client)
    monkeypatch.setattr(load.asyncio, "sleep", sleep)
    small = content_directory.Entry(**{**_entry("ns1").__dict__, "ns_id": 12})

    paths = await load.trained(3, {"ns0": _entry(), "ns1": small})

    assert paths == {"ns0": "lists", "ns1": "exhaustive"}
    assert slept == [load.TRAINING_POLL_S] * 2
    states = iter([([], {(MODEL, vector_lists.UNTRAINED): 1500})] * 3)
    with pytest.raises(RuntimeError, match="ns0 still train"):
        await load.trained(3, {"ns0": _entry()}, wait_s=0)


def _disk(table: str, disk: str, kind: str, cache: str, store: str) -> dict[str, str]:
    return {"table": table, "disk": disk, "type": kind, "cache": cache, "store": store}


@pytest.mark.parametrize(
    ("rows", "stores", "why"),
    [
        ([], (), "holds no MergeTree table"),
        (
            [
                _disk("vectors", "cached_s3", "ObjectStorage", "/c/", "S3"),
                _disk("heads", "default", "Local", "", "None"),
            ],
            ("None", "S3"),
            "1 tables of 'db' keep their parts on a disk that is not an object store behind a "
            "filesystem cache, such as heads on default",
        ),
        ([_disk("vectors", "s3", "ObjectStorage", "", "S3")], ("S3",), "such as vectors on s3"),
        ([_disk("vectors", "cached_s3", "ObjectStorage", "/c/", "S3")], ("S3",), None),
        # A local object store behind a cache, as dev/clickhouse-shard/ keeps the tables:
        # not refused, and named, since its cold reads come from the page cache.
        ([_disk("vectors", "cached", "ObjectStorage", "/c/", "Local")], ("Local",), None),
    ],
)
async def test_cold_figures_need_the_tables_on_an_object_store_behind_a_cache(
    rows, stores, why
) -> None:
    class Shard:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            assert params == {"db": "db"}
            return rows

    found = await load.shard_storage(Shard(), "db")

    assert found.stores == stores
    if why is None:
        assert found.refusal is None
    else:
        assert found.refusal is not None and why in found.refusal


def _logged(statements: int, read: int, fetched: int, cached: int, cpu: float, gets: int):
    return {
        "statements": statements,
        "read_bytes": read,
        "fetched_bytes": fetched,
        "cached_bytes": cached,
        "cpu_s": cpu,
        "gets": gets,
    }


class Server:
    def __init__(self, row: dict[str, Any] | None = None, busy: int = 0) -> None:
        self.executed: list[str] = []
        self.queries: list[dict[str, Any]] = []
        self.row = row or _logged(2, 100, 40, 60, 0.25, 3)
        self.busy = busy

    async def execute(self, statement: str) -> None:
        self.executed.append(statement)

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if self.busy:
            self.busy -= 1
            raise OverloadedError("busy", retry_after_s=1)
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
    servers = [Server(), Server(_logged(1, 50, 0, 50, 0.5, 1))]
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
    assert got.reads == load.Reads(3, 150, 40, 110, 0.75, 4)
    for s in servers:
        assert s.executed == ["SYSTEM FLUSH LOGS"]
        assert s.queries == [{"tag": tag}]
    assert ch.current_query_tag() != tag


def test_a_searchs_reads_take_every_statement_under_its_tag_and_bytes_read_once() -> None:
    sql = " ".join(load._STATEMENTS.split())

    # A secondary statement logs its own CPU and storage reads, which its initial one does
    # not hold; its rows and bytes read are already in the initial statement's.
    assert "AND is_initial_query" not in sql
    assert "countIf(is_initial_query) AS statements" in sql
    assert "sumIf(read_bytes, is_initial_query) AS read_bytes" in sql
    # The cache's reads from its object store, S3 or a local one.
    assert "CachedReadBufferReadFromSourceBytes" in sql


async def test_a_busy_servers_query_log_is_read_again(monkeypatch) -> None:
    slept: list[float] = []

    async def sleep(s: float) -> None:
        slept.append(s)

    monkeypatch.setattr(load.asyncio, "sleep", sleep)

    assert await load.reads([Server(busy=2)], "t") == load.Reads(2, 100, 40, 60, 0.25, 3)
    assert slept == [1.0, 2.0]
    with pytest.raises(OverloadedError):
        await load.reads([Server(busy=load.READ_TRIES)], "t")


async def test_a_search_weighs_its_lexical_leg_as_knowledge_search_does(monkeypatch) -> None:
    seen: dict[str, Any] = {}

    async def search(org, namespaces, text, caller, **kw):
        seen.update(org=org, namespaces=namespaces, text=text, **kw)
        return content_search.ContentAnswer([], [], 1, 1)

    monkeypatch.setattr(content_search, "search", search)

    await load.search_of(["ns0"], "a b", [1], whole_org=False, early=True)()

    assert seen == {
        "org": load.ORG,
        "namespaces": ["ns0"],
        "text": "a b",
        "limit": 10,
        "whole_org": False,
        "early": True,
        "lexical_weight": KnowledgeSearchInput.model_fields["lexical_weight"].default,
    }


async def test_a_search_embeds_its_query_as_the_generators_vector() -> None:
    queries = corpus.queries(SPEC, 3)
    before = content_embedding.documents_vector
    reads = Reads.of("t", ["docs"])

    with load.generator_embeds(queries):
        got = await content_embedding.documents_vector(queries[1].text, MODEL, reads=reads)
        unknown = await content_embedding.documents_vector("not a query", MODEL, reads=reads)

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

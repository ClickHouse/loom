"""The content scale ladder's loader and searches (`bench/content_scale_load.py`) on a
Postgres database and content shards of the test's own (LOOM_PG_DSN, LOOM_CH_*): the
generator's documents written through the content writers, each in a reader's access group
or namespace-wide, every vector of record landing, and a resumed load finding every one of
them landed and writing nothing; the slice's training state and the path a search takes; a
stack on a local disk refused for cold figures; a search over them, its query embedded as
the generator's vector, answering the same page warm, with the shards' file caches dropped
and fully cold, every cache-drop statement accepted by the server; each search's statements
found in the query log under its own tag; and, the term statistics refreshed over the
namespace-wide documents, the exact hybrid truth's top 10 met by the search. A load over
every namespace of the ladder, several writes in flight at the writers' default batch timer,
starting from the server's default pool wait, which the loader raises while it writes,
landing every document and vector. A hosted load over four loader processes
(`bench/content_scale_loaders.py`), of the generator's documents and of a real corpus's
long text at --batch 200 and the default Postgres statement timeout, leaving the rows one
loader leaves, each loader's writes in flight set by its second batch's longest loop block,
written alone, with its lag under its bound and peak RSS recorded; the load that ended read
back from its saved figures (`loaded.json`), and a resume whose record lost a bucket's last
documents writing them again, finding each landed, with no new version; and a loader's peak
RSS after 4,000 documents within 20% of that after 800. And a slice trained by its writer
read as rung H1 reads one (`bench/content_scale_slices.py`): its lists and their rows, each
query's ranking by the server's int8 score with the queries sent as a table larger than a
form field holds, each reader's top 10 from it by the server's bitmap scoring as the exact
top 10 over the documents the reader reads, its records over its own lists, and each content
table's live rows of it with their compressed bytes; and a slice grown since its training,
short of the retraining growth, trained by its writer on the rows it holds at the harness's
call (`hosted.trained_at_rows`), settled once its earlier generation's code rows are
deleted. A slice's rows in two parts that no merge picks, half of them deleted: their bytes
are each part's compressed bytes weighed by the slice's live share of the rows the part
counts. Rung L's writer, as its process runs it, timing each of its writes of one document
beside its batches, and the writer's six steps within it in the order the write chain gate
names them, its upserts landing as new versions over the live ones, and its readers' warm
gets by address of the documents they read, both sections read by `judge` as measured. Rung
L's run from a rig output whose generator check failed: its load_generator section recorded
as load, its corpus loaded, its write_chain and get sections judged as measured, and, once
its writer stopped, its keyed_reads and erasure_lookup sections judged as measured, its
statements section counting every op's statements and its vector_layout the slices' parts.
Rung H2's legs (`bench/content_scale_hosted.py`) on the two pooled shards: the ladder's
namespaces and a neighbour org's spread over both, the neighbour holding the first documents
the load writes and no others; the org leg's whole-org searches reaching both shards
complete, each with its candidate statements' CPU from every replica's query log; and the
latency leg's searches at a rate, each answer complete, with the search service's replicas
counted and its busiest replica's CPU a second read from every replica's metric log, then
the victim's beside the neighbour's load in a process of its own. Rung H2's lexical leg
(`bench/content_scale_lexical.py`) on a shard whose every posting it reads, so no pair is
read: each query's lexical top 10, with the pair reads at their setting and at 0, of the
namespace alone and beside the two namespaces placed on its shard that its documents are
dealt over, the exact BM25 top 10 the harness reads of what the reader reads, each score
alike; each arm's candidate statements read back from the query log, and the rows of a
word's read cut at a level; with the reads cut in both placed namespaces, each holding a
relevant passage, the cap on pair reads binding on a question that needs more than the
statement holds, recorded question by question; and with the commonest words capped, the
exact top read from the chunk versions holding a drawn word the same as that of every
posting. And a directory layout's documents, each in its directory's group, which a reader
granted it reads with the namespace-wide documents alone. A resumed load after the last
sections ended a search's page: the masking pass taking what is left of each ended version's
code rows, postings and chunk terms, a pass cut short included, and the load writing their
documents again, the search reading by key what it read before in as many rescoring rounds.
Rung H1's own legs on one pooled shard, each writing the section its gate line reads with
every check measured but the cache's. And one loader over long text at the hosted defaults:
its peak RSS while its documents 1,801 to 2,000 land within 20% of that while 201 to 400
land, each from the RSS at its span's start."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import multiprocessing
import platform
import queue
import sys
import threading
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from bench import content_scale_corpus as corpus
from bench import content_scale_fit as fits
from bench import content_scale_gates as gates
from bench import content_scale_hosted as hosted
from bench import content_scale_lexical as lexical
from bench import content_scale_load as load
from bench import content_scale_loaders as loaders
from bench import content_scale_rig as rig
from bench import content_scale_run as run
from bench import content_scale_slices as slices
from server.core import ch, content_directory, rmt_carry
from server.erasure.store import content_passes
from server.knowledge.app import content_search
from server.knowledge.app import content_writer as cw
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.store import shard_writes, vector_codes
from server.settings import Settings, settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from tests.integration._content_shards import Shards, settle_term_changes, writer_shards
from tests.integration._resources import unique_org
from tests.integration.test_content_writers_pg import _namespace
from tests.integration.test_vector_training_pg import _train
from tests.unit._content_scale import generator_batches

pytestmark = pytest.mark.asyncio

DOCUMENTS = 60
LONG_WORDS = 1600  # a real document's words: about 10 windows
GROUPS = 4
WIDE_EVERY = 6  # about ten namespace-wide documents, which the term statistics count

LINUX_ONLY = pytest.mark.skipif(
    sys.platform != "linux", reason="a loader reads its peak RSS from /proc"
)


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        yield found


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Batches sent at once, slices read whole, every vector candidate rescored in one
    round, every term's postings read and none capped, and a budget no local statement
    reaches: both legs rank every row exactly, as the truth does."""
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    monkeypatch.setattr(settings, "content_exhaustive_rows", 10**9)
    monkeypatch.setattr(settings, "knowledge_content_lexical_df_share_cap", 1.0)
    monkeypatch.setattr(settings, "knowledge_content_lexical_postings_per_term", 1_000_000)
    monkeypatch.setattr(settings, "content_rescore_round", 10**4)
    monkeypatch.setattr(settings, "content_rescore_limit", 10**4)
    monkeypatch.setattr(settings, "content_retrain_growth", 1e9)
    monkeypatch.setattr(settings, "content_training_check_seconds", 3600.0)
    for shape in (content_search.ONE, content_search.SOME):
        monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[content_search.OP], shape, 60_000)
    content_search.reset()


async def test_loaded_documents_answer_their_truth_alike_warm_and_cold(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "ladder")
    monkeypatch.setattr(load, "ORG", entry.org)
    spec = corpus.Spec(seed=3, dims=load.width(entry), topics=8, words=40)
    layout = corpus.Layout(DOCUMENTS, fixed_groups=GROUPS, wide_every=WIDE_EVERY)
    docs = list(corpus.documents(spec, 0, DOCUMENTS))
    assert any(layout.group_of(d.index) is None for d in docs)

    loaded = await load.write_batch(entry, docs, layout)

    chunks = sum(len(d.texts) for d in docs)
    assert loaded == load.Loaded(documents=DOCUMENTS, chunks=chunks)

    # A resumed load finds every document and vector landed, and writes nothing again.
    shard = entry.shard_of_bucket(0)
    client = await content_directory.writer_client(shard)
    count = "SELECT count() AS n FROM vectors WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64}"
    ids = {"o": entry.org_id, "n": entry.ns_id}
    [before] = await client.query_all(count, ids)
    landed = await load.written_before(entry, range(DOCUMENTS))
    assert {d: len(c) for d, (_, c) in landed.items()} == {d.index: len(d.texts) for d in docs}
    resumed, counts = await load.load_documents(
        entry, spec, layout, list(range(DOCUMENTS)), resume=True
    )
    assert resumed == load.Loaded(documents=DOCUMENTS, chunks=chunks)
    assert counts == {d.index: len(d.texts) for d in docs}
    [after] = await client.query_all(count, ids)
    assert int(after["n"]) == int(before["n"]) == chunks

    # A slice under the exhaustive threshold is read whole, with no training due.
    assert await load.trained(shard, {entry.namespace: entry}, wait_s=0) == {
        entry.namespace: "exhaustive"
    }
    # The test's ClickHouse keeps its parts on a local disk: no cold figure means anything.
    database = (await content_directory.get_shard(shard)).database
    storage = await load.shard_storage(await content_directory.search_client(shard), database)
    assert storage.stores == ("None",)
    assert storage.refusal is not None
    assert "not an object store behind a filesystem cache" in storage.refusal

    # The hour of term changes settled, as a rung waits for it, then the refresh.
    await settle_term_changes([shard])
    await load.term_statistics(shard, wait_s=0)

    queries = corpus.queries(spec, 4)
    readers = {"all": list(range(GROUPS)), "half": [0, 2]}
    truth_chunks = [
        rig.Chunk(
            load.chunk_id(d.index, c),
            entry.namespace,
            layout.group_of(d.index),
            d.vectors[c],
            d.texts[c],
            load.chunk_key(entry, d, c),
        )
        for d in docs
        for c in range(len(d.texts))
    ]
    scopes = {"one": frozenset({entry.namespace})}
    terms = [t for q in queries for t in rig.query_terms(q.text)]
    stats = rig.frequencies([truth_chunks], scopes, terms)
    assert stats["one"].chunks > 0  # the namespace-wide chunks give real statistics
    cases = [rig.Case(name, "one", frozenset(g)) for name, g in readers.items()]
    truth = rig.hybrid_truth(
        [truth_chunks], [(q.vector, q.text) for q in queries], cases, scopes, stats
    )
    servers = await run.reached(shard, ch.get_client())
    assert len(servers) == 1  # the test's one ClickHouse, under two endpoints

    for name, groups in readers.items():
        readable = {c.id for c in truth_chunks if c.group is None or c.group in groups}
        for q, want in zip(queries, truth[name], strict=True):
            with load.generator_embeds(queries):
                pages = {
                    cache: await load.measured(
                        load.search_of(
                            [entry.namespace], q.text, groups, whole_org=False, early=False
                        ),
                        servers,
                        cache,
                    )
                    for cache in load.Cache
                }
            warm = pages[load.Cache.WARM]
            assert len(warm.page) == rig.TOP and warm.coverage == 0
            assert set(warm.page) <= readable
            assert pages[load.Cache.COLD_DATA].page == warm.page
            assert pages[load.Cache.COLD].page == warm.page
            assert rig.recall_at(warm.page, want) == 1.0, (name, q.text)
            for found in pages.values():
                assert found.reads.statements >= 1
                assert found.reads.read_bytes > 0


async def test_a_resumed_load_writes_the_ended_documents_again_once_the_pass_took_them(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The earlier run's last sections ended a search's page: the masking pass took the
    first two of its versions, a pass cut short before its chunk terms took a third one's
    code rows and postings alone, and no pass reached the others. The resumed run's pass
    takes what is left of each, and its load writes their documents again. Rescoring 10
    vectors a round up to 20, the search then reads by key what it read before, in as many
    rounds, and no code row is stored twice. The pass stages heads half a second old, not
    the recount's five minutes."""
    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.5)
    monkeypatch.setattr(settings, "content_rescore_round", 10)
    monkeypatch.setattr(settings, "content_rescore_limit", 20)
    entry = await _namespace(shards, "ladder-resumed")
    monkeypatch.setattr(load, "ORG", entry.org)
    spec = corpus.Spec(seed=3, dims=load.width(entry), topics=8, words=40)
    layout = corpus.Layout(DOCUMENTS, fixed_groups=GROUPS, wide_every=WIDE_EVERY)
    docs = list(corpus.documents(spec, 0, DOCUMENTS))
    await load.write_batch(entry, docs, layout)
    shard = entry.shard_of_bucket(0)
    client = await content_directory.writer_client(shard)
    servers = await run.reached(shard, ch.get_client())
    queries = corpus.queries(spec, 1)
    search = load.search_of(
        [entry.namespace], queries[0].text, range(GROUPS), whole_org=False, early=False
    )
    ids = {"o": entry.org_id, "n": entry.ns_id}

    async def current(uris: list[str]) -> dict[str, Any]:
        found = await shard_writes.heads_of(
            client, entry.org_id, entry.ns_id, [doc_address(u) for u in uris]
        )
        by_key = {doc_address(u): u for u in uris}
        out: dict[str, list[Any]] = {u: [] for u in uris}
        for h in found:
            out[by_key[bytes(h.doc_key)]].append(h)
        return {u: cb.current(hs) for u, hs in out.items()}

    async def rows(table: str, version: int) -> int:
        sql = (
            f"SELECT count() AS n FROM {table} WHERE content_version = {{v:UInt64}} "
            "AND org_id = {o:UInt64} AND ns_id = {n:UInt64}"
        )
        [row] = await client.query_all(sql, {**ids, "v": version})
        return int(row["n"])

    with load.generator_embeds(queries):
        shown = [h.source_uri for h in (await search()).hits]
        before, _ = await load.keyed(search, servers, load.Cache.WARM)
    # The bounded keep takes more than one round, so a second code row of a chunk shows.
    assert before.rescore_rounds > 1
    # A hit is a chunk: a document may show more than once.
    page = list(dict.fromkeys(shown))
    masked, cut, unmasked = page[:2], page[2], page[3:]
    assert unmasked
    versions = {u: h.content_version for u, h in (await current(page)).items()}
    await load.end_versions(entry, set(masked))
    await asyncio.sleep(settings.knowledge_content_recount_settle_s + 1)
    await run.masking_pass(shard)
    await load.end_versions(entry, {cut, *unmasked})
    for table in ("vector_codes", "postings"):
        await client.execute(
            f"DELETE FROM {table} WHERE content_version = {{v:UInt64}} "
            "AND org_id = {o:UInt64} AND ns_id = {n:UInt64}",
            {**ids, "v": versions[cut]},
        )
    indexed = {u: await rows("chunk_terms", versions[u]) > 0 for u in page}
    assert indexed == {u: u not in masked for u in page}

    await run.mask_ended(shard, [entry])
    resumed, _ = await load.load_documents(entry, spec, layout, list(range(DOCUMENTS)), resume=True)

    assert resumed == load.Loaded(documents=DOCUMENTS, chunks=sum(len(d.texts) for d in docs))
    heads = await current(page)
    for u in page:
        assert heads[u].state == "live" and heads[u].content_version > versions[u], u
        for table in ("vector_codes", "postings", "chunk_terms"):
            assert await rows(table, versions[u]) == 0, (u, table)
        assert await rows("postings", heads[u].content_version) > 0, u
    [codes] = await client.query_all(
        "SELECT count() AS n, uniqExact(doc_key, content_version, chunk) AS keys "
        "FROM vector_codes WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64}",
        ids,
    )
    assert int(codes["n"]) == int(codes["keys"]) == resumed.chunks
    with load.generator_embeds(queries):
        after, _ = await load.keyed(search, servers, load.Cache.WARM)
        assert [h.source_uri for h in (await search()).hits] == shown
    assert after == before


async def test_a_directory_layout_lands_a_directorys_documents_in_one_readers_group(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "ladder-directory")
    monkeypatch.setattr(load, "ORG", entry.org)
    spec = corpus.Spec(seed=3, dims=load.width(entry), topics=8, words=20)
    layout = corpus.Layout(DOCUMENTS, fixed_groups=GROUPS, wide_every=WIDE_EVERY, by_directory=True)
    # A generated document's directory is its topic.
    docs = list(corpus.documents(spec, 0, DOCUMENTS))
    group = {d.index: layout.group_of(d.index, d.directory) for d in docs}

    assert (await load.write_batch(entry, docs, layout)).refused == 0

    shard = entry.shard_of_bucket(0)
    client = await content_directory.writer_client(shard)
    rows = await client.query_all(
        "SELECT doc_key, access_group FROM heads WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64}",
        {"o": entry.org_id, "n": entry.ns_id},
    )
    stored = {bytes(r["doc_key"]): bytes(r["access_group"]) for r in rows}
    by_topic: dict[int, set[bytes]] = {}
    for d in docs:
        assert stored[doc_address(d.uri)] == load.access_group(entry, group[d.index]).id
        if group[d.index] is not None:
            by_topic.setdefault(d.topic, set()).add(stored[doc_address(d.uri)])
    assert len(by_topic) > 1 and all(len(found) == 1 for found in by_topic.values())
    # A reader granted one directory's group reads its documents and the namespace-wide
    # ones, and no other.
    granted = group[next(d.index for d in docs if group[d.index] is not None)]
    scope = hosted.reader_scope(entry, [granted])
    search = await content_directory.search_client(shard)
    model = entry.models[0]
    stats = await vector_codes.slice_stats(search, entry.org_id, {entry.ns_id: model}, scope)
    want = sum(len(d.texts) for d in docs if group[d.index] in (None, granted))
    assert stats[entry.ns_id].readable == want < stats[entry.ns_id].rows


async def test_a_write_names_each_document_it_did_not_land_whole_with_its_cause(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "ladder-unlanded")
    monkeypatch.setattr(load, "ORG", entry.org)
    spec = corpus.Spec(seed=3, dims=load.width(entry), topics=4, words=20)
    layout = corpus.Layout(8, fixed_groups=GROUPS, wide_every=WIDE_EVERY)
    docs = list(corpus.documents(spec, 0, 8))
    assert (await load.write_batch(entry, docs[:4], layout)).unlanded == {}
    # A vector of a version a delete has ended since is dropped, and a first write at an
    # address that holds a live head is refused.
    [version] = (await load.live_versions(entry, [1])).values()
    assert await load.end_versions(entry, {docs[1].uri}) == 1
    stale = load.embedded(entry, doc_address(docs[1].uri), version, docs[1].vectors)[:1]

    got = await load.write_batch(entry, [docs[0], *docs[4:]], layout, again=stale)

    assert load.unlanded_of(docs, got) == {0: "refused", 1: "vectors_dropped"}
    assert (got.documents, got.refused, got.vectors_dropped) == (4, 1, 1)


async def test_a_load_over_every_namespace_lands_at_the_default_batch_timer(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    defaults = type(settings).model_fields
    for name in ("content_writer_batch_seconds", "ch_pool_wait_ms"):
        monkeypatch.setattr(settings, name, defaults[name].default)
    monkeypatch.setattr(load, "ORG", unique_org("ladder-load"))
    entries = await load.place(shards.pooled[0])
    spec = corpus.Spec(seed=5, dims=load.width(entries[load.NAMESPACES[0]]), topics=8, words=40)
    total = 400
    layout = corpus.Layout(total, fixed_groups=GROUPS, wide_every=WIDE_EVERY)

    # Ten writes of 50 documents or fewer, eight of them at once at first.
    async with load.writing():
        loaded = await load.load(entries, spec, layout, total, 50, in_flight=8)

    docs = list(corpus.documents(spec, 0, total))
    assert (loaded.documents, loaded.refused, loaded.vectors_dropped) == (total, 0, 0)
    assert loaded.counts == [len(d.texts) for d in docs]
    client = await content_directory.writer_client(shards.pooled[0])
    rows = await client.query_all(
        "SELECT ns_id, count() AS n FROM vectors WHERE org_id = {o:UInt64} GROUP BY ns_id",
        {"o": entries[load.NAMESPACES[0]].org_id},
    )
    chunks = {e.ns_id: 0 for e in entries.values()}
    for d in docs:
        chunks[entries[load.namespace_of(d.index)].ns_id] += len(d.texts)
    assert {int(r["ns_id"]): int(r["n"]) for r in rows} == chunks


# Each namespace's live heads, postings and vector rows, by its ns_id.
_TABLE_ROWS = {
    "heads": "SELECT ns_id, count() AS n FROM heads FINAL WHERE org_id = {o:UInt64} "
    "AND state = 'live' GROUP BY ns_id",
    "postings": "SELECT ns_id, count() AS n FROM postings WHERE org_id = {o:UInt64} GROUP BY ns_id",
    "vectors": "SELECT ns_id, count() AS n FROM vectors WHERE org_id = {o:UInt64} GROUP BY ns_id",
}


async def _table_rows(
    shard: int, entries: Mapping[str, content_directory.Entry]
) -> dict[str, dict[str, int]]:
    """Each table's rows of the org of `entries`, by namespace."""
    client = await content_directory.writer_client(shard)
    names = {e.ns_id: ns for ns, e in entries.items()}
    org_id = entries[load.NAMESPACES[0]].org_id
    out: dict[str, dict[str, int]] = {}
    for table, sql in _TABLE_ROWS.items():
        rows = await client.query_all(sql, {"o": org_id})
        out[table] = {names[int(r["ns_id"])]: int(r["n"]) for r in rows}
    return out


def _real_corpus(path: Path, lines: int) -> None:
    """A real corpus's file of `lines` documents of random words, each under one of seven
    directories: about 11 KB and 10 windows a document, in sentences and paragraphs, as a
    long web page."""
    rng = np.random.default_rng(3)
    words = [f"word{k}" for k in range(300)]
    with path.open("w", encoding="utf-8") as f:
        for i in range(lines):
            drawn = rng.choice(words, LONG_WORDS)
            said = [" ".join(drawn[k : k + 14]) + "." for k in range(0, LONG_WORDS, 14)]
            text = "\n\n".join(" ".join(said[k : k + 8]) for k in range(0, len(said), 8))
            f.write(json.dumps({"text": text, "path": f"repo/d{i % 7}/f{i}.md"}) + "\n")


async def _no_mark(n: int) -> None:
    return None


def _h1_args(
    shards: Shards, out: Path, *, documents: int, corpus: str, **changes: Any
) -> argparse.Namespace:
    """A rung H1 run's arguments for one loader of `documents` from `corpus` at the hosted
    defaults (`--batch` 200, writes in flight from the second batch, 8 embedding calls at
    once) on the test's services, with `changes` over them: each names one of them."""
    args = {
        "rung": "H1",
        "leg": None,
        "corpus": corpus,
        "rig": None,
        "texts": None,
        "documents": documents,
        "queries": 2,
        "seed": 0,
        "writer": shards.writer,
        "search": shards.search,
        "database": shards.databases[0],
        "out": str(out),
        "deal_dir": None,
        "resume": False,
        "loaders": 1,
        "batch": 200,
        "in_flight": None,
        "neighbour_documents": 0,
        "training_wait": 120.0,
        "embed_concurrency": 8,
    }
    assert changes.keys() <= args.keys(), changes.keys() - args.keys()
    return argparse.Namespace(**(args | changes))


@LINUX_ONLY
@pytest.mark.parametrize("generated", [True, False], ids=["generator", "real"])
async def test_a_load_over_four_processes_leaves_the_rows_of_the_one_process_load(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, generated: bool
) -> None:
    """2,000 of the generator's documents, or 1,000 of the real corpus's long ones, loaded
    over four loader processes (`loaders.load_over_processes`) leave each namespace the live
    heads, postings and vectors one loader leaves, and the legs the same counts. The real
    corpus's long documents go at --batch 200 and the default Postgres statement timeout:
    each loader's writes in flight come from its second batch's longest loop block, its
    loop's lag stays under half the timeout, and its peak RSS is recorded. The checkpoint
    between trains the first namespace's slice on every row the loaders wrote before it;
    each bucket's record and live heads hold its documents; a resume of the load that ended
    reads it back from its saved figures, and one whose record lost a bucket's last
    documents writes them again, finding each landed, with no new version."""
    monkeypatch.setattr(load, "ORG", unique_org("ladder-loaders"))
    # The loaders' checks a moment apart, each ending within the wait; the checkpoint
    # trains lists of 8 rows with the send bound waited out short.
    monkeypatch.setattr(settings, "content_training_check_seconds", 0.2)
    monkeypatch.setattr(settings, "content_list_rows", 8)
    monkeypatch.setattr(settings, "content_list_min_rows", 2)
    monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 0.05)
    # Sixteen connections a process, so five processes' inserts fit the test's server.
    monkeypatch.setattr(settings, "ch_pool_maxsize", 16)
    timeout_ms = Settings.model_fields["pg_statement_timeout_ms"].default
    monkeypatch.setattr(settings, "pg_statement_timeout_ms", timeout_ms)
    # A long document holds five times the generator's rows: half as many of them, so the
    # test's server holds the inserts of two loads.
    shard, total, queries = shards.pooled[0], 2000 if generated else 1000, 2
    one = await load.place(shard)
    fixed = hosted.FIXED
    model = one[fixed].models[0]
    spec = corpus.Spec(seed=5, dims=load.width(one[fixed]), topics=8, words=20, chunks_mean=2.0)
    rig_out, texts = tmp_path / "rig.json", tmp_path / "corpus.jsonl"
    rig_out.write_text(json.dumps({"spec": asdict(spec), "generator_check": []}))
    _real_corpus(texts, total + 10)

    async def source() -> hosted.Source:
        if generated:
            return hosted.generator_source(spec, queries)
        return await hosted.real_source(texts, model, queries)

    args = _h1_args(
        shards,
        tmp_path / "h1.json",
        documents=total,
        corpus="generator" if generated else "real",
        rig=str(rig_out),
        texts=str(texts),
        queries=queries,
        loaders=4,
        batch=50 if generated else 200,
        embed_concurrency=2,
    )
    marked: list[tuple[int, int, int]] = []
    alone = argparse.Namespace(**{**vars(args), "loaders": 1, "out": str(tmp_path / "one.json")})

    async with load.writing():
        single = hosted.Run(alone, one, hosted.layouts(total), await source(), exhaustive_rows=0)
        by_one = await loaders.load_over_processes(single, total, [], _no_mark)
        four = await load.place(shard, org=load.neighbour(1))
        run = hosted.Run(args, four, hosted.layouts(total), await source(), exhaustive_rows=0)

        async def at_mark(n: int) -> None:
            entry = run.entries[fixed]
            with hosted.overridden("content_exhaustive_rows", 0):
                await hosted.trained_at_rows(run, [fixed])
            _, writer = await hosted._clients(run)
            trained = await slices.settled(writer, entry.org_id, entry.ns_id, model, 60.0)
            marked.append((n, run.rows[fixed], trained.rows))

        half = [single.rows[fixed] // 2]
        loaded = await loaders.load_over_processes(run, total, half, at_mark)

    assert (loaded["documents"], loaded["refused"], loaded["vectors_dropped"]) == (total, 0, 0)
    assert loaded["loaders"] == 4 and loaded["cpu_s_a_document"] > 0
    assert by_one["loaders"] == 1 and by_one["documents"] == total
    # Each loader's writes in flight, 2.5 s over four times its second batch's longest loop
    # block, from 1 to 8; its loop's lag under half the default Postgres statement timeout,
    # past which the load stops; and its peak RSS. The one loader's second batch holds 200.
    assert loaded["lag_bound_s"] == timeout_ms / 2000 == 2.5
    assert by_one["by_loader"][0]["longest_block_s"] is not None
    for figures in (by_one, loaded):
        assert len(figures["by_loader"]) == figures["loaders"]
        for one_loader in figures["by_loader"]:
            longest = one_loader["longest_block_s"]
            if longest is None:  # a loader of one batch
                assert one_loader["in_flight"] is None
            else:
                assert 0 < longest < 2.5
                want = min(8, max(1, math.floor(2.5 / (4 * longest))))
                assert one_loader["in_flight"] == want
            assert one_loader["lag_p99_s"] < 2.5
            assert one_loader["peak_rss_mb"] > 0
    # Its 3 documents in 10 over 6 buckets and each other's 1 in 10 over 2: 20 buckets, 5 a
    # loader.
    assert run.entries[fixed].writer_buckets == 6
    assert (run.rows, run.wide_rows, run.group_rows) == (
        single.rows,
        single.wide_rows,
        single.group_rows,
    )
    assert (run.ended, dict(run.directories)) == (sorted(single.ended), dict(single.directories))
    rows = await _table_rows(shard, one)
    assert await _table_rows(shard, run.entries) == rows
    assert rows["heads"] == dict(hosted.dealt(total))
    assert rows["vectors"] == dict(single.rows)
    # The checkpoint once every loader drained: its slice trained on every row they wrote.
    [(n, at, trained)] = marked
    assert at >= n and trained == at
    folder = tmp_path / "h1.deal"
    sizes = {(ns, b): n for ns, b, n in run.results["deal"]["sizes"]}
    assert sum(sizes.values()) == total
    for (ns, b), n in sizes.items():
        record = loaders.read_record(folder, (ns, b))
        assert (record.written, record.sent) == (n, n)
        assert await load.live_heads(run.entries[ns], b) == n

    # A record that lost a bucket's last five documents: they are written again, finding
    # each landed, so nothing is sent and no version added.
    args.resume = True
    source_again = await source()

    def resumed() -> hosted.Run:
        return hosted.Run(
            args,
            run.entries,
            hosted.layouts(total),
            source_again,
            results=run.results,
            exhaustive_rows=0,
        )

    # The load ended: a resume reads it back, with no loader started.
    read_back = resumed()
    assert await loaders.load_over_processes(read_back, total, [], _no_mark) == loaded
    assert (read_back.rows, read_back.group_rows) == (single.rows, single.group_rows)

    # A record that lost a bucket's last five documents, its figures not saved: they are
    # written again, finding each landed, so nothing is sent and no version added.
    (folder / loaders.LOADED).unlink()
    key = max(sizes, key=lambda k: sizes[k])
    before = loaders.read_record(folder, key)
    job = loaders.Job(
        number=0,
        buckets=(key,),
        entries=dict(run.entries),
        total=total,
        folder=str(folder),
        batch=50,
        in_flight=None,
        training_wait=120.0,
        spec=spec if generated else None,
        texts=str(texts),
        model=model,
    )
    with loaders.reading(job) as reader:
        last = list(reader.counted(loaders.dealt_pairs(folder, key)))[-5:]
    lost = loaders.Record(before.written - 5, before.rows - sum(c for _, _, c in last), before.sent)
    loaders.record_path(folder, key).write_text(json.dumps(asdict(lost)))
    again = resumed()

    async with load.writing():
        reloaded = await loaders.load_over_processes(again, total, [], _no_mark)

    assert reloaded["documents"] == total and again.rows == single.rows
    assert loaders.read_record(folder, key) == before
    assert await _table_rows(shard, run.entries) == rows


@LINUX_ONLY
async def test_a_loaders_peak_rss_after_4000_documents_is_within_a_fifth_of_that_after_800(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A loader's peak RSS after 4,000 documents within 20% of its peak after 800, each load
    in a loader of its own: nothing is kept for a document once its batch lands. Five times
    the documents, as many as the test's ClickHouse holds the rows of."""
    monkeypatch.setattr(load, "ORG", unique_org("ladder-rss"))
    monkeypatch.setattr(settings, "content_training_check_seconds", 0.2)
    shard = shards.pooled[0]
    peaks = []
    for k, total in enumerate((800, 4000)):
        entries = await load.place(shard, org=load.neighbour(k + 1))
        spec = corpus.Spec(
            seed=5, dims=load.width(entries[hosted.FIXED]), topics=8, words=20, chunks_mean=1.0
        )
        rig_out = tmp_path / f"rig-{total}.json"
        rig_out.write_text(json.dumps({"spec": asdict(spec), "generator_check": []}))
        args = _h1_args(
            shards,
            tmp_path / f"h1-{total}.json",
            documents=total,
            corpus="generator",
            rig=str(rig_out),
            in_flight=2,
            embed_concurrency=2,
        )
        source = hosted.generator_source(spec, 2)
        run = hosted.Run(args, entries, hosted.layouts(total), source, exhaustive_rows=0)
        async with load.writing():
            loaded = await loaders.load_over_processes(run, total, [], _no_mark)
        assert loaded["documents"] == total
        peaks.append(loaded["peak_rss_mb"])

    few, many = peaks
    assert many <= 1.2 * few, peaks


def _peaks_while_landing(
    run: hosted.Run, spans: Sequence[tuple[int, int]], stop: threading.Event
) -> dict[int, int]:
    """The peak RSS in MB of the one loader process the load starts while each span of
    documents lands, as its buckets' records say, by the span's last count. For a span
    `(first, last)` its high-water mark is set back to its RSS once `first` documents landed
    and read once `last` did, every 0.2 s from outside until `stop` is set."""
    earlier = {p.pid for p in multiprocessing.active_children()}
    # The load deals the documents, then starts exactly one child process: the loader.
    # Listing the children reaps one that already exited; the load still reads its exitcode.
    started: list[int] = []
    while not started:
        if stop.wait(0.2):
            return {}
        children = multiprocessing.active_children()
        started = [p.pid for p in children if p.pid is not None and p.pid not in earlier]
    [pid] = started
    folder = loaders.deal_folder(run.args)
    buckets = [(ns, b) for ns, b, _ in run.results["deal"]["sizes"]]

    def waited(n: int) -> bool:
        while sum(loaders.read_record(folder, key).written for key in buckets) < n:
            if stop.wait(0.2):
                return False
        return True

    peaks: dict[int, int] = {}
    for first, last in spans:
        if not waited(first):
            break
        Path(f"/proc/{pid}/clear_refs").write_text("5")
        if not waited(last):
            break
        peaks[last] = loaders.high_water_mb(pid)
    return peaks


@pytest.mark.skipif(platform.libc_ver()[0] != "glibc", reason="the arena cap is glibc's")
@LINUX_ONLY  # nearest the def, so checked first: off Linux the skip names /proc
async def test_a_loaders_peak_rss_on_long_text_while_documents_1801_to_2000_land_is_within_a_fifth_of_201_to_400(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One loader over documents of about 10 windows at the hosted defaults: `--batch` 200,
    writes in flight from its second batch and 8 embedding calls at once. Its peak RSS while
    documents 1,801 to 2,000 land is within 20% of its peak while documents 201 to 400 land.
    Each peak counts from the RSS at its span's start, so each covers one batch, and the
    first batch, which opens its connections and starts its threads, is not counted. A glibc
    malloc arena keeps what was freed in it, so without the loader's cap on arenas
    (`fewer_arenas`) each thread's arena holds what its batches built and the RSS grows with
    the documents written. The load writes a batch past 2,000, so its process still runs
    when the later peak is read."""
    monkeypatch.setattr(load, "ORG", unique_org("ladder-rss-long"))
    monkeypatch.setattr(settings, "content_training_check_seconds", 0.2)
    batch, few, many = 200, 400, 2000
    total = many + batch
    entries = await load.place(shards.pooled[0])
    texts = tmp_path / "corpus.jsonl"
    _real_corpus(texts, total + 10)
    args = _h1_args(
        shards, tmp_path / "h1.json", documents=total, corpus="real", texts=str(texts), batch=batch
    )
    source = await hosted.real_source(texts, entries[hosted.FIXED].models[0], 2)
    run = hosted.Run(args, entries, hosted.layouts(total), source, exhaustive_rows=0)
    stop = threading.Event()
    spans = [(few - batch, few), (many - batch, many)]
    watch = asyncio.create_task(asyncio.to_thread(_peaks_while_landing, run, spans, stop))
    try:
        async with load.writing():
            loaded = await loaders.load_over_processes(run, total, [], _no_mark)
    finally:
        stop.set()
        peaks = await watch
    assert loaded["documents"] == total
    assert peaks[many] <= 1.2 * peaks[few], peaks


async def test_a_trained_slice_gives_each_reader_its_exact_top_and_records_over_its_lists(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "ladder-lists")
    monkeypatch.setattr(load, "ORG", entry.org)
    # Lists of 8 rows for a slice of any size, the send bound a training waits out short,
    # and no batch starting a check: the test trains the slice once its rows are in.
    monkeypatch.setattr(settings, "content_exhaustive_rows", 0)
    monkeypatch.setattr(settings, "content_list_rows", 8)
    monkeypatch.setattr(settings, "content_list_min_rows", 2)
    monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 0.05)
    monkeypatch.setattr(cw, "_check_training", lambda _b, _shard: None)
    spec = corpus.Spec(seed=5, dims=load.width(entry), topics=8, words=20)
    layout = corpus.Layout(DOCUMENTS, fixed_groups=GROUPS, wide_every=WIDE_EVERY)
    docs = list(corpus.documents(spec, 0, DOCUMENTS))
    await load.write_batch(entry, docs, layout)
    await _train(entry)

    shard = entry.shard_of_bucket(0)
    search = await content_directory.search_client(shard)
    writer = await content_directory.writer_client(shard)
    model = entry.models[0]
    generation = await slices.settled(writer, entry.org_id, entry.ns_id, model, 60.0)
    lists = await slices.lists_of(search, entry.org_id, entry.ns_id, model, generation)

    rows = [(d, c) for d in docs for c in range(len(d.texts))]
    assert lists.total == len(rows)
    assert len(lists.centres.lists) > 1
    assert set(lists.rows) == {int(x) for x in lists.centres.lists}
    assert await slices.parts(search, entry.ns_id) >= 1
    # A growth checkpoint's bytes: each content table's live rows of the slice, a head a
    # document and a vector and a code row a chunk, and their compressed bytes.
    tables = await slices.table_bytes(search, entry.org_id, entry.ns_id)
    assert set(tables) == set(gates.BYTES_TABLES)
    assert tables["heads"]["rows"] == DOCUMENTS
    assert tables["vectors"]["rows"] == tables["vector_codes"]["rows"] == len(rows)
    assert all(t["bytes"] > 0 and t["rows"] > 0 for t in tables.values()), tables

    # Queries at the model's full width, more than a form field of 128 KiB would hold.
    queries = np.asarray([q.vector for q in corpus.queries(spec, 24)], dtype=np.float32)
    assert len(slices.query_table(queries).files[0].data) > 128 * 1024
    ranked = await slices.top_rows(search, entry, lists, queries, len(rows))
    assert len(ranked) == len(queries)
    probe_orders = slices.orders(lists, queries)
    values, scales = corpus.int8_rows(np.concatenate([d.vectors for d in docs]))
    for granted in ([0, 1, 2, 3], [0, 2]):
        scope = hosted.reader_scope(entry, granted)
        groups = await slices.readable_groups(search, entry.org_id, entry.ns_id, scope)
        readable = np.asarray(
            [layout.group_of(d.index) in (None, *granted) for d, _ in rows], dtype=bool
        )
        truth = rig.top_k(values, scales, queries, rig.TOP, readable)
        for i, want in enumerate(truth):
            top = slices.readable_top(ranked[i], groups)
            assert top is not None
            exact = (values[want].astype(np.float32) @ queries[i]) * scales[want]
            assert np.allclose(ranked[i].scores[top], exact, rtol=1e-5), (granted, i)
        stats = await vector_codes.slice_stats(search, entry.org_id, {entry.ns_id: model}, scope)
        assert stats[entry.ns_id].readable == int(readable.sum())
        records = slices.records(lists, probe_orders, ranked, groups)
        assert records is not None
        assert records[:, 1, -1].max() <= lists.total
        assert records[:, 0, -1].mean() >= slices.REACH


async def test_a_slice_grown_since_its_training_is_trained_on_the_rows_it_holds(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "ladder-retrain")
    monkeypatch.setattr(load, "ORG", entry.org)
    monkeypatch.setattr(settings, "content_exhaustive_rows", 0)
    monkeypatch.setattr(settings, "content_list_rows", 8)
    monkeypatch.setattr(settings, "content_list_min_rows", 2)
    monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 0.05)
    monkeypatch.setattr(slices, "SETTLE_POLL_S", 0.1)
    # No batch starts a check: the test trains the first half, then the harness the whole.
    check = cw._check_training
    monkeypatch.setattr(cw, "_check_training", lambda _b, _shard: None)
    spec = corpus.Spec(seed=5, dims=load.width(entry), topics=8, words=20)
    layout = corpus.Layout(DOCUMENTS, fixed_groups=GROUPS, wide_every=WIDE_EVERY)
    docs = list(corpus.documents(spec, 0, DOCUMENTS))
    await load.write_batch(entry, docs[: DOCUMENTS // 2], layout)
    await _train(entry)
    await load.write_batch(entry, docs[DOCUMENTS // 2 :], layout)
    monkeypatch.setattr(cw, "_check_training", check)

    shard = entry.shard_of_bucket(0)
    writer = await content_directory.writer_client(shard)
    model = entry.models[0]
    before = await slices.settled(writer, entry.org_id, entry.ns_id, model, 60.0)
    rows = sum(len(d.texts) for d in docs)
    # Grown short of `content_retrain_growth` times its rows: the writer trains it no more.
    assert before.rows < rows
    source = hosted.Source(fits.GENERATOR, [], lambda wanted: iter(()))
    harness = hosted.Run(
        SimpleNamespace(training_wait=120.0), {"n": entry}, {}, source, exhaustive_rows=0
    )

    await hosted.trained_at_rows(harness, ["n"])

    after = await slices.settled(writer, entry.org_id, entry.ns_id, model, 60.0)
    assert after.generation > before.generation
    assert after.rows == rows
    # Settled once the earlier generation's code rows are deleted: the slice's live code
    # rows, which `table_bytes` counts, are the new generation's alone.
    assert await vector_codes.slice_rows(writer, entry.org_id, entry.ns_id) == {
        (model, after.generation): rows
    }
    search = await content_directory.search_client(shard)
    tables = await slices.table_bytes(search, entry.org_id, entry.ns_id)
    assert tables["vector_codes"]["rows"] == tables["vectors"]["rows"] == rows


async def test_table_bytes_weigh_each_part_by_the_slices_live_share_of_its_rows(
    shards: Shards,
) -> None:
    client = await content_directory.writer_client(shards.pooled[0])
    # No merge fits the table's size bound, which a delete's mutation does not read: the
    # rows the delete masks stay in their parts.
    await client.execute(
        "CREATE TABLE ladder_bytes (org_id UInt64, ns_id UInt64, k UInt32, x String) "
        "ENGINE = MergeTree PARTITION BY ns_id % 64 ORDER BY (org_id, ns_id, k) SETTINGS "
        "max_bytes_to_merge_at_max_space_in_pool = 1, max_bytes_to_merge_at_min_space_in_pool = 1"
    )
    ids = {"o": 7, "n": 9}
    # Two parts of 50 rows: the slice's first 30 beside 20 of a neighbour in its partition,
    # then its next 50. Half of the slice's rows are deleted from each.
    await client.execute(
        "INSERT INTO ladder_bytes SELECT {o:UInt64}, {n:UInt64} + 64 * (number >= 30), "
        "number, hex(sipHash64(number)) FROM numbers(50)",
        ids,
    )
    await client.execute(
        "INSERT INTO ladder_bytes SELECT {o:UInt64}, {n:UInt64}, 30 + number, "
        "hex(sipHash64(number)) FROM numbers(50)",
        ids,
    )
    await client.execute("DELETE FROM ladder_bytes WHERE ns_id = {n:UInt64} AND k % 2 = 0", ids)
    parts = await client.query_all(
        "SELECT rows, data_compressed_bytes AS bytes FROM system.parts WHERE active "
        "AND database = currentDatabase() AND table = 'ladder_bytes' ORDER BY min_block_number"
    )
    # Each part still counts the rows the delete masked.
    assert [p["rows"] for p in parts] == [50, 50]
    live = (15, 25)
    want = sum(p["bytes"] * n / 50 for p, n in zip(parts, live, strict=True))

    search = await content_directory.search_client(shards.pooled[0])
    found = (await slices.table_bytes(search, 7, 9, ("ladder_bytes",)))["ladder_bytes"]

    assert found["rows"] == sum(live)
    assert abs(found["bytes"] - want) <= 1, (found, parts)


async def test_rung_ls_writer_times_its_chain_and_its_readers_gets_and_judge_reads_both(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(load, "ORG", unique_org("ladder-chain"))
    first = load.NAMESPACES[0]
    entries = await load.place(shards.pooled[0], (first, run.INGEST))
    spec = corpus.Spec(seed=5, dims=load.width(entries[first]), topics=8, words=20)
    layout = corpus.Layout(DOCUMENTS, fixed_groups=GROUPS, wide_every=WIDE_EVERY)
    # The first namespace's documents, as the run deals them.
    docs = [d for d in corpus.documents(spec, 0, DOCUMENTS) if load.namespace_of(d.index) == first]
    assert (await load.write_batch(entries[first], docs, layout)).refused == 0

    # The writer as its process runs it: batches of 4, and beside them four timed pairs.
    batches, pairs = 8, 4
    job = run.Ingest(spec, layout, DOCUMENTS, 1000.0, 4, 2)
    told: list[run.Told] = []
    done = asyncio.Event()

    def tell(t: run.Told) -> None:
        told.append(t)
        if sum(isinstance(x, run.BatchLanded) for x in told) >= batches:
            done.set()

    ingest = entries[run.INGEST]
    with run.timed_chain(tell):
        task = asyncio.create_task(run.ingest(ingest, job, tell))
        await asyncio.gather(*(run.timed_pair(ingest, job, j) for j in range(pairs)))
        await asyncio.wait_for(done.wait(), 120)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    landed = [t for t in told if isinstance(t, run.BatchLanded)]
    assert all(b.documents == job.batch for b in landed)
    # The timed writes alone were timed, each running the writer's six steps in the order
    # the gate names them.
    timed = [t for t in told if isinstance(t, run.ChainTimed)]
    assert sorted(t.kind for t in timed) == ["add"] * pairs + ["upsert"] * pairs
    for t in timed:
        assert [s.step for s in t.steps] == list(gates.WRITE_STEPS), t
        assert all(s.ms > 0 for s in t.steps)
        assert t.ms >= sum(s.ms for s in t.steps)
    # Each upsert wrote a new version over the live one: revision 2 live, 1 superseded.
    client = await content_directory.writer_client(ingest.shard_of_bucket(0))
    first = job.start + run.TIMED_PAST
    keys = [doc_address(corpus.uri_of(first + 2 * j)) for j in range(pairs)]
    heads = await shard_writes.heads_of(client, ingest.org_id, ingest.ns_id, keys)
    assert sorted((h.state, h.revision) for h in heads) == sorted(
        [("live", 2), ("superseded", 1)] * pairs
    )

    gets = await run.timed_gets(layout, {1.0: None, 0.01: [1]}, seed=0)

    readable = {1.0: (None, *range(GROUPS)), 0.01: (None, 1)}
    for row in gets:
        want = [d for d in docs if layout.group_of(d.index) in readable[row["share"]]]
        assert row["count"] == len(want) > 0
        assert 0 < row["p50_ms"] <= row["p99_ms"]
    results = {"write_chain": run.chain_section(timed), "get": gets}
    found = {r.gate: r for r in gates.judge(gates.RUNGS["L"], results, gates.Model())}
    for gate in ("write_chain", "get"):
        assert "not measured" not in {c.detail for c in found[gate].checks}, found[gate]
    checks = {c.name: c for c in found["write_chain"].checks}
    assert checks["the log first"].verdict == "pass"
    assert {checks[f"step {s}"].verdict for s in gates.WRITE_STEPS} == {"pass"}
    for kind in gates.WRITE_KINDS:
        assert checks[f"{kind} p99"].detail.endswith(f"over {pairs} writes")
    assert {c.name for c in found["get"].checks} == {
        f"get p99 at f = {s:g}" for s in gates.GET_SHARES
    }


async def test_rung_l_runs_as_load_on_a_generator_whose_check_failed(
    shards: Shards, monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Rung L's run on the stack from a rig output whose generator check failed: the corpus
    loaded, the load_generator section recorded as load, and the write_chain, get,
    keyed_reads and erasure_lookup sections written, judged as measured, beside the
    statements and vector_layout sections. The test's ClickHouse keeps its parts on a local
    disk, so the stack's storage is taken as remote; the readers' grants are drawn by hand,
    since a corpus this small reaches no narrow share; the searches, which rung L records as
    load, stand by until the writer timed an add and an upsert; the writer runs on this
    process's loop and pool (`run.writes`), as its process would on its own, and the run's
    last sections take their leases once it gave its own up, as once its process exited;
    and the masking pass stages heads half a second old, not the recount's five minutes."""
    monkeypatch.setattr(load, "ORG", unique_org("ladder-rung-l"))
    monkeypatch.setattr(run, "TIMED_EVERY_S", 0.2)
    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.5)
    # Two masked documents, so the keyed searches still find the second namespace's others.
    monkeypatch.setattr(run, "MASKED_DOCUMENTS", 2)
    shard, first = shards.pooled[0], load.NAMESPACES[0]
    width = load.width((await load.place(shard, (first,)))[first])
    failed = [{"name": fits.GENERATOR_FIGURES[0], "verdict": "fail", "detail": "outside"}]
    rig_out = tmp_path / "rig.json"
    spec = corpus.Spec(seed=5, dims=width, topics=8, words=20)
    rig_out.write_text(json.dumps({"spec": asdict(spec), "generator_check": failed}))
    term_statistics = load.term_statistics

    async def remote(client: object, database: str) -> load.Storage:
        return load.Storage(("S3",), None)

    async def settled(shard_id: int) -> None:
        await settle_term_changes([shard_id])
        await term_statistics(shard_id, wait_s=0)

    def grants(layout: corpus.Layout, counts: object, seed: int) -> dict[str, Any]:
        groups = (layout.group_of(d) for d in range(layout.documents))
        one = next(
            g for d, g in enumerate(groups) if load.namespace_of(d) == first and g is not None
        )
        return {cls: {1.0: None, 0.01: [one]} for cls in run.SCOPES}

    started: list[run.Writer] = []
    tasks: list[asyncio.Task[None]] = []

    def start_writer(job: run.Ingest) -> run.Writer:
        events: queue.Queue[run.Told] = queue.Queue()
        stop = threading.Event()
        task = asyncio.get_running_loop().create_task(run.writes(job, events.put, stop.is_set))
        process = SimpleNamespace(
            is_alive=lambda: not (task.done() or stop.is_set()),
            exitcode=0,
            join=lambda timeout=None: None,
        )
        writer = run.Writer(process, events, stop, job.rate, job.batch)
        started.append(writer)
        tasks.append(task)
        return writer

    async def search_cell(cls: str, share: float, groups: Any, cache: Any, *rest: Any) -> Any:
        [writer] = started
        deadline = time.monotonic() + 120
        while {t.kind for t in writer.chains} != set(gates.WRITE_KINDS):
            assert writer.alive and time.monotonic() < deadline, writer.error
            writer.poll()
            await asyncio.sleep(0.1)
        return {"class": cls, "share": share, "cache": str(cache)}

    writing = load.writing

    @contextlib.asynccontextmanager
    async def writing_once_the_writer_stopped() -> AsyncIterator[None]:
        # The writer's own block waits for nothing; the run's waits for the writer's task.
        await asyncio.gather(*(t for t in tasks if t is not asyncio.current_task()))
        async with writing():
            yield

    monkeypatch.setattr(load, "writing", writing_once_the_writer_stopped)
    monkeypatch.setattr(load, "shard_storage", remote)
    monkeypatch.setattr(load, "term_statistics", settled)
    monkeypatch.setattr(run, "draw_grants", grants)
    monkeypatch.setattr(run, "start_writer", start_writer)
    monkeypatch.setattr(run, "search_cell", search_cell)
    args = SimpleNamespace(
        documents=DOCUMENTS,
        seed=0,
        queries=2,
        ingest_rate=20.0,
        batch=4,
        in_flight=2,
        resume=False,
        database=(await content_directory.get_shard(shard)).database,
    )
    spec, generator = run.rig_generator(str(rig_out))
    saved: list[dict[str, Any]] = []

    results = await run._on_stack(
        args, spec, generator, shard, ch.get_client(), saved.append, earlier={}
    )
    await asyncio.gather(*tasks)

    assert saved[0]["load_generator"] == {
        "spec": asdict(spec),
        "generator_check": failed,
        "filtered_check": [],
        "load": True,
    }
    assert results["loaded"]["documents"] == DOCUMENTS
    assert (results["loaded"]["refused"], results["loaded"]["vectors_dropped"]) == (0, 0)
    assert len(results["searches"]) == len(run.SCOPES) * 2 * len(load.Cache)
    assert results["ingest"]["error"] == ""
    # The stand-in searches' rows hold no figures: the judge reads the run's other sections.
    measured = {k: v for k, v in results.items() if k != "searches"}
    found = {r.gate: r for r in gates.judge(gates.RUNGS["L"], measured, gates.Model())}
    for gate in ("write_chain", "get"):
        assert "not measured" not in {c.detail for c in found[gate].checks}, found[gate]
    assert set(results["write_chain"]["kinds"]) == set(gates.WRITE_KINDS)
    assert {c.name for c in found["get"].checks} == {
        f"get p99 at f = {s:g}" for s in gates.GET_SHARES
    }
    assert all(row["count"] > 0 for row in results["get"])
    # The sections written once the writer stopped.
    for gate in ("keyed_reads", "erasure_lookup"):
        assert "not measured" not in {c.detail for c in found[gate].checks}, found[gate]
    assert {s["case"] for s in results["keyed_reads"]["searches"]} == set(gates.KEYED_CASES)
    assert results["keyed_reads"]["rounds"]
    assert set(results["statements"]) == set(run.STATEMENT_OPS)
    assert all(n > 0 for n in results["statements"].values()), results["statements"]
    assert results["vector_layout"]["parts_per_partition"] >= 1
    deletes = results["erasure_lookup"]["deletes"]
    assert {d["table"] for d in deletes} <= set(content_passes.DROPPED)
    assert {c.verdict for c in found["erasure_lookup"].checks} == {"pass"}, found


async def test_h2s_legs_search_the_org_over_both_shards_beside_a_neighbour(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(load, "ORG", unique_org("ladder-h2"))
    monkeypatch.setattr(gates, "NEIGHBOUR_COUNTS", (1,))
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[content_search.OP], content_search.ORG, 60_000)
    # The cluster every replica's logs are read through: the test ClickHouse's own.
    monkeypatch.setattr(settings, "ch_cluster", "default")
    a, b = shards.pooled
    spread = [a, b] * (len(load.NAMESPACES) // 2)
    entries = await hosted.placed(spread)
    neighbour = load.neighbour(1)
    neighbours = {neighbour: await hosted.placed(spread, neighbour)}
    assert {ns: e.shard_ids() for ns, e in entries.items()} == {
        ns: (s,) for ns, s in zip(load.NAMESPACES, spread, strict=True)
    }
    spec = corpus.Spec(seed=7, dims=load.width(entries[hosted.FIXED]), topics=8, words=30)
    total = 8 * len(load.NAMESPACES)
    args = SimpleNamespace(
        rung="H2",
        latency_queries=2,
        in_flight=2,
        batch=total // 2,
        neighbour_concurrency=1,
        peak_rate=4.0,
        peak_seconds=1.0,
    )
    source = hosted.generator_source(spec, 4)
    run = hosted.Run(
        args,
        entries,
        hosted.layouts(total),
        source,
        neighbours=neighbours,
        exhaustive_rows=settings.content_exhaustive_rows,
        copy_below=total // 2,
    )
    feed = generator_batches(spec, total, total // 2)

    loaded = await hosted.load_corpus(run, feed, [1], lambda n: hosted.org_point(run, n))

    assert (loaded["documents"], loaded["left_out"]) == (total, 0)
    assert run.mirrored == {neighbour: total // 2}
    with load.generator_embeds(source.queries):
        for text in run.query_texts:
            got = await content_search.search(
                neighbour,
                list(load.NAMESPACES),
                text,
                run.caller,
                limit=50,
                lexical_weight=rig.LEXICAL_WEIGHT,
                whole_org=True,
            )
            assert (got.shards, got.answered, got.coverage) == (2, 2, [])
            assert got.hits
            assert {load.document_of(h.source_uri) for h in got.hits} <= set(range(total // 2))

    [point] = run.org_points
    for cls in gates.CLASSES:
        for found in point["classes"][cls].values():
            assert found["complete"] == len(run.query_texts)
            # ns0 is on one shard; the first five and the whole org span both
            assert found["shards"] == (1 if cls == "one" else 2)
            assert all(cpu is not None and cpu > 0 for cpu in found["cpu_s"]), (cls, found)

    found = await hosted.peak(run, np.random.default_rng(0))

    assert found["parts"] >= 1
    for mix in found["mixes"]:
        assert mix["errors"] == 0 and mix["offered_rate"] == args.peak_rate
        assert mix["sent"] >= 1 and mix["answered_rate"] > 0
        assert mix["late_p99_ms"] is not None
        assert mix["replicas"] and mix["replicas"][0] >= 1
        assert mix["replica_cpu_s"] is not None and mix["replica_cpu_s"] > 0
        for figures in mix["classes"].values():
            assert figures["searches"] >= 1 and figures["p99_ms"] > 0
            assert figures["incomplete"] == 0
    assert [r["neighbours"] for r in found["victim"]] == [0, 1]
    for row in found["victim"]:
        assert (row["errors"], row["neighbour_errors"]) == (0, 0)
        assert row["incomplete"] == dict.fromkeys(gates.CLASSES, 0)
        assert all(ms is not None for ms in row["p99_ms"].values())


async def _no_mark(n: int) -> None:
    raise AssertionError("the load has no mark")


async def test_h1s_own_legs_write_the_sections_their_gates_read(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rung H1's own legs on one pooled shard after a small load, the embedding queue it
    left settled: the visibility leg's writes, their chunks queued, embedded by the drain in
    a process of its own and landed through this process's listener, each write timed; a
    write to the bucket of a holder killed in its process refused as `writer_starting`, then
    taken once the lease expires. The statements leg's calls counted once over the one
    server. The erasure leg, from the shard's masking watermarks moved to its start, ending
    every directory document, half deleted and half superseded, then the masking and
    compaction passes, a version ended before the leg left alone: the hourly run's and the
    daily posting step's CPU and time apart, the patch parts written, applied and folded, no
    row left to a read that applies none. Each gate line reads its section with no check
    left unmeasured but the cache's, as the test's server caches no object store."""
    monkeypatch.setattr(load, "ORG", unique_org("ladder-h1"))
    monkeypatch.setitem(OP_SHAPE_BUDGETS_P99_MS[content_search.OP], content_search.ORG, 60_000)
    # The cluster every replica's logs are read through: the test ClickHouse's own.
    monkeypatch.setattr(settings, "ch_cluster", "default")
    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.5)
    monkeypatch.setattr(settings, "content_embed_drain_interval_seconds", 0.2)
    monkeypatch.setattr(cw, "take_wait_s", lambda _found: 0.0)
    monkeypatch.setattr(hosted, "VISIBLE_DOCUMENTS", 12)
    monkeypatch.setattr(hosted, "ENDED_EVERY", 1)
    monkeypatch.setattr(hosted, "CACHE_MARGIN_S", 0.0)
    monkeypatch.setattr(hosted, "STATEMENT_CALLS", 2)
    monkeypatch.setattr(run, "STATEMENT_CALLS", 2)

    async def no_lifetime(client: Any) -> float:
        return 0.0

    monkeypatch.setattr(hosted, "parts_lifetime_s", no_lifetime)
    entries = await hosted.placed(shards.pooled[:1])
    spec = corpus.Spec(seed=7, dims=load.width(entries[hosted.FIXED]), topics=8, words=30)
    total = 8 * len(load.DEAL)
    args = SimpleNamespace(rung="H1", in_flight=2, batch=8)
    source = hosted.generator_source(spec, 4)
    exhaustive = settings.content_exhaustive_rows
    h1 = hosted.Run(args, entries, hosted.layouts(total), source, exhaustive_rows=exhaustive)
    _, writer = await hosted._clients(h1)

    async with load.writing():
        await hosted.load_corpus(h1, generator_batches(spec, total, total // 2), [], _no_mark)
        await hosted.settle_queue(h1)
        [queued] = await writer.query_all("SELECT count() AS n FROM embed_queue")
        assert int(queued["n"]) == 0
        # The killed holder's lease expires in the least TTL; the load's leases, taken at
        # the fixture's, are given up as the leg starts its listener.
        monkeypatch.setattr(settings, "content_writer_lease_ttl_seconds", 6)
        results = {"visibility": await hosted.visibility_leg(h1)}
        results["statements"] = await hosted.statement_leg(h1)
        # A version ended before the erasure leg, as in an earlier hour, whose head is past
        # the settle time when the leg starts: the leg's timed run starts at the leg.
        fixed, earlier = h1.entries[hosted.FIXED], h1.gets[0]
        assert await load.end_versions(fixed, {corpus.uri_of(earlier)}) == 1
        await asyncio.sleep(settings.knowledge_content_recount_settle_s + 1)
        results["erasure_passes"] = await hosted.erasure_leg(h1)
        search, _ = await hosted._clients(h1)
        kept = await hosted.coded(search, fixed, [doc_address(corpus.uri_of(earlier))])
        assert kept, "the leg's masking run staged a version ended before the leg"

    seen = results["visibility"]
    assert (seen["documents"], seen["unseen"], seen["refused"]) == (12, 0, 0)
    assert seen["drain_failed_passes"] == 0
    assert seen["writes_timed"] >= 1 and seen["write_p99_ms"] > 0
    assert seen["holder_killed"]["code"] == "writer_starting"
    assert seen["holder_killed"]["refused_s"] < gates.WRITER_STARTING_S
    assert seen["holder_killed"]["retried"] is True
    assert set(results["statements"]) == set(run.STATEMENT_OPS)
    assert all(n >= 1 for n in results["statements"].values())
    erased = results["erasure_passes"]
    assert erased["ended"] == {"deleted": 4, "superseded": 4, "refused": 0}
    assert {h["table"] for h in erased["hours"]} >= {"vectors", "chunk_terms", "vector_codes"}
    assert all(h["table"] not in ("postings", "pair_postings") for h in erased["hours"])
    assert erased["masking_cpu_s"] > 0 and erased["daily_mask_cpu_s"] > 0
    assert 0 < erased["masking_s"] and erased["daily_mask_s"] > 0
    patch = erased["patch_parts"]
    assert patch["written"] >= 1 and patch["applied"] and patch["folded"], patch
    assert patch["rewritten_parts"] == 0 and erased["compacted_left"] == 0
    assert erased["stale_cache_keys"] == 0 and erased["cache_drop_accepted"] is None
    assert set(erased["merge_rates"]) <= set(hosted.MERGE_TABLES)
    model = gates.Model(statements=dict.fromkeys(run.STATEMENT_OPS, 10**6))
    for line in (gates.visibility, gates.statements, gates.erasure_passes):
        unmeasured = [c.name for c in line(results, model).checks if c.detail == "not measured"]
        assert unmeasured == [], (line.__name__, unmeasured)


async def test_h2s_lexical_leg_meets_the_exact_bm25_top_of_what_its_reader_reads(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "ladder-lexical")
    monkeypatch.setattr(load, "ORG", entry.org)
    monkeypatch.setattr(hosted, "FIXED", entry.namespace)
    monkeypatch.setattr(settings, "knowledge_content_lexical_pair_reads", 2)
    spec = corpus.Spec(seed=5, dims=load.width(entry), topics=8, words=40)
    layout = corpus.Layout(DOCUMENTS, fixed_groups=GROUPS, wide_every=WIDE_EVERY)
    docs = list(corpus.documents(spec, 0, DOCUMENTS))
    await load.write_batch(entry, docs, layout)
    run: Any = SimpleNamespace(entries={entry.namespace: entry})
    # one more than half the statement's two pair reads: two namespaces on the shard, the
    # documents dealt over them
    beside = await lexical.placed_beside(run)
    assert [e.shard_ids() for e in beside] == [entry.shard_ids()] * 2
    for i, placed in enumerate(beside):
        await load.write_batch(placed, docs[i::2], layout)
    shard = entry.shard_of_bucket(0)
    await settle_term_changes([shard])
    await load.term_statistics(shard, wait_s=0)
    search = await content_directory.search_client(shard)
    queries = corpus.queries(spec, 4)
    run.query_texts = [q.text for q in queries]

    # The leg reads every posting of each term here (`_settings`): no read is cut, so no
    # pair is read at either setting, and it ranks as the exact statements do, each score
    # alike; so does a search of the namespace with those placed beside it.
    scopes = [([entry], list(range(GROUPS))), ([entry], [0, 2]), ([entry, *beside], [0, 2])]
    for entries, groups in scopes:
        caller = load.reader(groups)
        namespaces = [e.namespace for e in entries]
        with load.generator_embeds(queries):
            for q in queries:
                arms = await lexical.with_and_without_pairs(namespaces, caller, q.text)
                assert [legs.plan.pair_reads for legs in arms] == [(), ()]
                truth = await lexical.exact_lexical_top(search, entries, caller, arms[0], rig.TOP)
                assert len(truth) == rig.TOP, (namespaces, groups, q.text)
                want = {r.key: r.score for r in truth}
                for legs in arms:
                    assert lexical.top_keys(legs.lexical, rig.TOP) == lexical.top_keys(
                        truth, rig.TOP
                    )
                    got = {r.key: r.score for r in legs.lexical if r.key in want}
                    assert got == pytest.approx(want, rel=1e-6)
    assert await lexical.lexical_recall(run, search, [0, 2]) == lexical.Recall(1.0, 1.0, 0)

    # The cost pass reads each arm's candidate statements from the query log, and, with a
    # budget that cuts the common words' reads at a level, the rows such a read reads.
    run.layouts = {entry.namespace: layout}
    with monkeypatch.context() as m:
        m.setattr(settings, "knowledge_content_lexical_postings_per_term", 5)
        cost = await lexical.lexical_cost(run, search)
    parts = await lexical.posting_parts(search, entry.ns_id)
    assert parts["postings"] > 0
    arms = {c["arm"]: c for c in cost["cpu"]}
    assert set(arms) == {"pairs", "without_pairs"}
    assert all(c["searches"] == len(queries) and c["ranges"] > 0 for c in arms.values())
    assert arms["pairs"]["ranges"] >= arms["without_pairs"]["ranges"]
    [rows] = cost["rows_a_term"]
    assert rows["parts"] == parts["postings"] and rows["words"] > 0 and rows["rows"] > 0

    # With that budget a word's read is cut in both placed namespaces, each holding one of
    # the relevant passages, so a question of two pairs or more needs more pair reads than
    # the two a statement holds: the namespace served first reads them, the other one none,
    # and the cap binds on the relevant passage that one holds. The labelled arm records
    # each question's pair reads needed and read, and the questions the cap bound on.
    questions = {f"q{i}": q.text for i, q in enumerate(queries)}
    passages = {doc_address(d.uri)[:8]: f"d{i}" for i, d in enumerate(docs[:2])}
    homes = {f"d{i}": frozenset({placed.ns_id}) for i, placed in enumerate(beside)}
    qrels = {q: {"d0": 1, "d1": 1} for q in questions}
    labelled = lexical.Labelled("generated", passages, questions, qrels, {}, homes)
    run.results, run.save = {"lexical": {}}, lambda results: None
    searched: list[tuple[Any, Any]] = []
    both = lexical.with_and_without_pairs

    async def spied(namespaces: Any, caller: Any, text: str) -> tuple[Any, Any]:
        found = await both(namespaces, caller, text)
        searched.append(found)
        return found

    with monkeypatch.context() as m, load.generator_embeds(queries):
        m.setattr(settings, "knowledge_content_lexical_postings_per_term", 5)
        m.setattr(lexical, "with_and_without_pairs", spied)
        await lexical.labelled_arm(run, search, labelled, beside, "labelled_beside")
    arm = run.results["lexical"]["labelled_beside"]
    assert (arm["questions"], arm["failed"], arm["pair_reads"]) == (len(queries), 0, 2)
    by = list(arm["by_question"].values())
    # one shard: the statement reads every pair it needs up to the cap, and none without
    assert all(q["pairs_read"] == min(q["pairs_needed"], 2) for q in by), by
    assert any(q["pairs_read"] > 0 for q in by), by
    assert all(without.plan.pair_reads == () for _, without in searched)
    assert all(q["capped"] == (q["pairs_needed"] > 2) for q in by), by
    assert arm["capped"] == sum(q["capped"] for q in by) > 0, by

    # With the commonest words drawing no candidates, the exact top is the top of every
    # posting, scores alike, and the drawn words' read and the keyed read decide it.
    monkeypatch.setattr(settings, "knowledge_content_lexical_df_share_cap", 0.5)
    scores = lexical._scores
    sent: list[bool] = []

    async def spied(
        client: Any, entries: Any, caller: Any, legs: Any, idfs: Any, depth: int, keys: Any = None
    ) -> list[Any]:
        sent.append(keys is not None)
        return await scores(client, entries, caller, legs, idfs, depth, keys)

    caller = load.reader(range(GROUPS))
    paths = []
    with load.generator_embeds(queries):
        for q in queries:
            legs = await lexical.lexical_legs([entry.namespace], caller, q.text)
            every = await scores(search, [entry], caller, legs, legs.idfs, rig.TOP)
            sent.clear()
            with monkeypatch.context() as m:
                m.setattr(lexical, "_scores", spied)
                found = await lexical.exact_lexical_top(search, [entry], caller, legs, rig.TOP)
            assert [r.key for r in found] == [r.key for r in every], q.text
            assert [r.score for r in found] == pytest.approx([r.score for r in every], rel=1e-9)
            if legs.drawn and legs.drawn < set(legs.idfs):
                paths.append(list(sent))
    assert [False, True] in paths, paths

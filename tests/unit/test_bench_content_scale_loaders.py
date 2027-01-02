"""bench/content_scale_loaders.py: a hosted rung's load over processes. Each namespace's
writer buckets deal the corpus evenly over the loaders up to the count where a namespace on
one shard runs out of buckets, the neighbour orgs' namespaces changed to the same counts
before the load; the deal writes each document's index and line offset once to the file of
its namespace and bucket, and hashes the bytes it read, which a resume checks; the buckets
go largest first to the loader with the fewest documents; a loader's share of each mark and
at H2 its caps; a bucket's record counts a batch written once every batch before it landed,
and is saved in a thread of its own, a batch's documents drawn once its records say it was
sent; a bucket resumes only when its live documents lie within its record; each mark runs
once every loader with a share reported it or is done; each loader in a process of its own,
one that exits without a word stopping the load, and keeping its malloc arenas few however
many of its threads allocate; a loader counts what landed, writes again what may not have,
then the rest, its copies in the neighbour orgs too, and leaves out a capped namespace's
documents past its cap; at H2 the buckets deal the documents each namespace writes, from a
sample's chunks a document; a real document chunked as its batch is drawn and embedded only
when the load wants it; a loader records its loop's lag p99 and its own peak RSS, not that
of the process that started it, and stops once a wake comes half the Postgres statement
timeout late; the loaders' figures add up as the legs read them; a deal that fails leaves no
file; a resume with an erasure leg whose masking pass started is refused; and the load deals
its buckets over the loaders, a resume keeps the deal, and a load that ended is read back,
from figures saved whole, with no loader. Fakes stand in for the services: no server."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import multiprocessing
import platform
import re
import sys
import threading
import time
from collections import Counter
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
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
from bench import content_scale_load as load
from bench import content_scale_loaders as loaders
from server.core import content_directory, pg
from server.embedding import content as content_embedding
from server.knowledge.app import content_writer as cw
from server.knowledge.app import vector_training
from server.knowledge.domain.content_seal import doc_address
from server.settings import settings
from tests._inner_run import run_inner
from tests.unit._docs_tables import ROOT
from tests.unit.embedder_tokens import TokenEmbedder, unit_vector
from tests.unit.test_bench_content_scale_hosted import (
    READY,
    SPEC,
    _args,
    _file,
    _run,
    _texts,
    exits_at_once,
)

FIXED = hosted.FIXED


def _entries(buckets: dict[str, int] | None = None, org: str = "o") -> dict[str, Any]:
    """The ladder's namespaces of `org` with their writer buckets, one each unless
    `buckets` names more."""
    counts = buckets or {}
    return {
        ns: SimpleNamespace(
            ns_id=i,
            org_id=1,
            org=org,
            namespace=ns,
            models=("m",),
            shard_ids=lambda: (1,),
            writer_buckets=counts.get(ns, 1),
        )
        for i, ns in enumerate(load.NAMESPACES)
    }


def _job(folder: Any, entries: Any, buckets: Any, *, number: int = 0, **more: Any) -> loaders.Job:
    found = {"total": 40, "batch": 4, "in_flight": 2, "training_wait": 60.0, "spec": SPEC}
    return loaders.Job(
        number=number,
        buckets=tuple(buckets),
        entries=entries,
        folder=str(folder),
        **{**found, **more},
    )


def _found(documents: int = 1, **more: Any) -> dict[str, Any]:
    """What a loader that wrote `documents` of one chunk each reports."""
    loaded = {
        "documents": documents,
        "chunks": documents,
        "refused": 0,
        "vectors_dropped": 0,
        "left_out": 0,
    }
    return {
        "loaded": {**loaded, "written": documents, "cpu_s": 0.0},
        "rows": {},
        "group_rows": {},
        "wide_rows": {},
        "directories": {},
        "gets": [],
        "ended": [],
        "mirrored": {},
        "copies": 0,
        "loader": {"in_flight": 2, "longest_block_s": 0.1, "lag_p99_s": 0.0, "peak_rss_mb": 100},
        "lag_ms": {0: 1},
        "unlanded": {},
        **more,
    }


async def _no_mark(*_: Any) -> None:
    raise AssertionError("no mark was asked for")


# --- the bucket counts and the deal -------------------------------------------------------
def _busiest(written: Mapping[str, int], n: int) -> int:
    """The documents the busiest of `n` loaders holds when each namespace's `written`
    documents are dealt over its buckets."""
    counts = loaders.bucket_counts(written, n)
    sizes = {
        (ns, b): k for ns, m in written.items() for b, k in enumerate(loaders._even(m, counts[ns]))
    }
    return loaders.busiest(sizes, n)


def test_each_namespace_takes_enough_buckets_that_none_holds_more_than_a_loaders_share() -> None:
    # H1's corpus over 30 loaders: the first namespace's 3 documents in 10 over 9 buckets,
    # each other's 1 in 10 over 3, a bucket a loader.
    assert loaders.bucket_counts(hosted.dealt(10**8), 30) == {
        ns: 9 if ns == FIXED else 3 for ns in load.NAMESPACES
    }
    assert loaders.bucket_counts(hosted.dealt(2000), 1) == dict.fromkeys(load.NAMESPACES, 1)
    # No more buckets than a namespace on one shard takes.
    most = content_directory.ONE_SHARD_BUCKETS
    assert loaders.bucket_counts(hosted.dealt(1000), 100)[FIXED] == most


@pytest.mark.parametrize("documents", [10**8, 10**9])
def test_the_busiest_loader_holds_about_its_even_share_up_to_the_one_shard_bucket_limit(
    documents,
) -> None:
    def spread(n: int) -> float:
        """The busiest of `n` loaders' documents over their mean."""
        return _busiest(hosted.dealt(documents), n) / (documents / n)

    assert max(spread(n) for n in range(1, 35)) <= 1.04
    # Past that, whole buckets are coarse against a loader's share, and from 54 loaders each
    # of the first namespace's 16 buckets holds more than a share.
    assert max(spread(n) for n in range(35, 65)) <= 1.2


def test_the_running_pages_h1_loader_count_is_the_fewest_at_the_busiest_loaders_floor() -> None:
    # A loader takes whole buckets and a namespace at most 16, so no loader count puts fewer
    # than the first namespace's documents over 16 on the busiest loader.
    written = loaders.to_write("H1", gates.RUNGS["H1"].documents, 0.0)
    floor = -(-written[FIXED] // content_directory.ONE_SHARD_BUCKETS)
    fewest = next(n for n in range(1, 129) if _busiest(written, n) == floor)
    page = (ROOT / "docs" / "benchmarks" / "running.md").read_text()
    # Whitespace collapsed, so a phrase matches wherever the page's lines wrap.
    h1 = " ".join(page.split("#### Rung H1", 1)[1].split("#### Rung H2", 1)[0].split())
    assert set(re.findall(r"--loaders (\d+)", h1)) == {str(fewest)}
    assert f"Run {fewest} loaders" in h1
    assert f"{floor / 10**6:g} million on the busiest loader" in h1


def test_at_h2_the_buckets_deal_the_documents_each_namespace_writes_not_those_dealt() -> None:
    # At 8.7 chunks a document the first namespace writes a full shard's 1.15 x 10^8 of the
    # 3 x 10^8 documents dealt to it; every other namespace all of its 10^8.
    written = loaders.to_write("H2", 10**9, 8.7)
    full = math.ceil(gates.FULL_SHARD_ROWS / 8.7)
    assert written == {ns: full if ns == FIXED else 10**8 for ns in load.NAMESPACES}
    assert loaders.to_write("H1", 10**8, 8.7) == dict(hosted.dealt(10**8))
    assert loaders.to_write("H2", 10**9, 0.0) == dict(hosted.dealt(10**9))
    dealt = dict(hosted.dealt(10**9))

    def spread(basis: Mapping[str, int], n: int) -> float:
        """The busiest of `n` loaders' documents written over their mean, with each
        namespace's buckets counted for the documents of `basis`."""
        counts = loaders.bucket_counts(basis, n)
        sizes = {
            (ns, b): k
            for ns, m in dealt.items()
            for b, k in enumerate(loaders._even(m, counts[ns]))
        }
        weights = loaders.weighed(sizes, written)
        return loaders.busiest(weights, n) / (sum(written.values()) / n)

    assert max(spread(written, n) for n in range(1, 65)) <= 1.08
    # Counted by the documents dealt, the first namespace's loaders stop early and the rest
    # load about a fifth longer.
    assert spread(dealt, 30) > 1.2
    # A bucket's weight is its dealt documents at its namespace's share written.
    sizes = {(FIXED, 0): 30, (FIXED, 1): 30, ("x", 0): 10}
    assert loaders.weighed(sizes, {FIXED: 20, "x": 10}) == {
        (FIXED, 0): 10,
        (FIXED, 1): 10,
        ("x", 0): 10,
    }


def test_a_capped_loads_chunks_a_document_come_from_the_first_documents_past_the_queries(
    tmp_path, monkeypatch
) -> None:
    embedder = TokenEmbedder(limit=64, dim=8)
    monkeypatch.setattr(content_embedding, "content_embedder", lambda model: embedder)
    monkeypatch.setattr(loaders, "SAMPLED", 2)
    words = ["one", "two two", "three three three", "four four four four"]
    path = Path(_texts(tmp_path, *({"text": w, "path": "a.md"} for w in words)))
    chunks = [len(hosted.chunk_texts(w, embedder)) for w in words]

    # Line 0 is the held-out query: the next two documents are sampled.
    assert loaders.chunks_a_document(path, 0, "m") == (chunks[1] + chunks[2]) / 2
    assert loaders.chunks_a_document(path, 3, "m") == 0.0


async def test_a_namespace_of_another_count_has_its_buckets_changed_before_the_load(
    monkeypatch,
) -> None:
    changed: list[tuple[str, str, int]] = []

    async def change_buckets(org: str, namespace: str, count: int) -> Any:
        changed.append((org, namespace, count))
        return SimpleNamespace(namespace=namespace, writer_buckets=count)

    monkeypatch.setattr(cw, "change_buckets", change_buckets)
    entries = _entries()
    counts = {**dict.fromkeys(load.NAMESPACES, 1), FIXED: 2}

    found = await loaders.with_buckets(entries, counts)

    assert changed == [("o", FIXED, 2)]
    assert {ns: e.writer_buckets for ns, e in found.items()} == counts
    assert entries[FIXED].writer_buckets == 1


def test_the_deal_writes_each_documents_index_and_line_once_to_its_buckets_file(
    tmp_path,
) -> None:
    rows = [{"text": f"text {i} café", "path": f"repo/d{i % 5}/f{i}.md"} for i in range(60)]
    rows[10] = {"text": " ", "path": "repo/blank.md"}  # no text: no document
    path = Path(_texts(tmp_path, *rows))
    entries = _entries({FIXED: 3, load.NAMESPACES[1]: 2})
    folder = tmp_path / "deal"
    folder.mkdir()

    # Lines 0 to 3 are the held-out queries: the load deals the 50 documents after them,
    # its first 7 copied into each neighbour org.
    dealt = loaders.deal_texts(path, 3, 50, entries, folder, 7)

    want = {i: (i, text, directory) for i, text, directory in hosted.texts(path)}
    found: dict[int, loaders.BucketKey] = {}
    with path.open("rb") as f:
        for key, n in dealt.sizes.items():
            pairs = list(loaders.dealt_pairs(folder, key))
            assert len(pairs) == n and pairs == sorted(pairs)
            for i, at in pairs:
                f.seek(at)
                assert hosted.text_line(path, i, f.readline()) == want[i]
                assert i not in found
                found[i] = key
    assert sorted(found) == [i for i in range(4, 55) if i != 10]
    for i, (ns, bucket) in found.items():
        assert ns == load.namespace_of(i) and bucket == hosted.bucket_of(entries[ns], i)
    names = {loaders.deal_path(folder, k).name for k in dealt.sizes}
    assert {p.name for p in folder.iterdir()} == names
    # The eighth document's index, and the bytes read up to the last document's line.
    assert dealt.copy_below == 12
    size = sum(len(line) for line in path.read_bytes().splitlines(keepends=True)[:55])
    digest = hashlib.sha256(path.read_bytes()[:size]).hexdigest()
    assert dealt.texts == {"texts_sha256": digest, "texts_bytes": size}
    assert loaders.prefix_digest(path, size) == digest
    # Every document copied: none past the last.
    again = tmp_path / "again"
    again.mkdir()
    assert loaders.deal_texts(path, 3, 50, entries, again, 50).copy_below == 55
    with pytest.raises(SystemExit, match="ran out with 1 documents to load"):
        loaders.deal_texts(path, 3, 56, entries, again, 0)


def test_the_generators_deal_writes_each_index_once_to_its_buckets_file(tmp_path) -> None:
    entries = _entries({FIXED: 2})

    dealt = loaders.deal_indices(40, entries, tmp_path, 5)

    seen: list[int] = []
    for key, n in dealt.sizes.items():
        pairs = list(loaders.dealt_pairs(tmp_path, key))
        got = [i for i, _ in pairs]
        assert len(got) == n and got == sorted(got) and {at for _, at in pairs} == {0}
        assert all((load.namespace_of(i), hosted.bucket_of(entries[key[0]], i)) == key for i in got)
        seen += got
    assert sorted(seen) == list(range(40))
    assert len([k for k in dealt.sizes if k[0] == FIXED]) == 2
    assert (dealt.copy_below, dealt.texts) == (5, {})


async def test_the_real_corpus_is_chunked_as_drawn_and_embeds_only_what_the_load_wants(
    tmp_path, monkeypatch
) -> None:
    embedder = TokenEmbedder(limit=64, dim=8)
    asked: list[str] = []
    events: list[str] = []
    embed_many, saved_whole = embedder.embed_many, loaders.saved_whole

    async def recorded(texts: list[str]) -> list[list[float]]:
        asked.extend(texts)
        events.append("embedded")
        return await embed_many(texts)

    def saved(path: Path, text: str) -> None:
        events.append("saved")
        saved_whole(path, text)

    monkeypatch.setattr(embedder, "embed_many", recorded)
    monkeypatch.setattr(content_embedding, "content_embedder", lambda model: embedder)
    monkeypatch.setattr(loaders, "saved_whole", saved)
    words = ["held out query", "first document", "second document", "third document"]
    rows = [{"text": w, "path": f"repo/d{i}/f.md"} for i, w in enumerate(words)]
    path = Path(_texts(tmp_path, *rows))
    entries = _entries()
    folder = tmp_path / "deal"
    folder.mkdir()
    loaders.deal_texts(path, 0, 3, entries, folder, 0)
    keys = sorted({(load.namespace_of(i), 0) for i in (1, 2, 3)})
    job = _job(folder, entries, keys, spec=None, texts=str(path), model="m", batch=3)
    streams = {k: loaders.dealt_pairs(folder, k) for k in keys}
    told: list[int] = []

    def landed() -> None:
        told.append(sum(loaders.read_record(folder, k).written for k in keys))

    records = loaders.Records(folder, keys)
    with loaders.reading(job) as reader, contextlib.closing(records):
        assert isinstance(reader, loaders.Texts)
        read, on_loop = reader.batch, []

        def batch(pairs: Any) -> Any:
            on_loop.append(threading.current_thread() is threading.main_thread())
            return read(pairs)

        monkeypatch.setattr(reader, "batch", batch)
        # The second document is left out: never chunked, embedded or recorded as sent.
        feed = loaders._job_batches(job, reader, streams, records, landed, lambda i: i != 2)
        batches = [b async for b in feed]
        assert on_loop == [False]  # read and chunked off the loop
        assert [b.chunks for b in batches] == [[(1, ["first document"]), (3, ["third document"])]]
        assert events == []  # saved as sent and embedded once its documents are awaited
        docs = await batches[0].documents()
        # Each of its buckets' records saved as sent before anything of it was embedded.
        assert events.index("embedded") == events.count("saved") == len(keys)
        assert sum(loaders.read_record(folder, k).sent for k in keys) == 2
        # The writer refused the third document.
        await batches[0].landed({3: "refused"})

    assert asked == ["first document", "third document"]
    assert [(d.index, d.directory) for d in docs] == [(1, "repo/d1"), (3, "repo/d3")]
    want = corpus.unit(np.asarray([unit_vector("first document", 8)], dtype=np.float32))
    assert np.allclose(docs[0].vectors, want)
    # The batch is told as landed once its records say so, the refused document recorded in
    # its bucket's.
    assert told == [2]
    third = (load.namespace_of(3), 0)
    found = {k: loaders.read_record(folder, k).unlanded for k in keys}
    assert found == {k: {"refused": [3]} if k == third else {} for k in keys}


async def test_a_reader_counts_each_documents_chunks_as_its_batch_draws_them() -> None:
    reader = loaders.Generated(SPEC)
    pairs = [(i, 0) for i in (3, 7, 11)]

    docs = await reader.batch(pairs).documents()

    assert [d.index for d in docs] == [3, 7, 11]
    assert list(reader.counted(pairs)) == [(d.index, d.directory, len(d.texts)) for d in docs]


def test_the_buckets_go_largest_first_to_the_loader_with_the_fewest_documents() -> None:
    a, b, c, d, e = ("a", 0), ("a", 1), ("b", 0), ("c", 0), ("d", 0)
    sizes = {a: 10, b: 9, c: 5, d: 4, e: 1}

    assert loaders.assigned(sizes, 2) == [(a, d, e), (b, c)]
    assert loaders.assigned(sizes, 9) == [(a,), (b,), (c,), (d,), (e,)]
    assert loaders.assigned(sizes, 1) == [tuple(sorted(sizes))]


def test_a_loaders_share_of_each_mark_is_its_share_of_the_documents_rounded_up() -> None:
    assert loaders.shares((100, 1000), 30, 90) == (34, 334)
    assert loaders.shares((100,), 0, 90) == ()
    # Together the shares reach each mark.
    parts = [loaders.shares((100, 1000), mine, 90) for mine in (30, 31, 29)]
    assert all(sum(p[i] for p in parts) >= mark for i, mark in enumerate((100, 1000)))


def test_at_h2_a_loaders_cap_is_its_share_of_a_full_shard_rounded_up() -> None:
    a, b, c = (FIXED, 0), (FIXED, 1), (load.NAMESPACES[1], 0)
    sizes = {a: 2, b: 1, c: 5}
    full = gates.FULL_SHARD_ROWS

    assert loaders.caps("H1", sizes, [a, c]) == {}
    assert loaders.caps("H2", sizes, [a, c]) == {FIXED: -(-full * 2 // 3), c[0]: full}
    assert loaders.caps("H2", sizes, [b]) == {FIXED: -(-full // 3)}
    assert loaders.caps("H2", sizes, [a])[FIXED] + loaders.caps("H2", sizes, [b])[FIXED] >= full


# --- a bucket's record --------------------------------------------------------------------
async def test_a_buckets_record_counts_a_batch_written_once_every_batch_before_it_landed(
    tmp_path, monkeypatch
) -> None:
    key = (FIXED, 1)
    threads: set[int] = set()
    saved_whole = loaders.saved_whole

    def saved(path: Path, text: str) -> None:
        threads.add(threading.get_ident())
        saved_whole(path, text)

    monkeypatch.setattr(loaders, "saved_whole", saved)
    with contextlib.closing(loaders.Records(tmp_path, [key])) as records:
        progress = records.buckets[key]
        first, second = progress.send(3, 7), progress.send(2, 4)
        assert loaders.read_record(tmp_path, key) == loaders.Record()  # saved once asked
        await records.save([key])
        assert loaders.read_record(tmp_path, key) == loaders.Record(written=0, rows=0, sent=5)

        # A write may still hold the first batch: the documents the second did not land
        # whole are recorded once the first landed, with its own.
        progress.land(second, {6: "refused"})
        await records.save([key])
        assert loaders.read_record(tmp_path, key) == loaders.Record(0, 0, 5)
        progress.land(first, {1: "vectors_dropped"})
        await records.save([key])
        lost = {"vectors_dropped": [1], "refused": [6]}
        assert loaders.read_record(tmp_path, key) == loaders.Record(5, 11, 5, lost)

        # A batch sent and never known to land.
        progress.send(2, 3)
        await records.save([key])
    # Each save ran in a thread of its own: the loop never waits on the disk.
    assert len(threads) == 1 and threading.get_ident() not in threads

    # The next loader writes it again, and records what it did not land whole of it.
    with contextlib.closing(loaders.Records(tmp_path, [key])) as again:
        assert again.buckets[key].record == loaders.Record(5, 11, 7, lost)
        again.buckets[key].caught_up(3, {8: "refused"})
        await again.save([key])
    lost["refused"].append(8)
    assert loaders.read_record(tmp_path, key) == loaders.Record(7, 14, 7, lost)
    assert [p.name for p in tmp_path.iterdir()] == [loaders.record_path(tmp_path, key).name]
    assert loaders.read_record(tmp_path, (FIXED, 2)) == loaders.Record()


async def test_a_bucket_resumes_only_when_its_live_documents_lie_within_its_record(
    monkeypatch,
) -> None:
    live = [0]

    async def live_heads(entry: Any, bucket: int) -> int:
        assert (entry.namespace, bucket) == (FIXED, 1)
        return live[0]

    monkeypatch.setattr(load, "live_heads", live_heads)
    entry = _entries()[FIXED]
    record = loaders.Record(written=5, rows=20, sent=8)

    for n in (5, 6, 8):
        live[0] = n
        await loaders.resumed(entry, 1, record)
    for n in (4, 9):
        live[0] = n
        with pytest.raises(RuntimeError, match=f"holds {n} live documents, its record 5 written"):
            await loaders.resumed(entry, 1, record)
    # A document the record says the writer refused has no live version; one whose vector
    # dropped does.
    record.unlanded = {"refused": [2], "vectors_dropped": [3]}
    live[0] = 4
    await loaders.resumed(entry, 1, record)
    live[0] = 3
    with pytest.raises(RuntimeError, match="holds 3 live documents, its record 5 written"):
        await loaders.resumed(entry, 1, record)


# --- the loaders and their marks ----------------------------------------------------------
async def test_each_mark_runs_once_every_loader_with_a_share_reported_it_or_is_done(
    monkeypatch, capsys
) -> None:
    run = _run()
    log: list[tuple[Any, ...]] = []
    trainer = SimpleNamespace(training=None)

    async def release(b: Any) -> None:
        assert b is trainer
        log.append(("release", run.rows[FIXED]))

    monkeypatch.setattr(vector_training, "lowest_bucket", lambda entry, shard: 0)
    monkeypatch.setattr(cw, "held_bucket", lambda org, ns, b: trainer if ns == FIXED else None)
    monkeypatch.setattr(cw, "release", release)
    jobs = [
        _job(".", run.entries, (), shares=s, number=k)
        for k, s in enumerate([(50, 500), (60, 600), ()])
    ]
    go = SimpleNamespace(value=0)
    reports: list[loaders.Report] = [
        ("mark", 0, (0, 52)),
        ("done", 2, _found()),  # it holds none of the first namespace's documents
        ("mark", 1, (0, 61)),
        ("mark", 0, (1, 480)),
        ("done", 0, _found(rows={FIXED: 490})),
        ("done", 1, _found(rows={FIXED: 470})),
    ]

    async def report(done: Any) -> loaders.Report:
        kind, number, value = reports.pop(0)
        log.append((kind, number, go.value))
        return kind, number, value

    async def at_mark(n: int) -> None:
        log.append(("at", n, run.rows[FIXED], run.chunks))

    found = await loaders.barriers(run, jobs, report, go, (100, 1000), at_mark, lambda: 300)

    # The first mark once both loaders with a share reported it, with their rows and the
    # chunks the loaders hold, then the checkpoint's trainer bucket let go; the second
    # missed, at the rows they ended with.
    assert log == [
        ("mark", 0, 0),
        ("done", 2, 0),
        ("mark", 1, 0),
        ("at", 100, 113, 300),
        ("release", 113),
        ("mark", 0, 1),
        ("done", 0, 1),
        ("done", 1, 1),
    ]
    assert go.value == 2 and run.rows[FIXED] == 950
    assert [f["rows"] for f in found] == [{FIXED: 490}, {FIXED: 470}, {}]
    assert "checkpoints not reached: [1000]" in capsys.readouterr().err

    reports[:] = [("mark", 0, (0, 52)), ("failed", 1, "OSError: gone")]
    go.value = 0
    with pytest.raises(RuntimeError, match="loader 1 failed: OSError: gone"):
        await loaders.barriers(run, jobs, report, go, (100,), at_mark, lambda: 0)


def stand_in_loader(
    job: loaders.Job, *, configured: Any, reports: Any, go: Any, chunks: Any
) -> None:
    """A loader's process as `in_processes` starts it, writing nothing: one with a share
    holds its chunks and reports the mark, and waits until it may go on, then each says it
    is done."""
    assert configured["content_training_check_seconds"] == 0.25
    rows = 50 + job.number
    if job.shares:
        chunks[job.number] = 10 + job.number
        reports.put(("mark", job.number, (0, rows)))
        while go.value < 1:
            time.sleep(0.01)
    reports.put(("done", job.number, _found(rows={FIXED: rows})))


async def test_each_loader_runs_in_a_process_of_its_own_and_the_mark_waits_for_them(
    monkeypatch, tmp_path
) -> None:
    run = _run()
    monkeypatch.setattr(settings, "content_training_check_seconds", 0.25)
    monkeypatch.setattr(vector_training, "lowest_bucket", lambda entry, shard: 0)
    monkeypatch.setattr(cw, "held_bucket", lambda org, ns, b: None)
    jobs = [_job(tmp_path, {}, (), shares=s, number=k) for k, s in enumerate([(60,), (60,), ()])]
    seen: list[tuple[int, int, int]] = []

    async def at_mark(n: int) -> None:
        seen.append((n, run.rows[FIXED], run.chunks))

    found = await loaders.in_processes(run, jobs, (100,), at_mark, target=stand_in_loader)

    assert seen == [(100, 101, 21)]
    assert [f["rows"] for f in found] == [{FIXED: 50 + k} for k in range(3)]


async def test_a_loader_that_exits_without_a_word_stops_the_load(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(loaders, "REPORT_POLL_S", 0.05)
    jobs = [_job(tmp_path, {}, (), shares=(60,))]

    with pytest.raises(RuntimeError, match="loader 0 exited with 5"):
        await loaders.in_processes(_run(), jobs, (100,), _no_mark, target=exits_at_once)


# A loader process whose work starts 30 threads that each allocate, as its embedding and
# writer threads do, then counts the process's glibc malloc arenas, a heap each in
# `malloc_info`'s report. "uncapped" leaves the arenas as glibc sets them.
_ARENAS = """
import ctypes, queue, sys, threading
from pathlib import Path
from bench import content_scale_loaders as loaders

def arenas():
    libc = ctypes.CDLL("libc.so.6")
    libc.fopen.restype = ctypes.c_void_p
    libc.fopen.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    libc.malloc_info.argtypes = [ctypes.c_int, ctypes.c_void_p]
    libc.fclose.argtypes = [ctypes.c_void_p]
    f = libc.fopen(sys.argv[2].encode(), b"w")
    libc.malloc_info(0, f)
    libc.fclose(f)
    return Path(sys.argv[2]).read_text().count("<heap nr=")

async def work(*_):
    allocated = threading.Barrier(31)
    def allocate():
        kept = [bytearray(32 * 1024) for _ in range(8)]
        allocated.wait()
        allocated.wait()
    threads = [threading.Thread(target=allocate) for _ in range(30)]
    for t in threads:
        t.start()
    allocated.wait()
    n = arenas()
    allocated.wait()
    for t in threads:
        t.join()
    return {"arenas": n}

if sys.argv[1] == "uncapped":
    loaders.fewer_arenas = lambda: None
loaders._loader = work
job = loaders.Job(
    number=0, buckets=(), entries={}, total=0, folder="", batch=1, in_flight=1,
    training_wait=0,
)
reports = queue.Queue()
loaders.loader_process(job, configured={}, reports=reports, go=None, chunks=None)
print(reports.get()[2]["arenas"])
"""


@pytest.mark.skipif(platform.libc_ver()[0] != "glibc", reason="counts glibc's malloc arenas")
def test_a_loader_keeps_its_malloc_arenas_few_however_many_of_its_threads_allocate(
    tmp_path,
) -> None:
    def arenas(case: str) -> int:
        argv = [sys.executable, "-c", _ARENAS, case, str(tmp_path / f"{case}.xml")]
        done = run_inner(argv, cwd=ROOT)
        assert done.returncode == 0, done.stderr
        return int(done.stdout.split()[-1])

    # glibc gives each allocating thread an arena of its own, up to eight a core.
    assert arenas("capped") <= loaders.ARENAS < arenas("uncapped")


def _write(log: list[tuple[Any, ...]], kind: str, lost: Mapping[int, str]) -> Any:
    """A write that lands each document of its batch whole but those of `lost` in the
    ladder's org, which it reports with their cause, counting none it refused as landed, as
    `load.write_batch` does."""

    async def write(entry: Any, batch: Any, layout: Any) -> load.Loaded:
        assert layout == hosted.layouts(40)[entry.namespace]
        log.append((kind, entry.org, entry.namespace, [d.index for d in batch]))
        mine = {d.index: lost[d.index] for d in batch if entry.org == "o" and d.index in lost}
        unlanded = {doc_address(d.uri): mine[d.index] for d in batch if d.index in mine}
        landed = [d for d in batch if mine.get(d.index) != "refused"]
        return load.Loaded(
            documents=len(landed),
            chunks=sum(len(d.texts) for d in landed),
            refused=len(batch) - len(landed),
            unlanded=unlanded,
        )

    return write


async def test_a_loader_counts_what_landed_writes_again_what_may_not_have_then_the_rest(
    monkeypatch, tmp_path
) -> None:
    entries = _entries({FIXED: 2})
    neighbour = load.neighbour(1)
    # The load's first 12 documents are copied into the neighbour org.
    loaders.deal_indices(40, entries, tmp_path, 12)
    mine = ((FIXED, 0), (FIXED, 1), (load.NAMESPACES[1], 0))
    docs = {d.index: d for d in corpus.documents(SPEC, 0, 40)}
    dealt = {k: [i for i, _ in loaders.dealt_pairs(tmp_path, k)] for k in mine}
    first = dealt[mine[0]]
    fixed = [i for k in mine[:2] for i in dealt[k]]
    # An earlier run landed the first bucket's first two documents, the second not whole,
    # and sent its third.
    landed = len(docs[first[0]].texts) + len(docs[first[1]].texts)
    record = {"written": 2, "rows": landed, "sent": 3, "unlanded": {"refused": [first[1]]}}
    loaders.record_path(tmp_path, mine[0]).write_text(json.dumps(record))
    # The third, written again, drops a vector, and the writer refuses a document of the
    # second namespace.
    refused = dealt[mine[2]][1]
    lost = {first[2]: "vectors_dropped", refused: "refused"}
    share = sum(len(docs[i].texts) for i in fixed) // 2
    log: list[tuple[Any, ...]] = []
    trainer = SimpleNamespace(training=None)
    told: list[int] = []

    async def release(b: Any) -> None:
        log.append(("release",))

    async def at_mark(i: int, rows: int) -> None:
        log.append(("mark", i, rows))

    monkeypatch.setattr(load, "write_again", _write(log, "again", lost))
    monkeypatch.setattr(load, "write_batch", _write(log, "write", lost))
    monkeypatch.setattr(vector_training, "lowest_bucket", lambda entry, shard: 0)
    monkeypatch.setattr(cw, "held_bucket", lambda org, ns, b: trainer)
    monkeypatch.setattr(cw, "release", release)
    # What landed is counted off the loop, which renews the leases meanwhile.
    counted_in: set[int] = set()
    counted = loaders.Generated.counted

    def counted_off(self: Any, pairs: Any) -> Any:
        counted_in.add(threading.get_ident())
        yield from counted(self, pairs)

    monkeypatch.setattr(loaders.Generated, "counted", counted_off)
    job = _job(
        tmp_path,
        entries,
        mine,
        shares=(share,),
        neighbours={neighbour: _entries({FIXED: 2}, org=neighbour)},
        copy_below=12,
    )

    found = await loaders.load_buckets(job, at_mark, told.append)

    assert counted_in and threading.get_ident() not in counted_in
    everything = [i for k in mine for i in dealt[k]]
    # A document the writer refused, recorded by the earlier run or refused now, holds no
    # rows and is not counted as landed, as a load with no resume counts none; one with a
    # vector dropped is.
    live = [i for i in everything if i not in (first[1], refused)]
    rows = {
        ns: sum(len(docs[i].texts) for i in live if load.namespace_of(i) == ns) for ns, _ in mine
    }
    # The window sent and not known to land is written again, its copy too; the rest once
    # each, none of the documents that landed before.
    wrote = [entry for entry in log if entry[0] in ("again", "write")]
    again = [("again", "o", FIXED, [first[2]])]
    if first[2] < 12:
        again.append(("again", neighbour, FIXED, [first[2]]))
    assert wrote[: len(again)] == again
    writes = [i for kind, org, _, got in wrote if (kind, org) == ("write", "o") for i in got]
    assert sorted(writes) == sorted(set(everything) - set(first[:3]))
    copied = [i for _, org, _, got in wrote[len(again) :] if org == neighbour for i in got]
    assert sorted(copied) == sorted(i for i in set(everything) - set(first[:3]) if i < 12)
    # At its share, once its writes drained, it lets the trainer bucket go, then waits.
    marks = [entry for entry in log if entry[0] in ("release", "mark")]
    assert marks[0] == ("release",) and marks[1][:2] == ("mark", 0) and len(marks) == 2
    assert marks[1][2] >= share
    assert found["loaded"]["documents"] == len(live)
    assert found["loaded"]["written"] == len(everything) - 3 - 1
    assert found["loaded"]["chunks"] == sum(len(docs[i].texts) for i in live)
    assert found["rows"] == rows
    assert told[-1] == found["loaded"]["chunks"] and told == sorted(told)
    # Each neighbour counts a copy of every document below the mark, landed before or not.
    below = [i for i in everything if i < 12]
    assert found["mirrored"] == {neighbour: len(below)}
    assert found["copies"] == sum(len(docs[i].texts) for i in below)
    # Each bucket records the documents not landed whole, the earlier run's too.
    unlanded = [
        {"refused": [first[1]], "vectors_dropped": [first[2]]},
        {},
        {"refused": [refused]},
    ]
    for key, lost_there in zip(mine, unlanded, strict=True):
        n = len(dealt[key])
        chunks = sum(len(docs[i].texts) for i in dealt[key])
        assert loaders.read_record(tmp_path, key) == loaders.Record(n, chunks, n, lost_there)
    assert {c: sorted(indices) for c, indices in found["unlanded"].items()} == {
        "refused": sorted([first[1], refused]),
        "vectors_dropped": [first[2]],
    }
    # What the legs read of the load, as the one process's load counts it, the refused
    # documents too.
    counted = _run()
    counted.layouts = hosted.layouts(40)
    for i in everything:
        counted.count(load.namespace_of(i), i, docs[i].directory, len(docs[i].texts))
    assert found["group_rows"] == {ns: dict(g) for ns, g in counted.group_rows.items()}
    assert found["wide_rows"] == dict(counted.wide_rows)
    assert sorted(found["gets"]) == sorted(counted.gets)


async def test_a_capped_loader_takes_no_document_of_its_namespace_past_its_cap(
    monkeypatch, tmp_path
) -> None:
    entries = _entries()
    loaders.deal_indices(40, entries, tmp_path, 0)
    key = (load.NAMESPACES[1], 0)
    dealt = [i for i, _ in loaders.dealt_pairs(tmp_path, key)]
    docs = {i: corpus.document(SPEC, i) for i in dealt}
    log: list[tuple[Any, ...]] = []
    monkeypatch.setattr(load, "write_batch", _write(log, "write", {}))
    monkeypatch.setattr(vector_training, "lowest_bucket", lambda entry, shard: 0)
    monkeypatch.setattr(cw, "held_bucket", lambda org, ns, b: None)
    # Past the first document's rows: the second is sent, the rest left out.
    cap = len(docs[dealt[0]].texts) + 1
    job = _job(tmp_path, entries, [key], caps={key[0]: cap}, batch=1)

    found = await loaders.load_buckets(job, _no_mark, lambda n: None)

    assert [got for *_, got in log] == [[dealt[0]], [dealt[1]]]
    assert (found["loaded"]["documents"], found["loaded"]["left_out"]) == (2, len(dealt) - 2)
    rows = sum(len(docs[i].texts) for i in dealt[:2])
    assert loaders.read_record(tmp_path, key) == loaders.Record(2, rows, 2)

    # A resume counts the two and takes none past the cap.
    log.clear()
    found = await loaders.load_buckets(job, _no_mark, lambda n: None)

    assert log == []
    assert (found["loaded"]["documents"], found["loaded"]["written"]) == (2, 0)


def test_the_lags_p99_is_the_wake_a_hundredth_of_them_are_later_than() -> None:
    assert loaders.lag_p99_s({}) is None
    assert loaders.lag_p99_s({3: 99, 800: 1}) == 0.003
    assert loaders.lag_p99_s({3: 98, 800: 2}) == 0.8
    assert loaders.lag_p99_s({12: 1}) == 0.012


@pytest.mark.skipif(sys.platform != "linux", reason="reads the process's status under /proc")
async def test_a_loader_records_its_loops_lag_and_peak_rss_and_stops_past_the_bound(
    monkeypatch,
) -> None:
    monkeypatch.setattr(loaders, "LAG_TICK_S", 0.01)
    monkeypatch.setattr(settings, "pg_statement_timeout_ms", 400)  # a bound of 0.2 s

    async def work(block_s: float) -> dict[str, Any]:
        for _ in range(5):
            await asyncio.sleep(0.02)
        time.sleep(block_s)  # noqa: ASYNC251 — the loop held, as a batch build holds it
        await asyncio.sleep(0.05)
        return {"loaded": {}, "loader": {"in_flight": 2}}

    found = await loaders.watched(work(0.05))

    assert found["loader"]["in_flight"] == 2
    assert 0 <= found["loader"]["lag_p99_s"] < 0.2
    assert found["loader"]["peak_rss_mb"] > 10
    assert sum(found["lag_ms"].values()) > 5 and max(found["lag_ms"]) >= 30

    # Past half the Postgres timeout the loader stops, naming the lag, its work cancelled.
    cancelled = asyncio.Event()

    async def held() -> dict[str, Any]:
        try:
            await work(0.3)
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {}

    with pytest.raises(loaders.LoopLagged, match=r"lagged 0\.\d s, past half the Postgres"):
        await loaders.watched(held())
    assert cancelled.is_set()


def _spawned_peak_rss_mb() -> int:
    async def work() -> dict[str, Any]:
        return {"loaded": {}, "loader": {}}

    found: dict[str, Any] = asyncio.run(loaders.watched(work()))
    return int(found["loader"]["peak_rss_mb"])


@pytest.mark.skipif(sys.platform != "linux", reason="reads the process's status under /proc")
def test_a_spawned_loaders_peak_rss_is_its_own_not_that_of_the_process_that_started_it() -> None:
    # A spawned process starts by vfork and exec, which carries the high-water mark of the
    # process that started it into its `ru_maxrss`. Here that mark is 400 MB past what the
    # starter holds now.
    held = b"x" * (400 << 20)
    del held
    starter = loaders.high_water_mb()
    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
        loader = pool.submit(_spawned_peak_rss_mb).result(timeout=120)

    assert 0 < loader < starter


def test_the_loaders_figures_add_up_as_the_legs_read_them(monkeypatch) -> None:
    monkeypatch.setattr(hosted, "DEAL_SAMPLE", 1)
    run = _run()
    one = _found(
        loaded={"documents": 3, "chunks": 9, "refused": 0, "vectors_dropped": 1, "left_out": 2},
        rows={FIXED: 6, "x": 3},
        group_rows={FIXED: {0: 4}},
        wide_rows={FIXED: 2},
        directories={5: {"a": 1}},
        gets=[7, 1],
        ended=[(9, "a")],
        mirrored={"n1": 2},
        copies=4,
        unlanded={"refused": [40, 7]},
    )
    two = _found(
        loaded={"documents": 2, "chunks": 4, "refused": 1, "vectors_dropped": 0, "left_out": 1},
        rows={FIXED: 4},
        group_rows={FIXED: {0: 1, 1: 3}},
        directories={2: {"b": 2}},
        gets=[0],
        ended=[(3, None)],
        mirrored={"n1": 1, "n2": 1},
        copies=2,
        unlanded={"refused": [12], "vectors_dropped": [3]},
    )
    one["loaded"] |= {"written": 2, "cpu_s": 1.0}
    two["loaded"] |= {"written": 2, "cpu_s": 0.5}
    one["loader"] = {
        "in_flight": 3,
        "longest_block_s": 0.5,
        "lag_p99_s": 0.2,
        "peak_rss_mb": 900,
    }
    two["loader"] = {
        "in_flight": 2,
        "longest_block_s": 0.7,
        "lag_p99_s": 0.9,
        "peak_rss_mb": 700,
    }
    # 99 wakes at most 10 ms late and one 900 ms late: one in a hundred is past the p99.
    one["lag_ms"], two["lag_ms"] = {10: 60, 900: 1}, {10: 39}

    loaded = loaders.tallied(run, [one, two], 12.5)

    assert loaded == {
        "documents": 5,
        "chunks": 13,
        "refused": 1,
        "vectors_dropped": 1,
        "left_out": 3,
        "seconds": 12.5,
        "loaders": 2,
        "cpu_s_a_document": 0.375,
        "in_flight": 2,
        "lag_p99_s": 0.01,
        "lag_bound_s": settings.pg_statement_timeout_ms / 2000,
        "peak_rss_mb": 900,
        "by_loader": [one["loader"], two["loader"]],
        "unlanded": {"refused": [7, 12, 40], "vectors_dropped": [3]},
    }
    assert run.rows == Counter({FIXED: 10, "x": 3}) and run.chunks == 13
    assert run.group_rows[FIXED] == Counter({0: 5, 1: 3})
    assert run.wide_rows == Counter({FIXED: 2})
    assert (run.gets, run.ended) == ([0, 1, 7], [(3, None), (9, "a")])
    assert (run.mirrored, run.copies) == (Counter(n1=3, n2=1), 6)
    # The lowest-numbered groups of them all, as one process's load keeps them.
    assert dict(run.directories) == {2: Counter(b=2)} and run.sampled == [-2]


def test_the_landed_row_counts_the_documents_the_load_sent_its_writers() -> None:
    # The caps left 180 of the 1,000 dealt out, as only H2's do: the writers never saw them.
    deal = {"corpus": "real", "sizes": [["a", 0, 600], ["b", 0, 400]]}
    loaded = {"left_out": 180, "unlanded": {"refused": [3], "vectors_dropped": [5, 9]}}
    assert loaders.documents_sent(deal, loaded) == 820
    row = {"corpus": "real", "documents": 820, "refused": 1, "vectors_dropped": 2}
    assert loaders.landed_row(deal, loaded) == row


# --- the load -----------------------------------------------------------------------------
def _deal_args(tmp_path: Any, **more: Any) -> SimpleNamespace:
    rig = _file(tmp_path, "rig.json", {"spec": asdict(SPEC), "generator_check": []})
    found = {
        "rung": "H1",
        "leg": None,
        "corpus": "generator",
        "rig": rig,
        "texts": None,
        "documents": 40,
        "queries": 3,
        "seed": 0,
        "neighbour_documents": 0,
        "writer": "w:1",
        "search": "s:1",
        "database": "db",
        "out": str(tmp_path / "h1.json"),
        "deal_dir": None,
        "resume": False,
        "loaders": 4,
        "batch": 4,
        "in_flight": 2,
        "training_wait": 60.0,
        "embed_concurrency": 1,
    }
    return SimpleNamespace(**{**found, **more})


def _legs_read(run: hosted.Run) -> tuple[Any, ...]:
    return (
        run.rows,
        run.chunks,
        dict(run.group_rows),
        run.wide_rows,
        dict(run.directories),
        run.gets,
        run.ended,
        run.mirrored,
        run.copies,
    )


async def test_the_load_deals_its_buckets_over_the_loaders_and_a_resume_keeps_the_deal(
    monkeypatch, tmp_path, capsys
) -> None:
    run = _run()
    run.entries = _entries()
    run.args = _deal_args(tmp_path)
    saved: list[dict[str, Any]] = []
    run.save = lambda r: saved.append(json.loads(json.dumps(r)))
    changed: list[str] = []
    started: list[tuple[list[loaders.Job], list[int]]] = []

    async def change_buckets(org: str, namespace: str, count: int) -> Any:
        changed.append(namespace)
        return SimpleNamespace(**{**vars(run.entries[namespace]), "writer_buckets": count})

    async def in_processes(run_: Any, jobs: Any, marks: Any, at_mark: Any) -> Any:
        started.append((list(jobs), list(marks)))
        return [
            _found(
                rows={FIXED: 5},
                group_rows={FIXED: {job.number: 5}},
                directories={job.number: {"d": 1}},
                gets=[job.number],
                ended=[(job.number, "d")],
                unlanded={"refused": [40 - job.number]},
            )
            for job in jobs
        ]

    monkeypatch.setattr(cw, "change_buckets", change_buckets)
    monkeypatch.setattr(loaders, "in_processes", in_processes)

    before = time.time()
    loaded = await loaders.load_over_processes(run, 40, [5, 50], _no_mark)

    # The first namespace's 12 documents over 6 buckets, each other's 4 over 2: 20 buckets
    # of about 2 documents, 5 a loader.
    counts = loaders.bucket_counts(hosted.dealt(40), 4)
    assert counts == {ns: 6 if ns == FIXED else 2 for ns in load.NAMESPACES}
    assert sorted(changed) == sorted(load.NAMESPACES)
    assert run.entries[FIXED].writer_buckets == 6
    folder = tmp_path / "h1.deal"
    sizes = loaders.deal_indices(40, run.entries, tmp_path, 0).sizes
    dealt = [[ns, b, n] for (ns, b), n in sorted(sizes.items())]
    dealt_at = saved[-1]["deal"].pop("started")
    assert saved[-1]["deal"] == {
        **loaders.deal_record(run.args),
        "copy_below": 0,
        "buckets": counts,
        "written": dict(hosted.dealt(40)),
        "sizes": dealt,
    }
    assert saved[-1]["deal"]["spec"] == asdict(SPEC)
    saved[-1]["deal"]["started"] = dealt_at
    # The load's window runs from its deal to its end, saved whole beside the deal.
    assert before <= dealt_at == loaded["window"][0] <= loaded["window"][1] <= time.time()
    assert json.loads((folder / loaders.LOADED).read_text())["loaded"] == loaded
    assert not list(folder.glob("*.part"))
    [(jobs, marks)] = started
    assert folder.is_dir() and marks == [5, 50]
    assert [job.number for job in jobs] == [0, 1, 2, 3]
    assert sorted(k for job in jobs for k in job.buckets) == sorted(sizes)
    for job in jobs:
        mine = sum(sizes[k] for k in job.buckets if k[0] == FIXED)
        assert job.shares == loaders.shares([5, 50], mine, 12)
        assert job.entries[FIXED].writer_buckets == 6 and job.caps == {}
        assert (job.folder, job.spec, job.total, job.batch) == (str(folder), SPEC, 40, 4)
    assert (loaded["loaders"], loaded["documents"]) == (4, 4)
    assert loaded["unlanded"] == {"refused": [37, 38, 39, 40], "vectors_dropped": []}
    landed = [{"corpus": "generator", "documents": 40, "refused": 4, "vectors_dropped": 0}]
    assert run.results["landed"] == landed
    legs_read = _legs_read(run)

    # A resume after the load ended reads its figures back, with no loader started and no
    # bucket's live documents read.
    async def live_heads(entry: Any, bucket: int) -> int:
        return live.get((entry.namespace, bucket), 0)

    live: dict[loaders.BucketKey, int] = {}
    monkeypatch.setattr(load, "live_heads", live_heads)
    resumed = _run()
    resumed.entries, resumed.args = run.entries, run.args
    resumed.args.resume = True
    resumed.results = saved[-1]
    saved.clear()
    started.clear()
    capsys.readouterr()

    assert await loaders.load_over_processes(resumed, 40, [5, 50], _no_mark) == loaded
    assert started == [] and _legs_read(resumed) == legs_read
    assert resumed.results["landed"] == landed
    assert "the load ended before the resume" in capsys.readouterr().err

    # The run stopped before the loaders were done, its first bucket's rows past the first
    # mark: a resume keeps the deal and the buckets' loaders, and runs each mark it is
    # given, the first as the loaders go on (the run leaves out a mark whose every point it
    # saved: `hosted.marks_left`).
    (folder / loaders.LOADED).unlink()
    first = (FIXED, 0)
    loaders.record_path(folder, first).write_text(json.dumps({"written": 3, "rows": 7, "sent": 4}))
    live[first] = 3

    again_loaded = await loaders.load_over_processes(resumed, 40, [5, 50], _no_mark)

    [(again, marks)] = started
    assert marks == [5, 50] and [j.buckets for j in again] == [j.buckets for j in jobs]
    assert [j.shares for j in again] == [j.shares for j in jobs]
    assert saved == [] and sorted(changed) == sorted(load.NAMESPACES)
    # Its window still starts at the deal: the cost leg reads the writer's CPU from there.
    assert again_loaded["window"][0] == dealt_at

    # A bucket with more live documents than its record sent refuses, before any loader.
    (folder / loaders.LOADED).unlink()
    live[first] = 5
    started.clear()
    with pytest.raises(RuntimeError, match=f"bucket 0 of {FIXED} holds 5 live documents"):
        await loaders.load_over_processes(resumed, 40, [5, 50], _no_mark)
    fixed = SimpleNamespace(**{**vars(resumed.entries[FIXED]), "writer_buckets": 3})
    resumed.entries = {**resumed.entries, FIXED: fixed}
    with pytest.raises(RuntimeError, match=f"{FIXED} changed writer buckets since"):
        await loaders.load_over_processes(resumed, 40, [5, 50], _no_mark)
    assert started == []


async def test_a_deal_that_fails_removes_its_files_so_a_retry_is_not_refused(
    monkeypatch, tmp_path
) -> None:
    rows = [{"text": f"t{i}", "path": f"repo/f{i}.md"} for i in range(30)]
    texts = _texts(tmp_path, *rows, {"text": "no path"})
    run = _run()
    run.entries = _entries()
    run.args = _deal_args(tmp_path, corpus="real", texts=texts, documents=31)
    run.source = hosted.Source(fits.SELF_HOSTED, [])

    async def change_buckets(org: str, namespace: str, count: int) -> Any:
        return SimpleNamespace(**{**vars(run.entries[namespace]), "writer_buckets": count})

    monkeypatch.setattr(cw, "change_buckets", change_buckets)

    # The deal reads each line the load writes before any write, and stops at one it cannot.
    with pytest.raises(ValueError, match="line 31: a document names its path"):
        await loaders.load_over_processes(run, 31, [], _no_mark)

    assert "deal" not in run.results
    assert not any((tmp_path / "h1.deal").iterdir())
    assert loaders.deal_refusal(run.args) is None


async def test_at_h2_each_neighbour_takes_the_loads_bucket_counts_and_each_loader_its_caps(
    monkeypatch, tmp_path
) -> None:
    run = _run()
    neighbour = load.neighbour(1)
    run.entries, run.neighbours = _entries(), {neighbour: _entries(org=neighbour)}
    run.args = _deal_args(tmp_path, rung="H2", neighbour_documents=6)
    changed: list[tuple[str, str, int]] = []
    started: list[loaders.Job] = []

    async def change_buckets(org: str, namespace: str, count: int) -> Any:
        changed.append((org, namespace, count))
        entries = run.neighbours[org] if org == neighbour else run.entries
        return SimpleNamespace(**{**vars(entries[namespace]), "writer_buckets": count})

    async def in_processes(run_: Any, jobs: Any, marks: Any, at_mark: Any) -> Any:
        started.extend(jobs)
        return [_found() for _ in jobs]

    monkeypatch.setattr(cw, "change_buckets", change_buckets)
    monkeypatch.setattr(loaders, "in_processes", in_processes)

    await loaders.load_over_processes(run, 40, [], _no_mark)

    counts = loaders.bucket_counts(hosted.dealt(40), 4)
    assert changed == [(org, ns, counts[ns]) for org in ("o", neighbour) for ns in load.NAMESPACES]
    assert {ns: e.writer_buckets for ns, e in run.neighbours[neighbour].items()} == counts
    deal = run.results["deal"]
    assert (deal["copy_below"], deal["neighbour_documents"]) == (6, 6)
    sizes = {(ns, b): n for ns, b, n in deal["sizes"]}
    for job in started:
        assert job.copy_below == 6
        assert job.neighbours[neighbour][FIXED].writer_buckets == counts[FIXED]
        assert job.caps == loaders.caps("H2", sizes, job.buckets)
    # Together each namespace's caps reach a full shard's rows.
    for ns in load.NAMESPACES:
        assert sum(job.caps.get(ns, 0) for job in started) >= gates.FULL_SHARD_ROWS


def test_a_run_resumes_only_a_dealt_load_of_the_same_stack_and_corpus(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in hosted.CLOUD_KEY:
        monkeypatch.setenv(name, f"{name.lower()}-value")
    monkeypatch.setattr(pg, "enabled", lambda: True)
    model = _file(tmp_path, "model.json", {"narrowest_draws": 40})
    texts = _texts(tmp_path, {"text": "a b", "path": "repo/a.md"})
    ready = [*READY, "--model", model, "--writer", "w:1", "--search", "s:1"]
    assert "--loaders" in hosted.refusal(_args(*ready, "--texts", texts, "--loaders", "0"))
    # A fresh run deals into a folder that holds no earlier run's files.
    (tmp_path / "h.deal").mkdir()
    assert hosted.refusal(_args(*ready, "--texts", texts)) is None
    (tmp_path / "h.deal" / "fixed-0.json").write_text("{}")
    assert hosted.refusal(_args(*ready, "--texts", texts)) == (
        "h.deal holds an earlier run's files: remove it or name another --deal-dir"
    )
    other = str(tmp_path / "other")
    assert hosted.refusal(_args(*ready, "--texts", texts, "--deal-dir", other)) is None

    # A resumed run needs the deal of the run it resumes, of the same stack and corpus.
    resume = [*ready, "--resume"]
    assert hosted.refusal(_args(*resume, "--texts", texts)) == (
        "h.json holds no dealt load to resume"
    )
    # Results that hold no JSON object name the file, which `run` refuses with exit 2.
    (tmp_path / "h.json").write_text("[]")
    with pytest.raises(ValueError, match="^h.json: not a JSON object$"):
        hosted.refusal(_args(*resume, "--texts", texts))
    args = _args(*resume, "--texts", texts)
    size = Path(texts).stat().st_size
    dealt = {"texts_sha256": loaders.prefix_digest(Path(texts), size), "texts_bytes": size}
    (tmp_path / "h.json").write_text(json.dumps({"deal": {**loaders.deal_record(args), **dealt}}))
    assert hosted.refusal(args) is None
    # Lines past those the deal read may be added; a byte it read may not change.
    with Path(texts).open("a") as f:
        f.write(json.dumps({"text": "c d", "path": "repo/c.md"}) + "\n")
    assert hosted.refusal(args) is None
    edited = _texts(tmp_path, {"text": "a c", "path": "repo/a.md"}, name="edited.jsonl")
    assert hosted.refusal(_args(*resume, "--texts", edited)) == (
        "h.json holds a load of another texts_sha256"
    )
    assert hosted.refusal(_args(*resume, "--texts", texts, "--seed", "9")) == (
        "h.json holds a load of another seed"
    )
    h2 = _args(*resume, "--texts", texts, "--leg", "org", rung="H2")
    assert hosted.refusal(h2) == "h.json holds a load of another rung, documents"
    assert hosted.refusal(_args(*resume, "--texts", texts, "--deal-dir", other)) == (
        f"the load resumes from its deal in {other}: --deal-dir"
    )
    # An erasure leg whose masking pass started and saved no section cannot run again on the
    # versions it ended; the run's other legs can.
    deal = json.loads((tmp_path / "h.json").read_text())["deal"]
    masked = {"deal": deal, hosted.ERASURE_ENDS: {"superseded": [], "deleted": [], "masked": True}}
    (tmp_path / "h.json").write_text(json.dumps(masked))
    assert hosted.refusal(args) == (
        "h.json's erasure leg ran its masking pass and saved no section: it needs a fresh"
        " load, or leave it out with --leg"
    )
    assert hosted.refusal(_args(*resume, "--texts", texts, "--leg", "growth")) is None
    (tmp_path / "h.json").write_text(json.dumps({**masked, "erasure_passes": {}}))
    assert hosted.refusal(args) is None
    unmasked = {**masked[hosted.ERASURE_ENDS], "masked": False}
    (tmp_path / "h.json").write_text(json.dumps({**masked, hosted.ERASURE_ENDS: unmasked}))
    assert hosted.refusal(args) is None

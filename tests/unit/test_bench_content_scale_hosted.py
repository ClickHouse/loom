"""bench/content_scale_hosted.py: a hosted rung refused without what its spend, its
services' drop, its corpus and its filtered draws need, and a resumed one without the deal
of the run it resumes; the corpus loaded in flight, a batch's namespaces at once and the
next batch embedded while the writes run, with no `--in-flight` the first batch alone and
its CPU on the loop setting the writes in flight, each namespace's chunks embedded as text
stored in it, drained at each checkpoint and the namespace-wide rows counted apart, a mark
the load never reached left out for the run to name; either rung's load over the loader
processes (`content_scale_loaders`, whose own test file covers them); each slice a leg reads
trained on its rows once the checks the load left have ended, no other slice with it, and
the whole corpus's point; each namespace's documents and groups as the deal gives them; the
real corpus's held-out queries; each growth point with the generator's spec beside it; the
filtered draws over one ranking and one probe order a layout; each statement's round as the
query log names its tables, and its failure; the hedges; the latency figures the gate lines
read with the timed passes unhedged and uncut, their partial answers and failed statements
counted, on a search client with no slot gate; the GET rate at the I/O pool's width; the
burst's partial answers, from no answer times; and the services stopped then deleted last
named first, each gone before the next, a refused delete tried again, on the way out whether
the run ended or failed, or kept and dropped later, all or one, their hours at their prices
with no hour in two entries, only by the ids the run recorded and the first recorded last,
and a service the drop on the way out left standing kept; the spend read against the cap
before and while the run works, a run refused without a cap or with its services priced past
its price, and stopped at its cap with its services dropped, kept or not. A resumed run
keeps the results, points and kept hours of the run it resumes, adds the hours of one killed
before it logged its spend, skips a writing leg whose section that run saved, measures each
mark whose measure that run did not save, its org points kept, and ends only the saved
erasure versions still live. At H2: a shard a namespace, none loaded past a loader's cap,
the neighbour orgs' copies of the documents below the load's copy mark, the whole-org
searches at each checkpoint, the searches at the peak's rate and the victim beside its
neighbours, each query drawn from every held-out one and each neighbour's from a share of
its own, each giving the section its gate line reads. The directory namespace's documents
dealt by directory, a generated one's topic and a real one's path's parent, the documents of
the lowest-numbered groups to take one counted by directory for the deal's figures in any
file order, and a real corpus refused, after every other refusal, at a line that is not
UTF-8 or not a JSON object, or a document that names no path, its blank lines skipped. A
filtered share that no grant reaches is recorded while the leg goes on, and each share is
saved as it is measured. The exhaustive leg runs at H1 alone and the cost leg at H2 alone:
the sweep at its marks on the load, both paths timed against the recall check's exact top,
and the cost leg's components priced at the model's rates, each hedge known by its query id
and a figure it could not read left out; each section judged as its gate reads it. H1's own
legs, at H1 alone: the documents the load keeps for them, the hourly masking run and the
daily posting step timed apart, each vector timed from its write until its chunks are read,
a drain's failed pass counted and the next one run, a drain gone ending the leg, a write to
a killed holder's bucket refused then taken on retry past its lease's take, a call's
statements counted over each service once and gets only of documents that landed, a cached
key dropped on a replica that holds it, the masking run starting from the erasure leg's
start, only the supersedes that landed counted, each child process exiting with the run's,
and the legs in order on a settled queue. Fakes stand in for the services: no server and no
spend."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import math
import multiprocessing
import os
import re
import signal
import sys
import threading
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Collection, Iterator
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
import pytest

from bench import content_scale as cli
from bench import content_scale_cloud as cloud
from bench import content_scale_corpus as corpus
from bench import content_scale_fit as fits
from bench import content_scale_gates as gates
from bench import content_scale_hosted as hosted
from bench import content_scale_lexical
from bench import content_scale_load as load
from bench import content_scale_loaders as loaders
from bench import content_scale_slices as slices
from bench.content_scale_run import ChainTimed
from server.core import ch, ch_params, content_directory, pg
from server.core.read_envelope import LegCoverage
from server.embedding import content as content_embedding
from server.erasure.app import content_compaction, content_masking
from server.erasure.store import content_passes
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import (
    content_bm25,
    content_search,
    embed_drain,
    vector_leg,
    vector_training,
    writer_client,
)
from server.knowledge.app import content_writer as cw
from server.knowledge.domain import vector_lists
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.vector_lists import Candidate, Generation, Rescored, SliceStats
from server.knowledge.store import vector_codes
from server.llm import embedding_route
from server.settings import settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from tests.unit._content_scale import generator_batches
from tests.unit.embedder_tokens import TokenEmbedder, unit_vector
from tests.unit.test_bench_content_scale_gates import passing_model

SPEC = corpus.Spec(seed=4, dims=8, topics=8, words=6)
SERVICES = ["--cloud-org", "org-1", "--service", "svc-w=5", "--service", "svc-s=4"]
READY = [*SERVICES, "--hourly-usd", "9", "--spend-cap-usd", "5000"]
# What a run of READY records it runs on until its spend is logged.
RUNNING = {"cloud_org": "org-1", "services": {"svc-w": 5.0, "svc-s": 4.0}, "hourly_usd": 9.0}


def _args(*extra: str, rung: str = "H1") -> Any:
    return cli.parser().parse_args(["run", "--rung", rung, "--out", "h.json", *extra])


@pytest.fixture
def cloud_key(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in hosted.CLOUD_KEY:
        monkeypatch.setenv(name, f"{name.lower()}-value")
    monkeypatch.setattr(pg, "enabled", lambda: True)


FEED = generator_batches(SPEC, 40, 8)


def _run(**args: Any) -> hosted.Run:
    queries = corpus.queries(SPEC, 3)
    source = hosted.generator_source(SPEC, 3)
    assert [q.index for q in source.queries] == [q.index for q in queries]
    defaults = {
        "rung": "H1",
        "latency_queries": 3,
        "burst_seconds": 0.1,
        "burst_concurrency": 3,
        "in_flight": 2,
        "batch": 8,
        "training_wait": 60.0,
        "neighbour_documents": 0,
    }
    namespace = SimpleNamespace(**{**defaults, **args})
    entries: Any = {
        ns: SimpleNamespace(
            ns_id=i, org_id=1, org="o", namespace=ns, models=("m",), shard_ids=lambda: (1,)
        )
        for i, ns in enumerate(load.NAMESPACES)
    }
    model = gates.Model(narrowest_draws=2)
    return hosted.Run(
        namespace, entries, hosted.layouts(40), source, model, io_pool=4, exhaustive_rows=777
    )


@pytest.fixture
def answer_times() -> Iterator[None]:
    """This process's answer times, which are process-wide, forgotten before the test and
    after it, whatever its end."""
    content_search.reset()
    yield
    content_search.reset()


def _answer(ms: float, complete: bool = True, shards: int = 1, answered: int = 1) -> Any:
    return hosted.Answered(ms, None if complete else "deadline", shards, answered)


# --- refusal ------------------------------------------------------------------------------
def _file(tmp_path: Any, name: str, content: dict[str, Any]) -> str:
    path = tmp_path / name
    path.write_text(json.dumps(content))
    return str(path)


def _texts(tmp_path: Any, *rows: dict[str, str], name: str = "c.jsonl") -> str:
    """A real corpus's JSONL file of `rows`."""
    path = tmp_path / name
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return str(path)


@pytest.mark.usefixtures("cloud_key")
def test_a_run_is_refused_until_its_drop_its_price_its_corpus_and_its_model_are_named(
    tmp_path, monkeypatch
) -> None:
    model = _file(tmp_path, "model.json", {"narrowest_draws": 40})
    ready = [*READY, "--texts", _texts(tmp_path, {"text": "a b", "path": "repo/a.md"})]
    assert hosted.refusal(_args(*ready)) == (
        "the filtered leg draws rung L's count at f = 0.001 from the model file: --model"
    )
    no_draws = _file(tmp_path, "empty.json", {})
    assert "--model" in hosted.refusal(_args(*ready, "--model", no_draws))
    assert hosted.refusal(_args(*ready, "--model", model)) is None
    assert hosted.refusal(_args(*ready, "--leg", "growth", "--leg", "latency")) is None
    # Either rung resumes, from the deal of the run it resumes.
    resume = [*ready, "--model", model, "--resume"]
    for rung, leg in (("H1", "growth"), ("H2", "org")):
        assert hosted.refusal(_args(*resume, "--leg", leg, rung=rung)) == (
            "the load resumes from its deal in h.deal: --deal-dir"
        )
    assert "--texts" in hosted.refusal(_args(*READY, "--model", model))

    generator = [*READY, "--corpus", "generator", "--model", model]
    grown = [*generator, "--leg", "growth"]
    assert "--rig" in hosted.refusal(_args(*grown))
    spec = asdict(corpus.Spec(seed=3))
    checked = [{"name": "rows for recall 0.95", "verdict": "pass", "detail": ""}]
    rig = _file(tmp_path, "rig.json", {"spec": spec, "generator_check": checked})
    assert hosted.refusal(_args(*grown, "--rig", rig)) is None
    # The generator is load: one whose check failed or never ran is not refused.
    failed = [{**checked[0], "verdict": "fail"}]
    for checks in ([], failed):
        unchecked = _file(tmp_path, "unchecked.json", {"spec": spec, "generator_check": checks})
        assert hosted.refusal(_args(*grown, "--rig", unchecked)) is None
    # A rig output that names no spec raises, naming the file, which `run` refuses on.
    no_spec = _file(tmp_path, "no_spec.json", {"generator_check": checked})
    why = f"^{re.escape(no_spec)} names no generator spec: --rig takes the rig's output$"
    with pytest.raises(ValueError, match=why):
        hosted.refusal(_args(*grown, "--rig", no_spec))
    # It runs the growth leg alone, whatever its check: no gate keeps a generator's filtered
    # or latency cells apart from the real corpus's.
    for extra in ([], ["--leg", "filtered"], ["--leg", "latency"]):
        argv = [*generator, *extra, "--rig", rig]
        assert hosted.refusal(_args(*argv)) == (
            "the generator is load: at H1 it runs the growth leg alone (--leg growth)"
        )

    assert "--hourly-usd" in hosted.refusal(_args(*SERVICES, "--texts", "c.jsonl"))
    # The corpus is not read before the run: its deal reads each line the load writes before
    # it writes one (`content_scale_loaders.deal_texts`). A file that is not there is
    # refused.
    pathless = _texts(tmp_path, {"text": ""}, {"text": "a b"}, name="pathless.jsonl")
    assert hosted.refusal(_args(*READY, "--texts", pathless, "--model", model)) is None
    missing = str(tmp_path / "missing.jsonl")
    assert hosted.refusal(_args(*READY, "--texts", missing, "--model", model)) == (
        "a real corpus is read from a file: --texts"
    )
    assert "--cloud-org and --service" in hosted.refusal(_args("--hourly-usd", "9"))
    monkeypatch.delenv(hosted.CLOUD_KEY[1])
    assert hosted.CLOUD_KEY[1] in hosted.refusal(_args(*ready))
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert "LOOM_PG_DSN" in hosted.refusal(_args(*ready))


def test_a_corpus_skips_blank_lines_and_names_the_line_it_cannot_read(tmp_path) -> None:
    path = tmp_path / "c.jsonl"
    named = json.dumps({"text": "a b", "path": "repo/a.md"})
    path.write_text(f"{named}\n\n{named}\n  \n")
    # Each document keeps its line's index, the blank lines between them counted.
    assert list(hosted.texts(path)) == [(0, "a b", "repo"), (2, "a b", "repo")]
    # A UTF-8 text and path decode to their characters, past a byte order mark.
    accented = '{"text": "caf\u00e9", "path": "d\u00e9j\u00e0/a.md"}\n'.encode()
    for data in (accented, b"\xef\xbb\xbf" + accented):
        path.write_bytes(data)
        assert list(hosted.texts(path)) == [(0, "caf\u00e9", "d\u00e9j\u00e0")]
    # Bad JSON, bytes that do not decode, and an escaped lone surrogate in a text or a path
    # are each named by file and line.
    for bad, why in (
        (b'{"text": "a b" "path": "a.md"}', "not a JSON object"),
        (b'["a b"]', "not a JSON object"),
        (b'{"text": "caf\xe9", "path": "a.md"}', "not UTF-8"),
        # the bytes a surrogate would take in UTF-8, which json.loads of bytes lets through
        (b'{"text": "a\xed\xa0\x80b", "path": "d/a.md"}', "not UTF-8"),
        (b'{"text": "c\\ud800d", "path": "d/a.md"}', "a lone surrogate, not UTF-8"),
        (b'{"text": "a b", "path": "d\\udc00/a.md"}', "a lone surrogate, not UTF-8"),
    ):
        path.write_bytes(named.encode() + b"\n\n" + bad + b"\n")
        with pytest.raises(ValueError, match=rf"^.*c\.jsonl, line 3: {why}$"):
            list(hosted.texts(path))


def test_every_leg_runs_unless_some_are_named() -> None:
    assert hosted.legs(_args()) == gates.LEGS["H1"]
    assert hosted.legs(_args(rung="H2")) == gates.LEGS["H2"]
    assert hosted.legs(_args("--leg", "latency")) == ("latency",)


@pytest.mark.usefixtures("cloud_key")
def test_h2_is_refused_on_the_generator_without_the_peaks_rate_and_for_h1s_legs(
    tmp_path,
) -> None:
    rates = dict.fromkeys(gates.COST_RATES, 1.0)
    model = _file(
        tmp_path, "model.json", {"narrowest_draws": 40, "peak_rate": 90.0, "cost_rates": rates}
    )
    texts = _texts(tmp_path, {"text": "a b", "path": "a.md"})
    ready = [*READY, "--texts", texts, "--model", model, "--labelled", _labelled_set(tmp_path)]

    assert hosted.refusal(_args(*ready, "--peak-rate", "90", rung="H2")) is None
    assert hosted.refusal(_args(*ready, "--peak-rate", "120", rung="H2")) is None
    peak = "rung H2's latency leg runs at the model's 3x peak: --peak-rate 90"
    assert hosted.refusal(_args(*ready, rung="H2")) == peak
    # below the model's peak, its gate line could only fail once the load is done
    assert hosted.refusal(_args(*ready, "--peak-rate", "80", rung="H2")) == peak
    no_peak = _file(tmp_path, "no_peak.json", {"narrowest_draws": 40, "cost_rates": rates})
    no_line = [*READY, "--texts", texts, "--model", no_peak, "--peak-rate", "90"]
    assert "--model with peak_rate" in hosted.refusal(_args(*no_line, rung="H2"))
    few = [*ready, "--peak-rate", "90", "--queries", "7"]
    assert hosted.refusal(_args(*few, rung="H2")) == (
        "each neighbour searches a share of the queries: --queries 8 or more"
    )
    assert hosted.refusal(_args(*ready, "--leg", "org", rung="H2")) is None
    assert hosted.refusal(_args(*ready, "--leg", "org", "--queries", "2", rung="H2")) is None
    generator = [*ready, "--corpus", "generator", "--rig", "rig.json", "--peak-rate", "90"]
    assert hosted.refusal(_args(*generator, rung="H2")) == (
        "rung H2 runs on real vectors: --corpus real"
    )
    assert hosted.refusal(_args(*ready, "--leg", "org")) == "rung H1 has no org leg"


# --- the corpus ---------------------------------------------------------------------------
def _sources(rows: list[list[tuple[int, int]]]) -> tuple[hosted.Batches, list[str]]:
    """Batches of documents (index, chunks) whose documents are drawn when awaited, and the
    log of each draw's start and end."""
    log: list[str] = []

    def batch(n: int, part: list[tuple[int, int]]) -> hosted.Batch:
        chunks = [(i, [f"d{i} c{c}" for c in range(k)]) for i, k in part]

        async def documents() -> list[corpus.Document]:
            log.append(f"draw {n}")
            await asyncio.sleep(0)
            log.append(f"drawn {n}")
            vectors = np.zeros((1, 2), dtype=np.float32)
            return [corpus.Document(i, -1, vectors, tuple(c)) for i, c in chunks]

        return hosted.Batch(chunks, documents)

    async def batches(wanted: hosted.Wanted) -> Any:
        for n, part in enumerate(rows):
            log.append(f"batch {n}")
            yield batch(n, [(i, k) for i, k in part if wanted(i)])

    return batches, log


def _feed(*found: hosted.Batch) -> hosted.Batches:
    async def batches(wanted: hosted.Wanted) -> Any:
        for batch in found:
            yield batch

    return batches


async def test_the_load_writes_in_flight_and_drains_at_each_checkpoint(monkeypatch) -> None:
    # Documents 0, 1 and 2 of each ten go to the first namespace (`load.DEAL`).
    run = _run(in_flight=2)
    batches, log = _sources(
        [[(0, 3), (3, 1)], [(1, 3), (4, 1)], [(2, 3), (5, 1)], [(10, 3), (16, 1)], [(11, 3)]]
    )
    running: list[str] = []
    most = [0]

    async def write_batch(entry, docs, layout):
        running.append(entry.namespace)
        most[0] = max(most[0], len(running))
        log.append(f"write {entry.namespace} {[d.index for d in docs]}")
        await asyncio.sleep(0)
        running.remove(entry.namespace)
        return load.Loaded(documents=len(docs), chunks=sum(len(d.texts) for d in docs))

    async def at_mark(n: int) -> None:
        assert not running  # the writes in flight drained
        log.append(f"mark {n} at {run.rows[hosted.FIXED]}")

    monkeypatch.setattr(load, "write_batch", write_batch)

    loaded = await hosted.load_corpus(run, batches, (12, 100), at_mark)

    assert loaded["documents"] == 9 and loaded["chunks"] == 19
    assert run.rows[hosted.FIXED] == 15 and run.rows[load.namespace_of(3)] == 1
    # The first two batches alone, each written before the next is drawn; then two batches,
    # each over its two namespaces at once, the second drawn while the first writes. The
    # fourth takes the rows sent past 12, so no batch follows before the mark.
    assert log.index("batch 1") > log.index(f"write {hosted.FIXED} [0]")
    assert log.index("batch 2") > log.index(f"write {hosted.FIXED} [1]")
    assert most[0] == 4
    mark = log.index("mark 12 at 12")
    assert log[:mark].count("batch 4") == 0
    assert log.index("draw 3") < log.index(f"write {hosted.FIXED} [2]")
    assert [line for line in log if line.startswith("mark")] == ["mark 12 at 12"]


@pytest.mark.parametrize(
    ("given", "block_s", "in_flight"),
    [(None, 0.05, 8), (None, 0.1, 6), (None, 0.25, 2), (None, 1.3, 1), (3, 0.05, 3)],
)
async def test_the_second_batchs_block_sets_the_writes_in_flight_at_the_default_timeout(
    monkeypatch, given, block_s, in_flight
) -> None:
    # Half the default timeout, 2.5 s, over four times the block, from 1 to 8; a given
    # --in-flight is kept.
    monkeypatch.setattr(settings, "pg_statement_timeout_ms", 5000)
    run = _run(in_flight=given)
    timed: list[list[int]] = []
    beside: dict[int, set[int]] = {}  # the batches writing as each starts
    running: list[int] = []
    most = [0]

    async def fixed(work):
        before = list(beside)
        got = await work
        timed.append([n for n in beside if n not in before])
        return got, block_s

    async def write_batch(entry, docs, layout):
        n = docs[0].index // 10
        beside.setdefault(n, set(running))
        running.append(n)
        most[0] = max(most[0], len(set(running)))
        await asyncio.sleep(0.01)
        running.remove(n)
        return load.Loaded(documents=len(docs), chunks=len(docs))

    monkeypatch.setattr(hosted, "longest_block", fixed)
    monkeypatch.setattr(load, "write_batch", write_batch)

    loaded = await hosted.load_corpus(run, generator_batches(SPEC, 100, 10), (), _no_mark)

    assert loaded["documents"] == 100
    assert (loaded["in_flight"], loaded["longest_block_s"]) == (in_flight, block_s)
    # The first two batches alone and the second timed; then the writes in flight at once.
    assert timed == [[1]] and beside[0] == beside[1] == beside[2] == set()
    assert most[0] == in_flight


async def test_the_second_batchs_longest_loop_block_is_measured_and_the_first_is_not(
    monkeypatch,
) -> None:
    # The default timeout. The first batch holds the loop 0.3 s at once, which would give 2
    # writes in flight were it timed. The second holds it four times, 30 ms each, giving it
    # up between them: its longest block is about 30 ms, which gives 8, not the 120 ms of
    # them all, which would give 5.
    monkeypatch.setattr(settings, "pg_statement_timeout_ms", 5000)
    run = _run(in_flight=None)

    def held(seconds: float) -> None:
        ends = time.perf_counter() + seconds
        while time.perf_counter() < ends:  # a step of a batch's write, on the loop
            pass

    async def write_batch(entry, docs, layout):
        if docs[0].index == 0:
            held(0.3)
        if docs[0].index == 10:
            for _ in range(4):
                held(0.03)
                await asyncio.sleep(0.005)
        return load.Loaded(documents=len(docs), chunks=len(docs))

    monkeypatch.setattr(load, "write_batch", write_batch)

    loaded = await hosted.load_corpus(run, generator_batches(SPEC, 40, 10), (), _no_mark)

    assert loaded["documents"] == 40
    assert 0.015 <= loaded["longest_block_s"] and loaded["in_flight"] == 8


def test_a_resumed_load_measures_each_mark_the_run_it_resumes_saved_no_measure_at() -> None:
    run = _run(checkpoints=[100, 500])
    run.exhaustive_rows = 400
    run.points = [(fits.Point(fits.SELF_HOSTED, 100.0, np.zeros((1, 2, 1))), {})]
    run.org_points = [{"rows": 100}, {"rows": 500}]
    # A run killed between a size's two paths saved one.
    run.results["exhaustive"] = {
        "sweep": [
            {"path": "exhaustive", "rows": 100},
            {"path": "lists", "rows": 100},
            {"path": "exhaustive", "rows": 200},
        ]
    }

    marking = hosted.marks_left(run, ("growth", "org", "exhaustive"))

    swept = [n for n in hosted.sweep_rows(400) if n != 100]
    assert dict(marking) == {
        500: [hosted.checkpoint],
        **{n: [hosted.sweep_point] for n in swept},
    }
    assert hosted.marks_left(run, ("org",)) == {}


async def test_the_load_leaves_out_a_checkpoint_it_never_reached(monkeypatch, capsys) -> None:
    async def write_batch(entry, docs, layout):
        return load.Loaded(documents=len(docs), chunks=sum(len(d.texts) for d in docs))

    monkeypatch.setattr(load, "write_batch", write_batch)
    run = _run()
    run.layouts = {ns: corpus.Layout(40, fixed_groups=4, wide_every=4) for ns in load.NAMESPACES}
    seen: list[tuple[int, int]] = []

    async def at_mark(n: int) -> None:
        fixed = run.group_rows[hosted.FIXED]
        seen.append((n, sum(fixed.values()) + run.wide_rows[hosted.FIXED]))

    loaded = await hosted.load_corpus(run, FEED, (12, 4, 10**9), at_mark)

    docs = list(corpus.documents(SPEC, 0, 40))
    assert loaded["documents"] == 40
    assert loaded["chunks"] == sum(len(d.texts) for d in docs)
    assert "counts" not in loaded
    assert [n for n, _ in seen] == [4, 12]
    assert all(rows >= n for n, rows in seen)
    # A loader's marks are its shares of the run's: the run names the checkpoints it missed.
    assert "checkpoints not reached" not in capsys.readouterr().err
    assert sum(run.wide_rows.values()) > 0
    assert run.rows[hosted.FIXED] == sum(
        len(d.texts) for d in docs[::10] + docs[1::10] + docs[2::10]
    )
    for ns in load.NAMESPACES:
        mine = [d for d in docs if load.namespace_of(d.index) == ns]
        want: Counter[int] = Counter()
        wide = 0
        for d in mine:
            g = run.layouts[ns].group_of(d.index)
            if g is None:
                wide += len(d.texts)
            else:
                want[g] += len(d.texts)
        assert run.group_rows[ns] == want
        assert run.wide_rows[ns] == wide


@pytest.mark.parametrize("rung", ["H1", "H2"])
async def test_at_h2_a_namespace_takes_no_documents_past_its_cap(monkeypatch, rung) -> None:
    written: list[tuple[str, str, list[int]]] = []

    async def write_batch(entry, docs, layout):
        written.append((entry.org, entry.namespace, [d.index for d in docs]))
        return load.Loaded(documents=len(docs), chunks=sum(len(d.texts) for d in docs))

    marks: list[int] = []

    async def at_mark(n: int) -> None:
        marks.append(n)

    monkeypatch.setattr(load, "write_batch", write_batch)
    run = _run(rung=rung)
    # A loader's caps at H2, its first namespace's below every other's rows; none at H1.
    run.caps = {hosted.FIXED: 40, **{ns: 10**6 for ns in load.NAMESPACES[1:]}}
    if rung == "H1":
        run.caps = {}
    run.copy_below = 40
    run.entries = {ns: SimpleNamespace(org=load.ORG, namespace=ns) for ns in load.NAMESPACES}
    neighbour = load.neighbour(1)
    run.neighbours = {
        neighbour: {ns: SimpleNamespace(org=neighbour, namespace=ns) for ns in load.NAMESPACES}
    }

    loaded = await hosted.load_corpus(run, FEED, (40,), at_mark)

    docs = list(corpus.documents(SPEC, 0, 40))
    chunks = {d.index: len(d.texts) for d in docs}
    mine = sorted(
        i for o, ns, found in written if o == load.ORG and ns == hosted.FIXED for i in found
    )
    dealt = [d.index for d in docs if load.namespace_of(d.index) == hosted.FIXED]
    assert marks == [40]  # the last checkpoint is reached at the full shard
    if rung == "H1":  # one shard holds every namespace: nothing is left out
        assert mine == dealt and loaded["left_out"] == 0
        return
    # It writes a batch at a time while its rows are below its cap of 40, and no more.
    writes = [found for o, ns, found in written if o == load.ORG and ns == hosted.FIXED]
    before = sum(chunks[i] for found in writes[:-1] for i in found)
    assert before < 40 <= sum(chunks[i] for i in mine)
    assert mine == dealt[: len(mine)] and len(mine) < len(dealt)
    assert loaded["left_out"] == len(dealt) - len(mine)
    assert loaded["documents"] == 40 - loaded["left_out"]
    rows = sum(run.group_rows[hosted.FIXED].values()) + run.wide_rows[hosted.FIXED]
    assert rows == sum(chunks[i] for i in mine)
    # the other namespaces take all theirs, and a neighbour copies what was written: the cap
    # counts the ladder's own rows, the copies sit on the shard beside them
    for ns in load.NAMESPACES[1:]:
        theirs = sorted(i for o, n, found in written if o == load.ORG and n == ns for i in found)
        assert theirs == [d.index for d in docs if load.namespace_of(d.index) == ns]
    copies = sorted(i for o, _, found in written if o == neighbour for i in found)
    assert copies == sorted(i for o, _, found in written if o == load.ORG for i in found)


def test_the_neighbours_copies_add_about_two_percent_of_a_full_shard() -> None:
    documents = _args(rung="H2").neighbour_documents
    share = load.DEAL.count(0) / len(load.DEAL)  # the first namespace's 3 in 10
    copies = max(gates.NEIGHBOUR_COUNTS) * documents * share * corpus.Spec().chunks_mean

    assert copies / gates.FULL_SHARD_ROWS == pytest.approx(0.02, abs=0.005)


@pytest.mark.parametrize("documents", [800, 797])
def test_each_namespace_holds_the_documents_the_deal_gives_it(documents) -> None:
    dealt = hosted.dealt(documents)

    assert dealt == Counter(load.namespace_of(d) for d in range(documents))
    found = hosted.layouts(documents)
    n, m = dealt[hosted.PROPORTIONAL], dealt[hosted.DIRECTORY]
    assert found[hosted.PROPORTIONAL] == corpus.Layout(n, fixed_groups=-(-n // corpus.PER_GROUP))
    assert found[hosted.DIRECTORY] == corpus.Layout(
        m, fixed_groups=-(-m // corpus.PER_GROUP), by_directory=True
    )
    assert {found[ns] for ns in hosted.WHOLE_READ} == {corpus.Layout(documents)}
    # The filtered leg reads the three layouts, the two of one a ten documents side by side.
    assert hosted.FILTERED == {
        "fixed": hosted.FIXED,
        "proportional": load.NAMESPACES[-1],
        "directory": load.NAMESPACES[-2],
    }
    assert list(hosted.FILTERED) == list(gates.GROUP_LAYOUTS)
    assert abs(n - m) <= 1


def test_the_first_namespace_holds_three_documents_in_ten() -> None:
    dealt = hosted.dealt(800)

    assert dealt[hosted.FIXED] == 240
    assert hosted.layouts(800)[hosted.PROPORTIONAL].groups == 8


async def test_the_directory_namespace_deals_a_generated_document_by_its_topic(
    monkeypatch,
) -> None:
    written: dict[str, list[corpus.Document]] = {}

    async def write_batch(entry, docs, layout):
        assert layout == run.layouts[entry.namespace]
        written.setdefault(entry.namespace, []).extend(docs)
        return load.Loaded(documents=len(docs), chunks=sum(len(d.texts) for d in docs))

    async def at_mark(n: int) -> None:
        raise AssertionError(n)

    monkeypatch.setattr(load, "write_batch", write_batch)
    monkeypatch.setattr(hosted, "DEAL_SAMPLE", 2)
    run = _run()
    run.layouts = hosted.layouts(400)

    await hosted.load_corpus(run, generator_batches(SPEC, 400, 50), (), at_mark)

    docs = written[hosted.DIRECTORY]
    layout = run.layouts[hosted.DIRECTORY]
    assert docs and all(d.directory == str(d.topic) for d in docs)
    by_topic: dict[int, set[int | None]] = {}
    rows: Counter[int] = Counter()
    counted: dict[int, Counter[str | None]] = {}
    for d in docs:
        g = layout.group_of(d.index, d.directory)
        by_topic.setdefault(d.topic, set()).add(g)
        if g is not None:
            rows[g] += len(d.texts)
            counted.setdefault(g, Counter())[d.directory] += 1
    assert len(by_topic) > 1 and all(len(found - {None}) == 1 for found in by_topic.values())
    # The filtered leg's draws grant the groups the rows were counted in.
    assert run.group_rows[hosted.DIRECTORY] == rows
    # The two lowest-numbered groups to take a document have all their documents counted
    # by directory, for the deal's figures.
    assert len(counted) > 2
    assert run.directories == {g: counted[g] for g in sorted(counted)[:2]}


async def test_the_deal_counts_the_lowest_numbered_groups_in_any_file_order(
    monkeypatch,
) -> None:
    # Three directories' files and a sample of two. In path order the highest group's files
    # come first and the lowest group, coming last, takes its place; shuffled, the highest
    # is dropped after its first file and turned away at its second. Both orders count the
    # same two groups, each whole.
    async def write_batch(entry, docs, layout):
        return load.Loaded(documents=len(docs), chunks=len(docs))

    async def at_mark(n: int) -> None:
        raise AssertionError(n)

    layout = hosted.layouts(10**6)[hosted.DIRECTORY]
    grouped = [
        d
        for d in range(1000)
        if load.namespace_of(d) == hosted.DIRECTORY and layout.group_of(d, "") is not None
    ]
    groups = {path: layout.group_of(grouped[0], path) for path in ("a", "b", "c")}
    low, mid, high = sorted(groups, key=groups.__getitem__)
    assert len(set(groups.values())) == 3
    monkeypatch.setattr(load, "write_batch", write_batch)
    monkeypatch.setattr(hosted, "DEAL_SAMPLE", 2)

    async def sampled(*paths: str) -> dict[int, Counter[str | None]]:
        vectors = np.zeros((1, 2), dtype=np.float32)
        docs = [
            corpus.Document(d, -1, vectors, ("t",), directory=path)
            for d, path in zip(grouped, paths, strict=False)
        ]

        async def documents() -> list[corpus.Document]:
            return docs

        batch = hosted.Batch([(d.index, list(d.texts)) for d in docs], documents)
        run = _run()
        run.layouts = hosted.layouts(10**6)
        await hosted.load_corpus(run, _feed(batch), (), at_mark)
        return run.directories

    both = {groups[low]: Counter({low: 2}), groups[mid]: Counter({mid: 2})}
    assert await sampled(high, high, mid, mid, low, low) == both
    assert await sampled(low, high, mid, high, low, mid) == both


def test_the_directory_deal_says_how_far_its_groups_follow_directories() -> None:
    run = _run()
    run.directories[0] = Counter({"a": 3, "b": 1})
    run.directories[5] = Counter({"c": 2})
    assert not run.directories[9]  # a group that holds no document is left out

    assert hosted.directory_deal(run) == {
        "groups": 2,
        "documents_a_directory": 2.0,
        "directories_a_group": 1.5,
        "largest_directory_share": 5 / 6,
    }
    assert hosted.directory_deal(_run()) == {}


async def test_the_real_corpus_holds_out_documents_of_distinct_first_words(
    tmp_path, monkeypatch
) -> None:
    embedder = TokenEmbedder(limit=64, dim=8)
    monkeypatch.setattr(content_embedding, "content_embedder", lambda model: embedder)
    texts = [
        "alpha beta gamma delta epsilon zeta eta",
        "",
        "alpha beta gamma delta epsilon zeta theta",  # the same first words: skipped
        "iota kappa lambda mu nu xi omicron",
        "first loaded document",
    ]
    path = tmp_path / "corpus.jsonl"
    path.write_text(
        "".join(
            json.dumps({"text": t, "path": f"repo/d{i}/f.md"}) + "\n" for i, t in enumerate(texts)
        )
    )

    source = await hosted.real_source(path, "m", 2)

    assert (source.name, source.spec) == (fits.SELF_HOSTED, None)
    assert [(q.index, q.text) for q in source.queries] == [
        (0, "alpha beta gamma delta epsilon zeta"),
        (3, "iota kappa lambda mu nu xi"),
    ]
    assert np.allclose(np.linalg.norm(source.queries[0].vector), 1.0)
    with pytest.raises(SystemExit, match="holds 3 documents to hold out, 6 needed"):
        await hosted.real_source(path, "m", 6)


async def test_each_namespaces_chunks_are_embedded_as_text_stored_in_it(monkeypatch) -> None:
    embedder = TokenEmbedder(limit=64, dim=8)
    embed_many = embedder.embed_many
    calls: list[tuple[Any, list[str]]] = []

    async def recorded(texts: list[str]) -> list[list[float]]:
        calls.append((embedding_route._stored.get(), list(texts)))
        await asyncio.sleep(0)  # the namespaces' calls interleave
        return await embed_many(texts)

    monkeypatch.setattr(embedder, "embed_many", recorded)
    unit, on_loop = corpus.unit, []

    def converted(rows: np.ndarray) -> np.ndarray:
        on_loop.append(threading.current_thread() is threading.main_thread())
        return unit(rows)

    monkeypatch.setattr(corpus, "unit", converted)
    # Documents 0 to 2 of each ten go to the first namespace, 3 and 13 to the second.
    lines = [(i, f"document {i} text", f"repo/d{i}") for i in (0, 3, 1, 13, 2)]

    batch = hosted.text_batch(embedder, lines, 8, load.ORG)
    docs = await batch.documents()

    assert on_loop == [False, False]  # each namespace's vectors converted off the loop
    second = load.namespace_of(3)
    stored = {
        ns: [t for s, texts in calls if s == (load.ORG, (ns,)) for t in texts]
        for ns in (hosted.FIXED, second)
    }
    assert sorted(stored[hosted.FIXED]) == sorted(f"document {i} text" for i in (0, 1, 2))
    assert sorted(stored[second]) == ["document 13 text", "document 3 text"]
    assert all(s in ((load.ORG, (hosted.FIXED,)), (load.ORG, (second,))) for s, _ in calls)
    assert embedding_route._stored.get() is None
    # Each document in its order, with its own chunk's vector.
    assert [d.index for d in docs] == [0, 3, 1, 13, 2]
    for d in docs:
        want = corpus.unit(np.asarray([unit_vector(d.texts[0], 8)], dtype=np.float32))
        assert np.allclose(d.vectors, want) and d.directory == f"repo/d{d.index}"


# --- the growth points --------------------------------------------------------------------
@pytest.mark.parametrize("generator", [True, False])
async def test_a_growth_point_records_the_generators_spec_beside_its_facts(
    monkeypatch, generator
) -> None:
    run = _run()
    run.rows[hosted.FIXED] = 350
    if generator:
        run.source = hosted.generator_source(SPEC, 3)
    else:
        run.source = hosted.Source(fits.SELF_HOSTED, run.source.queries)
    records = np.zeros((3, 2, 2), dtype=np.float32)
    lists = SimpleNamespace(
        total=400, centres=SimpleNamespace(lists=[0, 1]), generation=SimpleNamespace(rows=300)
    )

    async def lists_of(run_: Any, ns: str) -> Any:
        return run.entries[ns], lists

    async def clients(run_: Any, ns: str = hosted.FIXED) -> Any:
        return "search", "writer"

    async def top_rows(client, entry, lists_, queries, depth):
        return ["ranked"]

    async def parts(client, ns_id):
        return 3

    tables = {t: {"bytes": 4096, "rows": 380} for t in gates.BYTES_TABLES}

    async def table_bytes(client, org_id, ns_id):
        entry = run.entries[hosted.FIXED]
        assert (client, org_id, ns_id) == ("search", entry.org_id, entry.ns_id)
        return tables

    monkeypatch.setattr(hosted, "_lists", lists_of)
    monkeypatch.setattr(hosted, "_clients", clients)
    monkeypatch.setattr(slices, "top_rows", top_rows)
    monkeypatch.setattr(slices, "orders", lambda lists_, queries: "orders")
    monkeypatch.setattr(slices, "records", lambda lists_, orders, ranked, groups: records)
    monkeypatch.setattr(slices, "parts", parts)
    monkeypatch.setattr(slices, "table_bytes", table_bytes)

    await hosted.growth_point(run, 10**5)

    [(point, meta)] = run.points
    assert (point.source, point.n) == (run.source.name, 1e5)
    facts = {
        "rung": "H1",
        "rows": 400,
        "loaded": 350,
        "lists": 2,
        "trained_rows": 300,
        "parts": 3,
        # Each content table's live rows of the slice, and their compressed bytes.
        "tables": tables,
    }
    # `content_scale.py growth` ties a generator's points to the rig that checked its spec.
    assert meta == ({**facts, "spec": asdict(SPEC)} if generator else facts)
    assert run.results["checkpoints"] == [meta]


# --- the filtered draws -------------------------------------------------------------------
async def test_filtered_draws_take_each_shares_count_and_read_the_servers_share(
    monkeypatch,
) -> None:
    run = _run(seed=0)
    held = 50  # namespace-wide rows every reader reads, under the narrowest share
    for ns in hosted.FILTERED.values():
        run.group_rows[ns] = Counter({g: 10 for g in range(10_000)})
        run.wide_rows[ns] = held
    total = 10 * 10_000 + held
    lists = SimpleNamespace(total=total)
    depths: list[int] = []
    probe_orders: list[Any] = []
    reached = np.asarray([[[0.5, 1.0], [10.0, 30.0]]], dtype=np.float32)
    short = np.asarray([[[0.5, 0.6], [10.0, 30.0]]], dtype=np.float32)
    answers = iter([reached, None, short] * 100)

    async def lists_of(run_: Any, ns: str) -> Any:
        return run.entries[ns], lists

    async def clients(run_: Any, ns: str = hosted.FIXED) -> Any:
        return "search", "writer"

    async def top_rows(client, entry, lists_, queries, depth):
        depths.append(depth)
        return ["ranked"]

    def orders(lists_: Any, queries: np.ndarray) -> Any:
        probe_orders.append(object())
        return probe_orders[-1]

    def records(lists_, orders_, ranked, groups):
        assert orders_ is probe_orders[-1] and ranked == ["ranked"]
        return next(answers)

    async def slice_stats(client, org_id, models, scope):
        [ns_id] = models
        return {ns_id: SliceStats(ns_id, "m", 4, 10_000, 3_000)}

    async def readable_groups(client, org_id, ns_id, scope):
        return frozenset({1})

    monkeypatch.setattr(hosted, "_lists", lists_of)
    monkeypatch.setattr(hosted, "_clients", clients)
    monkeypatch.setattr(slices, "top_rows", top_rows)
    monkeypatch.setattr(slices, "orders", orders)
    monkeypatch.setattr(slices, "records", records)
    monkeypatch.setattr(vector_codes, "slice_stats", slice_stats)
    monkeypatch.setattr(slices, "readable_groups", readable_groups)
    for entry in run.entries.values():
        entry.models = ("m",)
    saved: list[int] = []
    run.save = lambda results: saved.append(len(results["filtered_rows"]))

    await hosted.filtered(run, np.random.default_rng(0))

    found = run.results["filtered_rows"]
    # Each share's draws are saved as they are measured.
    assert saved == list(range(1, len(found) + 1))
    assert all(r["granted"] for r in found)
    # One ranking and one probe order a layout, for every draw of every share.
    assert depths == [slices.depth_for(gates.NARROWEST)] * 3
    assert len(probe_orders) == 3
    assert [(r["layout"], r["share"]) for r in found] == [
        (layout, share) for layout in gates.GROUP_LAYOUTS for share in gates.FILTERED_SHARES
    ]
    for r in found:
        want = 2 if r["share"] == gates.NARROWEST else gates.FILTERED_DRAWS[r["share"]]
        assert len(r["draws"]) == want
        for d in r["draws"]:
            assert d["share_read"] == 0.3
            read = d["groups"] * 10 + held
            assert abs(read - r["share"] * total) <= corpus.SHARE_TOLERANCE * r["share"] * total
    draws = [d for r in found for d in r["draws"]]
    assert [(d["rows"], d["past_ranking"]) for d in draws[:3]] == [
        (30.0, False),
        (None, True),
        (None, False),
    ]


async def test_a_share_no_grant_reaches_is_recorded_and_the_leg_goes_on(monkeypatch) -> None:
    run = _run(seed=0)
    for ns in hosted.FILTERED.values():
        run.group_rows[ns] = Counter({g: 10 for g in range(10_000)})
        run.wide_rows[ns] = 50
    # One directory holds the namespace: no grant of whole groups reads any share of it.
    run.group_rows[hosted.DIRECTORY] = Counter({0: 100_000})
    run.directories[0] = Counter({"repo": 10_000})
    reached = np.asarray([[[0.5, 1.0], [10.0, 30.0]]], dtype=np.float32)

    async def lists_of(run_: Any, ns: str) -> Any:
        return run.entries[ns], SimpleNamespace(total=200_050)

    async def clients(run_: Any, ns: str = hosted.FIXED) -> Any:
        return "search", "writer"

    async def top_rows(client, entry, lists_, queries, depth):
        return ["ranked"]

    async def slice_stats(client, org_id, models, scope):
        [ns_id] = models
        return {ns_id: SliceStats(ns_id, "m", 4, 10_000, 3_000)}

    async def readable_groups(client, org_id, ns_id, scope):
        return frozenset({1})

    monkeypatch.setattr(hosted, "_lists", lists_of)
    monkeypatch.setattr(hosted, "_clients", clients)
    monkeypatch.setattr(slices, "top_rows", top_rows)
    monkeypatch.setattr(slices, "orders", lambda lists_, queries: "order")
    monkeypatch.setattr(slices, "records", lambda lists_, orders_, ranked, groups: reached)
    monkeypatch.setattr(vector_codes, "slice_stats", slice_stats)
    monkeypatch.setattr(slices, "readable_groups", readable_groups)
    saved: list[int] = []
    run.save = lambda results: saved.append(len(results["filtered_rows"]))

    await hosted.filtered(run, np.random.default_rng(0))

    found = run.results["filtered_rows"]
    assert [(r["layout"], r["share"], r["granted"]) for r in found] == [
        (layout, share, layout != "directory")
        for layout in gates.GROUP_LAYOUTS
        for share in gates.FILTERED_SHARES
    ]
    assert all(r["draws"] for r in found if r["granted"])
    assert all(r["draws"] == [] for r in found if not r["granted"])
    # Each cell is saved as it is measured, and the deal is recorded beside them.
    assert saved == list(range(1, len(found) + 1))
    assert run.results["directory_deal"]["documents_a_directory"] == 10_000


# --- the slices trained at their rows -----------------------------------------------------
@pytest.mark.parametrize("trained", [1, 10**5, 26 * 10**7])
def test_a_slice_is_due_at_its_rows_once_it_grew_by_a_row(trained) -> None:
    done = Generation("m", 1, True, datetime(2026, 1, 1), rows=trained, lists=3)

    def due(rows: int) -> bool:
        return vector_lists.due(rows, done, exhaustive_rows=0, growth=hosted.AT_ITS_ROWS)

    assert due(trained + 1)
    assert not due(trained)


async def test_each_slice_is_trained_on_its_rows_by_the_writer_that_holds_it(monkeypatch) -> None:
    run = _run()
    buckets = {
        ns: SimpleNamespace(training_checked=5.0, training=None) for ns in hosted.FILTERED.values()
    }
    log: list[tuple[Any, ...]] = []

    async def clients(run_: Any, ns: str) -> Any:
        return "search", f"writer of {ns}"

    def held(org: str, namespace: str, bucket: int) -> Any:
        assert (org, bucket) == ("o", 0)
        return buckets.get(namespace)

    def check(b: Any, shard: Any) -> None:
        log.append(("check", b, shard, b.training_checked, settings.content_retrain_growth))

    async def settled(client, org_id, ns_id, model, wait_s):
        log.append(("settled", client, ns_id, model, wait_s, settings.content_retrain_growth))

    monkeypatch.setattr(hosted, "_clients", clients)
    monkeypatch.setattr(cw, "held_bucket", held)
    monkeypatch.setattr(cw, "_check_training", check)
    monkeypatch.setattr(vector_training, "lowest_bucket", lambda entry, shard: shard - 1)
    monkeypatch.setattr(slices, "settled", settled)
    before = settings.content_retrain_growth

    await hosted.trained_at_rows(run, [hosted.FIXED, hosted.PROPORTIONAL])

    # Every check starts at once, as a batch starts one, before any slice is waited on.
    at = hosted.AT_ITS_ROWS
    inf = float("-inf")
    assert log == [
        ("check", buckets[hosted.FIXED], f"writer of {hosted.FIXED}", inf, at),
        ("check", buckets[hosted.PROPORTIONAL], f"writer of {hosted.PROPORTIONAL}", inf, at),
        ("settled", f"writer of {hosted.FIXED}", 0, "m", 60.0, at),
        ("settled", f"writer of {hosted.PROPORTIONAL}", 7, "m", 60.0, at),
    ]
    assert settings.content_retrain_growth == before

    # A bucket this process does not hold, as after a load over processes, is taken.
    taken = SimpleNamespace(training_checked=5.0, training=None)
    took: list[tuple[str, int]] = []

    async def holding(entry: Any, bucket: int) -> Any:
        took.append((entry.namespace, bucket))
        return taken

    monkeypatch.setattr(load, "holding", holding)
    del buckets[hosted.PROPORTIONAL]
    log.clear()
    await hosted.trained_at_rows(run, [hosted.FIXED, hosted.PROPORTIONAL])
    assert took == [(hosted.PROPORTIONAL, 0)]
    assert log[1] == ("check", taken, f"writer of {hosted.PROPORTIONAL}", inf, at)
    assert settings.content_retrain_growth == before


async def test_the_checks_the_load_left_end_before_a_slice_is_trained_at_its_rows(
    monkeypatch,
) -> None:
    run = _run()
    org, other, neighbour = run.entries[hosted.FIXED].org, load.NAMESPACES[1], load.neighbour(1)
    fixed = (org, hosted.FIXED)
    ran: list[tuple[Any, ...]] = []

    def bucket(owner: str, ns: str) -> cw.Bucket:
        own = {**vars(run.entries[ns]), "org": owner}
        entry: Any = SimpleNamespace(**own, shard_of_bucket=lambda b: 1)
        lease: Any = SimpleNamespace(name=ns, nonce=None, lost=False)
        return cw.Bucket(entry, 0, lease)

    keys = [fixed, (org, other), (neighbour, hosted.FIXED)]
    buckets = {key: bucket(*key) for key in keys}
    run.neighbours = {neighbour: {hosted.FIXED: buckets[neighbour, hosted.FIXED].entry}}

    async def clients(run_: Any, ns: str) -> Any:
        return "search", "writer"

    async def training(t: Any) -> None:
        ran.append((t.entry.org, t.entry.namespace, settings.content_retrain_growth))

    async def settled(client, org_id, ns_id, model, wait_s):
        await asyncio.gather(*(b.training for b in buckets.values() if b.training))
        ran.append(("settled", ns_id, settings.content_retrain_growth))

    monkeypatch.setattr(hosted, "_clients", clients)
    monkeypatch.setattr(cw, "held_bucket", lambda org, ns, b: buckets.get((org, ns)))
    monkeypatch.setattr(vector_training, "lowest_bucket", lambda entry, shard: 0)
    monkeypatch.setattr(vector_training, "run", training)
    monkeypatch.setattr(slices, "settled", settled)
    monkeypatch.setattr(settings, "content_training_check_seconds", 0.2)
    growth = settings.content_retrain_growth
    # The load's last batches left every slice's check waiting for its time, the neighbour
    # org's the longest.
    for key, b in buckets.items():
        b.training_checked = time.monotonic() + (0.2 if key[0] == neighbour else 0)
        cw._check_training(b, "writer")

    await hosted.trained_at_rows(run, [hosted.FIXED])

    # All run at the catalog's growth, then the named slice's own check at its rows: no
    # other slice, in the ladder's org or a neighbour's, is trained at its rows.
    assert sorted(ran[:3]) == sorted((*key, growth) for key in keys)
    assert ran[3:] == [(*fixed, hosted.AT_ITS_ROWS), ("settled", 0, hosted.AT_ITS_ROWS)]
    assert settings.content_retrain_growth == growth

    # A check that does not end within the wait ends the run before any training.
    stuck = asyncio.ensure_future(asyncio.Event().wait())
    buckets[neighbour, hosted.FIXED].training = stuck
    run.args.training_wait = 0.05
    ran.clear()
    try:
        with pytest.raises(RuntimeError, match="1 training checks did not end"):
            await hosted.trained_at_rows(run, [hosted.FIXED])
        assert ran == [] and not stuck.done()
    finally:
        stuck.cancel()


@pytest.mark.parametrize(("final", "points"), [(80, [5, 50, 80]), (51, [5, 50])])
async def test_the_run_trains_the_slices_its_legs_read_and_measures_the_whole_corpus(
    monkeypatch, final, points
) -> None:
    log: list[tuple[Any, ...]] = []
    totals: list[int] = []
    entries = _run().entries

    async def place(shard: int, namespaces: Any = (), org: Any = None) -> Any:
        return entries

    async def real_source(path, model, count):
        return hosted.Source(fits.SELF_HOSTED, [])

    async def load_over_processes(run, total, marks, at_mark):
        totals.append(total)
        idle = settings.content_writer_idle_release_seconds
        log.append(("load", tuple(marks), settings.content_exhaustive_rows, idle))
        for n in marks:
            run.rows[hosted.FIXED] = n + 1
            await at_mark(n)
        run.rows[hosted.FIXED] = final
        return {"documents": 100, "window": [0.0, 1.0], "in_flight": 2}

    async def trained_at_rows(run, namespaces):
        log.append(("trained", list(namespaces), settings.content_writer_idle_release_seconds))

    async def growth_point(run, n):
        log.append(("point", n, settings.content_exhaustive_rows))
        run.points.append((None, {"loaded": run.rows[hosted.FIXED]}))

    async def filtered(run, rng):
        log.append(("filtered", settings.content_writer_idle_release_seconds))

    monkeypatch.setattr(load, "place", place)
    monkeypatch.setattr(hosted, "real_source", real_source)
    monkeypatch.setattr(loaders, "load_over_processes", load_over_processes)
    monkeypatch.setattr(hosted, "trained_at_rows", trained_at_rows)
    monkeypatch.setattr(hosted, "growth_point", growth_point)
    monkeypatch.setattr(hosted, "filtered", filtered)
    exhaustive = settings.content_exhaustive_rows
    idle = settings.content_writer_idle_release_seconds
    legs = ["--leg", "growth", "--leg", "filtered", "--checkpoints", "5,50"]
    args = _args(*READY, "--texts", "c.jsonl", "--documents", "100", *legs)
    results: dict[str, Any] = {}

    await hosted._on_stack(args, [3], results, lambda _: None, lambda _: None)

    # The writers hold their buckets through the load and the trainings, not after.
    fixed, both, held = [hosted.FIXED], sorted(hosted.FILTERED.values()), hosted.HOLD_S
    want: list[tuple[Any, ...]] = [("load", (5, 50), 0, held)]
    for n in (5, 50):
        want += [("trained", fixed, held), ("point", n, 0)]
    want.append(("trained", both, held))
    want += [("point", n, 0) for n in points[2:]]
    assert log == [*want, ("filtered", idle)]
    assert settings.content_exhaustive_rows == exhaustive
    assert totals == [100]

    log.clear()
    await hosted._on_stack(
        _args(*READY, "--texts", "c.jsonl", "--leg", "filtered"), [3], {}, list, list
    )
    assert log == [("load", (), exhaustive, held), ("trained", both, held), ("filtered", idle)]


# --- latency ------------------------------------------------------------------------------
def _statement(
    host: str,
    round_: str | None,
    start_us: int,
    ms: float = 10.0,
    gets: int = 1,
    cpu_s: float = 0.0,
):
    return load.Statement(host, round_, ms, gets, start_us, cpu_s)


def test_each_statements_round_is_the_first_of_its_tables_by_the_rounds_order() -> None:
    assert load.round_of(["ladder.vectors"]) == "vectors"
    assert load.round_of(["ladder.postings", "ladder.vector_codes"]) == "candidates"
    assert load.round_of(["ladder.segments", "ladder.heads"]) == "heads"
    assert load.round_of(["ladder.chunk_terms"]) == "completion"
    # a candidate statement that read neither leg
    assert load.round_of(["ladder.access_principal_groups", "ladder.placement"]) == "candidates"
    assert load.round_of(["ladder.placement", "ladder.heads"]) == "heads"
    assert load.round_of(["system.one"]) is None
    assert load.round_of([]) is None


def test_a_hedge_is_a_statement_of_a_round_sent_while_another_still_ran() -> None:
    searches = [
        # Overlapping candidate statements on two replicas, then one on the first's.
        [
            _statement("a", "candidates", 0),
            _statement("b", "candidates", 5_000),
            _statement("a", "candidates", 8_000),
        ],
        # Statements of different rounds overlapping, and one after its round's ended.
        [
            _statement("a", "heads", 0),
            _statement("a", "vectors", 1_000),
            _statement("a", "heads", 20_000),
        ],
    ]

    assert hosted.hedges(searches) == {"sent": 2, "same_replica": 1}


async def test_a_passs_statements_are_read_from_every_replica_by_its_tag(monkeypatch) -> None:
    monkeypatch.setattr(settings, "ch_cluster", "ladder")
    run: dict[str, Any] = {}

    class Client:
        async def execute(self, sql: str) -> None:
            run["flush"] = sql

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            run["sql"], run["params"] = sql, params
            row = {"host": "r1", "ms": 12, "gets": 3, "start_us": 100, "cpu_s": 0.25, "failed": 0}
            return [
                {**row, "search": 0, "tables": ["d.vectors"], "rows": 0},
                {**row, "search": 0, "tables": ["d.postings"], "failed": 1, "rows": 0},
                {**row, "search": 2, "tables": ["d.heads"], "host": "r2", "rows": 40},
            ]

    found = await hosted.statements(Client(), "p1")

    assert run["flush"] == "SYSTEM FLUSH LOGS ON CLUSTER 'ladder'"
    assert "clusterAllReplicas('ladder', system.query_log)" in run["sql"]
    assert "type = 'ExceptionWhileProcessing' AS failed" in run["sql"]
    assert run["params"] == {
        "prefix": "content-ladder:p1:",
        "pattern": "content-ladder:p1:([0-9]+)",
    }
    assert hosted.tag_of("p1", 7) == "content-ladder:p1:7"
    assert "ProfileEvents['UserTimeMicroseconds']" in run["sql"]
    assert found == {
        0: [
            _statement("r1", "vectors", 100, 12.0, 3, 0.25),
            load.Statement("r1", "candidates", 12.0, 3, 100, 0.25, failed=True),
        ],
        2: [load.Statement("r2", "heads", 12.0, 3, 100, 0.25, rows=40)],
    }
    assert "read_rows AS rows" in run["sql"]
    # A failed statement's time is left out of its round's.
    timed = [hosted.Timed(_answer(0.0), found[0])]
    assert hosted.of_round(timed, "candidates") == []
    assert hosted.of_round(timed, "vectors") == found[0][:1]


async def test_the_io_pool_width_is_read_from_the_search_services_settings() -> None:
    class Client:
        async def query_all(self, sql: str) -> list[dict[str, Any]]:
            assert "system.server_settings" in sql and "max_io_thread_pool_size" in sql
            return [{"width": 100}]

    assert await hosted.io_pool_width(Client()) == 100


def _content(*coverage: tuple[str, str | None]) -> content_search.ContentAnswer:
    entries = [
        LegCoverage(leg="knowledge", state=state, reason=reason) for state, reason in coverage
    ]
    return content_search.ContentAnswer([], entries, 1, 1)


def test_an_answer_lost_a_part_unless_its_partial_entries_are_caps() -> None:
    assert hosted.partial_of(_content()) is None
    assert hosted.partial_of(_content(("partial", content_search.PAGE_SHORT))) is None
    assert hosted.partial_of(_content(("partial", "lexical_capped"))) is None
    assert hosted.partial_of(_content(("partial", "deadline"))) == "deadline"
    lost = _content(("partial", "namespace_unavailable"), ("partial", "input_unavailable"))
    assert hosted.partial_of(lost) == "namespace_unavailable"


async def test_a_search_returns_its_time_and_whether_its_answer_lost_a_part(monkeypatch) -> None:
    run = _run()
    seen: dict[str, Any] = {}

    async def search(org, namespaces, text, caller, *, limit, whole_org, lexical_weight):
        seen.update(
            org=org,
            text=text,
            whole_org=whole_org,
            lexical_weight=lexical_weight,
            tag=ch.current_query_tag(),
        )
        return _content(("partial", "deadline"))

    monkeypatch.setattr(content_search, "search", search)

    found = await hosted.searched(run, "org", "a b", "content-ladder:p:1")

    assert found.partial == "deadline" and found.ms >= 0
    assert seen == {
        "org": load.ORG,
        "text": "a b",
        "whole_org": True,
        "tag": "content-ladder:p:1",
        # The weight `knowledge.search` serves, so the ladder measures what the op serves.
        "lexical_weight": KnowledgeSearchInput.model_fields["lexical_weight"].default,
    }


async def test_an_uncut_pass_raises_every_class_budget_and_its_statements_bound() -> None:
    budgets = OP_SHAPE_BUDGETS_P99_MS[content_search.OP]
    before = dict(budgets)
    shapes = (content_search.ONE, content_search.SOME, content_search.ORG)

    with hosted.uncut():
        for shape in shapes:
            assert content_search.budget_s(shape) == hosted.UNCUT_S
        assert ch.class_timeout_s("read") == hosted.UNCUT_S

    assert budgets == before
    assert all(content_search.budget_s(shape) < 1.0 for shape in shapes)
    assert ch.class_timeout_s("read") == settings.ch_timeout_read_s


async def test_the_legs_searches_run_on_a_client_with_no_slot_gate(monkeypatch) -> None:
    run = _run()
    built: list[Any] = []

    class Client:
        def __init__(self, host: str, port: int, database: str) -> None:
            self.route = (host, port, database)
            self.pool = settings.ch_pool_maxsize
            self.closed = False
            built.append(self)

        async def connect_once(self) -> None:
            assert settings.ch_pool_maxsize == 0

        async def disconnect(self) -> None:
            self.closed = True

    async def get_shard(shard: int) -> Any:
        assert shard == 1  # the shard of `_run`'s namespaces
        return SimpleNamespace(warehouse="w")

    async def get_warehouse(name: str) -> Any:
        return name

    monkeypatch.setattr(content_directory, "get_shard", get_shard)
    monkeypatch.setattr(content_directory, "get_warehouse", get_warehouse)
    monkeypatch.setattr(content_directory, "search_route", lambda s, w: ("h", 9000, "d"))
    monkeypatch.setattr(ch, "ContentShardClient", Client)
    served = content_directory.search_client
    pool = settings.ch_pool_maxsize

    async with hosted.ungated(run):
        [client] = built
        assert (client.route, client.pool) == (("h", 9000, "d"), 0)
        assert await content_directory.search_client(1) is client

    assert client.closed
    assert content_directory.search_client is served
    assert settings.ch_pool_maxsize == pool


async def test_the_latency_leg_times_uncut_unhedged_passes_and_reads_hedges_from_the_burst(
    monkeypatch,
) -> None:
    run = _run()
    hedging = content_search._percentile
    budget = content_search.budget_s(content_search.ORG)
    passes: list[tuple[str, tuple[str, ...], load.Cache, int, bool, bool]] = []
    monkeypatch.setattr(content_search, "_times", {})

    def state() -> tuple[bool, bool]:
        return (
            content_search._percentile is hedging,
            content_search.budget_s(content_search.ORG) == budget,
        )

    async def timed(run_, cls, texts, cache):
        passes.append((cls, tuple(texts), cache, settings.content_candidate_threads, *state()))
        content_search.answer_times(1, cls)  # the times a search leaves
        start = 0
        out = []
        for i, _ in enumerate(texts):
            found = [_statement("r1", name, start) for name in ("vectors", "heads", "candidates")]
            # A failed statement, and the first search's answer lost a part.
            found.append(load.Statement("r1", "candidates", 9.0, 0, start, failed=True))
            out.append(hosted.Timed(_answer(50.0, complete=i != 0), found))
            start += 100_000
        return out

    seen: dict[str, Any] = {}

    async def cold_gets(run_, texts):
        seen["cold_gets"] = state()
        return 3000.0, 2

    async def burst(run_, texts):
        seen["burst"] = state()
        seen["burst_times"] = dict(content_search._times)
        hedge = [_statement("a", "candidates", 0), _statement("a", "candidates", 1)]
        section = {
            "p99_ms": {c: 100.0 for c in gates.CLASSES},
            "searches": {c: 100 for c in gates.CLASSES},
            "partial": {c: 0 for c in gates.CLASSES},
            "to_serve_s": 30.0,
        }
        return section, [hedge]

    @contextlib.asynccontextmanager
    async def ungated(run_: Any) -> AsyncIterator[None]:
        seen["ungated"] = (True, True)
        yield

    monkeypatch.setattr(hosted, "timed", timed)
    monkeypatch.setattr(hosted, "cold_gets", cold_gets)
    monkeypatch.setattr(hosted, "burst", burst)
    monkeypatch.setattr(hosted, "ungated", ungated)
    before = settings.content_candidate_threads

    found = await hosted.latency(run)

    threads = [p[3] for p in passes[1:7]]
    assert threads == list(gates.HOSTED_THREADS)
    assert settings.content_candidate_threads == before
    assert content_search._percentile is hedging
    assert content_search.budget_s(content_search.ORG) == budget
    cold_start = passes[-len(gates.CLASSES) :]
    assert [p[2] for p in cold_start] == [load.Cache.COLD] * len(gates.CLASSES)
    # Every timed pass, the cold starts too, runs unhedged and uncut; the burst as the
    # server does.
    assert not any(p[4] or p[5] for p in passes)
    # The burst starts with no answer times, so the timed passes set none of its hedges.
    assert seen == {
        "ungated": (True, True),
        "cold_gets": (False, False),
        "burst": (True, True),
        "burst_times": {},
    }
    texts = tuple(q.text for q in run.source.queries)
    lexical = [p for p in passes if p[1] != texts]
    assert {len(t.split()) for p in lexical for t in p[1]} == {1, 3}
    assert {p[2] for p in passes} == set(load.Cache)
    assert [r["round"] for r in found["rounds"]] == list(gates.HOSTED_ROUNDS)
    # The failed statements are left out of the times, and counted with the lost answers.
    searches = sum(len(p[1]) for p in passes)
    assert found["failed_statements"] == searches
    assert found["partial_answers"] == len(passes) + 2
    assert found["threads"]["1"] == 10.0
    # The hedges of the burst alone.
    assert found["hedges"] == {"sent": 1, "same_replica": 1}
    assert (found["gets_a_second"], found["io_pool_width"]) == (3000.0, 4)
    model = gates.Model.from_json(passing_model())
    line = gates.hosted_latency({"latency": found}, model)
    checks = {c.name: c for c in line.checks}
    assert not [c for c in line.checks if c.detail == "not measured"]
    assert "GETs a second a replica at 4 I/O threads" in checks
    assert checks["timed answers whole"].verdict == "fail"


async def test_the_get_rate_comes_from_cold_rounds_at_the_io_pools_width(monkeypatch) -> None:
    run = _run(burst_seconds=1.0)
    clock = [0.0]
    in_flight = [0, 0]
    drops: list[load.Cache] = []
    searched: list[tuple[str, str]] = []

    async def drop_caches(run_: Any, cache: load.Cache) -> None:
        drops.append(cache)
        clock[0] += 0.5  # the drops' time is left out of the rate's

    async def search(run_, cls, text, tag):
        in_flight[0] += 1
        in_flight[1] = max(in_flight)
        await asyncio.sleep(0)
        in_flight[0] -= 1
        searched.append((text, tag))
        clock[0] += 0.01
        # A shard failed in one search of the second round.
        return hosted.Answered(100.0, "input_unavailable" if len(searched) == 6 else None, 1, 1)

    async def statements(client, pass_id):
        assert {tag.rsplit(":", 1)[0] for _, tag in searched} == {f"content-ladder:{pass_id}"}
        return {
            0: [_statement("a", "candidates", 0, gets=10)],
            1: [_statement("b", "candidates", 0, gets=8), _statement("b", "heads", 0, gets=4)],
        }

    async def clients(run_: Any) -> Any:
        return "search", "writer"

    monkeypatch.setattr(hosted, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(hosted, "drop_caches", drop_caches)
    monkeypatch.setattr(hosted, "searched", search)
    monkeypatch.setattr(hosted, "statements", statements)
    monkeypatch.setattr(hosted, "_clients", clients)

    rate, partial = await hosted.cold_gets(run, ["a", "b", "c"])

    # Two rounds of 4 searches at once before the deadline, 0.04 s of searching each.
    assert drops == [load.Cache.COLD_DATA] * 2
    assert in_flight[1] == 4
    assert [text for text, _ in searched] == ["a", "b", "c", "a", "b", "c", "a", "b"]
    assert rate == pytest.approx(12 / 0.08)
    assert partial == 1


async def test_a_burst_counts_its_replicas_and_its_partial_answers(monkeypatch) -> None:
    run = _run()
    clock = [0.0]
    counts = iter([2, 2, 3])
    searched: list[tuple[str, str]] = []

    async def search(run_, cls, text, tag):
        searched.append((cls, tag))
        clock[0] += 0.02
        await asyncio.sleep(0)
        return _answer(100.0 + 10 * len(searched), cls != "org")

    async def replicas(client) -> int:
        clock[0] += 0.001
        return next(counts, 3)

    async def statements(client, pass_id):
        return {
            0: [_statement("a", "candidates", 0, gets=10)],
            1: [_statement("b", "candidates", 0, gets=8), _statement("b", "heads", 0, gets=4)],
        }

    async def nothing(*_: Any) -> None:
        return None

    async def clients(run_: Any, ns: str = hosted.FIXED) -> Any:
        return "search", "writer"

    monkeypatch.setattr(hosted, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(hosted, "REPLICAS_POLL_S", 0.0)
    monkeypatch.setattr(hosted, "searched", search)
    monkeypatch.setattr(hosted, "replicas", replicas)
    monkeypatch.setattr(hosted, "statements", statements)
    monkeypatch.setattr(hosted, "drop_caches", nothing)
    monkeypatch.setattr(hosted, "_clients", clients)

    section, found = await hosted.burst(run, ["a b", "c d"])

    started = 0.001  # the clock once the replicas were first counted
    assert section["to_serve_s"] == pytest.approx(0.062 - started, abs=0.03)
    assert set(section["p99_ms"]) == set(gates.CLASSES)
    assert {cls for cls, _ in searched} == set(gates.CLASSES)
    by = Counter(cls for cls, _ in searched)
    assert section["searches"] == {c: by[c] for c in gates.CLASSES}
    assert section["partial"] == {"one": 0, "five": 0, "org": by["org"]}
    assert len({tag.rsplit(":", 1)[0] for _, tag in searched}) == 1
    assert [len(f) for f in found] == [1, 2]


# --- the services -------------------------------------------------------------------------
def _cloud(
    states: dict[str, list[str]],
    failing: set[str],
    seen: list[tuple[str, str]],
    primary: str | None = None,
    undeletable: frozenset[str] = frozenset(),
    terminating: int = 2,
):
    """The Cloud API: `failing` services answer 500, `undeletable` ones answer 500 to a
    delete, and `primary` refuses its delete while another service of the warehouse is
    not yet gone. A deleted service reads `terminating` `terminating` times, then is not
    found, as is a service `states` does not hold. A service's endpoints are at its id's
    host, public and private link."""
    gone_after: dict[str, int] = {}

    def gone(service: str) -> bool:
        return gone_after.get(service, 1) <= 0

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/organizations/org-1/services/")
        service = path.split("/")[0]
        seen.append((request.method, path))
        assert request.headers["authorization"].startswith("Basic ")
        if service in failing:
            return httpx.Response(500, json={"error": "down"})
        if service not in states:
            return httpx.Response(404, json={"error": "not found"})
        if request.method == "PATCH":
            assert json.loads(request.content) == {"command": "stop"}
            return httpx.Response(200, json={"result": {}})
        if request.method == "GET":
            if service in gone_after:
                if gone(service):
                    return httpx.Response(404, json={"error": "not found"})
                gone_after[service] -= 1
                return httpx.Response(200, json={"result": {"state": "terminating"}})
            left = states[service]
            state = left.pop(0) if len(left) > 1 else left[0]
            endpoints = [
                {"protocol": "https", "host": f"{service}.us-east-1.aws.cloud", "port": 8443},
                {"protocol": "nativesecure", "host": f"{service}.vpce.cloud", "port": 9440},
            ]
            return httpx.Response(200, json={"result": {"state": state, "endpoints": endpoints}})
        if service in undeletable:
            return httpx.Response(500, json={"error": "down"})
        if service == primary and any(not gone(s) for s in states if s != service):
            return httpx.Response(409, json={"error": "delete the other services first"})
        gone_after[service] = terminating
        return httpx.Response(200, json={"result": {}})

    return httpx.MockTransport(handler)


@pytest.mark.usefixtures("cloud_key")
async def test_each_service_is_stopped_then_deleted_last_named_first(monkeypatch, capsys) -> None:
    monkeypatch.setattr(hosted, "STATE_POLL_S", 0.0)
    seen: list[tuple[str, str]] = []
    states = {"svc-w": ["stopping", "stopping", "stopped"], "svc-s": ["stopped"]}
    transport = _cloud(states, {"svc-x"}, seen, primary="svc-w")

    left = await hosted.drop_services("org-1", ["svc-w", "svc-x", "svc-s"], transport)

    assert left == ["svc-x"]
    # Each delete waits for its service to be gone, so the primary's comes after.
    assert seen == [
        ("PATCH", "svc-w/state"),
        ("GET", "svc-w"),
        ("GET", "svc-w"),
        ("GET", "svc-w"),
        ("PATCH", "svc-x/state"),
        ("PATCH", "svc-s/state"),
        ("GET", "svc-s"),
        ("DELETE", "svc-s"),
        ("GET", "svc-s"),
        ("GET", "svc-s"),
        ("GET", "svc-s"),
        ("DELETE", "svc-w"),
        ("GET", "svc-w"),
        ("GET", "svc-w"),
        ("GET", "svc-w"),
    ]
    assert "service svc-x: HTTPStatusError" in capsys.readouterr().err


@pytest.mark.usefixtures("cloud_key")
async def test_a_primary_named_last_is_deleted_once_the_others_are_gone(monkeypatch) -> None:
    monkeypatch.setattr(hosted, "STATE_POLL_S", 0.0)
    seen: list[tuple[str, str]] = []
    states = {"svc-r": ["stopped"], "svc-q": ["stopped"], "svc-p": ["stopped"]}
    transport = _cloud(states, set(), seen, primary="svc-p")

    left = await hosted.drop_services("org-1", ["svc-r", "svc-q", "svc-p"], transport)

    assert left == []
    deletes = [path for method, path in seen if method == "DELETE"]
    assert deletes == ["svc-p", "svc-q", "svc-r", "svc-p"]


@pytest.mark.usefixtures("cloud_key")
async def test_a_delete_that_never_finishes_is_left_and_its_primary_with_it(
    monkeypatch, capsys
) -> None:
    monkeypatch.setattr(hosted, "STATE_POLL_S", 0.0)
    monkeypatch.setattr(hosted, "DELETE_WAIT_S", -1.0)
    seen: list[tuple[str, str]] = []
    states = {"svc-p": ["stopped"], "svc-q": ["stopped"]}
    # svc-q's delete is taken, but it stays terminating past the wait: svc-p waits on it.
    transport = _cloud(states, set(), seen, primary="svc-p", terminating=10**6)

    left = await hosted.drop_services("org-1", ["svc-p", "svc-q"], transport)

    assert sorted(left) == ["svc-p", "svc-q"]
    err = capsys.readouterr().err
    assert "service svc-q: TimeoutError: service svc-q was not terminated" in err
    assert "service svc-p: HTTPStatusError" in err


@pytest.mark.usefixtures("cloud_key")
async def test_deletes_refused_with_no_progress_are_left(monkeypatch, capsys) -> None:
    monkeypatch.setattr(hosted, "STATE_POLL_S", 0.0)
    seen: list[tuple[str, str]] = []
    states = {"svc-p": ["stopped"], "svc-q": ["stopped"]}
    # svc-q stops, then fails its delete: svc-p waits on it.
    transport = _cloud(states, set(), seen, primary="svc-p", undeletable=frozenset({"svc-q"}))

    left = await hosted.drop_services("org-1", ["svc-p", "svc-q"], transport)

    assert sorted(left) == ["svc-p", "svc-q"]
    assert [path for method, path in seen if method == "DELETE"] == ["svc-q", "svc-p"]
    err = capsys.readouterr().err
    assert "service svc-p: HTTPStatusError" in err and "service svc-q: HTTPStatusError" in err


@pytest.mark.usefixtures("cloud_key")
async def test_a_service_the_api_no_longer_finds_is_gone_and_not_deleted(
    monkeypatch, capsys
) -> None:
    monkeypatch.setattr(hosted, "STATE_POLL_S", 0.0)
    seen: list[tuple[str, str]] = []
    # svc-s was deleted after its drop stopped waiting, or before the drop saved its record.
    transport = _cloud({"svc-w": ["stopped"]}, set(), seen, primary="svc-w")
    drop = hosted.drop_services
    monkeypatch.setattr(hosted, "drop_services", functools.partial(drop, transport=transport))
    kept = {"cloud_org": "org-1", "services": {"svc-w": 5.0, "svc-s": 4.0}, "at": time.time()}
    results: dict[str, Any] = {"kept": kept}

    # The record ends, so `guard` and `drop` stop retrying it.
    assert await hosted.drop_kept(results) == []

    assert "kept" not in results
    assert [path for method, path in seen if method == "DELETE"] == ["svc-w"]
    assert "service svc-s is gone already" in capsys.readouterr().err


@pytest.mark.usefixtures("cloud_key")
async def test_each_service_is_read_and_must_be_the_runs_writer_or_search() -> None:
    seen: list[tuple[str, str]] = []
    running = {"svc-w": ["running"], "svc-s": ["running"], "svc-prod": ["running"]}
    transport = _cloud(running, {"svc-down"}, seen)
    # The writer at its public host, the search service at its private link host.
    writer, search = "svc-w.us-east-1.aws.cloud:8443", "svc-s.vpce.cloud:9440"

    async def refusal(*services: str) -> str | None:
        return await hosted.service_refusal("org-1", services, writer, search, transport)

    assert await refusal("svc-w", "svc-s") is None
    # Read only: nothing is stopped or deleted.
    assert seen == [("GET", "svc-w"), ("GET", "svc-s")]

    # A mistyped id, which a drop would take for gone while the service meant runs on.
    assert await refusal("svc-w-typo", "svc-s") == (
        "the Cloud API finds no service svc-w-typo in org-1: --service"
    )
    found = await refusal("svc-w", "svc-down")
    assert found is not None
    assert found.startswith("the Cloud API did not read service svc-down: HTTPStatusError")
    # Another service of the org, which a drop would delete while the run's runs on.
    assert await refusal("svc-prod", "svc-s") == (
        f"service svc-prod is not --writer {writer}'s: --service names the insert service "
        "(--writer's) first, then the search service (--search's)"
    )
    assert await refusal("svc-w", "svc-prod") == (
        f"service svc-prod is not --search {search}'s: --service names the insert service "
        "(--writer's) first, then the search service (--search's)"
    )
    # The search service first, which the delete order would take for the insert service.
    assert (await refusal("svc-s", "svc-w") or "").startswith("service svc-s is not --writer")
    # A service left out, or one more, is refused before any read.
    del seen[:]
    want = (
        "--service names each service the run uses, 2 here: the insert service (--writer's) "
        "first, then the search service (--search's)"
    )
    assert await refusal("svc-w") == want
    assert await refusal("svc-w", "svc-s", "svc-prod") == want
    assert seen == []
    # A writer that also serves the searches is the run's one service.
    found = await hosted.service_refusal("org-1", ["svc-w"], writer, writer, transport)
    assert found is None
    found = await hosted.service_refusal("org-1", ["svc-w", "svc-s"], writer, writer, transport)
    assert found == (
        "--service names each service the run uses, 1 here: the one service --writer and "
        "--search share"
    )


@pytest.mark.usefixtures("cloud_key")
async def test_a_service_read_with_no_endpoints_or_an_unreadable_body_is_refused() -> None:
    bodies = {
        "svc-bare": httpx.Response(200, json={"result": {"state": "running"}}),
        "svc-html": httpx.Response(200, text="<html>maintenance</html>"),
        "svc-other": httpx.Response(200, json={"error": "shape"}),
    }
    transport = httpx.MockTransport(lambda r: bodies[r.url.path.rsplit("/", 1)[-1]])
    writer = "svc-w.us-east-1.aws.cloud:8443"

    # No endpoints matches no host; a body with no service in it is a read that failed.
    async def refusal(service: str) -> str:
        return await hosted.service_refusal("org-1", [service], writer, writer, transport) or ""

    assert await refusal("svc-bare") == (
        f"service svc-bare is not --writer {writer}'s: --service names the one service "
        "--writer and --search share"
    )
    assert (await refusal("svc-html")).startswith(
        "the Cloud API did not read service svc-html: JSONDecodeError"
    )
    assert (await refusal("svc-other")).startswith(
        "the Cloud API did not read service svc-other: KeyError"
    )


@pytest.mark.usefixtures("cloud_key")
async def test_the_org_and_each_service_id_reach_the_cloud_api_as_one_path_segment(
    monkeypatch,
) -> None:
    monkeypatch.setattr(hosted, "STATE_POLL_S", 0.0)
    # Unquoted, `abc/backups` reads a sub-resource of `abc` and `..` the organization.
    quoted = {"abc/backups": "abc%2Fbackups", "a?b": "a%3Fb", "..": "%2E%2E"}
    prefix = "/v1/organizations/o%2Fp/services/"
    seen: list[tuple[str, str]] = []
    deleted: set[str] = set()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode()
        assert path.startswith(prefix), path
        seen.append((request.method, path.removeprefix(prefix)))
        service = path.removeprefix(prefix).partition("/")[0]
        if request.method == "DELETE":
            deleted.add(service)
        elif request.method == "GET" and service in deleted:
            return httpx.Response(404, json={"error": "not found"})
        endpoints = [{"protocol": "https", "host": "w.cloud", "port": 8443}]
        return httpx.Response(200, json={"result": {"state": "stopped", "endpoints": endpoints}})

    transport = httpx.MockTransport(handler)
    for service in quoted:
        found = await hosted.service_refusal("o/p", [service], "w.cloud:1", "w.cloud:1", transport)
        assert found is None
    assert await hosted.drop_services("o/p", list(quoted), transport) == []

    ids = list(quoted.values())
    assert seen == [
        *(("GET", q) for q in ids),
        *(step for q in ids for step in (("PATCH", f"{q}/state"), ("GET", q))),
        *(step for q in ids[::-1] for step in (("DELETE", q), ("GET", q))),
    ]


def test_a_service_serves_an_endpoint_at_its_hosts_first_label_on_any_port() -> None:
    endpoints = [{"protocol": "https", "host": "abc1.us-east-1.aws.cloud", "port": 8443}]

    assert cloud.serves(endpoints, "abc1.us-east-1.aws.cloud:8443")
    assert cloud.serves(endpoints, "ABC1.us-east-1.aws.cloud")
    # A private link host shares the service's label and not its port.
    assert cloud.serves(endpoints, "abc1.vpce.us-east-1.aws.cloud:9440")
    assert not cloud.serves(endpoints, "abc12.us-east-1.aws.cloud:8443")
    assert not cloud.serves([], "abc1.us-east-1.aws.cloud:8443")


def test_an_id_is_one_cloud_api_path_segment_dots_included() -> None:
    assert cloud.segment("abc-1") == "abc-1"
    assert cloud.segment("abc/backups") == "abc%2Fbackups"
    assert cloud.segment("..") == "%2E%2E"
    assert cloud.segment("a.b?c#d") == "a%2Eb%3Fc%23d"


@pytest.mark.usefixtures("cloud_key")
async def test_a_service_that_never_stops_is_left_and_not_deleted(monkeypatch) -> None:
    monkeypatch.setattr(hosted, "STATE_POLL_S", 0.0)
    monkeypatch.setattr(hosted, "STOP_WAIT_S", -1.0)
    seen: list[tuple[str, str]] = []

    left = await hosted.drop_services(
        "org-1", ["svc-w"], _cloud({"svc-w": ["stopping"]}, set(), seen)
    )

    assert left == ["svc-w"]
    assert ("DELETE", "svc-w") not in seen


@pytest.fixture
def stubbed_stack(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[str]]]:
    """Rung H1's stack stubbed out: the drops it asks for, each leaving the search
    service."""
    dropped: list[tuple[str, list[str]]] = []

    async def nothing(*_: Any) -> None:
        return None

    async def register(stack: load.Stack, count: int, *, resume: bool) -> list[int]:
        assert count == hosted.SHARDS["H1"]
        return [3]

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[None]:
        yield

    async def drop(org: str, services: list[str]) -> list[str]:
        dropped.append((org, list(services)))
        return ["svc-s"]

    monkeypatch.setattr(pg, "open_pool", nothing)
    monkeypatch.setattr(pg, "close_pool", nothing)
    cell = SimpleNamespace(connect=nothing, disconnect=nothing)
    monkeypatch.setattr(ch, "get_client", lambda: cell)
    monkeypatch.setattr(ch, "disconnect_content_shard_clients", nothing)
    monkeypatch.setattr(load, "register", register)
    monkeypatch.setattr(load, "writing", writing)
    monkeypatch.setattr(hosted, "drop_services", drop)
    return dropped


def _spent(hours: float = 0.0) -> dict[str, Any]:
    what = f"rung H1, real corpus, {', '.join(gates.LEGS['H1'])}"
    return {"what": what, "hours": hours, "dollars": round(hours * 9, 2)}


async def test_a_run_that_fails_saves_what_it_measured_and_drops_its_services(
    stubbed_stack, monkeypatch, capsys
) -> None:
    saved: list[dict[str, Any]] = []

    async def failing(args, shards, results, save, keep, *, points) -> None:
        results["loaded"] = {"documents": 10}
        save(dict(results))
        raise RuntimeError("the filtered leg failed")

    monkeypatch.setattr(hosted, "_on_stack", failing)
    args = _args(*READY, "--writer", "w:1", "--search", "s:1")

    with pytest.raises(RuntimeError, match="the filtered leg failed"):
        await hosted.rung(args, lambda r: saved.append(json.loads(json.dumps(r))), list)

    assert stubbed_stack == [("org-1", ["svc-w", "svc-s"])]
    # Saved before it spends and while it runs with its start and what it runs on, which its
    # spend replaces.
    for running in saved[:2]:
        assert running.pop("started_at") == pytest.approx(time.time(), abs=60)
        assert running.pop("running") == RUNNING
    capped = {"rung": "H1", "spend_cap": {"usd": 5000.0}}
    loaded = {**capped, "loaded": {"documents": 10}}
    # Its services are kept over its drop, and the one the drop left standing from the run's
    # end, at its price, with no endpoints: `drop` and `guard` find it.
    at = saved[-1]["kept"]["at"]
    assert abs(at - time.time()) < 60
    every = {"cloud_org": "org-1", "services": {"svc-w": 5.0, "svc-s": 4.0}, "at": at}
    assert saved == [
        capped,
        loaded,
        {**loaded, "spend": [_spent()], "kept": every},
        {**loaded, "spend": [_spent()], "kept": {**every, "services": {"svc-s": 4.0}}},
    ]
    err = capsys.readouterr().err
    assert "spend: 0.00 dollars over 0.00 h" in err
    assert "services NOT dropped, kept for `content_scale.py drop` and `guard`: svc-s" in err


async def test_a_run_that_ends_saves_its_results_and_spend_and_keeps_its_points(
    stubbed_stack, monkeypatch
) -> None:
    saved: list[dict[str, Any]] = []
    kept: list[Any] = []
    point = (fits.Point(fits.SELF_HOSTED, 1e5, np.zeros((1, 2, 1), dtype=np.float32)), {})

    async def ended(args, shards, results, save, keep, *, points) -> None:
        assert shards == [3]
        keep([point])
        results["latency"] = {"head_check_ms": 4.0}

    monkeypatch.setattr(hosted, "_on_stack", ended)
    args = _args(*READY, "--writer", "w:1", "--search", "s:1")

    results = await hosted.rung(
        args, lambda r: saved.append(json.loads(json.dumps(r))), kept.append
    )

    measured = {
        "rung": "H1",
        "spend_cap": {"usd": 5000.0},
        "latency": {"head_check_ms": 4.0},
        "spend": [_spent()],
    }
    started = saved.pop(0)
    assert started.pop("started_at") == pytest.approx(time.time(), abs=60)
    assert started == {"rung": "H1", "spend_cap": {"usd": 5000.0}, "running": RUNNING}
    # Saved before the drop with every service kept, then with the one it left standing.
    every = {"cloud_org": "org-1", "services": RUNNING["services"], "at": saved[-1]["kept"]["at"]}
    standing = {**every, "services": {"svc-s": 4.0}}
    assert saved == [{**measured, "kept": every}, {**measured, "kept": standing}]
    assert results == saved[-1]
    assert kept == [[point]]
    assert stubbed_stack == [("org-1", ["svc-w", "svc-s"])]


async def test_a_run_s_services_stay_recorded_until_its_own_drop_took_them(
    stubbed_stack, monkeypatch
) -> None:
    saved: list[dict[str, Any]] = []

    async def killable_drop(org: str, services: list[str]) -> list[str]:
        # A run killed here, in the drop's waits on Cloud, leaves them to `drop` and `guard`.
        [before] = [r for r in saved if "kept" in r]
        assert before["kept"]["services"] == {"svc-w": 5.0, "svc-s": 4.0}
        assert "started_at" not in before and "running" not in before
        return []

    async def ended(args, shards, results, save, keep, *, points) -> None:
        return None

    monkeypatch.setattr(hosted, "_on_stack", ended)
    monkeypatch.setattr(hosted, "drop_services", killable_drop)

    results = await hosted.rung(
        _args(*READY, "--writer", "w:1", "--search", "s:1"),
        lambda r: saved.append(json.loads(json.dumps(r))),
        list,
    )

    assert "kept" not in results and saved[-1] == results


async def test_kept_services_are_dropped_later_each_with_its_hours_at_its_price(
    stubbed_stack, monkeypatch, capsys
) -> None:
    async def ended(args, shards, results, save, keep, *, points) -> None:
        return None

    monkeypatch.setattr(hosted, "_on_stack", ended)
    args = _args(*READY, "--writer", "w:1", "--search", "s:1", "--keep-services")

    results = await hosted.rung(args, lambda _: None, lambda _: None)

    assert stubbed_stack == []
    kept = json.loads(json.dumps(results["kept"]))
    assert (kept["cloud_org"], kept["services"]) == ("org-1", {"svc-w": 5.0, "svc-s": 4.0})
    # The suites on the kept services reach its shard by these.
    assert (kept["writer"], kept["search"], kept["database"]) == ("w:1", "s:1", "content_ladder")
    assert results["spend_cap"] == {"usd": 5000.0}
    assert "run `content_scale.py guard`" in capsys.readouterr().err

    # Two hours on, the drop leaves the search service: both services' two hours are spent at
    # their prices, and the search service stays kept from then, with the endpoints.
    now = kept["at"] + 7200
    monkeypatch.setattr(hosted, "time", SimpleNamespace(time=lambda: now))
    assert await hosted.drop_kept(results) == ["svc-s"]
    assert stubbed_stack == [("org-1", ["svc-w", "svc-s"])]
    assert results["spend"][1] == {
        "what": "services kept until dropped: svc-w, svc-s",
        "hours": 2.0,
        "dollars": 18.0,
    }
    assert results["kept"] == {**kept, "services": {"svc-s": 4.0}, "at": now}

    async def all_dropped(org: str, services: list[str]) -> list[str]:
        stubbed_stack.append((org, list(services)))
        return []

    monkeypatch.setattr(hosted, "drop_services", all_dropped)
    monkeypatch.setattr(hosted, "time", SimpleNamespace(time=lambda: now + 360))
    assert await hosted.drop_kept(results) == []
    assert stubbed_stack[-1] == ("org-1", ["svc-s"])
    # Its hours since the last drop, at its own price.
    assert (results["spend"][2]["hours"], results["spend"][2]["dollars"]) == (0.1, 0.4)
    assert "kept" not in results


async def test_a_drop_of_one_service_keeps_the_others_and_no_two_entries_hold_an_hour(
    monkeypatch,
) -> None:
    dropped: list[list[str]] = []

    async def drop(org: str, services: list[str]) -> list[str]:
        dropped.append(list(services))
        return []

    now = [3 * 3600.0]
    monkeypatch.setattr(hosted, "drop_services", drop)
    monkeypatch.setattr(hosted, "time", SimpleNamespace(time=lambda: now[0]))
    kept = {
        "cloud_org": "org-1",
        "services": {"svc-w": 5.0, "svc-s": 4.0},
        "at": 0.0,
        "writer": "w:1",
        "search": "s:1",
        "database": "content_ladder",
    }
    results: dict[str, Any] = {"rung": "H1", "spend": [_spent(1.0)], "kept": dict(kept)}

    assert await hosted.drop_kept(results, ["svc-s"]) == []

    assert dropped == [["svc-s"]]
    both = "services kept until dropped: svc-w, svc-s"
    assert results["spend"] == [_spent(1.0), {"what": both, "hours": 3.0, "dollars": 27.0}]
    # The migration suite runs on the writer alone, at the endpoints the run kept.
    assert results["kept"] == {**kept, "services": {"svc-w": 5.0}, "at": now[0]}

    # The writer two hours later: five hours kept in all, $37 of them, beside the run's.
    now[0] = 5 * 3600.0
    assert await hosted.drop_kept(results) == []
    assert results["spend"][-1] == {
        "what": "services kept until dropped: svc-w",
        "hours": 2.0,
        "dollars": 10.0,
    }
    assert "kept" not in results
    found = gates.spend("H1", {"spend": results["spend"]}, gates.Model())
    assert found.checks[0].detail.startswith("$46 over 6.0 h")


@pytest.mark.usefixtures("cloud_key")
def test_a_drop_is_refused_without_kept_services_a_recorded_id_or_a_key(monkeypatch) -> None:
    kept = {"kept": {"services": {"svc-w": 5.0, "svc-s": 4.0}}}
    assert hosted.drop_refusal({"rung": "H1"}) == "the run kept no services"
    assert hosted.drop_refusal(kept) is None
    assert hosted.drop_refusal(kept, ["svc-s"]) is None
    # A drop acts on the ids the run recorded alone, never on a name or a prefix.
    assert hosted.drop_refusal(kept, ["svc-s", "svc", "svc-w-2"]) == (
        "the run kept no service svc, svc-w-2: a drop takes only the ids it recorded"
    )
    # Cloud deletes the first service only once the others are gone: alone, it would be
    # stopped and left standing.
    assert hosted.drop_refusal(kept, ["svc-w"]) == (
        "Cloud deletes the first service the run recorded, svc-w, only once the others are "
        "gone: drop svc-s first, or with it"
    )
    assert hosted.drop_refusal(kept, ["svc-w", "svc-s"]) is None
    assert hosted.drop_refusal({"kept": {"services": {"svc-w": 5.0}}}, ["svc-w"]) is None
    monkeypatch.delenv(hosted.CLOUD_KEY[0])
    assert hosted.CLOUD_KEY[0] in hosted.drop_refusal(kept)


@pytest.mark.usefixtures("cloud_key")
def test_a_run_is_refused_without_a_spend_cap_or_with_its_services_priced_past_its_price(
    tmp_path, capsys
) -> None:
    texts = _texts(tmp_path, {"text": "a b", "path": "repo/a.md"})
    model = _file(tmp_path, "model.json", {"narrowest_draws": 40})
    corpus_and_model = ["--texts", texts, "--model", model]
    assert hosted.refusal(_args(*READY, *corpus_and_model)) is None
    uncapped = [*SERVICES, "--hourly-usd", "9", *corpus_and_model]
    for rung, legs in (("H1", []), ("H2", ["--leg", "org"])):
        assert hosted.refusal(_args(*uncapped, *legs, rung=rung)) == (
            "it stops and drops its services at a spend cap: --spend-cap-usd"
        )
    priced_past = [*SERVICES, "--hourly-usd", "8", "--spend-cap-usd", "50", *corpus_and_model]
    assert hosted.refusal(_args(*priced_past)) == (
        "the services' prices, $9.00 an hour, pass --hourly-usd"
    )
    # Prices that add up to --hourly-usd pass, though 1.1 + 2.2 is 3.3000000000000003.
    summed = ["--cloud-org", "org-1", "--service", "svc-w=1.1", "--service", "svc-s=2.2"]
    summed += ["--hourly-usd", "3.3", "--spend-cap-usd", "50", *corpus_and_model]
    assert hosted.refusal(_args(*summed)) is None
    # Each service is named with its price an hour, and once.
    for service in ("svc-w", "svc-w=", "svc-w=0", "svc-w=-1", "=4", "svc-w=nan"):
        with pytest.raises(SystemExit):
            _args("--service", service)
    capsys.readouterr()
    with pytest.raises(SystemExit):
        _args("--service", "svc-w=5", "--service", "svc-w=4")
    assert "--service svc-w: each service is named once" in capsys.readouterr().err


def test_the_meter_counts_every_spend_entry_and_each_kept_services_hours_at_its_price() -> None:
    kept = {"services": {"svc-w": 5.0, "svc-s": 4.0}, "at": 3600.0}
    results = {"spend": [_spent(1.0)], "kept": kept}
    answers = {"spend": [{"what": "the agents' model calls", "hours": 0.0, "dollars": 2.5}]}

    assert hosted.metered(results, [answers], 3 * 3600.0) == 9.0 + 2.5 + 2 * 9.0
    assert hosted.metered({"spend": [_spent(1.0)]}, [{}], 3 * 3600.0) == 9.0


async def test_the_cap_is_read_before_the_work_starts_and_while_it_runs(monkeypatch) -> None:
    monkeypatch.setattr(hosted, "METER_S", 0.01)
    started: list[str] = []

    async def work() -> str:
        started.append("work")
        return "done"

    with pytest.raises(hosted.CapReached, match=r"\$12\.00, reached --spend-cap-usd 10\.00"):
        await hosted.capped(work, lambda: 12.0, 10.0)
    assert started == []
    assert await hosted.capped(work, lambda: 9.0, 10.0) == "done"

    # Cancelled at the cap, the work's own exits run before CapReached reaches the caller,
    # and an exit that fails does not hide it.
    readings = iter([0.0, 5.0, 11.0])
    exits: list[str] = []

    async def forever() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            exits.append("cancelled")
            raise RuntimeError("a loader did not stop")

    with pytest.raises(hosted.CapReached) as reached:
        await hosted.capped(forever, lambda: next(readings), 10.0)
    assert exits == ["cancelled"] and reached.value.dollars == 11.0


@pytest.mark.parametrize("keeping", [False, True], ids=["dropped", "kept"])
def test_a_run_stops_at_its_spend_cap_saves_drops_its_services_and_exits_nonzero(
    keeping, stubbed_stack, monkeypatch, tmp_path, capsys
) -> None:
    async def forever(args, shards, results, save, keep, *, points) -> None:
        results["loaded"] = {"documents": 10}
        save(results)
        await asyncio.Event().wait()

    # An hour at each reading of the clock.
    readings = iter(range(100))
    clock = SimpleNamespace(monotonic=lambda: 3600.0 * next(readings), time=lambda: 0.0)
    monkeypatch.setattr(hosted, "_on_stack", forever)
    monkeypatch.setattr(hosted, "METER_S", 0.01)
    monkeypatch.setattr(hosted, "time", clock)
    monkeypatch.setattr(cli, "_refused", lambda args: None)
    monkeypatch.chdir(tmp_path)
    capped = [*SERVICES, "--hourly-usd", "9", "--spend-cap-usd", "20"]
    kept = ["--keep-services"] if keeping else []
    args = _args(*capped, "--writer", "w:1", "--search", "s:1", *kept)

    assert cli.run(args) == 1

    # The services it named are dropped, even when it was to keep them, and the one the drop
    # left standing is kept for `drop` and the guard, with no endpoints.
    assert stubbed_stack == [("org-1", ["svc-w", "svc-s"])]
    saved = json.loads((tmp_path / "h.json").read_text())
    assert saved["loaded"] == {"documents": 10}
    assert saved["kept"] == {"cloud_org": "org-1", "services": {"svc-s": 4.0}, "at": 0.0}
    assert saved["spend_cap"]["usd"] == 20.0 and saved["spend_cap"]["reached"] >= 20.0
    [spent] = saved["spend"]
    assert spent["dollars"] >= saved["spend_cap"]["reached"]
    assert "stopped at the spend cap: its spend, $" in capsys.readouterr().err


@pytest.mark.usefixtures("cloud_key")
async def test_the_caps_stop_and_a_drop_delete_the_recorded_ids_and_no_other(monkeypatch) -> None:
    monkeypatch.setattr(hosted, "STATE_POLL_S", 0.0)
    seen: list[tuple[str, str]] = []
    # The organization holds other services whose names share the run's ids.
    names = ("svc-w", "svc-s", "svc-w-2", "svc-s-old", "svc")
    drop = hosted.drop_services
    transport = _cloud({name: ["stopped"] for name in names}, set(), seen)
    monkeypatch.setattr(hosted, "drop_services", functools.partial(drop, transport=transport))
    # A resumed run whose earlier spend is past its cap stops before its work starts.
    args = _args(*SERVICES, "--hourly-usd", "9", "--spend-cap-usd", "5", "--writer", "w:1")
    with pytest.raises(hosted.CapReached):
        await hosted.rung(args, lambda _: None, list, earlier={"spend": [_spent(1.0)]})
    assert {path.split("/")[0] for _, path in seen} == {"svc-w", "svc-s"}

    # A drop of one kept service, on the organization as it was.
    seen.clear()
    transport = _cloud({name: ["stopped"] for name in names}, set(), seen)
    monkeypatch.setattr(hosted, "drop_services", functools.partial(drop, transport=transport))
    kept = {"cloud_org": "org-1", "services": {"svc-w": 5.0, "svc-s": 4.0}, "at": time.time()}
    assert await hosted.drop_kept({"kept": kept}, ["svc-s"]) == []
    assert {path.split("/")[0] for _, path in seen} == {"svc-s"}


async def test_a_resumed_run_keeps_what_the_run_it_resumes_measured_and_its_kept_hours(
    stubbed_stack, monkeypatch
) -> None:
    point = (fits.Point(fits.SELF_HOSTED, 1e5, np.zeros((1, 2, 1), dtype=np.float32)), {})
    registered: list[bool] = []
    seen: dict[str, Any] = {}

    async def register(stack: load.Stack, count: int, *, resume: bool) -> list[int]:
        registered.append(resume)
        return [3]

    async def resumed(args, shards, results, save, keep, *, points) -> None:
        seen.update(results=json.loads(json.dumps(results)), points=points)

    monkeypatch.setattr(load, "register", register)
    monkeypatch.setattr(hosted, "_on_stack", resumed)
    kept = {"cloud_org": "org-1", "services": {"svc-w": 9.0}, "at": time.time() - 7200}
    earlier = {"rung": "H1", "loaded": {"documents": 10}, "spend": [_spent(1.0)], "kept": kept}
    args = _args(*READY, "--writer", "w:1", "--search", "s:1", "--resume")

    results = await hosted.rung(args, lambda _: None, list, earlier=earlier, points=[point])

    assert registered == [True] and seen["points"] == [point]
    assert seen["results"]["loaded"] == {"documents": 10} and "kept" not in seen["results"]
    [before, held] = seen["results"]["spend"]
    assert before == _spent(1.0) and held["what"] == "services kept until the run resumed"
    assert held["hours"] == pytest.approx(2.0, abs=0.01)
    assert held["dollars"] == pytest.approx(18.0, abs=0.1)
    assert results["spend"][:2] == [before, held] and len(results["spend"]) == 3
    assert earlier["kept"] == kept
    # The run saved its start with its results until its spend replaced it.
    assert seen["results"]["started_at"] == pytest.approx(time.time(), abs=60)
    assert "started_at" not in results


# At the rate the killed run recorded, as `drop` and `guard` price its hours, or at this
# run's 9 dollars an hour when its results name no `running`.
@pytest.mark.parametrize(
    ("record", "dollars"),
    [({"running": {**RUNNING, "hourly_usd": 7.0}}, 21.0), ({}, 27.0)],
    ids=["recorded", "unrecorded"],
)
async def test_a_resumed_run_adds_the_hours_of_a_run_killed_before_its_spend(
    stubbed_stack, monkeypatch, record, dollars
) -> None:
    seen: dict[str, Any] = {}

    async def resumed(args, shards, results, save, keep, *, points) -> None:
        seen.update(json.loads(json.dumps(results)))

    monkeypatch.setattr(hosted, "_on_stack", resumed)
    # What the results of a run killed three hours ago hold: its start, with or without
    # what it ran on, and neither its spend nor kept services, which it logs on its way out.
    earlier = {
        "rung": "H1",
        "loaded": {"documents": 10},
        "started_at": time.time() - 3 * 3600,
        **record,
    }

    results = await hosted.rung(
        _args(*READY, "--writer", "w:1", "--search", "s:1", "--resume"),
        lambda _: None,
        list,
        earlier=earlier,
    )

    [gone] = seen["spend"]
    assert gone["what"] == "services of a run killed before its spend, until the run resumed"
    assert gone["hours"] == pytest.approx(3.0, abs=0.01)
    assert gone["dollars"] == pytest.approx(dollars, abs=0.1)
    # The resumed run records what it runs on in place of the killed run's record.
    assert seen["started_at"] > earlier["started_at"]
    assert seen["running"] == RUNNING
    assert results["spend"][0] == gone and len(results["spend"]) == 2
    assert "started_at" not in results and "running" not in results
    # Kept only as the stubbed drop left the search service standing.
    assert results["kept"]["services"] == {"svc-s": 4.0}


# --- rung H2 ------------------------------------------------------------------------------
def _h2_run(**args: Any) -> hosted.Run:
    run = _run(**args)
    run.args.rung = "H2"
    return run


async def test_h2_places_a_shard_a_namespace_and_h1_one_shard(monkeypatch) -> None:
    placed: list[tuple[int, tuple[str, ...], str | None]] = []

    async def place(shard: int, namespaces=load.NAMESPACES, org=None):
        placed.append((shard, tuple(namespaces), org))
        return {ns: SimpleNamespace(shard=shard) for ns in namespaces}

    monkeypatch.setattr(load, "place", place)
    shards = list(range(10, 10 + len(load.NAMESPACES)))

    found = await hosted.placed(shards, load.neighbour(2))

    assert placed == [
        (s, (ns,), load.neighbour(2)) for ns, s in zip(load.NAMESPACES, shards, strict=True)
    ]
    assert {ns: e.shard for ns, e in found.items()} == dict(
        zip(load.NAMESPACES, shards, strict=True)
    )
    placed.clear()
    await hosted.placed([3])
    assert placed == [(3, load.NAMESPACES, None)]
    with pytest.raises(ValueError):
        await hosted.placed(shards[:2])


async def test_each_neighbour_holds_the_documents_below_the_loads_copy_mark(monkeypatch) -> None:
    written: list[tuple[str, str, list[int]]] = []
    chunks: Counter[str] = Counter()

    async def write_batch(entry, docs, layout):
        written.append((entry.org, entry.namespace, [d.index for d in docs]))
        chunks[entry.org] += sum(len(d.texts) for d in docs)
        return load.Loaded(documents=len(docs), chunks=sum(len(d.texts) for d in docs))

    async def at_mark(n: int) -> None:
        raise AssertionError("no checkpoint was asked for")

    monkeypatch.setattr(load, "write_batch", write_batch)
    run = _h2_run()
    run.copy_below = 12
    orgs = [load.neighbour(1), load.neighbour(2)]
    run.entries = {ns: SimpleNamespace(org=load.ORG, namespace=ns) for ns in load.NAMESPACES}
    run.neighbours = {
        org: {ns: SimpleNamespace(org=org, namespace=ns) for ns in load.NAMESPACES} for org in orgs
    }

    loaded = await hosted.load_corpus(run, FEED, (), at_mark)

    assert loaded["documents"] == 40
    assert run.chunks == loaded["chunks"] == chunks[load.ORG]
    assert run.mirrored == {org: 12 for org in orgs}
    # The neighbours' chunk rows, which the cost leg adds to the load's own.
    assert run.copies == chunks[orgs[0]] + chunks[orgs[1]] > 0
    assert chunks[orgs[0]] == chunks[orgs[1]]
    for org in orgs:
        copies = sorted(i for o, _, docs in written if o == org for i in docs)
        assert copies == list(range(12))
        for o, ns, docs in written:
            if o == org:
                assert {load.namespace_of(i) for i in docs} == {ns}


async def test_a_batch_is_told_the_documents_the_ladders_writes_did_not_land_whole(
    monkeypatch,
) -> None:
    lost = {3: "refused", 12: "vectors_dropped"}

    async def write_batch(entry, docs, layout):
        # A neighbour's copies are not the ladder's documents: their refusals are not told.
        mine = entry.org == load.ORG
        unlanded = {
            doc_address(d.uri): lost.get(d.index, "refused")
            for d in docs
            if d.index in lost or not mine
        }
        return load.Loaded(documents=len(docs), chunks=len(docs), unlanded=unlanded)

    told: list[dict[int, str]] = []

    async def landed(unlanded: Any) -> None:
        told.append(dict(unlanded))

    async def at_mark(n: int) -> None:
        raise AssertionError("no checkpoint was asked for")

    monkeypatch.setattr(load, "write_batch", write_batch)
    run = _h2_run()
    run.copy_below = 20
    org = load.neighbour(1)
    run.entries = {ns: SimpleNamespace(org=load.ORG, namespace=ns) for ns in load.NAMESPACES}
    run.neighbours = {org: {ns: SimpleNamespace(org=org, namespace=ns) for ns in load.NAMESPACES}}
    batch = replace(hosted.generator_batch(list(corpus.documents(SPEC, 0, 20))), landed=landed)

    await hosted.load_corpus(run, _feed(batch), (), at_mark)

    assert told == [lost]


async def test_an_org_point_searches_each_class_warm_and_fully_cold(monkeypatch) -> None:
    run = _h2_run()
    run.results["shards"] = 8
    saved: list[dict[str, Any]] = []
    run.save = lambda r: saved.append(json.loads(json.dumps(r)))
    passes: list[tuple[str, load.Cache, int]] = []

    async def timed(run_, cls, texts, cache):
        passes.append((cls, cache, settings.content_exhaustive_rows))
        cpu = 0.002 * run_.chunks**0.5
        found = [
            _statement("r1", "candidates", 0, cpu_s=cpu),
            _statement("r2", "candidates", 0, cpu_s=3 * cpu),
            # a hedge of the second shard's statement, cancelled once the first answered
            _statement("r1", "candidates", 5, cpu_s=cpu),
            _statement("r1", "heads", 0, cpu_s=9.0),
        ]
        ms = 100.0 * (run_.chunks / 1e6) ** 0.05
        return [
            hosted.Timed(_answer(ms * (1 + i / 100), i > 0, 8, 8 if i else 2), found)
            for i, _ in enumerate(texts)
        ]

    monkeypatch.setattr(hosted, "timed", timed)

    with hosted.overridden("content_exhaustive_rows", 0):
        for chunks in (1e6, 1e7, 1e8, 1e9):
            run.chunks = int(chunks)
            await hosted.org_point(run, int(chunks / 8))

    assert passes[:3] == [
        ("one", load.Cache.WARM, 777),
        ("one", load.Cache.WARM, 777),
        ("one", load.Cache.COLD, 777),
    ]
    assert [p[0] for p in passes[::3]] == list(gates.CLASSES) * 4
    point = run.org_points[0]
    assert (point["rows"], point["chunks"]) == (125_000, 10**6)
    warm = point["classes"]["org"]["warm"]
    assert warm["complete"] == len(run.query_texts) - 1
    assert warm["shards"] == 8
    # The candidate rounds' 2, 6 and 2 CPU-s at 10^6 chunks, the hedge's included, over the
    # shards that answered: 2 of the first search's 8, and all 8 of each other's. The heads
    # round is not counted.
    rest = [pytest.approx(1.25)] * (len(run.query_texts) - 1)
    assert warm["cpu_s"] == [pytest.approx(5.0), *rest]
    assert [len(r["org_fanout"]["points"]) for r in saved] == [1, 2, 3, 4]
    assert saved[-1]["org_fanout"]["shards"] == 8
    line = gates.org_fanout(saved[-1], gates.Model.from_json(passing_model()))
    assert not [c for c in line.checks if c.detail == "not measured"]
    assert {c.name: c for c in line.checks}["whole-org warm answers complete"].detail == (
        "4 incomplete"
    )


def test_a_search_with_no_shard_answering_has_no_cpu_a_shard() -> None:
    found = [_statement("r1", "candidates", 0, cpu_s=1.0)]

    out = hosted.org_searches(
        [hosted.Timed(_answer(900.0, False, 8, 0), found), hosted.Timed(_answer(80.0), [])]
    )

    assert out == {"ms": [900.0, 80.0], "cpu_s": [None, None], "complete": 1, "shards": 8}


def test_the_reader_reads_a_fixed_namespace_whole_and_the_narrowest_share_of_the_others() -> None:
    run = _h2_run()
    run.layouts = hosted.layouts(gates.RUNGS["H2"].documents)
    groups = run.layouts[hosted.PROPORTIONAL].groups
    assert groups == 10**7  # one a ten of its 10^8 documents
    assert run.layouts[hosted.DIRECTORY].groups == groups

    assert run.caller == load.reader(range(10_000))
    # every fixed group, and with the namespace-wide documents the narrowest share
    assert run.layouts[hosted.FIXED].groups <= 10_000
    wide = 1 / corpus.WIDE_EVERY
    assert wide + (1 - wide) * 10_000 / groups >= gates.NARROWEST
    run = _h2_run()  # at 40 documents the fixed layout's groups are the most
    assert run.caller == load.reader(range(run.layouts[hosted.FIXED].groups))


def test_a_one_or_five_namespace_search_draws_from_the_namespaces_read_whole() -> None:
    rng = np.random.default_rng(0)

    drawn = [ns for _ in range(400) for cls in ("one", "five") for ns in hosted.drawn(cls, rng)]

    assert set(drawn) == set(hosted.WHOLE_READ)
    # A reader reads the namespaces dealt in proportion and by directory through grants.
    assert set(hosted.WHOLE_READ) == set(load.NAMESPACES) - {hosted.PROPORTIONAL, hosted.DIRECTORY}
    assert hosted.drawn("org", rng) == list(load.NAMESPACES)


async def test_searches_at_the_peak_draw_classes_by_the_mix_and_count_what_failed(
    monkeypatch,
) -> None:
    run = _h2_run(peak_rate=4000.0, peak_seconds=0.05, latency_queries=1)
    seen: list[tuple[str, int]] = []
    texts: list[str] = []

    async def attempted(org, cls, namespaces, text, caller, tag):
        seen.append((cls, len(namespaces)))
        texts.append(text)
        await asyncio.sleep(0)
        if len(seen) % 10 == 0:
            return None
        return _answer(50.0, len(seen) % 7 != 0, len(namespaces), len(namespaces))

    async def replicas(client) -> int:
        return 2 + len(seen) // 50

    async def replica_cpu(client, since, until):
        assert until >= since
        return {"a": 4.0, "b": 6.5}

    async def clients(run_: Any, ns: str = hosted.FIXED) -> Any:
        return "search", "writer"

    monkeypatch.setattr(hosted, "attempted", attempted)
    monkeypatch.setattr(hosted, "replicas", replicas)
    monkeypatch.setattr(hosted, "replica_cpu", replica_cpu)
    monkeypatch.setattr(hosted, "_clients", clients)
    monkeypatch.setattr(hosted, "REPLICAS_POLL_S", 0.0)

    mix = {"one": 0.5, "five": 0.0, "org": 0.5}
    found = await hosted.at_peak(run, "E6", mix, np.random.default_rng(0))

    assert {cls for cls, _ in seen} == {"one", "org"}
    assert {(cls, n) for cls, n in seen} == {("one", 1), ("org", len(load.NAMESPACES))}
    # each query drawn from every held-out one, not the timed passes' first
    assert set(texts) == set(run.texts) and len(run.texts) > len(run.query_texts)
    assert found["errors"] == len(seen) // 10
    assert found["sent"] == len(seen)
    assert found["offered_rate"] == 4000.0
    answered = sum(c["searches"] for c in found["classes"].values())
    assert answered == len(seen) - found["errors"]
    short = sum(1 for i in range(1, len(seen) + 1) if i % 7 == 0 and i % 10 != 0)
    assert sum(c["incomplete"] for c in found["classes"].values()) == short > 0
    assert found["answered_rate"] > 0 and found["late_p99_ms"] >= 0
    assert found["replicas"] and found["replicas"][0] == 2
    assert found["replica_cpu_s"] == 6.5
    assert set(found["classes"]) == {"one", "org"}
    assert set(found["classes"]["one"]) == {"p50_ms", "p99_ms", "searches", "incomplete"}


async def test_the_victim_searches_beside_each_count_of_neighbours(monkeypatch) -> None:
    run = _h2_run(neighbour_concurrency=2, latency_queries=2)
    run.source = hosted.Source(fits.GENERATOR, corpus.queries(SPEC, 8))
    running: Counter[str] = Counter()
    beside: list[tuple[int, frozenset[str]]] = []
    counts: list[int] = []
    texts: list[str] = []

    async def attempted(org, cls, namespaces, text, caller, tag):
        if org == load.ORG:
            texts.append(text)
            beside.append((len(beside), frozenset(o for o, n in running.items() if n)))
            await asyncio.sleep(0)
            return _answer(100.0, cls != "five")
        running[org] += 1
        await asyncio.sleep(0)
        running[org] -= 1
        return None if org == load.neighbour(8) else _answer(300.0, True, 8, 8)

    @contextlib.asynccontextmanager
    async def neighbours(run_, k, seed):
        # the processes' load as tasks on this loop: each neighbour's searches until stop
        counts.append(k)
        stop = asyncio.Event()
        rng = np.random.default_rng(seed)
        tasks = [
            asyncio.create_task(
                hosted.neighbour_load(
                    load.neighbour(i),
                    [q.text for q in hosted.share(run_.source.queries, i)],
                    run_.caller,
                    stop,
                    rng,
                )
            )
            for i in range(1, k + 1)
            for _ in range(run_.args.neighbour_concurrency)
        ]
        await asyncio.sleep(0)
        found: list[int] = []
        yield found
        stop.set()
        found += await asyncio.gather(*tasks)

    monkeypatch.setattr(hosted, "attempted", attempted)
    monkeypatch.setattr(hosted, "neighbours", neighbours)
    monkeypatch.setattr(hosted, "FAILED_PAUSE_S", 0.0)

    rows = await hosted.victim(run, np.random.default_rng(0))

    assert counts == [0, *gates.NEIGHBOUR_COUNTS]
    assert set(texts) == set(run.texts) and len(run.texts) > len(run.query_texts)
    assert [r["neighbours"] for r in rows] == [0, *gates.NEIGHBOUR_COUNTS]
    per = len(gates.CLASSES) * len(run.query_texts)
    for i, k in enumerate((0, *gates.NEIGHBOUR_COUNTS)):
        seen = set().union(*(orgs for _, orgs in beside[i * per : (i + 1) * per]))
        assert seen <= {load.neighbour(j) for j in range(1, k + 1)}
    assert rows[0]["p99_ms"] == {c: 100.0 for c in gates.CLASSES}
    assert rows[0]["incomplete"] == {"one": 0, "five": len(run.query_texts), "org": 0}
    assert rows[-1]["neighbour_errors"] > 0 and rows[-2]["neighbour_errors"] == 0
    assert not running or max(running.values()) == 0


def test_each_neighbour_searches_a_share_of_the_queries_no_other_searches() -> None:
    queries = corpus.queries(SPEC, 400)

    shares = [hosted.share(queries, i) for i in range(1, max(gates.NEIGHBOUR_COUNTS) + 1)]

    assert [len(found) for found in shares] == [50] * 8
    indexes = [q.index for found in shares for q in found]
    assert sorted(indexes) == sorted(q.index for q in queries)


async def test_a_neighbours_load_draws_its_queries_at_random(monkeypatch) -> None:
    stop = asyncio.Event()
    seen: list[str] = []

    async def attempted(org, cls, namespaces, text, caller, tag):
        assert (org, cls, namespaces) == (load.neighbour(3), "org", load.NAMESPACES)
        seen.append(text)
        if len(seen) == 60:
            stop.set()
        return _answer(10.0)

    monkeypatch.setattr(hosted, "attempted", attempted)
    texts = [f"text {i}" for i in range(6)]

    failed = await hosted.neighbour_load(
        load.neighbour(3), texts, frozenset(), stop, np.random.default_rng(1)
    )

    assert failed == 0 and len(seen) == 60
    assert set(seen) == set(texts)
    assert seen[:6] != texts  # drawn, not cycled in order


def stand_in_neighbour(org, queries, caller, concurrency, *, configured, seed, stop, ready, failed):
    """A neighbour's process as `neighbours` starts it, searching nothing: ready at once,
    and reporting the searches it was told to keep running as failed once stopped."""
    i = int(org.rsplit("-", 1)[1])
    assert configured["content_exhaustive_rows"] == 4321
    assert seed == (77, i) and caller
    # its own share of the held-out queries: one in eight, from its own offset
    assert [q.index for q in queries] == [q.index for q in corpus.queries(SPEC, 20)[i - 1 :: 8]]
    ready.set()
    stop.wait(60)
    failed.value = concurrency + i


async def test_each_neighbour_runs_in_a_process_of_its_own_until_the_block_ends(
    monkeypatch,
) -> None:
    run = _h2_run(neighbour_concurrency=3)
    run.source = hosted.Source(fits.GENERATOR, corpus.queries(SPEC, 20))
    monkeypatch.setattr(settings, "content_exhaustive_rows", 4321)

    async with hosted.neighbours(run, 2, 77, target=stand_in_neighbour) as failed:
        assert failed == []

    assert failed == [3 + 1, 3 + 2]

    async with hosted.neighbours(run, 0, 77, target=stand_in_neighbour) as failed:
        pass
    assert failed == []


def exits_at_once(*args: Any, **kwargs: Any) -> None:
    raise SystemExit(5)


async def test_a_neighbour_that_exits_before_searching_stops_the_victim(monkeypatch) -> None:
    run = _h2_run(neighbour_concurrency=1)
    monkeypatch.setattr(hosted, "NEIGHBOUR_POLL_S", 0.01)

    with pytest.raises(RuntimeError, match="a neighbour's process exited with 5"):
        async with hosted.neighbours(run, 1, 0, target=exits_at_once):
            raise AssertionError("the victim never searches beside a neighbour that is gone")


async def test_a_replicas_cpu_a_second_is_read_from_every_replicas_metric_log(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "ch_cluster", "ladder")
    asked: dict[str, Any] = {}

    class Client:
        async def execute(self, sql: str) -> None:
            asked["flush"] = sql

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            asked["sql"], asked["params"] = sql, params
            return [{"host": "a", "cpu_s": 120.0}, {"host": "b", "cpu_s": 60.0}]

    found = await hosted.replica_cpu(Client(), 1000.2, 1059.5)

    assert asked["flush"] == "SYSTEM FLUSH LOGS ON CLUSTER 'ladder'"
    assert "clusterAllReplicas('ladder', system.metric_log)" in asked["sql"]
    assert asked["params"] == {"since": 1000, "until": 1060}
    assert found == {"a": 2.0, "b": 1.0}


async def test_h2s_latency_leg_gives_each_figure_its_gate_line_reads(monkeypatch) -> None:
    run = _h2_run()
    mixes: list[str] = []

    async def at_peak(run_, name, mix, rng):
        mixes.append(name)
        return {
            "mix": name,
            "offered_rate": 100.0,
            "sent": 59_800,
            "answered_rate": 99.6,
            "late_p99_ms": 3.0,
            "errors": 0,
            "classes": {
                c: {"p50_ms": 100.0, "p99_ms": 300.0, "searches": 9, "incomplete": 0} for c in mix
            },
            "replicas": [2, 3],
            "replica_cpu_s": 5.0,
        }

    async def victim(run_, rng):
        return [
            {
                "neighbours": k,
                "p50_ms": dict.fromkeys(gates.CLASSES, 90.0),
                "p99_ms": dict.fromkeys(gates.CLASSES, 200.0),
                "incomplete": dict.fromkeys(gates.CLASSES, 0),
                "errors": 0,
                "neighbour_errors": 0,
            }
            for k in (0, *gates.NEIGHBOUR_COUNTS)
        ]

    async def parts(client, ns_id):
        return 11

    async def clients(run_: Any, ns: str = hosted.FIXED) -> Any:
        return "search", "writer"

    monkeypatch.setattr(hosted, "at_peak", at_peak)
    monkeypatch.setattr(hosted, "victim", victim)
    monkeypatch.setattr(slices, "parts", parts)
    monkeypatch.setattr(hosted, "_clients", clients)

    found = await hosted.peak(run, np.random.default_rng(0))

    assert mixes == list(gates.MIXES)
    line = gates.peak_latency({"latency": found}, gates.Model.from_json(passing_model()))
    assert not [c for c in line.checks if c.detail == "not measured"]
    assert line.verdict == "pass", [c for c in line.checks if c.verdict == "fail"]


async def test_h2_places_its_neighbours_and_runs_each_leg_on_the_load(monkeypatch) -> None:
    orgs: list[str | None] = []
    marked: list[tuple[str, int]] = []

    async def placed(shards, org=None):
        orgs.append(org)
        return {ns: SimpleNamespace(models=("m",)) for ns in load.NAMESPACES}

    async def real_source(path, model, count):
        return hosted.Source(fits.SELF_HOSTED, corpus.queries(SPEC, 2))

    exhaustive: list[int] = []

    async def load_over_processes(run, total, marks, at_mark):
        # H2's load runs over the loaders, as H1's does.
        assert total == gates.RUNGS["H2"].documents
        exhaustive.append(settings.content_exhaustive_rows)
        assert run.exhaustive_rows == 3333
        for n in marks:
            await at_mark(n)
        return {"documents": 1, "window": [0.0, 1.0], "in_flight": 2}

    async def point(name: str, run: Any, n: int) -> None:
        marked.append((name, n))
        if name == "growth":
            run.points.append((None, {"loaded": run.rows[hosted.FIXED]}))

    trained: list[list[str]] = []

    async def trained_at_rows(run, namespaces):
        trained.append(list(namespaces))

    async def filtered(run, rng):
        run.results["filtered_rows"] = [{"layout": "fixed"}]
        run.save(run.results)

    async def peak(run, rng):
        return {"mixes": []}

    windows: list[tuple[float, float] | None] = []

    async def cost(run, rng):
        windows.append(run.load_window)
        assert run.floor_vcpu == 24.0
        return {"components": {}}

    async def clients(run, ns=hosted.FIXED):
        return "search", "writer"

    async def service_vcpu(client):
        # Read idle, before the load and the peaks add replicas.
        assert client == "search" and not exhaustive
        return 24.0

    async def lexical(run, rng):
        # last, after the cost leg: it writes into the first namespace
        assert {"latency", "cost"} <= set(run.results)
        run.results["lexical"] = {"recall": {}}

    monkeypatch.setattr(settings, "content_exhaustive_rows", 3333)
    monkeypatch.setattr(hosted, "placed", placed)
    monkeypatch.setattr(hosted, "real_source", real_source)
    monkeypatch.setattr(loaders, "load_over_processes", load_over_processes)
    monkeypatch.setattr(hosted, "growth_point", lambda run, n: point("growth", run, n))
    monkeypatch.setattr(hosted, "org_point", lambda run, n: point("org", run, n))
    monkeypatch.setattr(hosted, "trained_at_rows", trained_at_rows)
    monkeypatch.setattr(hosted, "filtered", filtered)
    monkeypatch.setattr(hosted, "peak", peak)
    monkeypatch.setattr(hosted, "cost", cost)
    monkeypatch.setattr(hosted, "_clients", clients)
    monkeypatch.setattr(hosted, "service_vcpu", service_vcpu)
    monkeypatch.setattr(content_scale_lexical, "leg", lexical)
    args = _args(*READY, "--texts", "c.jsonl", "--peak-rate", "90", rung="H2")
    results: dict[str, Any] = {"rung": "H2"}
    saved: list[set[str]] = []

    await hosted._on_stack(
        args, list(range(len(load.NAMESPACES))), results, lambda r: saved.append(set(r)), list
    )

    assert orgs == [None, *(load.neighbour(k) for k in range(1, 9))]
    assert marked == [(leg, n) for n in hosted.CHECKPOINTS["H2"] for leg in ("growth", "org")]
    # each growth point's slice trained at its rows, then the slices the filtered leg reads
    checkpoints = len(hosted.CHECKPOINTS["H2"])
    assert trained == [[hosted.FIXED]] * checkpoints + [sorted(hosted.FILTERED.values())]
    assert results["shards"] == len(load.NAMESPACES)
    assert results["latency"] == {"mixes": []}
    assert results["lexical"] == {"recall": {}}
    assert results["neighbours"] == {}
    # The cost leg runs after the other legs but the lexical one, their sections saved
    # before it, with the load's window to read the writer's CPU over.
    assert results["cost"] == {"components": {}}
    assert {"filtered_rows", "latency"} <= saved[-1] and "cost" not in saved[-1]
    [(since, until)] = windows
    assert since <= until

    orgs.clear()
    args = _args(*READY, "--texts", "c.jsonl", "--leg", "org", rung="H2")
    results = {"rung": "H2"}
    await hosted._on_stack(args, list(range(len(load.NAMESPACES))), results, saved.append, list)
    assert orgs == [None]  # no latency leg: no neighbour
    # the growth leg loads with the exhaustive path off; the org leg alone keeps it
    assert exhaustive == [0, 3333]
    assert set(results) == {"rung", "corpus", "shards", "loaded"}


async def test_a_resumed_h2_run_keeps_the_org_points_it_resumes_and_measures_the_rest(
    monkeypatch,
) -> None:
    marks: list[list[int]] = []

    async def placed(shards, org=None):
        return {ns: SimpleNamespace(models=("m",)) for ns in load.NAMESPACES}

    async def real_source(path, model, count):
        return hosted.Source(fits.SELF_HOSTED, corpus.queries(SPEC, 2))

    async def load_over_processes(run, total, left, at_mark):
        marks.append(list(left))
        for n in left:
            await at_mark(n)
        return {"documents": 1, "window": [0.0, 1.0], "in_flight": 2}

    async def timed(run, cls, texts, cache):
        return []

    monkeypatch.setattr(hosted, "placed", placed)
    monkeypatch.setattr(hosted, "real_source", real_source)
    monkeypatch.setattr(loaders, "load_over_processes", load_over_processes)
    monkeypatch.setattr(hosted, "timed", timed)
    monkeypatch.setattr(hosted, "org_searches", lambda found: {})
    earlier = {"rows": 100, "chunks": 5, "classes": {}}
    results: dict[str, Any] = {"rung": "H2", "org_fanout": {"shards": 9, "points": [earlier]}}
    legs = ["--leg", "org", "--checkpoints", "100,500"]
    args = _args(*READY, "--texts", "c.jsonl", *legs, rung="H2")

    await hosted._on_stack(args, list(range(len(load.NAMESPACES))), results, list, list)

    assert marks == [[500]]
    [kept, added] = results["org_fanout"]["points"]
    assert kept == earlier and added["rows"] == 500


# --- the exhaustive threshold (H1) --------------------------------------------------------
@pytest.mark.usefixtures("cloud_key")
def test_the_exhaustive_leg_runs_at_h1_and_the_cost_leg_at_h2_on_the_models_rates(
    tmp_path, monkeypatch
) -> None:
    texts = _texts(tmp_path, {"text": "a b", "path": "a.md"})
    model = _file(tmp_path, "model.json", {"cost_rates": dict.fromkeys(gates.COST_RATES, 1.0)})
    ready = [*READY, "--texts", texts, "--model", model]

    assert hosted.refusal(_args(*ready, "--leg", "exhaustive")) is None
    assert hosted.refusal(_args(*ready, "--leg", "cost", rung="H2")) is None
    assert hosted.refusal(_args(*ready, "--leg", "cost")) == "rung H1 has no cost leg"
    assert hosted.refusal(_args(*ready, "--leg", "exhaustive", rung="H2")) == (
        "rung H2 has no exhaustive leg"
    )
    # The cost leg prices each component at the model's rates: a model that lacks any is
    # refused before the load, with the rates it lacks named.
    some = _file(tmp_path, "some.json", {"cost_rates": {"get_usd": 1.0}})
    found = hosted.refusal(
        _args(*READY, "--texts", texts, "--model", some, "--leg", "cost", rung="H2")
    )
    lacking = ", ".join(name for name in gates.COST_RATES if name != "get_usd")
    assert found == f"the cost leg prices at the model's rates: --model with {lacking}"
    no_model = hosted.refusal(_args(*READY, "--texts", texts, "--leg", "cost", rung="H2"))
    assert no_model.startswith("the cost leg prices at the model's rates")
    # A threshold of 0 has no sizes around it to sweep.
    monkeypatch.setattr(settings, "content_exhaustive_rows", 0)
    assert hosted.refusal(_args(*ready, "--leg", "exhaustive")) == (
        "the exhaustive leg sweeps sizes around content_exhaustive_rows, which is 0"
    )


async def test_the_sweep_runs_at_its_marks_on_the_load_with_every_slice_training(
    monkeypatch,
) -> None:
    log: list[tuple[Any, ...]] = []
    entries = _run().entries

    async def place(shard: int, namespaces: Any = (), org: Any = None) -> Any:
        return entries

    async def real_source(path, model, count):
        return hosted.Source(fits.SELF_HOSTED, [])

    async def load_over_processes(run, total, marks, at_mark):
        log.append(("load", tuple(marks), settings.content_exhaustive_rows))
        for n in marks:
            run.rows[hosted.FIXED] = n
            await at_mark(n)
        return {"documents": 100, "window": [0.0, 1.0], "in_flight": 2}

    async def trained_at_rows(run, namespaces):
        log.append(("trained", list(namespaces)))

    async def growth_point(run, n):
        log.append(("point", n))
        run.points.append((None, {"loaded": n}))

    async def sweep_point(run, n):
        log.append(("sweep", n, run.exhaustive_rows, settings.content_exhaustive_rows))

    monkeypatch.setattr(settings, "content_exhaustive_rows", 400)
    monkeypatch.setattr(load, "place", place)
    monkeypatch.setattr(hosted, "real_source", real_source)
    monkeypatch.setattr(loaders, "load_over_processes", load_over_processes)
    monkeypatch.setattr(hosted, "trained_at_rows", trained_at_rows)
    monkeypatch.setattr(hosted, "growth_point", growth_point)
    monkeypatch.setattr(hosted, "sweep_point", sweep_point)
    ready = [*READY, "--texts", "c.jsonl", "--documents", "100"]

    results: dict[str, Any] = {}
    await hosted._on_stack(_args(*ready, "--leg", "exhaustive"), [3], results, list, list)

    # The sweep's sizes are the setting read before the load, a quarter to four times over,
    # and the decades, each swept as the load passes it; a slice below the setting trains
    # too.
    sizes = (100, 200, 400, 800, 1600, 10**5, 10**7)
    assert hosted.sweep_rows(400) == list(sizes)
    assert log == [("load", sizes, 0), *(("sweep", n, 400, 0) for n in sizes)]
    assert settings.content_exhaustive_rows == 400
    assert results["loaded"]["documents"] == 100

    # Beside the growth leg, the load stops at each leg's marks, both legs' at a shared one.
    log.clear()
    legs = ["--leg", "growth", "--leg", "exhaustive", "--checkpoints", "100,500"]
    await hosted._on_stack(_args(*ready, *legs), [3], {}, list, list)
    assert log[0] == ("load", (100, 200, 400, 500, 800, 1600, 10**5, 10**7), 0)
    assert log[1:5] == [
        ("trained", [hosted.FIXED]),
        ("point", 100),
        ("sweep", 100, 400, 0),
        ("sweep", 200, 400, 0),
    ]


def _key(query: int, chunk: int) -> vector_lists.Key:
    return (0, bytes([query]), 1, chunk)


def _rescored(query: int, chunk: int, score: float) -> Rescored:
    key = _key(query, chunk)
    return Rescored(Candidate(1, key[0], "m", key[1], key[2], key[3], 0), score, False, 0)


def test_a_sweeps_figures_leave_failed_statements_out_and_a_lost_search_misses_its_top() -> None:
    top = [(_key(0, j), 1 - j / 100) for j in range(10)]
    rescored = [_rescored(0, j, 1 - j / 100) for j in range(10)]
    ran = [
        _statement("r1", "candidates", 0, ms=20.0, cpu_s=0.5),
        load.Statement("r1", "candidates", 900.0, 0, 0, 9.0, failed=True),
        _statement("r1", "vectors", 0, ms=1.0, cpu_s=0.1),
    ]
    found = [hosted.Swept(ran, rescored), hosted.Swept([], [])]

    # The second search lost its statement and rescored none: its top counts as missed.
    assert hosted.sweep_figures(found, [top, top]) == {
        "cpu_s": 0.5,
        "p50_ms": 20.0,
        "p99_ms": 20.0,
        "recall": 0.5,
    }
    with pytest.raises(RuntimeError, match="no candidate statement"):
        hosted.sweep_figures([hosted.Swept(ran[1:], rescored)], [top])
    with pytest.raises(RuntimeError, match="no exact top"):
        hosted.sweep_figures(found[:1], [[]])


async def test_the_exact_top_is_the_recall_checks_as_the_reader_reads_the_slice(
    monkeypatch,
) -> None:
    run = _run()
    seen: dict[str, Any] = {}
    ranked = {"rows": 7}

    def truth_sql(org_id, ns_id, model, vector, scope, *, rows, depth):
        seen.update(slice=(org_id, ns_id, model), scope=scope, rows=rows, depth=depth)
        return "SQL", {"q": list(vector)}

    async def truth(client, sql, params, *, ns_id, threads):
        seen.update(sql=sql, ns_id=ns_id, threads=threads, bound=ch.statement_timeout_var.get())
        return [(_key(0, 0), 0.9)], ranked["rows"]

    monkeypatch.setattr(vector_codes, "truth_sql", truth_sql)
    monkeypatch.setattr(vector_codes, "truth", truth)
    monkeypatch.setattr(settings, "content_recall_truth_rows", 50)
    entry = run.entries[hosted.FIXED]

    # A slice of 7 rows holds one readable row: that one is its top.
    found = await hosted.exact_top(None, entry, np.ones(8), run.caller)

    assert found == [(_key(0, 0), 0.9)]
    assert seen["slice"] == (entry.org_id, entry.ns_id, "m")
    assert (seen["rows"], seen["depth"]) == (50, vector_lists.RESCORE_DEPTH)
    assert seen["scope"].principals == run.caller
    assert seen["scope"].ordinary == frozenset({entry.ns_id})
    assert (seen["sql"], seen["ns_id"]) == ("SQL", entry.ns_id)
    assert (seen["threads"], seen["bound"]) == (slices.TRUTH_THREADS, slices.SCAN_S)
    # One readable row of the 50 ranked, where the slice may hold more: the recall check
    # leaves such a query out, so it has no top.
    ranked["rows"] = 50
    assert await hosted.exact_top(None, entry, np.ones(8), run.caller) == []


async def test_the_sweep_times_both_paths_at_each_size_and_its_section_judges_the_setting(
    monkeypatch,
) -> None:
    run = _run()
    saved: list[dict[str, Any]] = []
    run.save = lambda r: saved.append(json.loads(json.dumps(r)))
    queries = {q.text: i for i, q in enumerate(run.source.queries)}
    by_vector = {tuple(q.vector.tolist()): i for i, q in enumerate(run.source.queries)}
    log: list[Any] = []
    searches: list[tuple[str, int]] = []

    async def trained_at_rows(run_, namespaces):
        log.append(("trained", list(namespaces), run_.rows[hosted.FIXED]))

    async def clients(run_, ns=hosted.FIXED):
        return "search", "writer"

    async def exact_top(client, entry, vector, caller):
        assert (client, entry, caller) == ("search", run.entries[hosted.FIXED], run.caller)
        query = by_vector[tuple(np.asarray(vector).tolist())]
        return [(_key(query, j), 1 - j / 100) for j in range(10)]

    async def rescore_round(batch, send):
        return [_rescored(c.doc_key[0], c.chunk, 1 - c.chunk / 100) for c in batch]

    async def searched(run_, cls, text, tag):
        # A search with its vector leg alone, unhedged and uncut: the exhaustive path reads
        # every row and finds the whole top, the lists miss its last row.
        assert (cls, content_bm25.query_terms(text)) == ("one", [])
        assert content_search._percentile(1, content_search.CANDIDATES, 0.95) is None
        assert content_search.budget_s(content_search.ONE) == hosted.UNCUT_S
        threshold = settings.content_exhaustive_rows
        searches.append((tag, threshold))
        chunks = 10 if threshold == hosted.EVERY_ROW else 9
        batch = [_rescored(queries[text], j, 0).candidate for j in range(chunks)]
        await vector_leg.rescore_round(batch, None)
        return _answer(1.0)

    async def statements(client, pass_id):
        # The exhaustive path's scan takes a tenth of a ms a row; the lists' 5 ms at any
        # size. A failed statement's time is not its work's.
        rows, threshold = run.rows[hosted.FIXED], settings.content_exhaustive_rows
        ms = rows / 10 if threshold == hosted.EVERY_ROW else 5.0
        assert [tag for tag, _ in searches[-3:]] == [hosted.tag_of(pass_id, i) for i in range(3)]
        return {
            i: [
                _statement("r1", "candidates", 0, ms=ms * (1 + i / 100), cpu_s=ms / 1000),
                load.Statement("r1", "candidates", 1e6, 0, 0, 9.0, failed=True),
                _statement("r1", "vectors", 0, ms=1.0, cpu_s=0.001),
            ]
            for i in range(3)
        }

    monkeypatch.setattr(hosted, "trained_at_rows", trained_at_rows)
    monkeypatch.setattr(hosted, "_clients", clients)
    monkeypatch.setattr(hosted, "exact_top", exact_top)
    monkeypatch.setattr(vector_leg, "rescore_round", rescore_round)
    monkeypatch.setattr(hosted, "searched", searched)
    monkeypatch.setattr(hosted, "statements", statements)
    threshold = settings.content_exhaustive_rows

    sizes = hosted.sweep_rows(run.exhaustive_rows)
    for n in sizes:
        run.rows[hosted.FIXED] = n + 3  # a slice the load took a batch past its mark
        await hosted.sweep_point(run, n)

    assert sizes == [194, 388, 777, 1554, 3108, 10**5, 10**7]
    assert log == [("trained", [hosted.FIXED], n + 3) for n in sizes]
    # Each path's queries searched once to warm, then timed, at its own threshold, which is
    # put back after.
    paths = [hosted.EVERY_ROW] * 6 + [0] * 6
    assert [t for _, t in searches] == paths * len(sizes)
    assert settings.content_exhaustive_rows == threshold
    section = saved[-1]["exhaustive"]
    assert [len(s["exhaustive"]["sweep"]) for s in saved] == list(range(1, 2 * len(sizes) + 1))
    assert section["setting"] == 777
    at = {(r["path"], r["rows"]): r for r in section["sweep"]}
    # The mark's row beside the rows its slice held, whose scan took 78 ms.
    assert at["exhaustive", 777] == {
        "path": "exhaustive",
        "rows": 777,
        "slice_rows": 780,
        "cpu_s": pytest.approx(0.078),
        "p50_ms": pytest.approx(78.0 * 1.01),
        "p99_ms": pytest.approx(float(np.quantile([78.0, 78.0 * 1.01, 78.0 * 1.02], 0.99))),
        "recall": 1.0,
    }
    assert at["lists", 3108]["recall"] == pytest.approx(0.9)
    assert at["lists", 3108]["p50_ms"] == pytest.approx(5.05)
    # The rule picks 777 rows, the largest whose exhaustive p99 fits the scoped p99 of 100
    # ms: the setting in force passes and another fails.
    model = gates.Model.from_json(passing_model())
    line = gates.exhaustive(saved[-1], model)
    assert line.verdict == "pass"
    checks = {c.name: c for c in line.checks}
    assert checks["the threshold"].detail == "777 rows; in force 777"
    assert checks["a larger count"].detail == "1,554 rows do not fit"
    other = {"exhaustive": {**section, "setting": 1554}}
    assert gates.exhaustive(other, model).verdict == "fail"
    # A run that stopped before twice the setting leaves no evidence it is not too small.
    short = [r for r in section["sweep"] if r["rows"] <= 777]
    line = gates.exhaustive({"exhaustive": {**section, "sweep": short}}, model)
    assert line.verdict == "fail"
    assert {c.name: c.detail for c in line.checks}["a larger count"] == (
        "none above 777 rows measured"
    )
    assert line.then == "sweep the exhaustive path past 777 rows"


def test_a_setting_ten_times_off_still_leaves_a_measured_count() -> None:
    model = gates.Model.from_json(passing_model())

    def sweep(setting: int, fits: int) -> dict[str, Any]:
        """The exhaustive path's rows at each size, its p99 at the scoped p99 at `fits`."""
        rows = [
            {"path": "exhaustive", "rows": n, "cpu_s": 0.1, "p50_ms": 1.0, "recall": 1.0}
            for n in hosted.sweep_rows(setting)
        ]
        for r in rows:
            r["p99_ms"] = model.scoped_p99_ms * r["rows"] / fits
        return {"exhaustive": {"sweep": rows, "setting": setting}}

    # Ten times too large: 10^5 fits and 275,000 does not.
    line = gates.exhaustive(sweep(1_100_000, 110_000), model)
    assert line.then == "content_exhaustive_rows takes 100000"
    # Ten times too small: four times the setting fits and 10^7 does not.
    line = gates.exhaustive(sweep(110_000, 1_100_000), model)
    assert line.then == "content_exhaustive_rows takes 440000"
    assert {c.name: c.detail for c in line.checks}["a larger count"] == (
        "10,000,000 rows do not fit"
    )


# --- the cost (H2) ------------------------------------------------------------------------
RATES = {
    "searches_a_pb_second": 2.0,
    "ingest_chunks_a_pb_second": 10.0,
    "chunks_a_pb": 1e9,
    "active_share": 0.5,
    "cold_share": 0.1,
    "vcpu_a_busy_vcpu": 2.0,
    "warehouses_a_pb": 3.0,
    "warm_refills_a_day": 24.0,
    "vcpu_hour_usd": 0.1,
    "get_usd": 1e-6,
    "transfer_gb_usd": 0.05,
    "cache_gb_month_usd": 0.1,
}
FIGURES = hosted.CostFigures(
    candidate_cpu_s=0.03,
    whole_candidate_cpu_s=0.02,
    hedged_cpu_s=0.001,
    extra_rounds_cpu_s=0.002,
    cpu_s=0.05,
    cold_gets=10.0,
    bytes_a_get=1e6,
    result_bytes=1e4,
    scanned_bytes_a_chunk=200.0,
    floor_vcpu=8.0,
    ingest_cpu_s_a_chunk=1e-3,
)


def test_each_component_is_priced_at_the_models_rates_and_one_not_read_is_left_out() -> None:
    assert set(RATES) == set(gates.COST_RATES)
    # A vCPU-month is 73 dollars; a busy CPU-second a search, at 2 searches a second and
    # provisioned twice over, keeps 4 vCPU; a month holds 5,256,000 searches.
    month = 2.0 * 730 * 3600
    assert hosted.priced(FIGURES, RATES) == pytest.approx(
        {
            "candidate-scan CPU": 0.02 * 4 * 73,
            "restricted readers' extra probing": 0.01 * 4 * 73,
            "hedged statements": 0.001 * 4 * 73,
            "extra rescoring rounds": 0.002 * 4 * 73,
            "object-storage requests": 10 * 0.1 * month * 1e-6,
            "bytes transferred": 1e4 / 1e9 * month * 0.05,
            # 200 B a chunk of half a PB's 10^9 chunks warm: 100 GB
            "warm-set cache": 100 * 0.1,
            # a refill an hour reads the 100 GB in again at 1 MB a GET
            "replica starts and recovery": 730 * 1e5 * 1e-6,
            "idle elastic replicas": (8 * 3 - 0.05 * 4) * 73,
            "ingestion and merges": 1e-3 * 10 * 2 * 73,
        }
    )
    assert set(hosted.priced(FIGURES, RATES)) == set(gates.COST_COMPONENTS)
    # Searches that keep more vCPU busy than the service's floor leave none idle.
    busy = replace(FIGURES, floor_vcpu=0.01)
    assert hosted.priced(busy, RATES)["idle elastic replicas"] == 0.0
    # A figure the leg could not read leaves its components out, which the gate fails as not
    # measured.
    unread = replace(FIGURES, bytes_a_get=None, floor_vcpu=None, ingest_cpu_s_a_chunk=None)
    section = {"components": hosted.priced(unread, RATES), "scanned_bytes_a_chunk": 1000.0}
    line = gates.cost({"cost": section}, gates.Model.from_json(passing_model()))
    assert [c.name for c in line.checks if c.detail == "not measured"] == [
        "component: idle elastic replicas",
        "component: replica starts and recovery",
        "component: ingestion and merges",
    ]
    no_codes = hosted.priced(replace(FIGURES, scanned_bytes_a_chunk=None), RATES)
    assert "warm-set cache" not in no_codes
    assert "replica starts and recovery" not in no_codes


@pytest.mark.usefixtures("answer_times")
async def test_a_searchs_hedges_are_known_by_their_query_ids_and_its_rounds_counted(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "content_hedge_min_samples", 3)
    for _ in range(3):
        content_search.answer_times(1, content_search.CANDIDATES).add(
            0.01, settings.content_hedge_window
        )

    class Client:
        def __init__(self, name: str) -> None:
            self.name = name

        async def disconnect(self) -> None:
            pass

    async def search_client(shard: int) -> Any:
        return Client("pooled")

    async def fresh_client(shard: int) -> Any:
        return Client("fresh")

    async def cancel(client: Any, query_id: str) -> None:
        pass

    async def rescore_round(batch, send):
        return [_rescored(0, len(batch), 0.5)]

    ids: dict[str, list[str]] = {"pooled": [], "fresh": []}

    async def run_(client: Any, query_id: str) -> str:
        ids[client.name].append(query_id)
        await asyncio.sleep(5 if client.name == "pooled" else 0.01)
        return str(client.name)

    monkeypatch.setattr(content_directory, "search_client", search_client)
    monkeypatch.setattr(content_search, "_fresh_client", fresh_client)
    monkeypatch.setattr(content_search.store, "cancel", cancel)
    monkeypatch.setattr(vector_leg, "rescore_round", rescore_round)
    found = hosted.Watched()

    with hosted.watching(found):
        # shard 1 has timed enough answers to hedge; shard 2 none
        assert await content_search.hedged(1, content_search.CANDIDATES, run_, [9]) == "fresh"
        assert await content_search.hedged(2, content_search.CANDIDATES, run_, [9]) == "pooled"
        for n in range(3):
            await vector_leg.rescore_round([_rescored(0, 0, 0.5).candidate] * n, None)

    assert found.hedges == set(ids["fresh"]) and len(ids["fresh"]) == 1
    assert len(ids["pooled"]) == 2 and not found.hedges & set(ids["pooled"])
    assert found.rounds == 3
    assert found.rescored == [_rescored(0, n, 0.5) for n in range(3)]
    assert content_search._fresh_client is fresh_client
    for task in list(content_search._cancels):
        with contextlib.suppress(BaseException):
            await task


def _spent_row(search: int, table: str, query_id: str, cpu_s: float, **more: Any) -> Any:
    row = {"gets": 0, "result_bytes": 100, "fetched_bytes": 0, **more}
    return {**row, "search": search, "tables": [f"d.{table}"], "query_id": query_id, "cpu_s": cpu_s}


async def test_what_a_pass_spent_sets_each_hedge_apart_by_its_query_id(monkeypatch) -> None:
    monkeypatch.setattr(settings, "ch_cluster", "ladder")
    seen: dict[str, Any] = {}

    class Client:
        async def execute(self, sql: str) -> None:
            seen["flush"] = sql

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            seen["sql"], seen["params"] = sql, params
            return [
                _spent_row(0, "vector_codes", "a", 1.0, gets=2, fetched_bytes=1000),
                _spent_row(0, "vector_codes", "h", 0.5, gets=1, fetched_bytes=500),
                _spent_row(0, "vectors", "b", 3.0),
                _spent_row(0, "heads", "c", 0.25),
                _spent_row(2, "postings", "d", 1.0),
            ]

    watched = [hosted.Watched(rounds=3, hedges={"h"}), hosted.Watched(), hosted.Watched(rounds=1)]
    found = await hosted.spent(Client(), "p1", watched)

    assert seen["flush"] == "SYSTEM FLUSH LOGS ON CLUSTER 'ladder'"
    assert "clusterAllReplicas('ladder', system.query_log)" in seen["sql"]
    assert "is_initial_query" in seen["sql"]
    assert seen["params"]["prefix"] == "content-ladder:p1:"
    assert found == [
        hosted.Spent(
            candidates_cpu_s=1.0,
            rescoring_cpu_s=3.0,
            hedged_cpu_s=0.5,
            cpu_s=4.75,
            gets=3,
            result_bytes=400,
            fetched_bytes=1500,
            rounds=3,
        ),
        hosted.Spent(),
        hosted.Spent(candidates_cpu_s=1.0, cpu_s=1.0, result_bytes=100, rounds=1),
    ]
    # Each round past the first rescores as many candidates as the first.
    assert [s.extra_rounds_cpu_s for s in found] == [2.0, 0.0, 0.0]


class _Service:
    """A fake service the cost leg reads: its vCPU, its metric log and each pass's query
    log, the rows a search's statements would log as `search_once` stands in for it."""

    def __init__(self, searches: list[Any]) -> None:
        self.searches = searches
        self.vcpu = 16.0
        self.metric = {"n": 1000, "first": 1000, "cpu_s": 2.0}

    async def execute(self, sql: str) -> None:
        pass

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "CGroupMaxCPU" in sql:
            return [{"vcpu": self.vcpu}]
        if "system.metric_log" in sql:
            return [self.metric]
        assert "system.query_log" in sql
        out = []
        for s in self.searches:
            if not s.tag.startswith(params["prefix"]):
                continue
            i = int(s.tag.rsplit(":", 1)[1])
            cold = s.cache is load.Cache.COLD_DATA
            gets = {"gets": 5, "fetched_bytes": 5e5} if cold else {}
            out += [
                _spent_row(i, "vector_codes", "c", 0.02 if s.whole else 0.03, **gets),
                _spent_row(i, "vectors", "v", 0.01),
            ]
            if s.hedge:
                out.append(_spent_row(i, "vector_codes", s.hedge, 0.005, **gets))
        return out


@pytest.mark.usefixtures("answer_times")
async def test_the_cost_leg_prices_the_reference_readers_searches_as_its_gate_reads_them(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "content_hedge_min_samples", 12)
    run = _h2_run()
    run.model = gates.Model(cost_rates=RATES)
    run.chunks, run.copies, run.load_window = 900, 100, (1000.0, 2000.0)
    run.floor_vcpu = 24.0
    searches: list[Any] = []
    seen: set[tuple[frozenset[bytes], str, tuple[str, ...]]] = set()
    state = {"cache": load.Cache.WARM}
    service = _Service(searches)
    stage = content_search.Stage.CANDIDATES

    async def clients(run_, ns=hosted.FIXED):
        return service, service

    async def drop_caches(run_, cache):
        state["cache"] = cache

    async def table_bytes(client, org_id, ns_id, tables):
        assert (org_id, ns_id, tables) == (1, run.entries[hosted.FIXED].ns_id, ("vector_codes",))
        return {"vector_codes": {"rows": 1000, "bytes": 1_000_000}}

    async def fresh_client(shard):
        return None

    async def rescore_round(batch, send):
        return []

    async def search_once(org, namespaces, text, caller, *, whole_org, tag):
        # Two rescoring rounds, then the candidate statement: slow on a dropped cache and on
        # a reader's first search of a query over its namespaces, as it rescores and pages
        # rows another reader does not, and each warm one a little slower than the last, so
        # past the p95 of warm times alone. It is hedged as the server hedges it, once its
        # shard has timed enough answers and it runs past their p95; then the answer and the
        # candidate stage are timed.
        for _ in range(2):
            await vector_leg.rescore_round([], None)
        read = (caller, text, tuple(namespaces))
        cold = read not in seen or state["cache"] is load.Cache.COLD_DATA
        seen.add(read)
        elapsed = 1.0 if cold else 0.01 + len(searches) * 1e-6
        wait = content_search._percentile(1, content_search.CANDIDATES, 0.95)
        hedge = None
        if wait is not None and elapsed > wait:
            await content_search._fresh_client(1)
            hedge = content_search._query_id()
        window = settings.content_hedge_window
        content_search.answer_times(1, content_search.CANDIDATES).add(elapsed, window)
        content_search.stage_times(content_search.ORG, stage).add(elapsed, window)
        searches.append(
            SimpleNamespace(
                tag=tag,
                caller=caller,
                cache=state["cache"],
                namespaces=list(namespaces),
                whole_org=whole_org,
                whole=caller == run.caller,
                hedge=hedge,
            )
        )
        return _answer(1.0)

    monkeypatch.setattr(hosted, "_clients", clients)
    monkeypatch.setattr(hosted, "drop_caches", drop_caches)
    monkeypatch.setattr(slices, "table_bytes", table_bytes)
    monkeypatch.setattr(content_search, "_fresh_client", fresh_client)
    monkeypatch.setattr(vector_leg, "rescore_round", rescore_round)
    monkeypatch.setattr(hosted, "search_once", search_once)

    results = await hosted.cost(run, np.random.default_rng(3))

    # A pass of every class by each reader that fills the caches, its slow answers
    # forgotten, then warm passes until the shard has timed 12 answers: one pass of each
    # reader's 9 searches. Then every class warm by the reference reader, then warm by the
    # whole reader, then cold, each pass over the same namespaces as the warm ones.
    n = len(run.query_texts)
    warm, priced = searches[: 4 * 3 * n], searches[4 * 3 * n :]
    reference = load.reader(range(math.ceil(run.layouts[hosted.FIXED].groups * 0.3)))
    assert reference != run.caller
    readers = [reference] * 3 * n + [run.caller] * 3 * n
    assert [s.caller for s in warm] == readers * 2
    assert all(s.cache is load.Cache.WARM for s in warm)
    passes = [priced[i : i + n] for i in range(0, len(priced), n)]
    want = [(reference, load.Cache.WARM)] * 3 + [(run.caller, load.Cache.WARM)] * 3
    want += [(reference, load.Cache.COLD_DATA)] * 3
    assert [(p[0].caller, p[0].cache) for p in passes] == want
    for k, cls in enumerate(gates.CLASSES):
        drawn = [[s.namespaces for s in p] for p in passes[k::3]]
        drawn += [[s.namespaces for s in warm[i : i + n]] for i in range(k * n, len(warm), 3 * n)]
        assert len(drawn) == 7 and all(d == drawn[0] for d in drawn)
        assert all(s.whole_org == (cls == "org") for p in passes[k::3] for s in p)
    # Every priced search runs past the p95 of the warm answers before it and hedges, the
    # cold ones too, whose answers and stage times join no window; a reader's slow first
    # answer of a query kept in the window would leave the later ones unhedged.
    assert all(s.hedge for p in passes for s in p)
    window = settings.content_hedge_window
    for times in (
        content_search.answer_times(1, content_search.CANDIDATES),
        content_search.stage_times(content_search.ORG, stage),
    ):
        assert times.percentile(1.0, window=window, least=1) < 1.0
    assert results["figures"] == {
        "candidate_cpu_s": pytest.approx(0.03),
        "whole_candidate_cpu_s": pytest.approx(0.02),
        "hedged_cpu_s": pytest.approx(0.005),
        "extra_rounds_cpu_s": pytest.approx(0.005),
        "cpu_s": pytest.approx(0.045),
        "cold_gets": pytest.approx(10.0),
        "bytes_a_get": pytest.approx(1e5),
        "result_bytes": pytest.approx(300.0),
        "scanned_bytes_a_chunk": 1000.0,
        "floor_vcpu": 24.0,
        "ingest_cpu_s_a_chunk": pytest.approx(0.002),
    }
    figures = hosted.CostFigures(**results["figures"])
    assert results["components"] == pytest.approx(hosted.priced(figures, RATES))
    line = gates.cost({"cost": results}, gates.Model.from_json(passing_model()))
    assert line.verdict == "pass"
    assert not [c for c in line.checks if c.detail == "not measured"]


@pytest.mark.usefixtures("answer_times")
async def test_the_warm_passes_fill_each_shards_answer_times_or_fail(monkeypatch) -> None:
    monkeypatch.setattr(settings, "content_hedge_min_samples", 4)
    run = _h2_run()
    for i, ns in enumerate(load.NAMESPACES):
        run.entries[ns].shard_ids = lambda i=i: (i,)
    narrow = load.reader(range(1))
    searched: list[tuple[frozenset[bytes], list[str]]] = []
    read: set[tuple[frozenset[bytes], str, int]] = set()
    dead: set[int] = set()
    percentile = content_search._percentile
    modes: list[tuple[bool, bool]] = []

    async def search_once(org, namespaces, text, caller, *, whole_org, tag):
        assert (org, whole_org) == (load.ORG, namespaces == org_scope)
        searched.append((caller, list(namespaces)))
        uncut = content_search.budget_s(content_search.ORG) == hosted.UNCUT_S
        assert uncut == (ch.class_timeout_s("read") == hosted.UNCUT_S)
        modes.append((uncut, content_search._percentile is not percentile))
        for ns in namespaces:
            for shard in set(run.entries[ns].shard_ids()) - dead:
                # A reader's first answer of a query from a shard reads what no cache holds.
                elapsed = 0.01 if (caller, text, shard) in read else 1.0
                read.add((caller, text, shard))
                window = settings.content_hedge_window
                content_search.answer_times(shard, content_search.CANDIDATES).add(elapsed, window)
        return _answer(1.0)

    monkeypatch.setattr(hosted, "search_once", search_once)
    org_scope = list(load.NAMESPACES)
    scopes = {"one": [[hosted.FIXED]] * 3, "org": [org_scope] * 3}

    # A pass by each reader that fills the caches, its slow answers forgotten; then each
    # reader's pass gives the first namespace's shard 6 answers and every other 3: one more
    # pass of each.
    await hosted.warmed(run, scopes, (narrow, run.caller))

    one_pass = [[hosted.FIXED]] * 3 + [org_scope] * 3
    each = [(narrow, ns) for ns in one_pass] + [(run.caller, ns) for ns in one_pass]
    assert searched == each * 2
    # The filling pass runs uncut and unhedged, so a cold statement reads every list; the
    # warm passes as the server runs them.
    assert modes == [(True, True)] * 12 + [(False, False)] * 12
    window = settings.content_hedge_window
    for shard in range(len(load.NAMESPACES)):
        times = content_search.answer_times(shard, content_search.CANDIDATES)
        assert times.percentile(1.0, window=window, least=4) == 0.01
    # A shard that never answers is still short after as many passes as the setting.
    content_search.reset()
    searched.clear()
    dead.add(7)
    with pytest.raises(RuntimeError, match=r"shards \[7\] timed too few answers"):
        await hosted.warmed(run, scopes, (run.caller,))
    assert len(searched) == (1 + 4) * 6


async def test_the_writers_cpu_a_chunk_is_read_over_the_load_while_its_metric_log_holds_it(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "ch_cluster", "ladder")
    run = _run()
    run.chunks, run.copies = 900, 100
    service = _Service([])
    seen: dict[str, Any] = {}
    query_all = service.query_all

    async def read(sql: str, params: Any = None) -> list[dict[str, Any]]:
        seen["sql"], seen["params"] = sql, params
        return await query_all(sql, params)

    monkeypatch.setattr(service, "query_all", read)

    assert await hosted.ingest_cpu_s_a_chunk(run, service) is None  # no load ran
    run.load_window = (1000.4, 1600.2)
    assert await hosted.ingest_cpu_s_a_chunk(run, service) == pytest.approx(0.002)
    assert "clusterAllReplicas('ladder', system.metric_log)" in seen["sql"]
    assert seen["params"] == {"since": 1000, "until": 1601}
    # A log that lost the load's start, or holds none of it, misses its CPU.
    for metric in ({"n": 10, "first": 1061, "cpu_s": 1.0}, {"n": 0, "first": 0, "cpu_s": 0.0}):
        service.metric = metric
        assert await hosted.ingest_cpu_s_a_chunk(run, service) is None
    service.metric = {"n": 10, "first": 1060, "cpu_s": 1.0}
    assert await hosted.ingest_cpu_s_a_chunk(run, service) == pytest.approx(0.001)

    assert await hosted.service_vcpu(service) == 16.0
    assert "clusterAllReplicas('ladder', system.asynchronous_metrics)" in seen["sql"]
    service.vcpu = 0.0
    assert await hosted.service_vcpu(service) is None


# --- the run's own sections ---------------------------------------------------------------
@pytest.mark.usefixtures("cloud_key")
def test_the_runs_own_legs_run_at_h1_alone(tmp_path) -> None:
    model = _file(tmp_path, "model.json", {"narrowest_draws": 40, "peak_rate": 90.0})
    texts = _texts(tmp_path, {"text": "a b", "path": "a.md"})
    ready = [*READY, "--texts", texts, "--model", model]

    for leg in ("visibility", "statements", "erasure"):
        assert leg in hosted.legs(_args())
        assert hosted.refusal(_args(*ready, "--leg", leg)) is None
        h2 = _args(*ready, "--leg", leg, "--peak-rate", "90", rung="H2")
        assert hosted.refusal(h2) == f"rung H2 has no {leg} leg"


async def test_the_load_keeps_the_documents_the_statements_and_erasure_legs_read(
    monkeypatch,
) -> None:
    run = _run(in_flight=2)
    monkeypatch.setattr(hosted, "STATEMENT_CALLS", 2)
    monkeypatch.setattr(hosted, "ENDED_EVERY", 2)
    # Documents 0 to 2 of each ten go to the first namespace, 8 to the directory one.
    docs = [(i, f"dir{i % 3}") for i in (0, 1, 2, 8, 18, 28, 38, 10)]

    async def batches(wanted: hosted.Wanted) -> Any:
        vectors = np.zeros((1, 2), dtype=np.float32)
        part = [corpus.Document(i, -1, vectors, ("t",), directory=d) for i, d in docs]
        chunks = [(d.index, list(d.texts)) for d in part]
        yield hosted.Batch(chunks, functools.partial(_drawn, part))

    async def write_batch(entry, written, layout):
        return load.Loaded(documents=len(written), chunks=len(written))

    monkeypatch.setattr(load, "write_batch", write_batch)

    await hosted.load_corpus(run, batches, (), _no_mark)

    assert run.gets == [0, 1]
    # One directory document in `ENDED_EVERY` by its place in its namespace, with its
    # directory: documents 8 and 28, the first and third of the namespace.
    assert run.ended == [(8, "dir2"), (28, "dir1")]


async def _drawn(docs: list[corpus.Document]) -> list[corpus.Document]:
    return docs


async def _no_mark(n: int) -> None:
    raise AssertionError("no mark was asked for")


def _pass(
    table: str | None, start: int, end: int, cpu: float, tag: str = load.MASKING_TAG
) -> hosted.PassStatement:
    return hosted.PassStatement(tag, table, start, end, (end - start) / 1e6, cpu)


def test_the_hourly_masking_run_and_the_daily_posting_step_are_timed_apart() -> None:
    statements = [
        _pass(None, 0, 1_000_000, 0.5),  # the run's staging read
        _pass("vectors", 1_000_000, 3_000_000, 1.0),
        _pass("segments", 3_000_000, 4_000_000, 0.25),
        _pass("postings", 4_000_000, 10_000_000, 2.0),
        _pass("pair_postings", 20_000_000, 24_000_000, 4.0, "content_compaction"),
        _pass("heads", 30_000_000, 31_000_000, 9.0, "content_compaction"),
    ]
    parts = [
        hosted.PartEvent("vectors", "NewPart", "patch-a-all_1_1_0", 2_000_000, 0.0),
        hosted.PartEvent("segments", "MutatePart", "all_1_1_0_7", 3_500_000, 0.75),
        hosted.PartEvent("segments", "MutatePart", "all_2_2_0_7", 3_600_000, 0.5),
        hosted.PartEvent("postings", "MutatePart", "all_1_1_0_8", 5_000_000, 3.0),
        # a part another table gained in a delete's span, and one outside every span
        hosted.PartEvent("heads", "NewPart", "all_9_9_0", 2_000_000, 0.0),
        hosted.PartEvent("segments", "MutatePart", "all_3_3_0_9", 50_000_000, 7.0),
    ]

    found = hosted.mask_figures(statements, parts, masking_s=12.0)

    assert found["hours"] == [
        {"table": "segments", "part_versions": 2},
        {"table": "vectors", "part_versions": 1},
    ]
    # The hourly run's statements and its mutations' rewrites, over the two tables it
    # deleted from; its wall time without its delete on the posting table.
    assert found["masking_cpu_s"] == pytest.approx((0.5 + 1.0 + 0.25 + 1.25) / 2)
    assert found["masking_s"] == pytest.approx(12.0 - 6.0)
    # Every posting delete, under either pass's tag, is the daily step's.
    assert found["daily_mask_cpu_s"] == pytest.approx(2.0 + 3.0 + 4.0)
    assert found["daily_mask_s"] == pytest.approx(6.0 + 4.0)
    assert found["patch_parts"] == {
        "tables": ["chunk_terms", "vectors"],
        "written": 1,
        "rewritten_parts": 0,
    }

    none = hosted.mask_figures(statements[:3], parts, masking_s=5.0)
    assert none["daily_mask_cpu_s"] is None and none["daily_mask_s"] is None
    assert hosted.mask_figures([], [], 1.0)["masking_cpu_s"] is None


def test_the_patched_tables_the_masking_pass_deletes_a_superseded_version_from() -> None:
    assert hosted.MASKED_PATCHED == ("chunk_terms", "vectors")


async def test_a_superseded_versions_rows_are_read_as_many_versions_as_fit_a_form_field() -> None:
    sent: list[list[int]] = []

    class Shard:
        async def query_all(self, sql: str, params: Any, settings: Any) -> list[dict[str, Any]]:
            sent.append(params["versions"])
            return [{"n": len(params["versions"])}]

    versions = [10**18 + i for i in range(5000)]  # the erasure leg's at H1
    entry = SimpleNamespace(org_id=1, ns_id=2)

    found = await hosted.version_rows(Shard(), entry, versions)

    # Each table's read of every version, none over a form field's bound.
    assert found == len(versions) * len(hosted.MASKED_PATCHED)
    assert len(sent) > len(hosted.MASKED_PATCHED)
    widths = [sum(ch_params.rendered_width(v) for v in part) for part in sent]
    assert max(widths) <= ch_params.FIELD_BYTES


async def test_each_documents_vector_is_timed_from_its_write_until_each_chunk_is_read(
    monkeypatch,
) -> None:
    monkeypatch.setattr(hosted, "VISIBLE_POLL_S", 0.0)
    monkeypatch.setattr(hosted, "POLL_KEYS", 2)
    monkeypatch.setattr(gates, "VECTOR_VISIBLE_S", 0.2)
    found = hosted.Visible()
    polls: list[list[bytes]] = []
    landed: dict[bytes, int] = {}

    async def writes() -> None:
        now = time.monotonic()
        found.acked |= {b"a": (2, now), b"b": (1, now), b"c": (3, now)}

    async def seen(keys) -> dict[bytes, int]:
        polls.append(list(keys))
        if len(polls) >= 2:
            landed.update({b"a": 2, b"b": 1, b"c": 1})  # c's other chunks never land
        return {k: n for k, n in landed.items() if k in keys}

    task = asyncio.create_task(writes())
    times, unseen = await hosted.vector_times(found, task, seen, _fake_drain())

    assert unseen == 1 and len(times) == 3
    assert max(times) >= 0.2  # the one never read counts the time it was waited for
    assert [len(p) for p in polls[:2]] == [2, 1]  # a poll reads `POLL_KEYS` keys at most
    assert all(b"a" not in p and b"b" not in p for p in polls[3:])


async def test_a_write_that_failed_ends_the_vector_timing(monkeypatch) -> None:
    monkeypatch.setattr(hosted, "VISIBLE_POLL_S", 0.0)

    async def writes() -> None:
        raise RuntimeError("the writer failed")

    async def seen(keys) -> dict[bytes, int]:
        return {}

    with pytest.raises(RuntimeError, match="the writer failed"):
        await hosted.vector_times(
            hosted.Visible(), asyncio.create_task(writes()), seen, _fake_drain()
        )


def _fake_drain(failed: int = 0, exitcode: int | None = None) -> hosted.Drain:
    """A drain whose process runs, or exited with `exitcode` when one is given, and
    `failed` of whose passes failed."""
    process = SimpleNamespace(is_alive=lambda: exitcode is None, exitcode=exitcode)
    return hosted.Drain(process, SimpleNamespace(value=failed))


async def test_a_drain_that_exited_ends_the_vector_timing(monkeypatch) -> None:
    monkeypatch.setattr(hosted, "VISIBLE_POLL_S", 0.0)
    monkeypatch.setattr(gates, "VECTOR_VISIBLE_S", 0.2)
    found = hosted.Visible()

    async def writes() -> None:
        found.acked[b"a"] = (1, time.monotonic())

    async def seen(keys) -> dict[bytes, int]:
        return {}  # nothing embeds the chunks

    # A harness failure, not documents that were never visible.
    with pytest.raises(RuntimeError, match="the drain's process exited with 1"):
        await hosted.vector_times(
            found, asyncio.create_task(writes()), seen, _fake_drain(exitcode=1)
        )


async def test_a_failed_drain_pass_is_counted_and_the_next_one_runs(monkeypatch) -> None:
    async def nothing(*_: Any) -> None:
        return None

    monkeypatch.setattr(pg, "open_pool", nothing)
    monkeypatch.setattr(pg, "close_pool", nothing)
    monkeypatch.setattr(
        ch, "get_client", lambda: SimpleNamespace(connect=nothing, disconnect=nothing)
    )
    monkeypatch.setattr(ch, "disconnect_content_shard_clients", nothing)
    monkeypatch.setattr(settings, "content_embed_drain_interval_seconds", 0.0)
    stop, ready, passes = threading.Event(), threading.Event(), []

    async def drain() -> None:
        passes.append(ready.is_set())
        if len(passes) == 1:
            raise RuntimeError("the embedder timed out")
        stop.set()

    monkeypatch.setattr(embed_drain, "drain", drain)
    failed = SimpleNamespace(value=0)

    await hosted._drain(stop, ready, failed)

    assert passes == [True, True] and failed.value == 1


async def test_the_visibility_section_records_the_drains_failed_passes(monkeypatch) -> None:
    monkeypatch.setattr(hosted, "VISIBLE_DOCUMENTS", 2)
    run = _run()
    drains: list[hosted.Drain] = []

    async def ingest_entry(run_) -> Any:
        return run.entries[hosted.FIXED]

    async def clients(run_, ns=hosted.FIXED) -> tuple[Any, Any]:
        return SimpleNamespace(), SimpleNamespace()

    @contextlib.asynccontextmanager
    async def listening() -> AsyncIterator[None]:
        yield

    @contextlib.asynccontextmanager
    async def draining() -> AsyncIterator[hosted.Drain]:
        drains.append(_fake_drain(failed=2))
        yield drains[-1]

    async def visible_writes(entry, docs, group, found) -> None:
        found.timed.append(ChainTimed("write", 5.0, ()))

    async def vector_times(found, writes, seen, drain) -> tuple[list[float], int]:
        assert drain is drains[0]  # the drain's process is watched while the leg times
        await writes
        return [1.0, 2.0], 0

    async def holder_killed(run_) -> dict[str, Any]:
        return {"code": "writer_starting", "refused_s": 1.0, "retried": True}

    monkeypatch.setattr(hosted, "ingest_entry", ingest_entry)
    monkeypatch.setattr(hosted, "_clients", clients)
    monkeypatch.setattr(hosted, "listening", listening)
    monkeypatch.setattr(hosted, "draining", draining)
    monkeypatch.setattr(hosted, "visible_writes", visible_writes)
    monkeypatch.setattr(hosted, "vector_times", vector_times)
    monkeypatch.setattr(hosted, "holder_killed", holder_killed)

    section = await hosted.visibility_leg(run)

    assert section["drain_failed_passes"] == 2 and section["documents"] == 2


class _Started(Exception):
    """A child process stopped once it takes its settings."""


@pytest.mark.parametrize(
    ("target", "args", "kwargs"),
    [
        (hosted.drain_process, (), {"stop": None, "ready": None, "failed": None}),
        (hosted.holder_process, ("o", "ns", SPEC, 0, 0), {"ready": None}),
        (
            hosted.neighbour_process,
            ("o", [], frozenset(), 1),
            {"seed": (0, 1), "stop": None, "ready": None, "failed": None},
        ),
        (loaders.loader_process, (None,), {"reports": None, "go": None, "chunks": None}),
    ],
    ids=["drain", "holder", "neighbour", "loader"],
)
def test_a_runs_child_process_exits_once_the_process_that_started_it_is_gone(
    monkeypatch, target, args, kwargs
) -> None:
    # A coordinator killed with SIGKILL stops none of its children: each must watch it.
    calls: list[str] = []
    monkeypatch.setattr(loaders, "fewer_arenas", lambda: None)

    class Configured(dict):
        def items(self) -> Any:
            calls.append("settings")
            raise _Started

    monkeypatch.setattr(hosted, "exit_with_parent", lambda: calls.append("exit_with_parent"))

    with pytest.raises(_Started):
        target(*args, configured=Configured(), **kwargs)

    assert calls == ["exit_with_parent", "settings"]


def _child_of_a_killed_coordinator(pids: Any) -> None:
    hosted.exit_with_parent()
    pids.put(os.getpid())
    time.sleep(60)


def _coordinator(pids: Any) -> None:
    child = multiprocessing.get_context("spawn").Process(
        target=_child_of_a_killed_coordinator, args=(pids,)
    )
    child.start()
    child.join()


def _running(pid: int) -> bool:
    """Whether `pid` runs: a zombie waiting for its reaper does not."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


@pytest.mark.skipif(sys.platform != "linux", reason="reads the process table under /proc")
def test_exit_with_parent_exits_once_the_process_that_started_it_is_killed() -> None:
    ctx = multiprocessing.get_context("spawn")
    pids = ctx.Queue()
    coordinator = ctx.Process(target=_coordinator, args=(pids,))
    coordinator.start()
    child = pids.get(timeout=60)

    os.kill(coordinator.pid, signal.SIGKILL)
    coordinator.join()

    deadline = time.monotonic() + 30
    while _running(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _running(child)


def _starting() -> writer_client.WriterStarting:
    e = writer_client.WriterStarting(30)
    e.extra["retry_after_s"] = 0
    return e


async def test_a_write_to_a_killed_holders_bucket_is_refused_then_taken_on_retry(
    monkeypatch,
) -> None:
    answers: list[Any] = [_starting(), _starting(), [None]]

    async def submit(entry, entries):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(cw, "submit", submit)

    found = await hosted.killed_write(SimpleNamespace(), ["write"])

    assert found["code"] == "writer_starting" and found["retried"] is True
    assert 0 <= found["refused_s"] < 1.0 and answers == []

    answers[:] = [[None]]
    taken = await hosted.killed_write(SimpleNamespace(), ["write"])
    assert taken["code"] == "written" and taken["retried"] is False

    monkeypatch.setattr(cw, "operation_take_bound_s", lambda: 0.0)
    monkeypatch.setattr(hosted, "HOLDER_RETRY_MARGIN_S", 0.0)
    answers[:] = [_starting()]
    never = await hosted.killed_write(SimpleNamespace(), ["write"])
    assert (never["code"], never["retried"]) == ("writer_starting", False)


def test_a_killed_holders_write_is_retried_past_the_take_of_its_lease(monkeypatch) -> None:
    # A take of a dead holder's lease runs its TTL, then the TTL and the send bound again.
    monkeypatch.setattr(settings, "content_writer_lease_ttl_seconds", 300)
    bound = cw.operation_take_bound_s()

    assert bound >= 600
    assert hosted.holder_retry_s() == bound + hosted.HOLDER_RETRY_MARGIN_S


class _Replicas:
    """A service's client whose replicas are `hosts`, each logging `statements` under every
    tag."""

    def __init__(self, hosts: list[str], statements: int = 0) -> None:
        self.hosts, self.statements, self.sent = hosts, statements, []

    async def execute(self, sql: str) -> None:
        self.sent.append(sql)

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sent.append(sql)
        if "groupUniqArray(hostName())" in sql:
            return [{"hosts": sorted(self.hosts)}]
        assert params is not None and "content.get" in params["tag"]
        return [{"statements": self.statements}]


async def test_a_calls_statements_are_counted_over_each_service_once(monkeypatch) -> None:
    monkeypatch.setattr(settings, "ch_cluster", "ladder")
    search, writer, cell = (
        _Replicas(["s1", "s2"], 3),
        _Replicas(["s2", "s1"], 3),
        _Replicas(["c"], 1),
    )

    found = await hosted.services([search, writer, cell])
    counted = await hosted.tagged_statements(found, "content.get content-ladder:x")

    # Two endpoints of one service are read once; each service's replicas are all read.
    assert found == [search, cell] and counted == 4
    assert search.sent[1] == "SYSTEM FLUSH LOGS ON CLUSTER 'ladder'"
    assert "clusterAllReplicas('ladder', system.query_log)" in search.sent[2]
    assert "clusterAllReplicas('ladder', system.one)" in search.sent[0]


async def test_the_statements_leg_counts_rung_ls_calls_on_the_rungs_shard(monkeypatch) -> None:
    run = _run()
    run.gets = [0, 1, 2]
    ingest = SimpleNamespace(namespace=hosted.INGEST)
    called: dict[str, Any] = {}

    async def ingest_entry(found):
        return ingest

    async def clients(found, ns=hosted.FIXED):
        return _Replicas(["s"]), _Replicas(["w"])

    async def statement_counts(entry, spec, layout, start, queries, gets, counted):
        called.update(entry=entry, spec=spec, layout=layout, start=start, gets=gets)
        called["queries"] = [q.index for q in queries]
        called["counted"] = await counted("content.get content-ladder:x")
        return {"content.get": called["counted"]}

    monkeypatch.setattr(hosted, "ingest_entry", ingest_entry)
    monkeypatch.setattr(hosted, "_clients", clients)
    monkeypatch.setattr(ch, "get_client", lambda: _Replicas(["c"]))

    async def live_versions(entry, indices):
        assert entry is run.entries[hosted.FIXED] and list(indices) == [0, 1, 2]
        return {0: 5, 2: 6}  # document 1 was refused

    monkeypatch.setattr(hosted, "statement_counts", statement_counts)
    monkeypatch.setattr(load, "live_versions", live_versions)

    found = await hosted.statement_leg(run)

    assert found == {"content.get": 0}
    # Only the documents that landed are got: a get of a refused one finds nothing.
    assert called["entry"] is ingest and called["gets"] == [0, 2]
    assert called["spec"] == SPEC and called["layout"] == run.layouts[hosted.FIXED]
    assert called["start"] == hosted.STATEMENT_BASE
    assert called["queries"] == [q.index for q in run.source.queries]


async def test_the_runs_own_legs_run_in_order_on_a_settled_queue(monkeypatch) -> None:
    log: list[str] = []
    entries = _run().entries

    async def place(shard: int, namespaces: Any = (), org: Any = None) -> Any:
        return entries

    async def real_source(path, model, count):
        return hosted.Source(fits.SELF_HOSTED, [])

    async def load_over_processes(run, total, marks, at_mark):
        return {"documents": 100, "window": [0.0, 1.0], "in_flight": 2}

    def leg(name: str, section: Any = None) -> Any:
        async def measured(run: Any, *args: Any) -> Any:
            log.append(name)
            return section if section is not None else {name: 1}

        return measured

    monkeypatch.setattr(load, "place", place)
    monkeypatch.setattr(hosted, "real_source", real_source)
    monkeypatch.setattr(loaders, "load_over_processes", load_over_processes)
    monkeypatch.setattr(hosted, "settle_queue", leg("settle"))
    for name in ("visibility_leg", "statement_leg", "erasure_leg"):
        monkeypatch.setattr(hosted, name, leg(name))
    legs = ["--leg", "erasure", "--leg", "statements"]
    results: dict[str, Any] = {}
    saved: list[set[str]] = []

    args = _args(*READY, "--texts", "c.jsonl", *legs)

    await hosted._on_stack(args, [3], results, lambda r: saved.append(set(r)), list)

    # The statements leg before the erasure leg, whose ended versions a search would read.
    assert log == ["settle", "statement_leg", "erasure_leg"]
    assert results["statements"] == {"statement_leg": 1}
    assert results["erasure_passes"] == {"erasure_leg": 1}
    assert {"statements", "erasure_passes"} <= saved[-1]
    assert "statements" in saved[-2] and "erasure_passes" not in saved[-2]

    log.clear()
    await hosted._on_stack(
        _args(*READY, "--texts", "c.jsonl", "--leg", "statements"), [3], {}, list, list
    )
    assert log == ["statement_leg"]  # no queue to settle for the statements alone

    # A resumed run keeps the section of a leg that writes, which the run it resumes saved,
    # and runs the rest.
    log.clear()
    resumed = {"statements": {"kept": 1}}
    await hosted._on_stack(_args(*READY, "--texts", "c.jsonl", *legs), [3], resumed, list, list)
    assert log == ["settle", "erasure_leg"]
    assert resumed["statements"] == {"kept": 1}


class _Cache:
    """A service's client over replicas each caching `keys`, answering a drop on the
    replica named next in `drops`: a replica that does not hold the key refuses it. Its
    first `empty` reads of a key land on a replica that caches none."""

    def __init__(self, keys: list[str], drops: list[bool], stale: int = 0, empty: int = 0) -> None:
        self.keys, self.drops, self.stale, self.sent = keys, drops, stale, []
        self.empty = empty

    async def execute(self, sql: str) -> None:
        self.sent.append(sql)
        if not self.drops.pop(0):
            raise RuntimeError("the key does not exist on this replica")

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "remote_data_paths" in sql:
            assert "clusterAllReplicas('ladder', view(" in sql
            return [{"stale": self.stale}]
        if self.empty:
            self.empty -= 1
            return []
        return [{"cache_name": "s3_cache", "key": k} for k in self.keys[:1]]


async def test_a_cached_key_is_dropped_on_a_replica_that_holds_it(monkeypatch) -> None:
    monkeypatch.setattr(settings, "ch_cluster", "ladder")
    holding = _Cache(["ab12"], [False, True], stale=2)

    assert await hosted.cache_keys([_Cache([], []), holding]) == (2, True)
    assert holding.sent == ["SYSTEM DROP FILESYSTEM CACHE 's3_cache' KEY `ab12`"] * 2

    # A read that found no key on its replica is read again, not taken for no key cached.
    emptied = _Cache(["ab12"], [True], empty=3)
    assert await hosted.cache_keys([emptied]) == (0, True) and emptied.empty == 0

    monkeypatch.setattr(hosted, "CACHE_DROP_TRIES", 2)
    assert await hosted.cache_keys([_Cache(["ab12"], [False, False])]) == (0, False)
    assert await hosted.cache_keys([_Cache([], [])]) == (0, None)
    with pytest.raises(ValueError, match="a cache key the drop cannot name"):
        await hosted.cache_keys([_Cache(["x` KEY y"], [True])])


async def test_the_erasure_leg_with_nothing_to_supersede_fails_before_it_writes(
    monkeypatch,
) -> None:
    run = _run()
    run.ended = [(0, None), (1, "a"), (2, None), (3, "b")]
    wrote: list[str] = []

    class Writer(_Replicas):
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            if "currentDatabase()" in sql:
                return [{"db": "ladder"}]
            return await super().query_all(sql, params)

    async def clients(found, ns=hosted.FIXED):
        assert ns == hosted.DIRECTORY
        return _Replicas(["s"]), Writer(["w"])

    async def live_versions(entry, indices):
        assert list(indices) == [1, 3]
        return {}  # neither landed

    async def masking_from_now(writer, shard):
        wrote.append("marks")

    async def end_versions(entry, uris):
        wrote.append("ended")
        return len(uris)

    monkeypatch.setattr(hosted, "_clients", clients)
    monkeypatch.setattr(load, "live_versions", live_versions)
    monkeypatch.setattr(hosted, "masking_from_now", masking_from_now)
    monkeypatch.setattr(load, "end_versions", end_versions)

    with pytest.raises(RuntimeError, match="no live version to supersede"):
        await hosted.erasure_leg(run)

    # Neither a watermark moved nor a version ended.
    assert wrote == []


def _erasing(
    monkeypatch: pytest.MonkeyPatch, live: dict[int, int], refused: Collection[int] = ()
) -> list[Any]:
    """The erasure leg's stores faked over `live`, the live version of each document that
    has one: a delete ends a document's version, a superseding write gives it a new one
    unless `refused` names it, and the passes answer as on a store whose patch parts mask
    the rows of the versions ended. The log of what the leg ended, wrote and read."""
    log: list[Any] = []

    class Writer(_Replicas):
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            if "currentDatabase()" in sql:
                return [{"db": "ladder"}]
            return await super().query_all(sql, params)

    async def clients(found, ns=hosted.FIXED):
        assert ns == hosted.DIRECTORY
        return _Replicas(["s"]), Writer(["w"])

    async def live_versions(entry, indices):
        return {d: live[d] for d in indices if d in live}

    async def masking_from_now(writer, shard):
        log.append("marks")

    async def end_versions(entry, uris):
        log.append(("ended", sorted(uris)))
        for d in [d for d in live if corpus.uri_of(d) in uris]:
            live.pop(d)
        return len(uris)

    async def write_batch(entry, docs, layout, upserts=False):
        log.append(("wrote", [d.index for d in docs], upserts))
        landed = [d.index for d in docs if d.index not in refused]
        live.update({d: live[d] + 100 for d in landed})
        return load.Loaded(documents=len(landed), refused=len(docs) - len(landed))

    async def version_rows(search, entry, versions, patched=True):
        log.append(("rows", versions))
        return 0 if "masked" in log else 3

    async def masking_pass(shard):
        log.append("masked")

    async def compact_shard(shard, result, bound):
        log.append("compacted")

    async def no_parts(writer, table):
        return []

    async def no_logs(writer, clients, database, since):
        return [], []

    async def no_rates(clients, database):
        return {}

    async def no_lifetime(writer):
        return 0.0

    async def no_keys(clients):
        return 0, True

    async def server_now(writer):
        return 0

    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", -1.0)
    monkeypatch.setattr(hosted, "CACHE_MARGIN_S", 0.0)
    monkeypatch.setattr(hosted, "_clients", clients)
    monkeypatch.setattr(load, "live_versions", live_versions)
    monkeypatch.setattr(hosted, "masking_from_now", masking_from_now)
    monkeypatch.setattr(load, "end_versions", end_versions)
    monkeypatch.setattr(load, "write_batch", write_batch)
    monkeypatch.setattr(hosted, "version_rows", version_rows)
    monkeypatch.setattr(load, "server_now_us", server_now)
    monkeypatch.setattr(hosted, "masking_pass", masking_pass)
    monkeypatch.setattr(content_compaction, "compact_shard", compact_shard)
    monkeypatch.setattr(content_passes, "patched_parts", no_parts)
    monkeypatch.setattr(hosted, "pass_logs", no_logs)
    monkeypatch.setattr(hosted, "mask_figures", lambda *_: {"patch_parts": {"written": 1}})
    monkeypatch.setattr(hosted, "merge_rates", no_rates)
    monkeypatch.setattr(hosted, "parts_lifetime_s", no_lifetime)
    monkeypatch.setattr(hosted, "cache_keys", no_keys)
    return log


async def test_the_erasure_leg_counts_only_the_supersedes_that_landed(monkeypatch) -> None:
    run = _run(batch=10)
    run.ended = [(d, "a") for d in range(8)]
    # Documents 1, 3, 5 and 7 are superseded; the writes of 5 and 7 are refused.
    log = _erasing(monkeypatch, {d: 10 + d for d in range(8)}, refused={5, 7})

    section = await hosted.erasure_leg(run)

    # A refused write leaves its version live: its rows are not read as ones the masking
    # pass must take, and it is counted apart.
    assert section["ended"] == {"deleted": 4, "superseded": 2, "refused": 2}
    assert [e for e in log if e[0] == "rows"] == [("rows", [11, 13])] * 3
    assert section["patch_parts"]["applied"] is True


async def test_the_erasure_leg_whose_every_supersede_was_refused_fails_before_the_passes(
    monkeypatch,
) -> None:
    run = _run(batch=10)
    run.ended = [(0, "a"), (1, "a")]
    log = _erasing(monkeypatch, {0: 10, 1: 11}, refused={1})

    with pytest.raises(RuntimeError, match="the erasure leg superseded no version"):
        await hosted.erasure_leg(run)

    # No pass ran, so a resume may write the supersede again.
    assert log[-1] == ("wrote", [1], True)
    assert "masked" not in run.results[hosted.ERASURE_ENDS]


async def test_a_resumed_erasure_leg_ends_only_the_saved_versions_still_live(
    monkeypatch,
) -> None:
    run = _run(batch=10)
    run.ended = [(0, None), (1, "a"), (2, None), (3, "b")]
    # The killed run saved the versions it ends, deleted document 0 and superseded 3.
    saved = {"superseded": [[1, 7], [3, 8]], "deleted": [0, 2]}
    run.results[hosted.ERASURE_ENDS] = json.loads(json.dumps(saved))
    log = _erasing(monkeypatch, {1: 7, 3: 9, 2: 5})

    section = await hosted.erasure_leg(run)

    # No watermark moved again; the saved deletes ended, document 0's already gone, and only
    # document 1 superseded, as a new version of it; the rows read are of the saved
    # versions, and the supersede the killed run landed counts.
    assert log[:3] == [
        ("ended", [corpus.uri_of(0), corpus.uri_of(2)]),
        ("wrote", [1], True),
        ("rows", [7, 8]),
    ]
    assert section["ended"] == {"deleted": 2, "superseded": 2, "refused": 0}
    assert run.results[hosted.ERASURE_ENDS] == saved | {"masked": True}


async def test_a_supersede_whose_document_has_no_live_version_counts_as_refused(
    monkeypatch,
) -> None:
    run = _run(batch=10)
    run.ended = [(0, None), (1, "a"), (2, None), (3, "b")]
    # The killed run saved the versions it ends; document 3 has had no live version since.
    saved = {"superseded": [[1, 7], [3, 8]], "deleted": [0, 2]}
    run.results[hosted.ERASURE_ENDS] = json.loads(json.dumps(saved))
    log = _erasing(monkeypatch, {0: 4, 1: 7, 2: 5})

    section = await hosted.erasure_leg(run)

    # No new version replaced document 3's: its rows are not read, and it counts as refused.
    assert [e for e in log if e[0] == "rows"] == [("rows", [7])] * 3
    assert section["ended"] == {"deleted": 2, "superseded": 1, "refused": 1}


async def test_the_erasure_legs_masking_run_starts_where_an_hourly_run_would_have_left_it(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 30.0)
    now = datetime(2026, 6, 1, 12, tzinfo=UTC)
    fixed = SimpleNamespace(org_id=1, ns_id=2, org="o", namespace="ns0")
    trained = SimpleNamespace(org_id=1, ns_id=3, org="o", namespace="ns6")
    nonce = uuid.uuid4()
    began = now - timedelta(days=3)  # when a training of the load began
    training = content_passes.Mark(1, 3, content_passes.TRAINING, began, True, nonce, began)
    written: list[dict[str, Any]] = []

    async def placements(c, shard):
        assert shard == 7
        return content_masking.Placements([fixed, trained], [])

    async def marks(c, passes):
        assert set(passes) == {content_passes.MASKING, content_passes.TRAINING}
        return {(1, 3, content_passes.TRAINING): training}

    async def shard_now(c):
        return now

    async def write_marks(c, rows):
        written.extend(rows)

    monkeypatch.setattr(content_masking, "placements", placements)
    monkeypatch.setattr(content_passes, "marks", marks)
    monkeypatch.setattr(content_passes, "now", shard_now)
    monkeypatch.setattr(content_passes, "write_marks", write_marks)

    await hosted.masking_from_now(SimpleNamespace(), 7)

    # Every active namespace's watermark at the settle time ago, not the epoch: the timed
    # run stages only what the leg ends. A trained namespace's mark keeps its training's
    # nonce, or the run would go back to where that training began.
    upto = now - timedelta(seconds=30)
    assert [(r["ns_id"], r["pass"], r["watermark"], r["nonce"]) for r in written] == [
        (2, content_passes.MASKING, upto, content_masking.NO_NONCE),
        (3, content_passes.MASKING, upto, nonce),
    ]
    masking = content_passes.Mark(1, 3, content_passes.MASKING, upto, False, nonce, now)
    marks_after = {
        (1, 3, content_passes.TRAINING): training,
        (1, 3, content_passes.MASKING): masking,
    }
    assert content_masking.starts_from(marks_after, (1, 3)) == (upto, nonce)


# --- rung H2's lexical leg ----------------------------------------------------------------
def _labelled_set(tmp_path: Any) -> str:
    """A BEIR set of four passages, one titled and one blank, and three questions, the
    third judged with no relevant passage."""
    root = tmp_path / "tiny"
    (root / "qrels").mkdir(parents=True)
    passages = [
        {"_id": "p1", "title": "Alpha", "text": "alpha beta gamma"},
        {"_id": "p2", "title": "", "text": "delta epsilon"},
        {"_id": "p3", "title": "", "text": "   "},
        {"_id": "p4", "title": "", "text": "zeta eta theta"},
    ]
    (root / "corpus.jsonl").write_text("".join(json.dumps(p) + "\n" for p in passages))
    questions = [{"_id": f"q{i}", "text": f"question  {i}"} for i in (1, 2, 3)]
    (root / "queries.jsonl").write_text("".join(json.dumps(q) + "\n" for q in questions))
    (root / "qrels" / "test.tsv").write_text(
        "query-id\tcorpus-id\tscore\nq1\tp1\t1\nq2\tp4\t1\nq3\tp2\t0\n"
    )
    return str(root)


@pytest.mark.usefixtures("cloud_key")
def test_h2s_lexical_leg_is_refused_without_a_labelled_set_or_a_question(tmp_path) -> None:
    rates = dict.fromkeys(gates.COST_RATES, 1.0)
    model = _file(
        tmp_path, "model.json", {"narrowest_draws": 40, "peak_rate": 90.0, "cost_rates": rates}
    )
    texts = _texts(tmp_path, {"text": "a b", "path": "a.md"})
    ready = [*READY, "--texts", texts, "--model", model, "--peak-rate", "90"]

    assert hosted.refusal(_args(*ready, rung="H2")) == (
        "rung H2's lexical leg writes a labelled set into its slice: --labelled"
    )
    empty = tmp_path / "empty"
    empty.mkdir()
    assert hosted.refusal(_args(*ready, "--labelled", str(empty), rung="H2")) == (
        f"{empty} holds no labelled set: it lacks corpus.jsonl, queries.jsonl, qrels/test.tsv"
    )
    labelled = ["--labelled", _labelled_set(tmp_path)]
    assert hosted.refusal(_args(*ready, *labelled, rung="H2")) is None
    # a labelled arm of no question would judge nothing
    assert hosted.refusal(_args(*ready, *labelled, "--labelled-questions", "0", rung="H2")) == (
        "rung H2's lexical leg draws at least one question: --labelled-questions"
    )
    # no lexical leg: no set
    assert hosted.refusal(_args(*ready, "--leg", "latency", rung="H2")) is None

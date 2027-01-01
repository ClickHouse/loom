"""Rung L's run (`bench/content_scale.py run`): the corpus, drawn from the generator the rig
calibrated, loaded onto a stack of the ladder's own, the exact hybrid truth computed from
the same stream, then every class and readable share searched warm, cold-data and fully
cold. The generator is load, not evidence: the run takes it whether the rig's check passed
or not, and its results' load_generator section holds the spec with the rig's checks,
marked as load (`rig_generator`). The growth file's generator section is another, which
rung H3's gate reads.

The stack keeps the shards' parts on an object store behind a filesystem cache, as
ClickHouse Cloud does, and the run refuses one that does not and records which object store
it is (`content_scale_load.shard_storage`): the cold gate judges only a remote one. Once
loaded, it waits for each slice's training to catch up (`content_scale_load.trained`), and
each row records whether each of its namespaces is read through its lists or whole. The
first namespace holds 3 in 10 documents (`content_scale_load.DEAL`), so at the rung's size
the one-namespace class is searched through its lists.

The classes are one namespace, five, and the whole org of `NAMESPACES`. A reader of share f
reads the namespace-wide documents and is granted whole access groups until the chunks it
reads in its class's namespaces are within 5% of f of theirs (`content_scale_corpus.grant`);
at f = 1 it reads every group. A search's query vector is the generator's
(`content_scale_load.generator_embeds`). With `--ingest-rate` a writer keeps adding
documents while the searches run, each batch on its schedule, into a namespace and a group
no reader is granted, so the truth holds and the shard still takes the writes; the rate it
reached is recorded. The writer is a process of its own (`start_writer`): its documents'
drawing and its batches' work never hold up the loop that times the searches, which start
once its first batch has landed. Beside the batches, which it does not time, the writer adds
one document and then writes it again as a new version every `TIMED_EVERY_S`, each a write
of one document as a knowledge.add and an upsert are. It times each one's batch from once it
holds its bucket's lock (`content_writer.run`), so its wait behind the batches is not
counted, and the writer's steps (1) to (6) within it, each around the writer's function that
makes its store call. The write_chain section holds each step's p50 and p99 in the order the
steps ran, the chain's p50, p99 and count, and the p99 and count of adds and of upserts
apart. The writer draws its documents and builds their writes and vectors in threads, off
the loop that times the writes, so a timed write that resumes during that work waits a few
milliseconds for the interpreter's lock, not for the whole of the work. Without
`--ingest-rate` no writer runs and the run writes no write_chain section.

Each (class, share, cache) cell searches every query for its early page in one pass, then
for its complete answer in another. A warm cell first runs every complete search once,
untimed, so its timed searches find the caches as use leaves them, not as one search of the
same query just left them. A row of the results is one cell: recall@10 of the complete
answer against the truth, its p50 and p99, the mean bytes read, fetched from the object
store and read from the cache, CPU-seconds, GETs and statements of a complete search, the
p50 time to the first result (the answer less its rescoring and page stages) and to the
early page with the early page's recall, how often the complete top 10 differs from the
early one, how many answers came back short with no coverage note, and whether the writer
was ingesting throughout. The results are saved again after each row, so a run that stops
keeps the rows it finished.

After the cells, the one-namespace class's readers of f = 1 and f = 0.01 each get up to
1,000 documents they read by address (`shard_reads.get`), warm: every get once untimed, then
each one timed. The get section holds each reader's p50, p99 and count.

Once the writer has stopped, this process counts three more sections, in this order: each
op's most statements a call (`statement_counts`), the masking pass's deletes
(`erasure_section`) and each search's keyed reads and rounds (`keyed_section`). A resumed
run keeps the statements section of the run it resumes, when its file holds one. Right after
the load, vector_layout holds the most parts a `vector_codes` partition of the run's
namespaces holds, which the vector-growth gate records.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import itertools
import json
import multiprocessing
import queue
import secrets
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from multiprocessing.process import BaseProcess
from multiprocessing.queues import Queue
from multiprocessing.synchronize import Event
from pathlib import Path
from typing import Any, NamedTuple
from unittest import mock

import numpy as np

from bench import content_scale_corpus as corpus
from bench import content_scale_gates as gates
from bench import content_scale_load as load
from bench import content_scale_rig as rig
from bench import content_scale_slices as slices
from server.core import ch, content_directory, pg
from server.erasure.app import content_masking
from server.erasure.store import content_passes
from server.knowledge.app import content_search, shard_reads
from server.knowledge.app import content_writer as cw
from server.knowledge.domain.content_seal import doc_address
from server.settings import settings

SCOPES = {
    "one": load.NAMESPACES[:1],
    "five": load.NAMESPACES[:5],
    "org": load.NAMESPACES,
}
INGEST = "ingest"  # the namespace the concurrent writer adds to
TRUTH_BATCH = 4096  # documents a truth batch
# How often the writer process looks for its stop, and how long its parent waits for it to
# give up its leases before it is killed.
STOP_POLL_S = 1.0
STOP_WAIT_S = 120.0
# Beside its batches, the writer adds one document and then writes it again as a new version
# every `TIMED_EVERY_S`: the write chain's timed writes, one document each, as a
# knowledge.add and an upsert are. A pair waits for its vectors' batch twice, so up to
# `TIMED_IN_FLIGHT` run at once. Their documents lie `TIMED_PAST` past the batches' first,
# farther than any batches of a run reach.
TIMED_EVERY_S = 2.0
TIMED_IN_FLIGHT = 32
TIMED_PAST = 1 << 40
# The content writer's steps (1) to (6), as its module docstring numbers them, under the
# write_chain gate's names: each is timed around the writer's function that makes its store
# call.
STEP_CALLS = {
    "heads read": "_heads",
    "keys and holds": "_keys",
    "batch log": "_write_log",
    "rows": "_send_before_heads",
    "heads": "_insert_heads",
    "lease re-check": "_recheck",
}
GETS = 1000  # documents each reader of the get gate gets at most
# The keyed reads' refill and worst cases each search the first `KEYED_SEARCHES` queries in
# `KEYED_NAMESPACE`, read whole, once a first search's page had its documents' versions
# ended; the erasure section ends versions there too. No get reads that namespace, and every
# cell that reads it and the statements section run before. A resumed run has the masking
# pass take the ended versions' code rows, postings and chunk terms before it writes their
# documents again, so the keyed searches it counts again read each of their chunks once from
# the namespace's lists (`mask_ended`).
KEYED_NAMESPACE = SCOPES["five"][1]
KEYED_SEARCHES = 20
# The rescoring margin of a worst-case search, in deviations: no stopping rule holds under
# it, so the search rescores up to `content_rescore_limit`.
WORST_MARGIN = 1e9
# The keyed rounds whose statements the keyed_reads section times.
KEYED_ROUNDS = ("vectors", "heads", "completion", "segments")
# The ops the statements section counts, each called `STATEMENT_CALLS` times.
STATEMENT_OPS = ("content.search", "content.get", "content.write")
STATEMENT_CALLS = 20
# The documents of `KEYED_NAMESPACE` whose versions the run ends before its masking pass.
MASKED_DOCUMENTS = 100

Results = dict[str, Any]


def _chunk(
    d: corpus.Document, c: int, layout: corpus.Layout, entries: Mapping[str, Any]
) -> rig.Chunk:
    name = load.namespace_of(d.index)
    return rig.Chunk(
        load.chunk_id(d.index, c),
        name,
        layout.group_of(d.index),
        d.vectors[c],
        d.texts[c],
        load.chunk_key(entries[name], d, c),
    )


def chunks(
    spec: corpus.Spec,
    layout: corpus.Layout,
    total: int,
    entries: Mapping[str, content_directory.Entry],
) -> Iterator[list[rig.Chunk]]:
    """The corpus as the truth reads it, a batch at a time."""
    for batch in corpus.batches(spec, total, TRUTH_BATCH):
        yield [_chunk(d, c, layout, entries) for d in batch for c in range(len(d.texts))]


def wide_chunks(
    spec: corpus.Spec,
    layout: corpus.Layout,
    total: int,
    entries: Mapping[str, content_directory.Entry],
) -> Iterator[list[rig.Chunk]]:
    """The namespace-wide documents' chunks alone, the only ones the term statistics
    count, so their pass draws no other document."""
    for start in range(0, total, TRUTH_BATCH):
        end = min(start + TRUTH_BATCH, total)
        docs = [corpus.document(spec, d) for d in range(start, end) if layout.group_of(d) is None]
        yield [_chunk(d, c, layout, entries) for d in docs for c in range(len(d.texts))]


Grants = Mapping[str, Mapping[float, list[int] | None]]


def cases(grants: Grants) -> list[rig.Case]:
    return [
        rig.Case(f"{cls}@{share:g}", cls, None if g is None else frozenset(g))
        for cls, by_share in grants.items()
        for share, g in by_share.items()
    ]


def draw_grants(
    layout: corpus.Layout, counts: Sequence[int], seed: int
) -> dict[str, dict[float, list[int] | None]]:
    """One reader a class and share: every group at f = 1, else, beside the namespace-wide
    documents every reader reads, groups granted until the chunks it reads in the class's
    namespaces are within 5% of f of theirs."""
    rng = np.random.default_rng(seed)
    out: dict[str, dict[float, list[int] | None]] = {}
    for cls, namespaces in SCOPES.items():
        inside = [n if load.namespace_of(d) in namespaces else 0 for d, n in enumerate(counts)]
        groups, wide = corpus.group_rows(layout, inside)
        rows = {g: n for g, n in groups.items() if n}
        out[cls] = {}
        for share in gates.SHARES:
            granted = None if share == 1.0 else corpus.grant(rows, share, rng, held=wide)
            if share != 1.0 and granted is None:
                raise SystemExit(f"no draw of groups reaches f = {share:g} for {cls}")
            out[cls][share] = granted
    return out


def _last_ms(shape: str, stage: content_search.Stage) -> float:
    s = content_search.stage_times(shape, stage).percentile(1.0, window=1, least=1)
    return 0.0 if s is None else s * 1000


def _q(values: Sequence[float], q: float) -> float:
    found = load.quantile(values, q)
    return 0.0 if found is None else found


async def search_cell(
    cls: str,
    share: float,
    groups: Sequence[int],
    cache: load.Cache,
    queries: Sequence[corpus.Query],
    truth: Sequence[Sequence[int]],
    servers: Sequence[Any],
) -> Results:
    """One (class, share, cache) row: a warm-up pass for a warm cell, then every query's
    early page in one pass and its complete answer in the next."""
    whole_org = cls == "org"
    namespaces = SCOPES[cls]
    shape = content_search.scope_class(len(namespaces), whole_org=whole_org)

    def search(q: corpus.Query, *, early: bool) -> load.Search:
        return load.search_of(namespaces, q.text, groups, whole_org=whole_org, early=early)

    if cache is load.Cache.WARM:
        for q in queries:
            await search(q, early=False)()
    early = [await load.measured(search(q, early=True), servers, cache) for q in queries]
    full, first_ms = [], []
    for q in queries:
        found = await load.measured(search(q, early=False), servers, cache)
        later = _last_ms(shape, content_search.Stage.RESCORING) + _last_ms(
            shape, content_search.Stage.PAGE
        )
        first_ms.append(max(found.ms - later, 0.0))
        full.append(found)
    reads = sum((f.reads for f in full), load.Reads())
    n = len(queries)
    return {
        "class": cls,
        "share": share,
        "cache": str(cache),
        "queries": n,
        "recall": float(
            np.mean([rig.recall_at(f.page, w) for f, w in zip(full, truth, strict=True)])
        ),
        "p50_ms": _q([f.ms for f in full], 0.5),
        "p99_ms": _q([f.ms for f in full], 0.99),
        "read_bytes": reads.read_bytes / n,
        "fetched_bytes": reads.fetched_bytes / n,
        "cached_bytes": reads.cached_bytes / n,
        "cpu_s": reads.cpu_s / n,
        "gets": reads.gets / n,
        "statements": reads.statements / n,
        "first_result_ms": _q(first_ms, 0.5),
        "first_page_ms": _q([e.ms for e in early], 0.5),
        "first_page_recall": float(
            np.mean([rig.recall_at(e.page, w) for e, w in zip(early, truth, strict=True)])
        ),
        "late_change_share": sum(
            e.page[: rig.TOP] != f.page[: rig.TOP] for e, f in zip(early, full, strict=True)
        )
        / n,
        "unmarked_short": sum(len(f.page) < rig.TOP and not f.coverage for f in full),
    }


@dataclass(frozen=True)
class Ingest:
    """What the concurrent writer writes: documents from `start` on, in a group past the
    layout's, at `rate` a second in batches of `batch`, `in_flight` at once."""

    spec: corpus.Spec
    layout: corpus.Layout
    start: int
    rate: float
    batch: int
    in_flight: int


class BatchLanded(NamedTuple):
    """A batch the writer wrote: its index k, start in seconds and documents written."""

    k: int
    started: float
    documents: int


class StepTimed(NamedTuple):
    """A writer step of a timed write: when it first started within the write, and its time
    in all, in ms."""

    step: str
    start_ms: float
    ms: float


class ChainTimed(NamedTuple):
    """A timed write's batch (`content_writer.run`), from once it holds its bucket's lock:
    its kind, an upsert when its entry names a head, its time in ms, and each step it ran,
    in the order the steps started."""

    kind: str
    ms: float
    steps: tuple[StepTimed, ...]


class WriterFailed(NamedTuple):
    """The error that stopped the writer."""

    error: str


Told = BatchLanded | ChainTimed | WriterFailed


@dataclass
class _Chain:
    started: float
    steps: dict[str, tuple[float, float]] = field(default_factory=dict)  # first start, seconds


# Set in a timed write's task (`timed_pair`): the content writer batch it runs is timed.
_TIMED: ContextVar[bool] = ContextVar("content_ladder_timed", default=False)
# The timed batch a step's call runs within, in the task that runs it; None outside one.
_CHAIN: ContextVar[_Chain | None] = ContextVar("content_ladder_chain", default=None)


def _timed_step(step: str, call: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    async def timed(*args: Any, **kwargs: Any) -> Any:
        chain = _CHAIN.get()
        if chain is None:
            return await call(*args, **kwargs)
        started = time.monotonic()
        try:
            return await call(*args, **kwargs)
        finally:
            first, seconds = chain.steps.get(step, (started - chain.started, 0.0))
            chain.steps[step] = (first, seconds + time.monotonic() - started)

    return timed


def _timed_run(
    run: Callable[..., Awaitable[list[Any]]], tell: Callable[[Told], None]
) -> Callable[..., Awaitable[list[Any]]]:
    async def timed(bucket: Any, entries: list[Any]) -> list[Any]:
        if not _TIMED.get():
            return await run(bucket, entries)
        chain = _Chain(time.monotonic())
        token = _CHAIN.set(chain)
        try:
            refused = await run(bucket, entries)
        finally:
            _CHAIN.reset(token)
        if all(r is not None for r in refused):
            return refused  # refused whole: nothing written, so nothing to time
        ms = (time.monotonic() - chain.started) * 1000
        kind = "upsert" if any(e.over is not None for e in entries) else "add"
        steps = tuple(
            StepTimed(step, first * 1000, seconds * 1000)
            for step, (first, seconds) in chain.steps.items()
        )
        tell(ChainTimed(kind, ms, steps))
        return refused

    return timed


@contextlib.contextmanager
def timed_chain(tell: Callable[[Told], None]) -> Iterator[None]:
    """Each timed write's batch in this process (`timed_pair`) told as it returns, timed
    from once it holds its bucket's lock (`content_writer.run`) and by step (`STEP_CALLS`).
    The batches' writes are not timed, nor a write's wait for the lock, and a write that
    raises, or whose every entry is refused, is not told."""
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(cw, "run", _timed_run(cw.run, tell)))
        for step, name in STEP_CALLS.items():
            timed = _timed_step(step, getattr(cw, name))
            stack.enter_context(mock.patch.object(cw, name, timed))
        yield


def chain_section(timed: Sequence[ChainTimed]) -> Results | None:
    """The write_chain section from the writes `timed`: each step's p50 and p99, the steps
    in the order they ran, by their median start; the chain's p50, p99 and count; and each
    kind's p99 and count. None when nothing was timed."""
    if not timed:
        return None
    starts: defaultdict[str, list[float]] = defaultdict(list)
    times: defaultdict[str, list[float]] = defaultdict(list)
    for t in timed:
        for s in t.steps:
            starts[s.step].append(s.start_ms)
            times[s.step].append(s.ms)
    order = sorted(times, key=lambda s: float(np.median(starts[s])))
    kinds = {k: [t.ms for t in timed if t.kind == k] for k in gates.WRITE_KINDS}
    return {
        "steps": [
            {"step": s, "p50_ms": _q(times[s], 0.5), "p99_ms": _q(times[s], 0.99)} for s in order
        ],
        "p50_ms": _q([t.ms for t in timed], 0.5),
        "p99_ms": _q([t.ms for t in timed], 0.99),
        "count": len(timed),
        "kinds": {k: {"p99_ms": _q(ms, 0.99), "count": len(ms)} for k, ms in kinds.items() if ms},
    }


async def draw(spec: corpus.Spec, start: int, count: int) -> list[corpus.Document]:
    """`count` documents of the corpus from `start` on, drawn in a thread: the writer's loop
    times the writes (`timed_chain`)."""
    return await asyncio.to_thread(lambda: list(corpus.documents(spec, start, count)))


async def ingest(
    entry: content_directory.Entry, job: Ingest, landed: Callable[[BatchLanded], None]
) -> None:
    """`job`'s documents written into `entry`'s namespace until cancelled, in a group no
    reader is granted: batch k is due k * batch / rate seconds in, at most `in_flight` at
    once, so a write's own time does not slow the schedule. A batch starts at its due time,
    or later when no slot was free then."""
    hidden = job.layout.groups  # one past every group a reader may be granted
    began = time.monotonic()

    async def write(k: int) -> None:
        due = k * job.batch / job.rate
        started = max(due, time.monotonic() - began)
        await asyncio.sleep(max(0.0, began + due - time.monotonic()))
        docs = await draw(job.spec, job.start + k * job.batch, job.batch)
        got = await load.write_batch(entry, docs, job.layout, group_index=hidden)
        landed(BatchLanded(k, started, got.documents))

    def batches() -> Iterator[Any]:
        k = 0
        while True:
            yield write(k)
            k += 1

    await load.bounded(batches(), job.in_flight)


@contextlib.contextmanager
def timing() -> Iterator[None]:
    """The content writer batches this task runs in the block timed (`timed_chain`)."""
    token = _TIMED.set(True)
    try:
        yield
    finally:
        _TIMED.reset(token)


async def timed_pair(entry: content_directory.Entry, job: Ingest, j: int) -> None:
    """The timed writes of pair `j` (`timed_chain`), in the group `ingest` writes: document
    `job.start + TIMED_PAST + 2j` added alone, then written alone again as a new version,
    with the content of the document after it. A refused add is not written again."""
    hidden = job.layout.groups
    added, again = await draw(job.spec, job.start + TIMED_PAST + 2 * j, 2)
    with timing():
        landed = await load.write_batch(entry, [added], job.layout, group_index=hidden)
        if landed.refused:
            return  # the upsert reads the add's head: none landed
        again = replace(again, index=added.index)
        await load.write_batch(entry, [again], job.layout, group_index=hidden, upserts=True)


async def timed_writes(entry: content_directory.Entry, job: Ingest) -> None:
    """The timed writes beside `ingest`'s batches until cancelled: pair j is due
    `TIMED_EVERY_S` times j seconds in, at most `TIMED_IN_FLIGHT` at once."""
    began = time.monotonic()

    async def pair(j: int) -> None:
        await asyncio.sleep(max(0.0, began + j * TIMED_EVERY_S - time.monotonic()))
        await timed_pair(entry, job, j)

    await load.bounded((pair(j) for j in itertools.count()), TIMED_IN_FLIGHT)


def reached_rate(landed: Mapping[int, BatchLanded], batch: int, rate: float) -> float:
    """The documents a second the writer reached over the batches that landed in order from
    the first: their documents over the time from its start to the end of the last one's
    slot, its start plus `batch / rate`. A batch's landing lags its start by the writer's
    batch timers, so the time it landed would hold every rate below `rate`. When the last
    one started at its due time, as `ingest` computes it, the batches kept their schedule
    and reached `rate` exactly, less the documents refused: dividing by its start would
    round below `rate` for most rates."""
    k = 0
    while k in landed:
        k += 1
    if not k:
        return 0.0
    documents = sum(landed[i].documents for i in range(k))
    started = landed[k - 1].started
    if started <= (k - 1) * batch / rate:
        return documents / (k * batch) * rate
    return documents / (started + batch / rate)


async def write_until(
    job: Ingest, tell: Callable[[Told], None], stopped: Callable[[], bool]
) -> None:
    """The writer process's work: `writes` on a Postgres pool and ClickHouse clients of its
    own. It tells the error that stopped it."""
    await pg.open_pool()
    cell = ch.get_client()
    try:
        await cell.connect()
        await writes(job, tell, stopped)
    except Exception as e:  # noqa: BLE001 — a dead writer is told, and the searches go on
        tell(WriterFailed(f"{type(e).__name__}: {e}"))
    finally:
        await ch.disconnect_content_shard_clients()
        await cell.disconnect()
        await pg.close_pool()


async def writes(job: Ingest, tell: Callable[[Told], None], stopped: Callable[[], bool]) -> None:
    """The INGEST namespace's writer leases taken and given up (`load.writing`), and
    `ingest` run until `stopped`, and `timed_writes` beside it, telling each landed batch
    and each timed write (`timed_chain`)."""
    async with load.writing():
        entry = (await content_directory.resolve(load.ORG, [INGEST])).placed[INGEST]
        with timed_chain(tell):
            tasks = [
                asyncio.create_task(ingest(entry, job, tell)),
                asyncio.create_task(timed_writes(entry, job)),
            ]
            while not stopped() and not any(t.done() for t in tasks):
                await asyncio.wait(tasks, timeout=STOP_POLL_S, return_when=asyncio.FIRST_COMPLETED)
            for t in tasks:
                t.cancel()
            # A cancelled task's CancelledError is no Exception.
            for ended in await asyncio.gather(*tasks, return_exceptions=True):
                if isinstance(ended, Exception):
                    raise ended


def _writer_main(job: Ingest, events: Queue[Told], stop: Event) -> None:
    parent = multiprocessing.parent_process()

    def stopped() -> bool:
        # A writer whose run died stops too: a killed run leaves no writer behind.
        return stop.is_set() or parent is None or not parent.is_alive()

    asyncio.run(write_until(job, events.put, stopped))


@dataclass
class Writer:
    """The writer process that adds documents while the searches run, and what it told: each
    landed batch's start and documents, each timed write, and the error that stopped it."""

    process: BaseProcess
    events: Queue[Told]
    stop: Event
    rate: float
    batch: int
    landed: dict[int, BatchLanded] = field(default_factory=dict)
    chains: list[ChainTimed] = field(default_factory=list)
    error: str = ""

    def poll(self) -> None:
        """Takes in what the writer told since the last poll."""
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                return
            match event:
                case BatchLanded():
                    self.landed[event.k] = event
                case ChainTimed():
                    self.chains.append(event)
                case WriterFailed(error):
                    self.error = error

    @property
    def alive(self) -> bool:
        """Whether the writer process runs and had told no error at the last poll."""
        return self.process.is_alive() and not self.error

    def summary(self) -> Results:
        """What the writer wrote and the rate it reached, as of the last poll."""
        error = self.error
        if not error and not self.process.is_alive():
            error = f"the writer process exited with code {self.process.exitcode}"
        return {
            "documents": sum(b.documents for b in self.landed.values()),
            "batches": len(self.landed),
            "docs_per_s": reached_rate(self.landed, self.batch, self.rate),
            "error": error,
        }

    def write_chain(self) -> Results | None:
        """The write_chain section, as of the last poll."""
        return chain_section(self.chains)

    def close(self) -> None:
        """The process stopped: asked to give up its leases, killed when it does not."""
        self.stop.set()
        self.process.join(STOP_WAIT_S)
        if self.process.is_alive():
            self.process.kill()
            self.process.join()


def start_writer(job: Ingest) -> Writer:
    """The writer process started, fresh (spawned), so it inherits no loop, pool or client
    of this one."""
    ctx = multiprocessing.get_context("spawn")
    events, stop = ctx.Queue(), ctx.Event()
    process = ctx.Process(
        target=_writer_main, args=(job, events, stop), name="content-ladder-writer", daemon=True
    )
    process.start()
    return Writer(process, events, stop, job.rate, job.batch)


def rig_generator(path: str) -> tuple[corpus.Spec, Results]:
    """The generator of the rig's output at `path` (`content_scale.py rig`): its spec, and
    its section of a run's results, the spec with the rig's check and filtered check. A
    check that failed or never ran does not refuse it: a corpus drawn from it is load, not
    evidence, and its points join no fit unless its check passed (`content_scale_fit.fit`).
    ValueError when the file names no spec."""
    found = json.loads(Path(path).read_text())
    if not found.get("spec"):
        raise ValueError(f"{path} names no generator spec: --rig takes the rig's output")
    spec = corpus.Spec(**found["spec"])
    section = {
        "spec": asdict(spec),
        "generator_check": found.get("generator_check") or [],
        "filtered_check": found.get("filtered_check") or [],
        "load": True,
    }
    return spec, section


def drawn(args: argparse.Namespace) -> dict[str, Any]:
    """What sets a run's documents, readers, queries, truth and writer beside the generator,
    and the lexical weight the build searches at: a resumed run must be given the same. No
    flag sets the weight, so a file saved at another one needs a fresh run."""
    return {
        "documents": args.documents or gates.RUNGS["L"].documents,
        "seed": args.seed,
        "queries": args.queries,
        "ingest_rate": args.ingest_rate,
        "lexical_weight": rig.LEXICAL_WEIGHT,
    }


async def rung_l(
    args: argparse.Namespace,
    spec: corpus.Spec,
    generator: Results,
    save: Callable[[Results], None],
    earlier: Results,
) -> Results:
    """Rung L on the ClickHouse and Postgres this process's settings name, both the ladder's
    own and migrated: content shards live under the Postgres authority. Its corpus is drawn
    from the generator at `spec`, whose section (`rig_generator`) the results hold. `save`
    takes the results after each row; `earlier` holds the results of the run this one
    resumes, empty for a fresh run: its rows' cells are not searched again, and its
    statements section is kept."""
    if not pg.enabled():
        raise SystemExit("rung L needs the Postgres authority: set LOOM_PG_DSN")
    await pg.open_pool()
    cell = ch.get_client()
    try:
        await cell.connect()
        writer = args.writer or f"{settings.ch_host}:{settings.ch_port}"
        stack = load.Stack(writer, args.search or writer, args.database, args.target_bytes)
        [shard] = await load.register(stack, resume=args.resume)
        return await _on_stack(args, spec, generator, shard, cell, save, earlier)
    finally:
        await ch.disconnect_content_shard_clients()
        await cell.disconnect()
        await pg.close_pool()


async def _loaded(
    args: argparse.Namespace,
    spec: corpus.Spec,
    shard: int,
    readable: Mapping[str, content_directory.Entry],
    layout: corpus.Layout,
) -> tuple[load.Loaded, dict[str, str]]:
    """The corpus loaded by this process as the readable namespaces' writer, their term
    statistics refreshed and their slices trained; the path a search takes in each. The
    writer leases are given up once the training caught up, so nothing writes here while the
    searches run. A resumed load starts once the masking pass took the code rows, postings
    and chunk terms of the versions an earlier run ended (`mask_ended`)."""
    async with load.writing():
        if args.resume:
            await mask_ended(shard, readable.values())
        loaded = await load.load(
            readable,
            spec,
            layout,
            layout.documents,
            args.batch,
            in_flight=args.in_flight,
            resume=args.resume,
            progress=_progress,
        )
        if loaded.refused or loaded.vectors_dropped:
            raise SystemExit(
                f"{loaded.refused} documents refused and {loaded.vectors_dropped} vectors "
                "dropped: the truth would hold rows the store does not"
            )
        await load.term_statistics(shard)
        return loaded, await load.trained(shard, readable)


async def mask_ended(shard: int, entries: Iterable[content_directory.Entry]) -> None:
    """When a deletion ended a version in one of `entries`' namespaces, as an earlier run's
    last sections do, the masking pass run on `shard` once that version is past the
    recount's settle time, up to which the pass stages heads, then its daily step: they take
    the version's code rows, chunk terms, postings and pairs, and of a pass that run cut
    short, what that pass left. The pass leaves a deleted version's org list rows
    (`census.CONTENT_MASKS`). A run that ended nothing runs no pass, as a fresh run runs none
    before its last sections."""
    if not await load.any_ended(shard, entries):
        return
    # A second past the settle time, so the servers' clock puts the heads before the cutoff.
    await asyncio.sleep(settings.knowledge_content_recount_settle_s + 1)
    await masking_pass(shard)
    await daily_step(shard)


async def masking_pass(shard: int) -> None:
    """The masking pass run on `shard`; SystemExit when it failed there."""
    # A task of its own: the pass sets its query tag on the context it runs in.
    done = await asyncio.create_task(content_masking.run([shard]))
    if done.shards != 1:
        raise SystemExit("the masking pass failed on the shard: its warning says why")


async def daily_step(shard: int) -> None:
    """The masking pass's daily step on `shard`, its statements under the pass's query tag
    and the caller's tag kept for its own."""
    with ch.query_tag(load.MASKING_TAG):
        c = await content_directory.writer_client(shard)
        await content_masking.mask_postings(c, shard, await content_passes.now(c), [])


async def _on_stack(
    args: argparse.Namespace,
    spec: corpus.Spec,
    generator: Results,
    shard: int,
    cell: Any,
    save: Callable[[Results], None],
    earlier: Results,
) -> Results:
    search_client = await content_directory.search_client(shard)
    storage = await load.shard_storage(search_client, args.database)
    if storage.refusal is not None:
        raise SystemExit(
            f"refused: {storage.refusal}; build the stack as docs/benchmarks/running.md says"
        )
    results: Results = {
        "rung": "L",
        "load_generator": dict(generator),
        "drawn": drawn(args),
        "object_stores": list(storage.stores),
        "searches": list(earlier.get("searches") or []),
    }
    # Saved with the first save, so a later resume keeps them too. The run that counted them
    # had ended no version yet, and a masking pass since left the ended versions' org list
    # rows, which this run's whole-org searches would read.
    if earlier.get("statements"):
        results["statements"] = earlier["statements"]
    save(results)  # before the load, so a resumed run can check it loads the same corpus
    total = results["drawn"]["documents"]
    entries = await load.place(shard, (*load.NAMESPACES, INGEST))
    readable = {n: e for n, e in entries.items() if n != INGEST}
    width = load.width(entries[load.NAMESPACES[0]])
    if spec.dims != width:
        raise SystemExit(f"the rig's generator is {spec.dims} wide, the namespaces' model {width}")
    layout = corpus.Layout(total)
    loaded, paths = await _loaded(args, spec, shard, readable, layout)
    parts = [await slices.parts(search_client, e.ns_id) for e in readable.values()]
    results["vector_layout"] = {"parts_per_partition": max(parts)}
    grants = draw_grants(layout, loaded.counts, args.seed)
    queries = corpus.queries(spec, args.queries)
    terms = [t for q in queries for t in rig.query_terms(q.text)]
    scopes = {cls: frozenset(ns) for cls, ns in SCOPES.items()}
    stats = rig.frequencies(wide_chunks(spec, layout, total, readable), scopes, terms)
    truth = rig.hybrid_truth(
        chunks(spec, layout, total, readable),
        [(q.vector, q.text) for q in queries],
        cases(grants),
        scopes,
        stats,
    )
    servers = await reached(shard, cell)
    results["loaded"] = {k: v for k, v in asdict(loaded).items() if k != "counts"}
    searched = {(r["class"], r["share"], r["cache"]) for r in results["searches"]}
    writer = None
    if args.ingest_rate > 0:
        # Past the corpus at a base drawn afresh each run: a resumed run's writer must not
        # write a document an earlier run's wrote, since a rewrite naming no head is refused.
        start = total + secrets.randbelow(1 << 40)
        writer = start_writer(
            Ingest(spec, layout, start, args.ingest_rate, args.batch, args.in_flight)
        )
    try:
        # The searches start once the writer's first batch landed, past its leases' take.
        if writer is not None:
            writer.poll()
            while writer.alive and not writer.landed:
                await asyncio.sleep(STOP_POLL_S)
                writer.poll()
        for cls, by_share in grants.items():
            for share, groups in by_share.items():
                granted = range(layout.groups) if groups is None else groups
                for cache in load.Cache:
                    if (cls, share, str(cache)) in searched:
                        continue
                    with load.generator_embeds(queries):
                        row = await search_cell(
                            cls, share, granted, cache, queries, truth[f"{cls}@{share:g}"], servers
                        )
                    row["paths"] = {n: paths[n] for n in SCOPES[cls]}
                    if writer is not None:
                        writer.poll()
                    row["ingesting"] = writer is not None and writer.alive
                    results["searches"].append(row)
                    _writers(results, writer)
                    save(results)
        results["get"] = await timed_gets(layout, grants["one"], args.seed)
        if writer is not None:
            writer.poll()
        _writers(results, writer)
        save(results)
    finally:
        if writer is not None:
            writer.close()
    # The last sections write through this process, once the writer let the INGEST namespace
    # go. The statements come first: the other two end versions in `KEYED_NAMESPACE`, whose
    # refused heads make a search send more. The masking pass runs before the keyed
    # searches end theirs, so it stages its own documents' versions alone.
    async with load.writing():
        with load.generator_embeds(queries):
            if "statements" not in results:
                written = total + secrets.randbelow(1 << 40)
                gets = get_documents(layout, range(layout.groups), STATEMENT_CALLS, args.seed)

                async def counted(tag: str) -> int:
                    return (await load.reads(servers, tag)).statements

                results["statements"] = await statement_counts(
                    entries[INGEST], spec, layout, written, queries, gets, counted
                )
                save(results)
            results["erasure_lookup"] = await erasure_section(
                shard, readable[KEYED_NAMESPACE], layout, servers, args.seed
            )
            save(results)
            results["keyed_reads"] = await keyed_section(
                readable[KEYED_NAMESPACE], range(layout.groups), queries, servers
            )
    save(results)
    return results


def _writers(results: Results, writer: Writer | None) -> None:
    """The writer's sections as of its last poll; without a writer, none."""
    results["ingest"] = None if writer is None else writer.summary()
    results["write_chain"] = None if writer is None else writer.write_chain()


def _keyed_row(case: str, found: load.Keyed) -> Results:
    return {
        "case": case,
        "reads": found.reads,
        "refill_rounds": found.refill_rounds,
        "extra_rounds": found.extra_rounds,
    }


async def keyed_section(
    entry: content_directory.Entry,
    groups: Sequence[int],
    queries: Sequence[corpus.Query],
    servers: Sequence[Any],
) -> Results:
    """The keyed_reads section of a reader granted `groups`: each search's keyed reads and
    rounds (`load.Keyed`) in the normal, refill and worst cases, and each keyed round's GETs
    and p50 and p99 fully cold and warm (`load.summary`) from the normal searches, a round
    left out unless its statements ran both cold and warm. The refill and worst cases end
    versions in `KEYED_NAMESPACE` (`entry`) first, so the head check refuses them."""
    rows: list[Results] = []
    taken: dict[load.Cache, list[load.Statement]] = {load.Cache.COLD: [], load.Cache.WARM: []}

    def normal(text: str) -> load.Search:
        return load.search_of(SCOPES["one"], text, groups, whole_org=False, early=False)

    for cache, statements in taken.items():
        if cache is load.Cache.WARM:
            # An untimed pass first, as a warm cell runs one (`search_cell`).
            for q in queries:
                await normal(q.text)()
        for q in queries:
            found, sent = await load.keyed(normal(q.text), servers, cache)
            rows.append(_keyed_row("normal", found))
            statements.extend(sent)
    # Refill: a first page and its margin ended, so the margin runs out. Worst: a first page
    # deeper by as many heads as the refill rounds check, and a rescoring no margin stops.
    past = rig.TOP + settings.content_page_margin
    worst = past + settings.content_refill_rounds * settings.content_refill_heads
    cases = (("refill", past, settings.content_rescore_margin), ("worst", worst, WORST_MARGIN))

    def keyed_search(text: str, limit: int) -> load.Search:
        return load.search_of(
            [KEYED_NAMESPACE], text, groups, whole_org=False, early=False, limit=limit
        )

    for case, first, margin in cases:
        for q in queries[:KEYED_SEARCHES]:
            shown = await keyed_search(q.text, first)()
            await load.end_versions(entry, {h.source_uri for h in shown.hits})
            with mock.patch.object(settings, "content_rescore_margin", margin):
                search = keyed_search(q.text, rig.TOP)
                found, _ = await load.keyed(search, servers, load.Cache.WARM)
            rows.append(_keyed_row(case, found))
    cold, warm = taken[load.Cache.COLD], taken[load.Cache.WARM]
    rounds = [
        load.summary(name, load.of_round(cold, name), load.of_round(warm, name))
        for name in KEYED_ROUNDS
        if load.of_round(cold, name) and load.of_round(warm, name)
    ]
    return {"searches": rows, "rounds": rounds}


def bucket_firsts(entry: content_directory.Entry, start: int) -> list[int]:
    """The first document from `start` on of each of `entry`'s writer buckets."""
    first: dict[int, int] = {}
    d = start
    while len(first) < entry.writer_buckets:
        bucket = content_directory.doc_bucket(doc_address(corpus.uri_of(d)), entry.writer_buckets)
        first.setdefault(bucket, d)
        d += 1
    return sorted(first.values())


async def statement_counts(
    ingest: content_directory.Entry,
    spec: corpus.Spec,
    layout: corpus.Layout,
    start: int,
    queries: Sequence[corpus.Query],
    gets: Sequence[int],
    counted: Callable[[str], Awaitable[int]],
) -> dict[str, int]:
    """The statements section: the most initial statements a call of each op of
    `STATEMENT_OPS` sent over every server it reached (`counted`, from a call's tag), each
    call under a tag that names the op first, as a request's `log_comment` does
    (`bench/ch_cost_by_op.py`). content.search: `STATEMENT_CALLS` complete searches of each
    class by a reader of every group of `layout`; content.get: a get by address of each of
    `gets`, documents of the one-namespace class that reader reads; content.write:
    `STATEMENT_CALLS` new documents from `start` on, with their vectors' batch, in the
    INGEST namespace in a group no reader is granted. An op with no call is left out of
    the section, and its gate reports it as not measured."""
    most: dict[str, int] = {}

    async def call(op: str, run: Callable[[], Awaitable[Any]]) -> None:
        tag = f"{op} content-ladder:{secrets.token_hex(8)}"
        with ch.query_tag(tag):
            await run()
        most[op] = max(most.get(op, 0), await counted(tag))

    everyone = range(layout.groups)
    for cls, namespaces in SCOPES.items():
        for q in queries[:STATEMENT_CALLS]:
            search = load.search_of(
                namespaces, q.text, everyone, whole_org=cls == "org", early=False
            )
            await call("content.search", search)
    caller = load.reader(everyone)
    for d in gets:
        await call("content.get", functools.partial(_get, SCOPES["one"][0], d, caller))
    # A write to each bucket first, untagged: the first one starts the bucket's writer (its
    # lease, placement and batch-log replay), which a write to a running writer does not.
    warm = bucket_firsts(ingest, start)
    docs = [corpus.document(spec, d) for d in warm]
    await load.write_batch(ingest, docs, layout, group_index=layout.groups)
    for doc in corpus.documents(spec, warm[-1] + 1, STATEMENT_CALLS):
        written = functools.partial(
            load.write_batch, ingest, [doc], layout, group_index=layout.groups
        )
        await call("content.write", written)
    return most


async def erasure_section(
    shard: int,
    entry: content_directory.Entry,
    layout: corpus.Layout,
    servers: Sequence[Any],
    seed: int,
) -> Results:
    """The erasure_lookup section: `MASKED_DOCUMENTS` random documents of `KEYED_NAMESPACE`
    (`entry`) have their versions ended, and once they are past the recount's settle time,
    up to which the pass stages heads, the masking pass runs on the shard. A row for each
    delete the servers logged under the pass's tag: its plan (`load.planning`) and the rows
    it and its mutation read (`load.masking_deletes`)."""
    docs = [d for d in range(layout.documents) if load.namespace_of(d) == KEYED_NAMESPACE]
    picked = np.random.default_rng(seed).choice(len(docs), min(MASKED_DOCUMENTS, len(docs)), False)
    await load.end_versions(entry, {corpus.uri_of(docs[int(i)]) for i in picked})
    # A second past the settle time, so the servers' clock puts the heads before the cutoff.
    await asyncio.sleep(settings.knowledge_content_recount_settle_s + 1)
    since = [await load.server_now_us(s) for s in servers]
    plans: dict[str, load.Planned] = {}
    with load.planning(plans):
        await masking_pass(shard)
    rows = []
    for server, at in zip(servers, since, strict=True):
        for d in await load.masking_deletes(server, at):
            plan = plans[d.table]
            rows.append(
                {
                    "table": d.table,
                    "by_primary_key": plan.by_primary_key,
                    "rows_read": d.rows_read,
                    "rows_priced": plan.rows_priced,
                }
            )
    return {"deletes": rows}


def get_documents(
    layout: corpus.Layout, groups: Collection[int], count: int, seed: int
) -> list[int]:
    """`count` documents, or every one when fewer, drawn at random from those of the
    one-namespace class's namespace that a reader granted `groups` reads."""
    namespace = SCOPES["one"][0]
    held = set(groups)
    readable = [
        d
        for d in range(layout.documents)
        if load.namespace_of(d) == namespace and ((g := layout.group_of(d)) is None or g in held)
    ]
    picked = np.random.default_rng(seed).choice(len(readable), min(count, len(readable)), False)
    return [readable[int(i)] for i in picked]


async def _get(namespace: str, d: int, caller: frozenset[bytes]) -> None:
    found = await shard_reads.get(load.ORG, namespace, corpus.uri_of(d), caller)
    if found.document is None:
        raise SystemExit(f"a get of document {d}, which its reader reads, found nothing")


async def timed_gets(
    layout: corpus.Layout, grants: Mapping[float, list[int] | None], seed: int
) -> list[Results]:
    """The get section: the one-namespace class's reader of each of `gates.GET_SHARES`, as
    `grants` grant them, getting up to `GETS` documents it reads by address
    (`shard_reads.get`), warm: every get once untimed, then each one timed. Each share's
    p50, p99 and count."""
    namespace = SCOPES["one"][0]
    rows = []
    for share in gates.GET_SHARES:
        granted = grants[share]
        groups = range(layout.groups) if granted is None else granted
        caller = load.reader(groups)
        docs = get_documents(layout, groups, GETS, seed)
        for d in docs:
            await _get(namespace, d, caller)
        ms = []
        for d in docs:
            started = time.monotonic()
            await _get(namespace, d, caller)
            ms.append((time.monotonic() - started) * 1000)
        rows.append(
            {"share": share, "p50_ms": _q(ms, 0.5), "p99_ms": _q(ms, 0.99), "count": len(ms)}
        )
    return rows


async def reached(shard: int, cell: Any) -> list[Any]:
    """Every server a search's statements reach, the shard's search and writer services
    and the cell's ClickHouse, each once by its `serverUUID()`: two endpoints may name one
    server, whose query log would otherwise be read twice."""
    found: dict[str, Any] = {}
    for client in (
        await content_directory.search_client(shard),
        await content_directory.writer_client(shard),
        cell,
    ):
        [row] = await client.query_all("SELECT toString(serverUUID()) AS id")
        found.setdefault(str(row["id"]), client)
    return list(found.values())


def _progress(done: load.Loaded) -> None:
    rate = done.documents / done.seconds if done.seconds else 0.0
    print(
        f"loaded {done.documents:,} documents, {done.chunks:,} chunks in {done.seconds:.0f} s "
        f"({rate:,.1f} documents a second)",
        flush=True,
    )

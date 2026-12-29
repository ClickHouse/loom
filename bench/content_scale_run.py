"""Rung L's run (`bench/content_scale.py run`): the corpus, drawn from the generator the rig
calibrated and checked, loaded onto a stack of the ladder's own, the exact hybrid truth
computed from the same stream, then every class and readable share searched warm, cold-data
and fully cold.

The stack keeps the shards' parts on an object store behind a filesystem cache, as
ClickHouse Cloud does, and the run refuses one that does not
(`content_scale_load.cold_storage_refusal`). Once loaded, it waits for each slice's training
to catch up (`content_scale_load.trained`), and each row records whether each of its
namespaces is read through its lists or whole. The first namespace holds 3 in 10 documents
(`content_scale_load.DEAL`), so at the rung's size the one-namespace class is searched
through its lists.

The classes are one namespace, five, and the whole org of `NAMESPACES`. A reader of share f
reads the namespace-wide documents and is granted whole access groups until the chunks it
reads in its class's namespaces are within 5% of f of theirs (`content_scale_corpus.grant`);
at f = 1 it reads every group. A search's query vector is the generator's
(`content_scale_load.generator_embeds`). With `--ingest-rate` a writer keeps adding
documents while the searches run, each batch on its schedule, into a namespace and a group
no reader is granted, so the truth holds and the shard still takes the writes; the rate it
reached is recorded.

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
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import secrets
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

from bench import content_scale_corpus as corpus
from bench import content_scale_gates as gates
from bench import content_scale_load as load
from bench import content_scale_rig as rig
from server.core import ch, content_directory, pg
from server.knowledge.app import content_search
from server.settings import settings

SCOPES = {
    "one": load.NAMESPACES[:1],
    "five": load.NAMESPACES[:5],
    "org": load.NAMESPACES,
}
INGEST = "ingest"  # the namespace the concurrent writer adds to
TRUTH_BATCH = 4096  # documents a truth batch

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
    return float(np.quantile(values, q)) if values else 0.0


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


@dataclass
class Writer:
    """The writer that adds documents while the searches run: when it started, the
    documents it landed, and the error that stopped it."""

    started: float = field(default_factory=time.monotonic)
    documents: int = 0
    error: str = ""
    task: asyncio.Task[None] | None = None

    @property
    def alive(self) -> bool:
        return self.task is not None and not self.task.done()

    def summary(self) -> Results:
        seconds = time.monotonic() - self.started
        return {
            "documents": self.documents,
            "seconds": seconds,
            "docs_per_s": self.documents / seconds if seconds > 0 else 0.0,
            "error": self.error,
        }


async def ingest(
    entry: content_directory.Entry,
    spec: corpus.Spec,
    layout: corpus.Layout,
    start: int,
    rate: float,
    batch: int,
    in_flight: int,
    writer: Writer,
) -> None:
    """Documents from `start` on, written into `entry`'s namespace at `rate` a second until
    cancelled, in a group no reader is granted: batch k starts k * batch / rate seconds in,
    at most `in_flight` at once, so a write's own time does not slow the schedule. A
    failure is kept in `writer`, and the searches go on without it."""
    hidden = layout.groups  # one past every group a reader may be granted

    async def write(k: int) -> None:
        await asyncio.sleep(max(0.0, writer.started + k * batch / rate - time.monotonic()))
        docs = list(corpus.documents(spec, start + k * batch, batch))
        got = await load.write_batch(entry, docs, layout, group_index=hidden)
        writer.documents += got.documents

    def batches() -> Iterator[Any]:
        k = 0
        while True:
            yield write(k)
            k += 1

    try:
        await load.bounded(batches(), in_flight)
    except Exception as e:  # noqa: BLE001 — a dead writer is recorded and the searches go on
        writer.error = f"{type(e).__name__}: {e}"


class Unchecked(ValueError):
    """A rig's generator that is not evidence: its check failed or never ran."""


def calibrated(found: Mapping[str, Any]) -> corpus.Spec:
    """The generator spec of a rig's output (`content_scale.py rig`); Unchecked when a
    corpus drawn from it is not evidence."""
    checks = found.get("generator_check") or []
    if not checks:
        raise Unchecked("the rig ran without real vectors, so its generator is unchecked")
    failed = [c["name"] for c in checks if c["verdict"] != "pass"]
    if failed:
        raise Unchecked(f"the rig's generator check failed on {', '.join(failed)}")
    return corpus.Spec(**found["spec"])


async def rung_l(
    args: argparse.Namespace,
    spec: corpus.Spec,
    save: Callable[[Results], None],
    kept: Sequence[Results] = (),
) -> Results:
    """Rung L on the ClickHouse and Postgres this process's settings name, both the ladder's
    own and migrated: content shards live under the Postgres authority. `save` takes the
    results after each row; `kept` are the rows of the run this one resumes, whose cells are
    not searched again."""
    if not pg.enabled():
        raise SystemExit("rung L needs the Postgres authority: set LOOM_PG_DSN")
    await pg.open_pool()
    cell = ch.get_client()
    try:
        await cell.connect()
        writer = args.writer or f"{settings.ch_host}:{settings.ch_port}"
        stack = load.Stack(writer, args.search or writer, args.database, args.target_bytes)
        shard = await load.register(stack, resume=args.resume)
        async with load.writing():
            return await _on_stack(args, spec, shard, cell, save, kept)
    finally:
        await ch.disconnect_content_shard_clients()
        await cell.disconnect()
        await pg.close_pool()


async def _on_stack(
    args: argparse.Namespace,
    spec: corpus.Spec,
    shard: int,
    cell: Any,
    save: Callable[[Results], None],
    kept: Sequence[Results],
) -> Results:
    why = await load.cold_storage_refusal(
        await content_directory.search_client(shard), args.database
    )
    if why is not None:
        raise SystemExit(f"refused: {why}; build the stack as docs/benchmarks/running.md says")
    results: Results = {"rung": "L", "spec": asdict(spec), "searches": list(kept)}
    save(results)  # before the load, so a resumed run can check it loads the same corpus
    total = args.documents or gates.RUNGS["L"].documents
    entries = await load.place(shard, (*load.NAMESPACES, INGEST))
    readable = {n: e for n, e in entries.items() if n != INGEST}
    width = load.width(entries[load.NAMESPACES[0]])
    if spec.dims != width:
        raise SystemExit(f"the rig's generator is {spec.dims} wide, the namespaces' model {width}")
    layout = corpus.Layout(total)
    loaded = await load.load(
        readable,
        spec,
        layout,
        total,
        args.batch,
        in_flight=args.in_flight,
        resume=args.resume,
        progress=_progress,
    )
    if loaded.refused or loaded.vectors_dropped:
        raise SystemExit(
            f"{loaded.refused} documents refused and {loaded.vectors_dropped} vectors dropped: "
            "the truth would hold rows the store does not"
        )
    await load.term_statistics(shard)
    paths = await load.trained(shard, readable)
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
    searched = {(r["class"], r["share"], r["cache"]) for r in kept}
    writer = None
    if args.ingest_rate > 0:
        writer = Writer()
        # Past the corpus at a base drawn afresh each run: a resumed run's writer must not
        # write a document an earlier run's wrote, since a rewrite naming no head is refused.
        start = total + secrets.randbelow(1 << 40)
        writer.task = asyncio.create_task(
            ingest(
                entries[INGEST],
                spec,
                layout,
                start,
                args.ingest_rate,
                args.batch,
                args.in_flight,
                writer,
            )
        )
    try:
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
                    row["ingesting"] = writer is not None and writer.alive
                    results["searches"].append(row)
                    results["ingest"] = None if writer is None else writer.summary()
                    save(results)
    finally:
        if writer is not None and writer.task is not None:
            writer.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await writer.task
    return results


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

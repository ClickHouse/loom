"""Rung L's run (`bench/content_scale.py run`): the corpus loaded onto a stack of the
ladder's own, the exact hybrid truth computed from the same stream, then every class and
readable share searched warm, cold-data and fully cold, each query twice: once for its
early page and once for its complete answer.

The classes are one namespace, five, and the whole org of `NAMESPACES`. A reader of share
f is granted whole access groups until the chunks it reads in its class's namespaces are
within 5% of f of theirs (`content_scale_corpus.grant`); at f = 1 it reads every group. A
search's query vector is the generator's (`content_scale_load.generator_embeds`). With
`--ingest-rate` a writer keeps adding documents while the searches run, into a namespace
and a group no reader is granted, so the truth holds and the shard still takes the writes.

A row of the results is one (class, share, cache): recall@10 of the complete answer
against the truth, its p50 and p99, the mean bytes, CPU-seconds, GETs and statements a
search, the p50 time to the first result (the answer less its rescoring and page stages),
to the early page and to the complete answer, the recall of each, how often the complete
top 10 differs from the early one, and how many answers came back short with no coverage
note.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict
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


def chunks(
    spec: corpus.Spec,
    layout: corpus.Layout,
    total: int,
    entries: Mapping[str, content_directory.Entry],
) -> Iterator[list[rig.Chunk]]:
    """The corpus as the truth reads it, a batch at a time. The term statistics count no
    ladder chunk: every ladder document is access-listed, and they count a namespace-wide
    document's chunks alone."""
    for batch in corpus.batches(spec, total, TRUTH_BATCH):
        yield [
            rig.Chunk(
                load.chunk_id(d.index, c),
                load.namespace_of(d.index),
                layout.group_of(d.index),
                d.vectors[c],
                d.texts[c],
                load.chunk_key(entries[load.namespace_of(d.index)], d, c),
                counted=False,
            )
            for d in batch
            for c in range(len(d.texts))
        ]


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
    """One reader a class and share: every group at f = 1, else groups granted until the
    chunks it reads in the class's namespaces are within 5% of f of theirs."""
    rng = np.random.default_rng(seed)
    out: dict[str, dict[float, list[int] | None]] = {}
    for cls, namespaces in SCOPES.items():
        inside = [n if load.namespace_of(d) in namespaces else 0 for d, n in enumerate(counts)]
        rows = {g: n for g, n in corpus.group_rows(layout, inside).items() if n}
        out[cls] = {}
        for share in gates.SHARES:
            granted = None if share == 1.0 else corpus.grant(rows, share, rng)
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
    layout_name: str,
) -> dict[str, Any]:
    """One (class, share, cache) row: every query searched early and complete."""
    whole_org = cls == "org"
    namespaces = SCOPES[cls]
    shape = content_search.scope_class(len(namespaces), whole_org=whole_org)
    full_ms, early_ms, first_ms = [], [], []
    full_recall, early_recall, changed, short = [], [], 0, 0
    reads = load.Reads(0, 0, 0.0, 0)
    for q, want in zip(queries, truth, strict=True):
        early = await load.measured(
            load.search_of(namespaces, q.text, groups, whole_org=whole_org, early=True),
            servers,
            cache,
        )
        full = await load.measured(
            load.search_of(namespaces, q.text, groups, whole_org=whole_org, early=False),
            servers,
            cache,
        )
        later = _last_ms(shape, content_search.Stage.RESCORING) + _last_ms(
            shape, content_search.Stage.PAGE
        )
        first_ms.append(max(full.ms - later, 0.0))
        full_ms.append(full.ms)
        early_ms.append(early.ms)
        full_recall.append(rig.recall_at(full.page, want))
        early_recall.append(rig.recall_at(early.page, want))
        changed += early.page[: rig.TOP] != full.page[: rig.TOP]
        short += len(full.page) < rig.TOP and not full.coverage
        reads += full.reads
    n = len(queries)
    return {
        "class": cls,
        "share": share,
        "cache": str(cache),
        "layout": layout_name,
        "queries": n,
        "recall": float(np.mean(full_recall)),
        "p50_ms": _q(full_ms, 0.5),
        "p99_ms": _q(full_ms, 0.99),
        "bytes": reads.bytes / n,
        "cpu_s": reads.cpu_s / n,
        "gets": reads.gets / n,
        "statements": reads.statements / n,
        "first_result_ms": _q(first_ms, 0.5),
        "first_page_ms": _q(early_ms, 0.5),
        "complete_ms": _q(full_ms, 0.5),
        "first_page_recall": float(np.mean(early_recall)),
        "complete_recall": float(np.mean(full_recall)),
        "late_change_share": changed / n,
        "unmarked_short": short,
    }


async def ingest(
    entries: Mapping[str, content_directory.Entry],
    spec: corpus.Spec,
    layout: corpus.Layout,
    start: int,
    rate: float,
    batch: int,
) -> None:
    """Documents from `start` on, written into `INGEST` at `rate` a second until cancelled,
    in a group no reader is granted."""
    hidden = layout.groups  # one past every group a reader may be granted
    entry = entries[INGEST]
    d = start
    while True:
        docs = list(corpus.documents(spec, d, batch))
        await load.write_batch(entry, docs, layout, group_index=hidden)
        d += batch
        await asyncio.sleep(batch / rate)


async def rung_l(args: argparse.Namespace) -> dict[str, Any]:
    """Rung L on the ClickHouse and Postgres this process's settings name, both the
    ladder's own and migrated: content shards live under the Postgres authority."""
    if not pg.enabled():
        raise SystemExit("rung L needs the Postgres authority: set LOOM_PG_DSN")
    await pg.open_pool()
    cell = ch.get_client()
    await cell.connect()
    writer = args.writer or f"{settings.ch_host}:{settings.ch_port}"
    stack = load.Stack(writer, args.search or writer, args.database, args.target_bytes)
    shard = await load.register(stack)
    async with load.writing():
        return await _on_stack(args, shard, cell)


async def _on_stack(args: argparse.Namespace, shard: int, cell: Any) -> dict[str, Any]:
    total = args.documents or gates.RUNGS["L"].documents
    entries = await load.place(shard, (*load.NAMESPACES, INGEST))
    readable = {n: e for n, e in entries.items() if n != INGEST}
    spec = corpus.Spec(seed=args.seed, dims=load.width(entries[load.NAMESPACES[0]]))
    layout = corpus.Layout("fixed", total)
    loaded = await load.load(readable, spec, layout, total, args.batch, progress=_progress)
    await load.term_statistics(shard)
    grants = draw_grants(layout, loaded.counts, args.seed)
    queries = corpus.queries(spec, args.queries)
    terms = [t for q in queries for t in rig.query_terms(q.text)]
    scopes = {cls: frozenset(ns) for cls, ns in SCOPES.items()}
    stats = rig.frequencies(chunks(spec, layout, total, readable), scopes, terms)
    truth = rig.hybrid_truth(
        chunks(spec, layout, total, readable),
        [(q.vector, q.text) for q in queries],
        cases(grants),
        scopes,
        stats,
    )
    servers = await reached(shard, cell)
    task = None
    if args.ingest_rate > 0:
        task = asyncio.create_task(
            ingest(entries, spec, layout, total, args.ingest_rate, args.batch)
        )
    rows = []
    try:
        for cls, by_share in grants.items():
            for share, groups in by_share.items():
                granted = range(layout.groups) if groups is None else groups
                for cache in load.Cache:
                    with load.generator_embeds(queries):
                        row = await search_cell(
                            cls,
                            share,
                            granted,
                            cache,
                            queries,
                            truth[f"{cls}@{share:g}"],
                            servers,
                            args.layout,
                        )
                    rows.append(row)
    finally:
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    summary = {k: v for k, v in asdict(loaded).items() if k != "counts"}
    return {"rung": "L", "loaded": summary, "searches": rows, "ingesting": task is not None}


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
    print(
        f"loaded {done.documents:,} documents, {done.chunks:,} chunks in {done.seconds:.0f} s",
        flush=True,
    )

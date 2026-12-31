"""Rung L's answers section (`content_scale_gates.answers`): each BEIR set
`knowledge.search` serves today, written onto content shards from the windows the server
stored, searched through `content_search.search` both ways the gate names and paired with
today's answers query by query (docs/benchmarks/running.md, "Rung L's answers").

    PYTHONPATH=$PWD .venv/bin/python -m bench.content_scale_answers \\
        --set scifact=bench/out/beir/scifact.json --out bench/out/content_scale/answers.json
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import itertools
import json
import secrets
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from statistics import fmean
from typing import Any, Literal

import numpy as np

from bench import beir_knowledge as beir
from bench import content_scale_corpus as corpus
from bench import content_scale_hosted as hosted
from bench import content_scale_load as load
from bench import content_scale_rig as rig
from bench import prefix_dims
from bench.bootstrap import paired_bootstrap
from bench.content_scale import saver
from bench.content_scale_gates import ANSWER_WAYS
from bench.knowledge_retrieval import digest, sent_params
from server.clients._http import aclose
from server.core import ch, content_directory, pg
from server.core.content_directory import Entry
from server.core.schema import content_migrate
from server.embedding.embedder import Embedder, get_embedder
from server.embedding.normalize import query_text
from server.knowledge.app import content_search
from server.knowledge.app.search_legs import fused_rows
from server.knowledge.domain.chunking import embedding_text
from server.knowledge.domain.live_chunks import live_chunk_sql
from server.llm import customer
from server.observability import cost_accumulator
from server.settings import settings

EXHAUSTIVE, LISTS = ANSWER_WAYS
PAGE = beir.DEPTH  # passages an answer asks for, as today's harness asks knowledge.search
FUSION_DEPTH = fused_rows(PAGE)  # each leg's rows knowledge.search fuses for that page
SLICES = 16
LIST_ROWS = 100
WAREHOUSE = "answers"
# No document in a group (`wide_every=1`), so the harness's one reader reads them all;
# `documents` only bounds the group count.
NAMESPACE_WIDE = corpus.Layout(documents=1, wide_every=1)
VECTORS = prefix_dims.VECTORS / "answers.sqlite"
EMBED_BATCH = 256  # inputs a document embed sends
QUERY_EMBEDS = 8  # query embeds in flight
# Today's namespace's live windows under the label its search reads, in document and chunk
# order, each with whether it carries the report's corpus tag.
_WINDOWS = (
    "SELECT source_uri, content, context, has(tags, {corpus:String}) AS tagged "
    "FROM loom.chunks WHERE org = {org:String} AND namespace = {namespace:String} "
    "AND embedding_model = {em:String} "
    f"AND {live_chunk_sql(namespace='namespace', model='em')} ORDER BY source_uri, chunk_idx"
)

Kind = Literal["document", "query"]


@dataclass(frozen=True)
class BeirSet:
    """A set as today's path searched it: its namespace, its documents, its test queries
    with their whitespace collapsed, as a search embeds them, their judgements and each
    query's nDCG@10 on today's path, with the instrument today's report recorded."""

    name: str
    namespace: str
    documents: frozenset[str]
    queries: dict[str, str]
    qrels: dict[str, dict[str, int]]
    today: dict[str, float]
    instrument: dict[str, Any]


def read_set(name: str, report: Path, data_dir: Path) -> BeirSet:
    """Set `name` from `data_dir` and today's report of it, refused when the report did not
    search it through `knowledge.search` at the op's defaults with no reranker, or scored
    another corpus, queries or judgements."""
    docs, queries, qrels = beir.load(data_dir / name)
    found = json.loads(report.read_text())
    instrument = found["instrument"]
    if instrument.get("op") != "knowledge.search" or found.get("params") != sent_params(
        "knowledge.search", {}
    ):
        raise SystemExit(f"{report}: not knowledge.search at the op's defaults, unreranked")
    scored = (instrument.get("corpus"), instrument.get("queries"), instrument.get("qrels"))
    tag = beir.corpus_tag(docs, instrument["embedding_model"])
    if scored != (tag, digest(queries), digest(qrels)):
        raise SystemExit(f"{report} scored another corpus, queries or judgements than {name}")
    return BeirSet(
        name=name,
        namespace=f"{beir.PREFIX}{name}",
        documents=frozenset(d["source_uri"] for d in docs),
        queries={q: query_text(t) for q, t in queries.items()},
        qrels=qrels,
        today={r["id"]: float(r["metrics"]["ndcg@10"]) for r in found["queries"]},
        instrument=instrument,
    )


class Vectors:
    """Each text's vector as an embedder gives it, kept in an SQLite file by its kind, the
    model, its width and the text: a text is embedded once, and a rerun embeds nothing.
    A row a text, where `prefix_dims` keeps a file a batch, as the cell returns a set's
    windows in an order of its own; only each vector's prefix is read back, as a set's full
    vectors would take gigabytes."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS vectors (key TEXT PRIMARY KEY, v BLOB)")

    def close(self) -> None:
        self.db.close()

    def _has(self, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM vectors WHERE key = ?", (key,)).fetchone() is not None

    def _head(self, key: str, dims: int) -> np.ndarray:
        [blob] = self.db.execute("SELECT v FROM vectors WHERE key = ?", (key,)).fetchone()
        return np.frombuffer(blob, np.float32, count=dims)

    async def prefix(
        self, embedder: Embedder, kind: Kind, texts: Sequence[str], dims: int
    ) -> np.ndarray:
        """Each of `texts` as the first `dims` coordinates of its vector, renormalised as
        the content model cuts one (`prefix_dims.unit_prefix`). A text the store lacks is
        embedded first, a document's by `embed_many` and a query's by `embed`, and kept."""
        keys = [_key(embedder, kind, t) for t in texts]
        missing = list(dict.fromkeys(k for k in keys if not self._has(k)))
        by_key = dict(zip(keys, texts, strict=True))
        for i in range(0, len(missing), EMBED_BATCH):
            part = missing[i : i + EMBED_BATCH]
            got = await _embedded(embedder, kind, [by_key[k] for k in part])
            rows = [
                (k, np.asarray(v, np.float32).tobytes()) for k, v in zip(part, got, strict=True)
            ]
            self.db.executemany("INSERT OR REPLACE INTO vectors VALUES (?, ?)", rows)
            self.db.commit()
        heads = np.stack([self._head(k, dims) for k in keys])
        return prefix_dims.unit_prefix(heads, dims)


def _key(embedder: Embedder, kind: Kind, text: str) -> str:
    return hashlib.sha256(
        json.dumps([kind, embedder.model_name, embedder.dim, text]).encode()
    ).hexdigest()


async def _embedded(embedder: Embedder, kind: Kind, texts: list[str]) -> list[list[float]]:
    if kind == "document":
        return await embedder.embed_many(texts)
    slots = asyncio.Semaphore(QUERY_EMBEDS)

    async def one(text: str) -> list[float]:
        async with slots:
            return await embedder.embed(text)

    return list(await asyncio.gather(*(one(t) for t in texts)))


def documents(
    windows: Sequence[Mapping[str, Any]], vectors: np.ndarray
) -> tuple[list[str], list[corpus.Document]]:
    """Today's windows, in document and chunk order, as one document each with its windows'
    texts, contexts and vectors (the rows of `vectors`, in window order), and each
    document's source_uri by its index."""
    uris: list[str] = []
    docs: list[corpus.Document] = []
    at = 0
    for uri, group in itertools.groupby(windows, key=lambda w: w["source_uri"]):
        rows = list(group)
        docs.append(
            corpus.Document(
                index=len(docs),
                topic=-1,  # no generator topic
                vectors=vectors[at : at + len(rows)],
                texts=tuple(r["content"] for r in rows),
                contexts=tuple(r["context"] for r in rows),
            )
        )
        uris.append(uri)
        at += len(rows)
    return uris, docs


def compared(shard: Mapping[str, float], today: Mapping[str, float]) -> dict[str, Any]:
    """One way's row for one set from each query's nDCG@10 on the shard path and on today's:
    the queries, each path's mean, and the paired bootstrap of the shard path minus today's
    in nDCG@10 points at its defaults (each query its own cluster, 10,000 resamples, a fixed
    seed)."""
    ids = list(shard)
    b = paired_bootstrap([shard[q] - today[q] for q in ids])
    return {
        "queries": len(ids),
        "today_ndcg@10": fmean(today[q] for q in ids),
        "shard_ndcg@10": fmean(shard.values()),
        "mean": b.mean * 100,
        "lower": b.lb * 100,
        "upper": b.ub * 100,
        "wins_losses_ties": [b.wins, b.losses, b.ties],
    }


@dataclass(frozen=True)
class Placed:
    """A set on the shards: each document's source_uri on today's path by its index, the
    exhaustive way's namespace, the lists way's and each query's vector by its text."""

    uris: list[str]
    exhaustive: Entry
    lists: list[Entry]
    vectors: dict[str, list[float]]


async def stack(st: load.Stack) -> list[int]:
    """The stack's shards, the exhaustive way's first, each its database with a suffix:
    registered with the content migrations applied on the first run, and taken again by a
    later run that names the same services and target size. Every stack shares the
    warehouse's services, but a stack of another database has a target size of its own.
    Not `load.register`, which registers on a fresh directory or resumes one shard: this
    stack sits beside a ladder's and is resumed whole."""
    await load.refuse_shared()
    databases = [f"{st.database}_{i}" for i in range(SLICES + 1)]
    registry = await content_directory.registry()
    warehouse = registry.warehouses.get(WAREHOUSE)
    if warehouse is not None and (warehouse.writer, warehouse.search) != (st.writer, st.search):
        raise SystemExit(
            f"warehouse {WAREHOUSE!r} is registered on {warehouse.writer} and "
            f"{warehouse.search}, not {st.writer} and {st.search}"
        )
    found = [
        r for r in registry.shards.values() if r.warehouse == WAREHOUSE and r.database in databases
    ]
    sizes = sorted({r.target_bytes for r in found} - {st.target_bytes})
    if sizes:
        raise SystemExit(
            f"the {st.database!r} stack's shards are registered at {sizes} bytes, "
            f"not {st.target_bytes}"
        )
    have = {r.database: r.shard for r in found}
    new = [d for d in databases if d not in have]
    if new:
        async with content_directory.writing() as w:
            if warehouse is None:
                await content_directory.register_warehouse(w, WAREHOUSE, st.writer, st.search)
            for d in new:
                have[d] = await content_directory.register_shard(
                    w, "pooled", "", WAREHOUSE, d, st.target_bytes
                )
    shards = [have[d] for d in databases]
    for shard in shards:
        await content_migrate.apply_shard(shard)
    return shards


async def _one(shard: int, namespace: str) -> Entry:
    [entry] = (await load.place(shard, [namespace], load.ANSWERS_ORG)).values()
    return entry


async def windows_of(s: BeirSet, cell: Any, org: str, model: str) -> list[dict[str, Any]]:
    """The windows today's report of `s` searched: the live windows of its namespace under
    `model`, the label the search reads, refused unless they are the set's documents, each
    tagged with the report's corpus and model, and as many as the report counted."""
    params = {"org": org, "namespace": s.namespace, "em": model, "corpus": s.instrument["corpus"]}
    windows: list[dict[str, Any]] = await cell.query_all(_WINDOWS, params)
    held = {w["source_uri"] for w in windows}
    untagged = sum(not w["tagged"] for w in windows)
    counted = s.instrument.get("chunks")
    if held != s.documents or untagged or len(windows) != counted:
        raise SystemExit(
            f"{org}/{s.namespace} is not what today's report of {s.name} searched: "
            f"{len(s.documents - held)} documents missing and {len(held - s.documents)} "
            f"extra, {untagged} windows of another corpus or model, {len(windows)} windows "
            f"where the report counted {counted}"
        )
    return windows


async def embedded(
    s: BeirSet, cell: Any, store: Vectors, embedder: Embedder, dims: int, org: str
) -> tuple[list[str], list[corpus.Document], dict[str, list[float]]]:
    """Set `s`'s windows (`windows_of`) as documents, each document's source_uri by its
    index, and each query's vector by its text: each window's embedding input embedded as a
    write embeds it and each query as a search does, or read from `store`, cut to `dims`."""
    windows = await windows_of(s, cell, org, embedder.model_name)
    inputs = [embedding_text(w["context"], w["content"]) for w in windows]
    texts = list(s.queries.values())
    with customer.system(), cost_accumulator.isolated_op() as spent:
        vectors = await store.prefix(embedder, "document", inputs, dims)
        asked = await store.prefix(embedder, "query", texts, dims)
    print(f"{s.name}: {len(windows):,} windows embedded for ${spent.cost_usd:.4f}", flush=True)
    uris, docs = documents(windows, vectors)
    return uris, docs, {t: v.tolist() for t, v in zip(texts, asked, strict=True)}


async def _written(entry: Entry, docs: Sequence[corpus.Document]) -> None:
    got = await load.write_batch(entry, docs, NAMESPACE_WIDE)
    if got.refused or got.vectors_dropped:
        raise SystemExit(
            f"{entry.namespace}: {got.refused} documents refused and {got.vectors_dropped} "
            "vectors dropped"
        )


async def dealt(
    entries: Sequence[Entry], docs: Sequence[corpus.Document], args: argparse.Namespace
) -> None:
    """`docs` dealt document by document over `entries`, `--in-flight` writes of `--batch`
    documents at once, a write of each namespace in turn."""
    queues = []
    for k, e in enumerate(entries):
        part = docs[k :: len(entries)]
        queues.append([(e, part[i : i + args.batch]) for i in range(0, len(part), args.batch)])
    turns = [w for turn in itertools.zip_longest(*queues) for w in turn if w is not None]
    await load.bounded((_written(e, part) for e, part in turns), args.in_flight)
    print(f"{len(docs):,} documents written over {len(entries)} namespaces", flush=True)


@contextlib.contextmanager
def training() -> Iterator[None]:
    """The settings the lists way's slices are written and trained under: each trained, on
    the rows it holds, into lists of about `LIST_ROWS`, each writer holding its bucket
    throughout."""
    with (
        hosted.overridden("content_exhaustive_rows", 0),
        hosted.overridden("content_list_rows", LIST_ROWS),
        hosted.overridden("content_retrain_growth", hosted.AT_ITS_ROWS),
        hosted.overridden("content_writer_idle_release_seconds", hosted.HOLD_S),
    ):
        yield


async def write_sets(
    sets: Sequence[BeirSet],
    cell: Any,
    store: Vectors,
    embedder: Embedder,
    shards: Sequence[int],
    args: argparse.Namespace,
) -> dict[str, Placed]:
    """Each set placed under the run's id and written: first dealt over the lists way's
    slices under `training()`, then, once every slice's training settled, whole into the
    exhaustive way's namespace under the settings' `content_exhaustive_rows`, so no training
    check trains a set below it."""
    placed: dict[str, Placed] = {}
    docs_of: dict[str, list[corpus.Document]] = {}
    async with load.writing():
        with training():
            for s in sets:
                name = f"{s.name}-{args.run}"
                exhaustive = await _one(shards[0], f"{name}-x")
                lists = [await _one(sh, f"{name}-l{i:02d}") for i, sh in enumerate(shards[1:])]
                uris, docs, vectors = await embedded(
                    s, cell, store, embedder, load.width(exhaustive), args.org
                )
                await dealt(lists, docs, args)
                placed[s.name] = Placed(uris, exhaustive, lists, vectors)
                docs_of[s.name] = docs
            await paths([e for p in placed.values() for e in p.lists], args.training_wait)
        for s in sets:
            await dealt([placed[s.name].exhaustive], docs_of[s.name], args)
    return placed


async def paths(entries: Sequence[Entry], wait_s: float) -> set[str]:
    """How a search reads `entries`' slices once their training settled
    (`content_scale_load.trained`)."""
    by_shard: dict[int, dict[str, Entry]] = defaultdict(dict)
    for e in entries:
        by_shard[e.shard_ids()[0]][e.namespace] = e
    found: set[str] = set()
    for shard, on_shard in by_shard.items():
        found |= set((await load.trained(shard, on_shard, wait_s=wait_s)).values())
    return found


async def searched(s: BeirSet, p: Placed, namespaces: Sequence[str]) -> dict[str, Any]:
    """Every query of `s` searched over `namespaces` and scored: each query's nDCG@10, the
    answers that lost a part by why (`content_scale_hosted.partial_of`), and the answers
    some shard did not answer."""
    caller = load.reader([])
    ndcg: dict[str, float] = {}
    partial: Counter[str] = Counter()
    short = 0
    with (
        load.answered_embeds(p.vectors),
        hosted.overridden("knowledge_content_fusion_depth", FUSION_DEPTH),
    ):
        for qid, text in s.queries.items():
            a = await content_search.search(
                load.ANSWERS_ORG,
                namespaces,
                text,
                caller,
                limit=PAGE,
                lexical_weight=rig.LEXICAL_WEIGHT,
            )
            why = hosted.partial_of(a)
            if why is not None:
                partial[why] += 1
            short += a.answered < a.shards
            hits = [{"source_uri": p.uris[load.document_of(h.source_uri)]} for h in a.hits]
            ndcg[qid] = beir.score(beir.ranked_docs(hits, qid), s.qrels[qid])["ndcg@10"]
    return {"ndcg": ndcg, "partial": dict(partial), "shards_short": short}


async def answered(s: BeirSet, p: Placed, wait_s: float) -> dict[str, dict[str, Any]]:
    """Set `s`'s row of each way: its namespaces read as the way names, each query searched
    and scored, and compared with today's path."""
    rows = {}
    ways = (
        (EXHAUSTIVE, [p.exhaustive], settings.content_exhaustive_rows, "exhaustive"),
        (LISTS, p.lists, 0, "lists"),
    )
    for way, entries, exhaustive_rows, want in ways:
        with hosted.overridden("content_exhaustive_rows", exhaustive_rows):
            read = await paths(entries, wait_s)
            if read != {want}:
                raise SystemExit(f"{s.name}: the {way}'s namespaces are read {read}, not {want}")
            found = await searched(s, p, [e.namespace for e in entries])
        ndcg = found.pop("ndcg")
        rows[way] = {**compared(ndcg, s.today), **found, "per_query": ndcg}
        r = rows[way]
        print(
            f"{s.name} / {way}: {r['shard_ndcg@10']:.4f} vs {r['today_ndcg@10']:.4f}, "
            f"{r['mean']:+.2f} ({r['lower']:+.2f} to {r['upper']:+.2f}) points over "
            f"{r['queries']} queries",
            flush=True,
        )
    return rows


async def run(args: argparse.Namespace) -> dict[str, Any]:
    """The answers section of every `--set`, on the ClickHouse and Postgres the settings
    name: the cell that holds today's namespaces, and a content directory that holds the
    ladder's orgs alone."""
    twice = [name for name, n in Counter(name for name, _ in args.set).items() if n > 1]
    if twice:
        raise SystemExit(f"--set names each set once: {', '.join(twice)}")
    if not pg.enabled():
        raise SystemExit("content shards need the Postgres authority: set LOOM_PG_DSN")
    sets = [read_set(name, report, args.data_dir) for name, report in args.set]
    for s in sets:
        if s.instrument["embedding_model"] != settings.embedding_model:
            raise SystemExit(f"{s.name} was embedded with another model than this process's")
    embedder = get_embedder()
    if not embedder.model_name or embedder.model_name.startswith("fake"):
        raise SystemExit(f"embedding model {embedder.model_name!r} is unknown or fake")
    store = Vectors(args.vectors)
    save = saver(args.out)
    await pg.open_pool()
    cell = ch.get_client()
    try:
        await cell.connect()
        writer = args.writer or f"{settings.ch_host}:{settings.ch_port}"
        shards = await stack(
            load.Stack(writer, args.search or writer, args.database, args.target_bytes)
        )
        print(f"run {args.run}: each set's namespaces are named <set>-{args.run}-*", flush=True)
        placed = await write_sets(sets, cell, store, embedder, shards, args)
        for shard in shards:
            await load.term_statistics(shard)
        section: dict[str, Any] = {
            "instrument": {
                "run": args.run,
                "embedding_model": settings.embedding_model,
                "content_model": placed[sets[0].name].exhaustive.models[0],
                "page": PAGE,
                "lexical_weight": rig.LEXICAL_WEIGHT,
                "fusion_depth": FUSION_DEPTH,
                "list_rows": LIST_ROWS,
                "uncut": args.uncut,
                "today": {s.name: s.instrument for s in sets},
            }
        }
        with hosted.uncut() if args.uncut else contextlib.nullcontext():
            for s in sets:
                for way, row in (await answered(s, placed[s.name], args.training_wait)).items():
                    section.setdefault(way, {})[s.name] = row
                save({"answers": section})
        return section
    finally:
        store.close()
        await aclose()
        await ch.disconnect_content_shard_clients()
        await cell.disconnect()
        await pg.close_pool()


def _named(value: str) -> tuple[str, Path]:
    name, sep, path = value.partition("=")
    if not (name and sep and path):
        raise argparse.ArgumentTypeError(f"--set takes NAME=REPORT: {value!r}")
    return name, Path(path)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--set",
        type=_named,
        action="append",
        required=True,
        metavar="NAME=REPORT",
        help="a BEIR set under --data-dir, ingested into beir-NAME, and today's search report",
    )
    p.add_argument("--data-dir", type=Path, default=beir.DATA_DIR)
    p.add_argument("--org", default="bench", help="the org of today's namespaces")
    first = ", as the warehouse's first run registered it"
    p.add_argument("--writer", help=f"the shards' writer service, host:port{first}")
    p.add_argument("--search", help=f"the shards' search service, host:port{first}")
    p.add_argument(
        "--target-bytes",
        type=int,
        default=1 << 40,
        help="a shard's target size, as the stack's first run registered it",
    )
    p.add_argument(
        "--database",
        default="content_answers",
        help="the stack's database prefix: DATABASE_0..DATABASE_16, a stack of its own",
    )
    p.add_argument("--batch", type=int, default=50, help="documents a write holds")
    p.add_argument("--in-flight", type=int, default=4, help="writes run at once")
    p.add_argument("--vectors", type=Path, default=VECTORS, help="the vector store")
    p.add_argument("--training-wait", type=float, default=load.TRAINING_WAIT_S, help="seconds")
    p.add_argument("--uncut", action="store_true", help="no search class's deadline cuts")
    p.add_argument("--out", type=Path, required=True)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    args.run = secrets.token_hex(4)
    asyncio.run(run(args))
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

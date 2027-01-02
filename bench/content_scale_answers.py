"""Rung L's answers section (`content_scale_gates.answers`): each BEIR set
`knowledge.search` serves today, written onto content shards from the windows the server
stored, searched through `content_search.search` both ways the gate names and paired with
today's answers query by query (docs/benchmarks/running.md, "Rung L's answers").

    PYTHONPATH=$PWD .venv/bin/python -m bench.content_scale_answers \\
        --set scifact=bench/out/beir/scifact.json --out bench/out/content_scale/answers.json

With `--rung H1`, rung H1's answers section (`content_scale_gates.hosted_answers`) on the
services its run kept (`--results`), under the run's Postgres: ArguAna and SCIDOCS alone
(`H1_SETS`), each embedded by the content embedder of the ladder's directory namespace and
written into it in an access group of its own (`SET_GROUP`).
- inside the distractor namespace: each set's reader reads its documents and groups of the
  namespace's other documents drawn to `DISTRACTOR_SHARE` of their rows
  (`distractor_reader`); each query is searched and paired with today's, and the
  distractors' reach is counted from each query's exact top rows of what the reader reads
  (`bench/content_scale_reach.py`).
- the self-hosted model: where the namespace's model is the content endpoint's, each set
  whole in a namespace of its own of the answers org, paired with today's
  (`self_hosted_row`).
- agents: tasks from the sets' test queries, each run by `--agent-command` under the agent
  command contract once with a search tool over the distractor namespace that this process
  serves (`shard_tool`), and once with today's `knowledge.search` at `--today-url`, which
  this process relays, paired by task (`bench/content_scale_agents.py`). Each run's model
  dollars join the results' spend as it ends, from its reply or its usage file, and so do
  those of a run the tasks' stop cancels. A run that cost more than `--agent-run-usd` stops
  the tasks, and a run with no priced usage joins the spend at that figure, or at the most a
  run cost if more, marked estimated. The tasks stop with no row once the guard recorded
  that the run reached its cap, once the run's spend with theirs reaches it, or once a drop
  took a service they run on (`held`).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import itertools
import json
import math
import os
import secrets
import shlex
import sqlite3
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from statistics import fmean
from typing import Any, Literal

import httpx
import numpy as np

from bench import beir_knowledge as beir
from bench import content_scale_agents as agents
from bench import content_scale_corpus as corpus
from bench import content_scale_hosted as hosted
from bench import content_scale_load as load
from bench import content_scale_reach as reach
from bench import content_scale_rig as rig
from bench import content_scale_suites as suites
from bench import prefix_dims
from bench.bootstrap import paired_bootstrap
from bench.content_scale import saver
from bench.content_scale_gates import (
    ANSWER_AGENTS,
    ANSWER_DISTRACTOR,
    ANSWER_QUERIES,
    ANSWER_SELF_HOSTED,
    ANSWER_WAYS,
)
from bench.knowledge_retrieval import digest, sent_params
from server.clients._http import aclose
from server.core import ch, content_directory, pg
from server.core.content_directory import Entry
from server.core.schema import content_migrate
from server.embedding import content as content_embedding
from server.embedding.embedder import Embedder, get_embedder
from server.embedding.normalize import query_text
from server.knowledge.app import content_search
from server.knowledge.app.search_legs import fused_rows
from server.knowledge.domain.access_groups import (
    NIL_SOURCE,
    PRINCIPAL_ALL,
    PRINCIPAL_NAMESPACE,
    AccessScope,
)
from server.knowledge.domain.chunking import embedding_text
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.live_chunks import live_chunk_sql
from server.knowledge.store import vector_codes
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
    """A set as today's path searched it: its namespace, its test queries with their
    whitespace collapsed, as a search embeds them, their judgements and each query's nDCG@10
    on today's path, with the instrument today's report recorded, and each of its documents'
    title by its source_uri, which today's search serves with its hits."""

    name: str
    namespace: str
    queries: dict[str, str]
    qrels: dict[str, dict[str, int]]
    today: dict[str, float]
    instrument: dict[str, Any]
    titles: dict[str, str]

    @property
    def documents(self) -> frozenset[str]:
        """Its documents' source_uri."""
        return frozenset(self.titles)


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
        queries={q: query_text(t) for q, t in queries.items()},
        qrels=qrels,
        today={r["id"]: float(r["metrics"]["ndcg@10"]) for r in found["queries"]},
        instrument=instrument,
        titles={d["source_uri"]: d["title"] for d in docs},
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
    s: BeirSet,
    cell: Any,
    store: Vectors,
    embedder: Embedder,
    dims: int,
    org: str,
    *,
    label: str | None = None,
) -> tuple[list[str], list[corpus.Document], dict[str, list[float]]]:
    """Set `s`'s windows (`windows_of`, under `label`, else the embedder's model) as
    documents, each document's source_uri by its index, and each query's vector by its
    text: each window's embedding input embedded as a write embeds it and each query as a
    search does, or read from `store`, cut to `dims`."""
    windows = await windows_of(s, cell, org, label or embedder.model_name)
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
    """Every query of `s` searched over `namespaces` of the answers org by the reader of
    every document, and scored (`scored`)."""

    def named(uri: str) -> str:
        return p.uris[load.document_of(uri)]

    return await scored(s, load.ANSWERS_ORG, namespaces, load.reader([]), p.vectors, named)


async def scored(
    s: BeirSet,
    org: str,
    namespaces: Sequence[str],
    caller: frozenset[bytes],
    vectors: Mapping[str, list[float]],
    named: Callable[[str], str],
) -> dict[str, Any]:
    """Every query of `s` searched over `namespaces` of `org` by `caller`, each query's
    vector from `vectors`, and scored with each hit's address as today's report names it
    (`named`): each query's nDCG@10, the answers that lost a part by why
    (`content_scale_hosted.partial_of`), and the answers some shard did not answer."""
    ndcg: dict[str, float] = {}
    partial: Counter[str] = Counter()
    short = 0
    with (
        load.answered_embeds(vectors),
        hosted.overridden("knowledge_content_fusion_depth", FUSION_DEPTH),
    ):
        for qid, text in s.queries.items():
            a = await content_search.search(
                org,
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
            hits = [{"source_uri": named(h.source_uri)} for h in a.hits]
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


# --- rung H1 -------------------------------------------------------------------------------
# The sets rung H1's answers take: the two rung L serves whose licences (CC BY 4.0 each)
# allow this measurement.
H1_SETS = ("arguana", "scidocs")
DISTRACTOR_SHARE = 0.3
# Each set's documents in the distractor namespace: at indexes from its base, past every
# corpus document's and every leg's own, and in an access group of its own.
SET_BASE = {"arguana": 6 << 40, "scidocs": 7 << 40}
SET_GROUP = {"arguana": 1 << 40, "scidocs": (1 << 40) + 1}
# Each principal's code rows in a namespace, as the bitmaps count them.
_PRINCIPAL_ROWS = (
    "SELECT principal, sum(row_count) AS n FROM access_principal_groups "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND source = {nil:UUID} "
    "GROUP BY principal"
)


def h1_services(args: argparse.Namespace) -> suites.Kept:
    """The services rung H1's run kept (`--results`), which its answers run on. SystemExit
    for a set but ArguAna and SCIDOCS, results of no H1 run whose services are kept, or no
    agent command, bound on a run's model dollars, answers server or agent token."""
    names = [name for name, _ in args.set]
    other = [name for name in names if name not in H1_SETS]
    if other:
        raise SystemExit(
            f"rung H1's answers take {' and '.join(H1_SETS)} alone, the sets whose licences "
            f"allow this measurement: not {', '.join(other)}"
        )
    if sorted(names) != sorted(H1_SETS):
        raise SystemExit(f"rung H1's answers take both {' and '.join(H1_SETS)}: --set each")
    if not args.results:
        raise SystemExit("rung H1's answers run on the services its run kept: --results")
    try:
        found = json.loads(Path(args.results).read_text())
    except (OSError, ValueError) as e:
        raise SystemExit(str(e)) from e
    services = suites.kept(found)
    if found.get("rung") != "H1" or services is None:
        raise SystemExit(f"{args.results} names no rung H1 run whose services are still kept")
    if "usd" not in (found.get("spend_cap") or {}):
        raise SystemExit(f"{args.results} records no spend cap, which the agents' tasks stop at")
    if not args.agent_command:
        raise SystemExit("the agents' tasks run an agent command: --agent-command")
    usd = args.agent_run_usd
    if usd is None or not math.isfinite(usd) or usd <= 0:
        raise SystemExit(
            "--agent-run-usd: a finite number above 0, the most one agent run's model calls cost"
        )
    if not args.today_url:
        raise SystemExit("the agents' tasks search today's answers server too: --today-url")
    if not os.environ.get(agents.TOKEN):
        raise SystemExit(f"the agent's token on today's answers server: set {agents.TOKEN}")
    return services


def start_results(out: Path) -> dict[str, Any]:
    """The results a run of rung H1's answers starts from: no answers yet, and the spend
    entries a run before this one saved in `out`. A run writes the file whole, so a rerun
    keeps them, and the model dollars they hold stay counted."""
    earlier = json.loads(out.read_text()).get("spend") if out.exists() else None
    return {"answers": {}, "spend": list(earlier or [])}


def set_documents(name: str, docs: Sequence[corpus.Document]) -> list[corpus.Document]:
    """`docs` at set `name`'s indexes in the distractor namespace."""
    return [replace(d, index=SET_BASE[name] + d.index) for d in docs]


def set_uri(name: str, uris: Sequence[str], uri: str) -> str | None:
    """The source_uri of the hit at `uri` when it is a document of set `name`, at its index
    from the set's base; None for any other."""
    i = load.document_of(uri) - SET_BASE[name]
    return uris[i] if 0 <= i < len(uris) else None


def hit_name(name: str, uris: Sequence[str]) -> Callable[[str], str]:
    """A hit's address as today's report names it: a document of set `name` by its
    source_uri (`set_uri`); any other by its own address."""

    def named(uri: str) -> str:
        return set_uri(name, uris, uri) or uri

    return named


def set_principal(name: str) -> bytes:
    [found] = load.reader([SET_GROUP[name]]) - load.reader([])
    return found


def relevant_of(qrels: Mapping[str, int]) -> frozenset[str]:
    return frozenset(d for d, g in qrels.items() if g > 0)


@dataclass(frozen=True)
class Reader:
    """A set's reader in the distractor namespace: its principals, the namespace's groups
    granted beside the set's, and the share of the namespace's other rows it reads, as the
    bitmaps count them."""

    principals: frozenset[bytes]
    groups: int
    share: float


def distractor_reader(name: str, rows: Mapping[bytes, int], rng: np.random.Generator) -> Reader:
    """Set `name`'s reader: its documents' group and, beside the namespace-wide documents
    every reader reads, groups of the namespace's other documents granted until the rows it
    reads of them are within 5% of `DISTRACTOR_SHARE` (`corpus.grant`), from each
    principal's rows (`rows`). Every set's group is left out of the draw. SystemExit when no
    draw reaches the share."""
    left_out = {PRINCIPAL_ALL, PRINCIPAL_NAMESPACE, *load.reader([])}
    left_out |= {set_principal(n) for n in H1_SETS}
    pool = sorted(p for p in rows if p not in left_out)
    held = rows.get(PRINCIPAL_NAMESPACE, 0)
    by_index = {i: rows[p] for i, p in enumerate(pool)}
    grant = corpus.grant(by_index, DISTRACTOR_SHARE, rng, held=held)
    if grant is None:
        raise SystemExit(f"{name}: no grant of whole groups reaches f = {DISTRACTOR_SHARE:g}")
    read = held + sum(by_index[i] for i in grant)
    return Reader(
        frozenset(pool[i] for i in grant) | load.reader([SET_GROUP[name]]),
        len(grant),
        read / (held + sum(by_index.values())),
    )


async def principal_rows(
    client: ch.ContentShardClient, entry: content_directory.Entry
) -> dict[bytes, int]:
    params = {"org_id": entry.org_id, "ns_id": entry.ns_id, "nil": NIL_SOURCE}
    found = await client.query_all(_PRINCIPAL_ROWS, params)
    return {bytes(r["principal"]): int(r["n"]) for r in found}


async def share_read(
    client: ch.ContentShardClient,
    entry: content_directory.Entry,
    reader: Reader,
    own: int,
    sets: int,
) -> float:
    """The share of the namespace's other rows `reader` reads, as the server counts its
    readable rows for a search (`vector_codes.slice_stats`): less the `own` rows of its
    set, over the namespace's rows less the `sets` rows of every set."""
    scope = AccessScope(reader.principals, ordinary=frozenset({entry.ns_id}))
    stats = await vector_codes.slice_stats(
        client, entry.org_id, {entry.ns_id: entry.models[0]}, scope
    )
    found = stats[entry.ns_id]
    return (found.readable - own) / (found.rows - sets)


def agent_tasks(sets: Sequence[BeirSet], seed: int) -> list[agents.Task]:
    """Every test query of `sets` as a task, in an order the same for a seed: each set's
    queries shuffled, then taken from the sets in turn."""
    rng = np.random.default_rng(seed)
    queues = [
        [
            agents.Task(s.name, q, s.queries[q], relevant_of(s.qrels[q]))
            for q in map(str, rng.permutation(sorted(s.queries)))
        ]
        for s in sets
    ]
    return [t for turn in itertools.zip_longest(*queues) for t in turn if t is not None]


def shard_tool(entry: content_directory.Entry, placed: Mapping[str, H1Set]) -> agents.Search:
    """The shard path's search of set namespaces `beir-<set>`, the first the addressed one:
    the distractor namespace at knowledge.search's lexical weight, read by the addressed
    set's reader with the other sets' documents besides, so a call reads the distractors at
    the share one reader was drawn to. A hit of a set document is named by its set's
    namespace, its source_uri and its title as today's serves them, any other by the
    addressed namespace, its own address and title. KeyError for a namespace of no set."""
    sets = {f"{beir.PREFIX}{name}": p for name, p in placed.items()}
    readers = {ns: p.reader for ns, p in sets.items() if p.reader is not None}

    async def search(namespaces: Sequence[str], query: str, top_k: int) -> list[dict[str, Any]]:
        addressed, *others = namespaces
        reached = {ns: sets[ns] for ns in namespaces}
        documents = {set_principal(reached[ns].s.name) for ns in others}
        principals = readers[addressed].principals | documents
        a = await content_search.search(
            load.ORG,
            [entry.namespace],
            query,
            principals,
            limit=top_k,
            lexical_weight=rig.LEXICAL_WEIGHT,
        )
        hits = []
        for h in a.hits:
            namespace, uri, title = addressed, h.source_uri, h.title
            for ns, p in reached.items():
                if (held := set_uri(p.s.name, p.uris, h.source_uri)) is not None:
                    namespace, uri, title = ns, held, p.s.titles.get(held, h.title)
                    break
            hits.append(
                {
                    "namespace": namespace,
                    "source_uri": uri,
                    "title": title,
                    "content": h.text,
                    "score": h.score,
                }
            )
        return hits

    return search


# --- the H1 run ----------------------------------------------------------------------------
async def write_set(
    entry: content_directory.Entry,
    docs: Sequence[corpus.Document],
    group: int,
    args: argparse.Namespace,
) -> None:
    """`docs` written into `entry`'s namespace in access group `group`, `--batch` a write
    and `--in-flight` at once. A document an earlier run wrote is not written again, and of
    its vectors only those that did not land are sent (`load.written_before`)."""

    async def batch(part: Sequence[corpus.Document]) -> None:
        before = await load.written_before(entry, [d.index for d in part])
        again = [
            v
            for d in part
            if d.index in before
            for v in load.embedded(
                entry, doc_address(d.uri), before[d.index][0], d.vectors, before[d.index][1]
            )
        ]
        new = [d for d in part if d.index not in before]
        got = await load.write_batch(entry, new, NAMESPACE_WIDE, group, again=again)
        if got.refused or got.vectors_dropped:
            raise SystemExit(
                f"{entry.namespace}: {got.refused} documents refused and "
                f"{got.vectors_dropped} vectors dropped"
            )

    parts = [docs[i : i + args.batch] for i in range(0, len(docs), args.batch)]
    await load.bounded((batch(p) for p in parts), args.in_flight)


@dataclass
class H1Set:
    """A set on rung H1's shard: its documents, their source_uri by index, each query's
    vector, its own namespace for the self-hosted way (None where that way is not run), and
    once drawn its reader in the distractor namespace, with the share of the namespace's
    other rows that reader reads as the server counts them."""

    s: BeirSet
    docs: list[corpus.Document]
    uris: list[str]
    vectors: dict[str, list[float]]
    own: content_directory.Entry | None = None
    reader: Reader | None = None
    share: float | None = None

    @property
    def keys(self) -> dict[bytes, str]:
        """Each of its documents' keys in the distractor namespace, with its BEIR id."""
        return {
            doc_address(d.uri): u.removeprefix(beir.URI_PREFIX)
            for d, u in zip(self.docs, self.uris, strict=True)
        }


async def h1_sets(
    sets: Sequence[BeirSet],
    entry: content_directory.Entry,
    cell: Any,
    store: Vectors,
    embedder: Embedder,
    args: argparse.Namespace,
) -> dict[str, H1Set]:
    """Each set embedded by the distractor namespace's content embedder at its width, and
    written into that namespace in a group of its own; with the self-hosted way, whole into
    a namespace of the answers org of its own on the same shard as well."""
    out: dict[str, H1Set] = {}
    self_hosted = content_embedding.route_role(entry.models[0]) == "content"
    async with load.writing():
        for s in sets:
            uris, docs, vectors = await embedded(
                s, cell, store, embedder, embedder.dim, args.org, label=settings.embedding_model
            )
            placed = H1Set(s, set_documents(s.name, docs), uris, vectors)
            await write_set(entry, placed.docs, SET_GROUP[s.name], args)
            print(f"{s.name}: {len(docs):,} documents in {entry.namespace}", flush=True)
            if self_hosted:
                placed.own = await _one(entry.shard_ids()[0], f"{s.name}-{args.run}-own")
                if placed.own.models[0] != entry.models[0]:
                    raise SystemExit(f"{placed.own.namespace} is not under {entry.models[0]}")
                await dealt([placed.own], placed.docs, args)
            out[s.name] = placed
    if not self_hosted:
        print(
            f"{entry.models[0]} is not the content endpoint's model: the self-hosted way is "
            "not measured",
            flush=True,
        )
    return out


async def readers_of(
    placed: Mapping[str, H1Set], entry: content_directory.Entry, rng: np.random.Generator
) -> None:
    """Each set's reader in the distractor namespace (`distractor_reader`), refused unless
    every chunk of each set has its code row and the server counts each reader's share of
    the namespace's other rows within 5% of `DISTRACTOR_SHARE`."""
    client = await content_directory.search_client(entry.shard_ids()[0])
    rows = await principal_rows(client, entry)
    own = {name: rows.get(set_principal(name), 0) for name in placed}
    for name, p in placed.items():
        chunks = sum(len(d.texts) for d in p.docs)
        if own[name] != chunks:
            raise SystemExit(f"{name}: {own[name]:,} of its {chunks:,} chunks have a code row")
    for name, p in placed.items():
        p.reader = distractor_reader(name, rows, rng)
        p.share = await share_read(client, entry, p.reader, own[name], sum(own.values()))
        if abs(p.share - DISTRACTOR_SHARE) > corpus.SHARE_TOLERANCE * DISTRACTOR_SHARE:
            raise SystemExit(f"{name}: its reader reads {p.share:.4f} of the others' rows")
        print(f"{name}: {p.reader.groups:,} groups, {p.share:.4f} of the others' rows", flush=True)


async def run_h1(args: argparse.Namespace, services: suites.Kept) -> dict[str, Any]:
    """Rung H1's answers section, on the services its run kept, under the run's Postgres:
    each set inside the distractor namespace, by the self-hosted model, and through the
    agents' tasks, with the agents' model dollars in the results' spend beside the spend
    an earlier run saved in `--out`. Today's search is probed before anything is written."""
    sets = [read_set(name, report, args.data_dir) for name, report in args.set]
    for s in sets:
        if len(s.queries) < ANSWER_QUERIES:
            raise SystemExit(f"{s.name} has {len(s.queries)} test queries, not {ANSWER_QUERIES}")
        if s.instrument["embedding_model"] != settings.embedding_model:
            raise SystemExit(f"{s.name} was embedded with another model than this process's")
    today = agents.Served(args.today_url.rstrip("/"), os.environ[agents.TOKEN])
    asked = {s.namespace: next(iter(s.queries.values())) for s in sets}
    await agents.today_probe(today, args.org, asked)
    results = start_results(args.out)
    store = Vectors(args.vectors)
    save = saver(args.out)
    await pg.open_pool()
    cell = ch.get_client()
    try:
        await cell.connect()
        resolved = await content_directory.resolve(load.ORG, [hosted.DIRECTORY])
        entry = resolved.placed[hosted.DIRECTORY]
        shard = entry.shard_ids()[0]
        if (await content_directory.get_shard(shard)).database != services.database:
            raise SystemExit(f"{load.ORG}/{entry.namespace} is not on the kept database")
        embedder = content_embedding.content_embedder(entry.models[0])
        print(
            f"run {args.run}: the self-hosted way's namespaces are <set>-{args.run}-own", flush=True
        )
        placed = await h1_sets(sets, entry, cell, store, embedder, args)
        await load.term_statistics(shard)
        await readers_of(placed, entry, np.random.default_rng(args.seed))
        section = results["answers"] = h1_section(args, entry, sets)
        with hosted.uncut() if args.uncut else contextlib.nullcontext():
            for name, p in placed.items():
                section[ANSWER_DISTRACTOR][name] = await distractor_row(name, p, entry)
                save(results)
            for name, p in placed.items():
                if p.own is not None:
                    row = await self_hosted_row(name, p, p.own, args.training_wait)
                    section.setdefault(ANSWER_SELF_HOSTED, {})[name] = row
                    save(results)
            await h1_agents(args, entry, placed, today, results, save)
        return section
    finally:
        store.close()
        await aclose()
        await ch.disconnect_content_shard_clients()
        await cell.disconnect()
        await pg.close_pool()


async def distractor_row(name: str, p: H1Set, entry: content_directory.Entry) -> dict[str, Any]:
    """Set `name`'s row inside the distractor namespace: each query searched by the set's
    reader and compared with today's, the reader's grant with the share of the others' rows
    it reads as the server counts them (`share`) and as the bitmaps do (`drawn_share`), and
    the distractors' reach."""
    assert p.reader is not None
    caller = p.reader.principals
    found = await scored(
        p.s, load.ORG, [entry.namespace], caller, p.vectors, hit_name(name, p.uris)
    )
    ndcg = found.pop("ndcg")
    search = await content_directory.search_client(entry.shard_ids()[0])
    scope = AccessScope(caller, ordinary=frozenset({entry.ns_id}))
    queries = {q: p.vectors[text] for q, text in p.s.queries.items()}
    relevant = {q: relevant_of(p.s.qrels[q]) for q in p.s.queries}
    return {
        **compared(ndcg, p.s.today),
        **found,
        "groups": p.reader.groups,
        "share": p.share,
        "drawn_share": p.reader.share,
        "per_query": ndcg,
        "reach": await reach.set_reach(search, entry, scope, queries, relevant, p.keys),
    }


async def self_hosted_row(
    name: str, p: H1Set, own: content_directory.Entry, wait_s: float
) -> dict[str, Any]:
    """Set `name`'s row by the self-hosted model: the set whole in its own namespace, read
    as the shard path plans it once its training settled, compared with today's."""
    read = await paths([own], wait_s)
    found = await scored(
        p.s, load.ANSWERS_ORG, [own.namespace], load.reader([]), p.vectors, hit_name(name, p.uris)
    )
    ndcg = found.pop("ndcg")
    return {**compared(ndcg, p.s.today), **found, "read": sorted(read), "per_query": ndcg}


def h1_section(
    args: argparse.Namespace, entry: content_directory.Entry, sets: Sequence[BeirSet]
) -> dict[str, Any]:
    return {
        "instrument": {
            "rung": "H1",
            "run": args.run,
            "embedding_model": settings.embedding_model,
            "content_model": entry.models[0],
            "page": PAGE,
            "lexical_weight": rig.LEXICAL_WEIGHT,
            "fusion_depth": FUSION_DEPTH,
            "distractor_share": DISTRACTOR_SHARE,
            "uncut": args.uncut,
            "today": {s.name: s.instrument for s in sets},
            "agents": {
                "program": Path(shlex.split(args.agent_command)[0]).name,
                "tasks": args.agent_tasks,
                "page": agents.PAGE,
                "max_seconds": args.agent_seconds,
                "max_calls": args.agent_calls,
            },
        },
        ANSWER_DISTRACTOR: {},
    }


class Stopped(Exception):
    """The agents' tasks stopped before their row (`held`)."""


def held(path: str, services: Mapping[str, float] | None, answers: Mapping[str, Any]) -> None:
    """Stopped once the guard recorded that the run whose results are at `path` reached its
    cap (`reached`, whatever spend files the guard's meter reads), once the run no longer
    keeps `services`, those it kept when the agents' tasks started, or once its spend with
    the answers' spend (`content_scale_hosted.metered`) reaches the cap: the guard drops the
    services there, and a task run on what is left would count as a failure."""
    run = json.loads(Path(path).read_text())
    cap = run["spend_cap"]["usd"]
    if (reached := run["spend_cap"].get("reached")) is not None:
        raise Stopped(f"stopped at the spend cap: {hosted.cap_reached(reached, cap)}")
    kept = (run.get("kept") or {}).get("services")
    if not kept or kept != services:
        raise Stopped("a drop took a service they run on")
    if (dollars := hosted.metered(run, [answers], time.time())) >= cap:
        raise Stopped(f"stopped at the spend cap: {hosted.cap_reached(dollars, cap)}")


async def h1_agents(
    args: argparse.Namespace,
    entry: content_directory.Entry,
    placed: Mapping[str, H1Set],
    today: agents.Served,
    results: dict[str, Any],
    save: Callable[[dict[str, Any]], None],
) -> None:
    """The agents' tasks on two tools this process serves: the shard path's, which reads the
    sets' namespaces, all that today's probe lets the agent's token read on today's server
    (`agents.today_probe`, `agents.tool_app`), and a relay of `today`'s knowledge.search
    (`agents.relay_app`).

    Each run's model dollars join the results' spend as it ends or is cancelled. A run that
    cost more than `--agent-run-usd` stops the tasks. Each run with no priced usage is saved
    in a second entry, marked estimated, that counts them, at `--agent-run-usd` or at the
    most a run cost once one cost more. No row is written when no agent searched the shard
    path's tool, or when the tasks stopped at the run's spend cap or at a drop of its
    services (`held`), read before they start, as each run ends and once they end."""
    dollars: dict[str, Any] = {
        "what": f"rung H1's answers, run {args.run}: the agents' model calls",
        "hours": 0.0,
        "dollars": 0.0,
    }
    results["spend"].append(dollars)
    # Runs with no priced usage: one entry, added at the first.
    estimate: dict[str, Any] = {
        "what": f"rung H1's answers, run {args.run}: agent runs with no priced usage, each at "
        f"--agent-run-usd {args.agent_run_usd} or the most a run cost, if more",
        "hours": 0.0,
        "dollars": 0.0,
        "estimated": True,
        "runs": 0,
    }
    # What a run no usage prices is saved at: the bound, or the most a run cost once one
    # cost more, as the bound is then too small for the runs its stop cancels.
    most = args.agent_run_usd
    services = (json.loads(Path(args.results).read_text()).get("kept") or {}).get("services")

    def record(usd: float) -> None:
        nonlocal most
        most = max(most, usd)
        dollars["dollars"] += usd
        save(results)

    def estimated() -> None:
        if not estimate["runs"]:
            results["spend"].append(estimate)
        estimate["dollars"] += most
        estimate["runs"] += 1
        save(results)

    def spent(usd: float) -> None:
        record(usd)
        held(args.results, services, results)

    token = secrets.token_urlsafe(24)
    reads = [f"{beir.PREFIX}{name}" for name in placed]
    tool = agents.tool_app(shard_tool(entry, placed), token, args.org, reads)
    tasks = agent_tasks([p.s for p in placed.values()], args.seed)
    todays = httpx.AsyncClient(base_url=today.base_url, timeout=args.agent_seconds)
    relay = agents.relay_app(todays)
    # The setting at its least, so each search fuses what knowledge.search fuses for its
    # page (`content_search.fusion_depth`), whatever top_k the agent sends.
    with hosted.overridden("knowledge_content_fusion_depth", 1):
        async with todays, agents.serving(tool) as url, agents.serving(relay) as relayed:
            served = {
                "shard": agents.Served(url, token),
                "today": agents.Served(relayed, today.token, relay.state.unanswered),
            }
            try:
                held(args.results, services, results)
                row = await agents.paired_runs(
                    tasks, args.agent_tasks, served, args, spent, record, estimated
                )
                held(args.results, services, results)
            except (agents.Unpriced, agents.Unread, agents.OverBound) as e:
                raise SystemExit(str(e)) from e
            except Stopped as e:
                raise SystemExit(f"the agents' tasks wrote no row: {e}") from e
            finally:
                save(results)
    if not tool.state.searches:
        raise SystemExit("no agent searched the shard path's tool: the tasks measured nothing")
    results["answers"][ANSWER_AGENTS] = row
    save(results)
    print(f"agents: {row['detail']}", flush=True)


async def run(args: argparse.Namespace) -> dict[str, Any]:
    """The answers section of every `--set`, on the ClickHouse and Postgres the settings
    name: the cell that holds today's namespaces, and a content directory that holds the
    ladder's orgs alone. With `--rung H1`, rung H1's three ways on its kept services."""
    twice = [name for name, n in Counter(name for name, _ in args.set).items() if n > 1]
    if twice:
        raise SystemExit(f"--set names each set once: {', '.join(twice)}")
    services = h1_services(args) if args.rung == "H1" else None
    if not pg.enabled():
        raise SystemExit("content shards need the Postgres authority: set LOOM_PG_DSN")
    if services is not None:
        return await run_h1(args, services)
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
    h1 = p.add_argument_group("rung H1")
    h1.add_argument("--rung", choices=("L", "H1"), default="L")
    h1.add_argument("--results", help="the results of the H1 run whose services are kept")
    h1.add_argument("--agent-command", help="the agent under test, a command of the contract")
    h1.add_argument("--today-url", help="the server today's answers were searched on")
    h1.add_argument(
        "--agent-tasks",
        type=int,
        default=ANSWER_QUERIES,
        help="tasks run on both paths, drawn from the sets' test queries; a task broken on "
        "either path is replaced by the next query",
    )
    h1.add_argument("--agent-concurrency", type=int, default=4, help="tasks run at once")
    h1.add_argument("--agent-seconds", type=float, default=300.0, help="an agent run's budget")
    h1.add_argument("--agent-calls", type=int, default=8, help="an agent run's search calls")
    h1.add_argument(
        "--agent-run-usd",
        type=float,
        help="the most one agent run's model calls cost: a run that cost more stops the tasks, "
        "and a run with no priced usage is saved at it (or at the most a run cost, if more), "
        "marked estimated",
    )
    h1.add_argument("--seed", type=int, default=0, help="the grants' and the tasks' draws")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    args.run = secrets.token_hex(4)
    asyncio.run(run(args))
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

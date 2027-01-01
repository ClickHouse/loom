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
  distractors' reach is counted from each query's exact top `REACH_ROWS` rows of what the
  reader reads, one read scored against every query (`reach`).
- the self-hosted model: where the namespace's model is the content endpoint's, each set
  whole in a namespace of its own of the answers org, paired with today's
  (`self_hosted_row`).
- agents: tasks from the sets' test queries, each run by `--agent-command` under the agent
  command contract once with a search tool over the distractor namespace that this process
  serves, and once with today's `knowledge.search` at `--today-url`, paired by task
  (`agents`). Each reply's model dollars join the results' spend as they arrive.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import itertools
import json
import os
import secrets
import shlex
import socket
import sqlite3
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from statistics import fmean
from typing import Any, Literal

import numpy as np

from bench import agent_command, prefix_dims
from bench import beir_knowledge as beir
from bench import content_scale_corpus as corpus
from bench import content_scale_hosted as hosted
from bench import content_scale_load as load
from bench import content_scale_rig as rig
from bench import content_scale_suites as suites
from bench.bootstrap import paired_bootstrap
from bench.content_scale import saver
from bench.content_scale_gates import (
    ANSWER_DISTRACTOR,
    ANSWER_MARGIN,
    ANSWER_QUERIES,
    ANSWER_WAYS,
    REACH_COUNTS,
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
DISTRACTOR, SELF_HOSTED, AGENTS = ANSWER_DISTRACTOR, "the self-hosted model", "agents"
DISTRACTOR_SHARE = 0.3
# Each set's documents in the distractor namespace: at indexes from its base, past every
# corpus document's and every leg's own, and in an access group of its own.
SET_BASE = {"arguana": 6 << 40, "scidocs": 7 << 40}
SET_GROUP = {"arguana": 1 << 40, "scidocs": (1 << 40) + 1}
REACH_ROWS, REACH_TOP = 100, 10
REACH_BLOCK_ROWS = 16384  # rows scored at once against a set's queries
# The reach read's bound: one pass over the reader's rows, about 27 GB at rung H1, each
# block scored before the next is read.
REACH_READ_S = 6 * 3600.0
AGENT_PAGE = 10  # passages a search of the agents' tool answers, on either path
AGENT_TOKEN = "LOOM_ANSWERS_AGENT_TOKEN"  # the agent's token on today's answers server
AGENT_INSTRUCTION = (
    "Answer the request from the passages the knowledge.search tool finds, and list each "
    "passage that supports the answer in relied_on, as a document by its source_uri."
)
PATHS = ("shard", "today")
_KEY = np.dtype([("key_hi", ">u8"), ("key_lo", ">u8"), ("version", "<u8"), ("chunk", "<u4")])
# Each principal's code rows in a namespace, as the bitmaps count them.
_PRINCIPAL_ROWS = (
    "SELECT principal, sum(row_count) AS n FROM access_principal_groups "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND source = {nil:UUID} "
    "GROUP BY principal"
)


def h1_refusal(args: argparse.Namespace) -> str | None:
    """Why rung H1's answers may not start: a set but ArguAna and SCIDOCS, no results of an
    H1 run whose services are kept, or no agent command, answers server or agent token."""
    names = [name for name, _ in args.set]
    other = [name for name in names if name not in H1_SETS]
    if other:
        return (
            f"rung H1's answers take {' and '.join(H1_SETS)} alone, the sets whose licences "
            f"allow this measurement: not {', '.join(other)}"
        )
    if sorted(names) != sorted(H1_SETS):
        return f"rung H1's answers take both {' and '.join(H1_SETS)}: --set each"
    if not args.results:
        return "rung H1's answers run on the services its run kept: --results"
    try:
        found = json.loads(Path(args.results).read_text())
    except (OSError, ValueError) as e:
        return str(e)
    if found.get("rung") != "H1" or suites.kept(found) is None:
        return f"{args.results} names no rung H1 run whose services are still kept"
    if not args.agent_command:
        return "the agents' tasks run an agent command: --agent-command"
    if not args.today_url:
        return "the agents' tasks search today's answers server too: --today-url"
    if not os.environ.get(AGENT_TOKEN):
        return f"the agent's token on today's answers server: set {AGENT_TOKEN}"
    return None


def set_documents(name: str, docs: Sequence[corpus.Document]) -> list[corpus.Document]:
    """`docs` at set `name`'s indexes in the distractor namespace."""
    return [replace(d, index=SET_BASE[name] + d.index) for d in docs]


def hit_name(name: str, uris: Sequence[str]) -> Callable[[str], str]:
    """A hit's address as today's report names it: a document of set `name`, at its
    index from the set's base, by its source_uri; any other by its own address."""

    def named(uri: str) -> str:
        i = load.document_of(uri) - SET_BASE[name]
        return uris[i] if 0 <= i < len(uris) else uri

    return named


def set_principal(name: str) -> bytes:
    [found] = load.reader([SET_GROUP[name]]) - load.reader([])
    return found


@dataclass(frozen=True)
class Reader:
    """A set's reader in the distractor namespace: its principals, the namespace's groups
    granted beside the set's, and the share of the namespace's other rows it reads."""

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


def _varint(n: int) -> bytes:
    out = bytearray()
    while n >= 0x80:
        out.append(n & 0x7F | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def row_dtype(dims: int) -> np.dtype:
    """A `reach_sql` row as RowBinary lays it out: its key, version, chunk and scale, then
    its vector's length as a varint and its values."""
    return np.dtype(
        [
            *((f, _KEY.fields[f][0]) for f in ("key_hi", "key_lo")),
            ("version", "<u8"),
            ("chunk", "<u4"),
            ("scale", "<f4"),
            ("length", "u1", (len(_varint(dims)),)),
            ("vector", "i1", (dims,)),
        ]
    )


def reach_sql(entry: content_directory.Entry, scope: AccessScope) -> tuple[str, dict[str, Any]]:
    """Every `vectors` row of the namespace's slice whose code row the caller of `scope`
    reads, as `vector_codes.truth_sql` admits a row, in RowBinary: one read of the reader's
    rows, which the loader host scores against every query of a set."""
    params: dict[str, Any] = {
        "org_id": entry.org_id,
        "ns_id": entry.ns_id,
        "model": entry.models[0],
    }
    [readable] = vector_codes.readable_sql(params, scope, [entry.ns_id])
    slice_ = "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} AND model = {model:String}"
    sql = (
        "/* content:answers_reach */ SELECT doc_key, content_version, chunk, scale, vector "
        f"FROM vectors {slice_} AND (doc_key, content_version, chunk) IN "
        f"(WITH {readable} SELECT doc_key, content_version, chunk FROM vector_codes {slice_} "
        f"AND {vector_codes.readable_term([entry.ns_id])}) FORMAT RowBinary"
    )
    return sql, params


def _rows(body: bytes, dtype: np.dtype, length: np.ndarray) -> np.ndarray:
    rows = np.frombuffer(body, dtype)
    if not (rows["length"] == length).all():
        raise ValueError("a vector of another width than its model's")
    return rows


async def readable_rows(
    client: ch.ContentShardClient,
    entry: content_directory.Entry,
    scope: AccessScope,
    dims: int,
) -> AsyncIterator[np.ndarray]:
    """The rows `reach_sql` reads, `REACH_BLOCK_ROWS` at a time as they arrive, read around
    the search service's cache as the recall check reads, within `REACH_READ_S`."""
    sql, params = reach_sql(entry, scope)
    dtype = row_dtype(dims)
    length = np.frombuffer(_varint(dims), np.uint8)
    block = dtype.itemsize * REACH_BLOCK_ROWS
    pending = bytearray()
    with ch.statement_timeout(REACH_READ_S):
        opened = client.raw_stream(sql, params, settings=dict(vector_codes.TRUTH_READ))
        async with opened as stream:
            async for chunk in stream:
                pending += chunk
                while len(pending) >= block:
                    yield _rows(bytes(pending[:block]), dtype, length)
                    del pending[:block]
    if len(pending) % dtype.itemsize:
        raise ValueError("the reader's rows end inside a row")
    if pending:
        yield _rows(bytes(pending), dtype, length)


class Top:
    """Each query's best `k` rows of those added, ranked as `vector_codes.truth_sql` ranks
    them: the int8 values' dot product with the query times the row's scale, equal scores
    by (doc_key, content_version, chunk), each of those once."""

    def __init__(self, queries: np.ndarray, k: int = REACH_ROWS) -> None:
        self.queries = np.asarray(queries, np.float32)
        self.k = k
        n = len(self.queries)
        self.keys = [np.empty(0, _KEY) for _ in range(n)]
        self.scores = [np.empty(0, np.float32) for _ in range(n)]
        # Each query's kth best score so far: a row below it cannot enter.
        self.floor = np.full(n, -np.inf, np.float32)
        self.read = 0

    def add(self, block: np.ndarray) -> None:
        self.read += len(block)
        keys = np.empty(len(block), _KEY)
        for f in _KEY.names:
            keys[f] = block[f]
        # A row read twice, before its part merged, counts once, or the block's kth best
        # score below would sit above the true one.
        _, first = np.unique(keys, return_index=True)
        if len(first) < len(block):
            first.sort()
            block, keys = block[first], keys[first]
        scores = (block["vector"].astype(np.float32) @ self.queries.T) * block["scale"][:, None]
        floor = self.floor
        if len(block) > self.k:
            kth = np.partition(scores, len(block) - self.k, axis=0)[len(block) - self.k]
            floor = np.maximum(floor, kth)
        entering = scores >= floor
        for q in np.flatnonzero(entering.any(axis=0)):
            at = np.flatnonzero(entering[:, q])
            self._merge(q, keys[at], scores[at, q])

    def _merge(self, q: int, keys: np.ndarray, scores: np.ndarray) -> None:
        keys = np.concatenate([self.keys[q], keys])
        scores = np.concatenate([self.scores[q], scores])
        order = np.lexsort(
            (keys["chunk"], keys["version"], keys["key_lo"], keys["key_hi"], -scores)
        )
        keys, scores = keys[order], scores[order]
        _, first = np.unique(keys, return_index=True)  # a key's best row is its first
        kept = np.sort(first)[: self.k]
        self.keys[q], self.scores[q] = keys[kept], scores[kept]
        if len(kept) == self.k:
            self.floor[q] = self.scores[q][-1]

    def best(self, q: int) -> list[tuple[bytes, int, int]]:
        """Query `q`'s best rows, best first, each as (doc_key, content_version, chunk)."""
        return [(_doc_key(r), int(r["version"]), int(r["chunk"])) for r in self.keys[q]]


def _doc_key(row: np.void) -> bytes:
    return int(row["key_hi"]).to_bytes(8, "big") + int(row["key_lo"]).to_bytes(8, "big")


def reach_counts(
    rows: Sequence[tuple[bytes, int, int]], set_docs: Mapping[bytes, str], relevant: set[str]
) -> dict[str, int]:
    """One query's reach from its best rows, best first, each counted by its document: the
    corpus documents in the first `REACH_TOP` rows and in all of them, the query's relevant
    documents in each, and how many relevant documents it has. A set document is its set's
    (`set_docs`, by key) and counts only when relevant."""

    def counted(part: Sequence[tuple[bytes, int, int]]) -> tuple[int, int]:
        others = {key for key, _, _ in part if key not in set_docs}
        found = {set_docs[key] for key, _, _ in part if key in set_docs} & relevant
        return len(others), len(found)

    c10, r10 = counted(rows[:REACH_TOP])
    c100, r100 = counted(rows)
    return dict(zip(REACH_COUNTS, (c10, c100, r10, r100, len(relevant)), strict=True))


def relevant_of(qrels: Mapping[str, int]) -> set[str]:
    return {d for d, g in qrels.items() if g > 0}


async def reach(
    client: ch.ContentShardClient,
    entry: content_directory.Entry,
    reader: Reader,
    s: BeirSet,
    vectors: Mapping[str, list[float]],
    set_docs: Mapping[bytes, str],
) -> dict[str, Any]:
    """How far the distractors reach each query of `s`: its exact top `REACH_ROWS` rows of
    those `reader` reads, one read of them scored against every query (`Top`), counted by
    document (`reach_counts`), with each count's mean over the queries."""
    qids = list(s.queries)
    top = Top(np.asarray([vectors[s.queries[q]] for q in qids], np.float32))
    scope = AccessScope(reader.principals, ordinary=frozenset({entry.ns_id}))
    async for block in readable_rows(client, entry, scope, top.queries.shape[1]):
        top.add(block)
    per_query = {
        q: reach_counts(top.best(i), set_docs, relevant_of(s.qrels[q])) for i, q in enumerate(qids)
    }
    means = {k: fmean(c[k] for c in per_query.values()) for k in REACH_COUNTS}
    return {"rows": REACH_ROWS, "read": top.read, "means": means, "per_query": per_query}


# --- the agents' tasks ----------------------------------------------------------------------
@dataclass(frozen=True)
class Task:
    """A test query of a set, which an agent answers citing the passages that support it."""

    set: str
    query_id: str
    text: str


def agent_tasks(sets: Sequence[BeirSet], count: int, seed: int) -> list[Task]:
    """`count` tasks, the same for a seed: each set's test queries shuffled, then taken from
    the sets in turn, each query once."""
    rng = np.random.default_rng(seed)
    queues = [
        [Task(s.name, str(q), s.queries[str(q)]) for q in rng.permutation(sorted(s.queries))]
        for s in sets
    ]
    turns = [t for turn in itertools.zip_longest(*queues) for t in turn if t is not None]
    return turns[:count]


def cited(result: agent_command.CommandResult, relevant: set[str]) -> bool | None:
    """Whether an agent's run succeeded: a document it relied on is among the query's
    relevant ones. A run past its budget failed; None for a broken run (`agent_error`)."""
    if result.outcome == "over_budget":
        return False
    if result.reply is None:
        return None
    keys = {
        r["key"].removeprefix(beir.URI_PREFIX)
        for r in result.reply["relied_on"]
        if r["kind"] == "document"
    }
    return bool(keys & relevant)


class Unpriced(ValueError):
    """An agent's reply whose usage no price prices: its spend could not be counted."""


def reply_usd(reply: Mapping[str, Any]) -> float:
    """The model dollars of an agent's reply, priced from its usage by model at the price
    table's rates: `by_model`, else the totals under its one model. Unpriced for usage the
    table does not price."""
    usage = reply["usage"]
    by_model = usage.get("by_model")
    if by_model is None:
        spent = usage["input_tokens"] + usage["output_tokens"]
        if not spent:
            return 0.0
        if len(reply["models"]) != 1:
            raise Unpriced(
                f"an agent's reply spent {spent:,} tokens over models {reply['models']} with "
                "no usage by model: its spend cannot be counted"
            )
        by_model = {reply["models"][0]: usage}
    unpriced = [m for m in by_model if not cost_accumulator.is_priced(m)]
    if unpriced:
        raise Unpriced(f"no price for the agent's models {unpriced}: its spend cannot be counted")
    return sum(
        cost_accumulator.turn_cost_usd(
            m, input_tokens=t["input_tokens"], output_tokens=t["output_tokens"]
        )
        for m, t in by_model.items()
    )


def agents_row(pairs: Sequence[tuple[bool, bool]], broken: int) -> dict[str, Any]:
    """The agents' verdict from each task's success on the shard path and on today's:
    `pass` when the paired bootstrap's lower bound of the shard path minus today's, in
    points of success, stays above `ANSWER_MARGIN` over at least `ANSWER_QUERIES` tasks;
    `unresolved` under that many, else `fail`."""
    n = len(pairs)
    b = paired_bootstrap([float(shard) - float(today) for shard, today in pairs])
    shard = fmean(float(s) for s, _ in pairs) if n else 0.0
    today = fmean(float(t) for _, t in pairs) if n else 0.0
    lower = b.lb * 100
    verdict = "unresolved" if n < ANSWER_QUERIES else "pass" if lower > ANSWER_MARGIN else "fail"
    detail = (
        f"lower bound {lower:+.2f} points over {n} tasks, {shard:.3f} of them answered with a "
        f"relevant citation on the shard path against {today:.3f} on today's; {broken} left "
        "out as broken runs"
    )
    return {
        "verdict": verdict,
        "detail": f"unresolved: {detail}" if verdict == "unresolved" else detail,
        "tasks": n,
        "broken": broken,
        "shard_success": shard,
        "today_success": today,
        "mean": b.mean * 100,
        "lower": lower,
        "upper": b.ub * 100,
        "wins_losses_ties": [b.wins, b.losses, b.ties],
    }


@dataclass(frozen=True)
class Served:
    """Where an agent's search tool is served on one path, with the agent's token there."""

    base_url: str
    token: str


async def agent_run(
    task: Task, served: Served, held: Sequence[str], args: argparse.Namespace
) -> agent_command.CommandResult:
    """`task` run once by the agent command with the search tool `served`. Both paths send
    the same request but for its endpoint's address: today's org and the set's namespace
    there, whose name the shard path's tool reads as the set."""
    endpoint = {
        "base_url": served.base_url,
        "org": args.org,
        "run_id": args.run,
        "namespace": f"{beir.PREFIX}{task.set}",
        "ops": ["knowledge.search"],
        "fields": {"knowledge.search": {"top_k": AGENT_PAGE, "namespace_scope": "this"}},
    }
    request = agent_command.build_request(
        {"request": task.text, "instruction": AGENT_INSTRUCTION},
        endpoint,
        {"max_seconds": args.agent_seconds, "max_calls": args.agent_calls},
    )
    env = agent_command.child_environment(os.environ, held, served.token, served.base_url, args.org)
    return await agent_command.run_command(
        args.agent_command, request, env, args.agent_seconds, secrets=held
    )


async def agents(
    tasks: Sequence[Task],
    qrels: Mapping[str, Mapping[str, Mapping[str, int]]],
    paths: Mapping[str, Served],
    args: argparse.Namespace,
    spent: Callable[[float], None],
) -> dict[str, Any]:
    """Each task run by the agent command once on each of `paths`, `--agent-concurrency`
    tasks at once, and the verdict of each task's pair (`agents_row`). A task broken on
    either path is left out. Each reply's model dollars go to `spent` as it arrives; a run
    that ended with no reply leaves its dollars unread, and is counted."""
    held = [p.token for p in paths.values()]
    found: dict[int, dict[str, bool | None]] = {}
    unread = 0

    async def one(i: int, task: Task) -> None:
        nonlocal unread
        relevant = relevant_of(qrels[task.set][task.query_id])
        found[i] = {}
        for path in PATHS:
            result = await agent_run(task, paths[path], held, args)
            if result.reply is None:
                unread += 1
            else:
                spent(reply_usd(result.reply))
            found[i][path] = cited(result, relevant)

    await load.bounded((one(i, t) for i, t in enumerate(tasks)), args.agent_concurrency)
    outcomes = [found[i] for i in range(len(tasks))]
    pairs = [
        (bool(o["shard"]), bool(o["today"]))
        for o in outcomes
        if None not in (o["shard"], o["today"])
    ]
    row = agents_row(pairs, len(tasks) - len(pairs))
    row["unread_runs"] = unread
    row["per_task"] = [
        {"set": t.set, "query": t.query_id, **o} for t, o in zip(tasks, outcomes, strict=True)
    ]
    return row


def tool_app(search: Callable[[str, str], Awaitable[list[dict[str, Any]]]], token: str) -> Any:
    """The agents' search tool on the shard path: `POST /v1/knowledge.search` with `token`
    as its bearer, answered by `search(namespace, query)` in knowledge.search's shape."""
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    def refused(status: int, code: str, message: str) -> JSONResponse:
        return JSONResponse({"detail": {"code": code, "message": message}}, status_code=status)

    async def knowledge_search(request: Request) -> JSONResponse:
        if request.headers.get("authorization") != f"Bearer {token}":
            return refused(401, "unauthenticated", "not this run's agent token")
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return refused(422, "invalid_request", "knowledge.search takes a JSON object")
        query, namespace = body.get("query"), body.get("namespace")
        if not isinstance(query, str) or not query.strip() or not isinstance(namespace, str):
            return refused(422, "invalid_request", "knowledge.search takes a query and a namespace")
        try:
            results = await search(namespace, query)
        except KeyError:
            return refused(404, "not_found", f"no namespace {namespace!r}")
        return JSONResponse({"results": results})

    return Starlette(routes=[Route("/v1/knowledge.search", knowledge_search, methods=["POST"])])


@contextlib.asynccontextmanager
async def serving(app: Any) -> AsyncIterator[str]:
    """`app` served on a free local port on this process's loop, so its searches share the
    process's clients: its base URL."""
    import uvicorn

    sock = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(
        uvicorn.Config(app, log_level="warning", access_log=False, log_config=None)
    )
    serve = asyncio.ensure_future(server.serve(sockets=[sock]))
    try:
        while not server.started:
            if serve.done():
                serve.result()
                raise RuntimeError("the agents' search tool stopped before it listened")
            await asyncio.sleep(0.05)
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        await asyncio.wait({serve}, timeout=10)
        serve.cancel()
        sock.close()


def shard_tool(
    entry: content_directory.Entry,
    readers: Mapping[str, Reader],
    names: Mapping[str, Callable[[str], str]],
) -> Callable[[str, str], Awaitable[list[dict[str, Any]]]]:
    """The shard path's search of set namespace `beir-<set>`: the distractor namespace read
    by the set's reader, a page of `AGENT_PAGE` at knowledge.search's lexical weight, each
    hit a set document by its source_uri and any other by its own address. KeyError for a
    namespace of no set."""

    async def search(namespace: str, query: str) -> list[dict[str, Any]]:
        name = namespace.removeprefix(beir.PREFIX)
        reader, named = readers[name], names[name]
        a = await content_search.search(
            load.ORG,
            [entry.namespace],
            query,
            reader.principals,
            limit=AGENT_PAGE,
            lexical_weight=rig.LEXICAL_WEIGHT,
        )
        return [
            {
                "namespace": namespace,
                "source_uri": named(h.source_uri),
                "title": h.title,
                "content": h.text,
                "score": h.score,
            }
            for h in a.hits
        ]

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
    its reader in the distractor namespace once drawn."""

    s: BeirSet
    docs: list[corpus.Document]
    uris: list[str]
    vectors: dict[str, list[float]]
    own: content_directory.Entry | None = None
    reader: Reader | None = None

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
        share = await share_read(client, entry, p.reader, own[name], sum(own.values()))
        if abs(share - DISTRACTOR_SHARE) > corpus.SHARE_TOLERANCE * DISTRACTOR_SHARE:
            raise SystemExit(f"{name}: its reader reads {share:.4f} of the others' rows")
        print(f"{name}: {p.reader.groups:,} groups, {share:.4f} of the others' rows", flush=True)


async def run_h1(args: argparse.Namespace) -> dict[str, Any]:
    """Rung H1's answers section, on the services its run kept (`--results`), under the
    run's Postgres: each set inside the distractor namespace, by the self-hosted model, and
    through the agents' tasks, with the agents' model dollars in the results' spend."""
    sets = [read_set(name, report, args.data_dir) for name, report in args.set]
    for s in sets:
        if len(s.queries) < ANSWER_QUERIES:
            raise SystemExit(f"{s.name} has {len(s.queries)} test queries, not {ANSWER_QUERIES}")
        if s.instrument["embedding_model"] != settings.embedding_model:
            raise SystemExit(f"{s.name} was embedded with another model than this process's")
    services = suites.kept(json.loads(Path(args.results).read_text()))
    assert services is not None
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
        results: dict[str, Any] = {"answers": h1_section(args, entry, sets)}
        section = results["answers"]
        with hosted.uncut() if args.uncut else contextlib.nullcontext():
            for name, p in placed.items():
                section[DISTRACTOR][name] = await distractor_row(name, p, entry)
                save(results)
            for name, p in placed.items():
                if p.own is not None:
                    row = await self_hosted_row(name, p, p.own, args.training_wait)
                    section.setdefault(SELF_HOSTED, {})[name] = row
                    save(results)
            await h1_agents(args, entry, placed, results, save)
        return section
    finally:
        store.close()
        await aclose()
        await ch.disconnect_content_shard_clients()
        await cell.disconnect()
        await pg.close_pool()


async def distractor_row(name: str, p: H1Set, entry: content_directory.Entry) -> dict[str, Any]:
    """Set `name`'s row inside the distractor namespace: each query searched by the set's
    reader and compared with today's, the reader's grant, and the distractors' reach."""
    assert p.reader is not None
    caller = p.reader.principals
    found = await scored(
        p.s, load.ORG, [entry.namespace], caller, p.vectors, hit_name(name, p.uris)
    )
    ndcg = found.pop("ndcg")
    search = await content_directory.search_client(entry.shard_ids()[0])
    return {
        **compared(ndcg, p.s.today),
        **found,
        "groups": p.reader.groups,
        "share": p.reader.share,
        "per_query": ndcg,
        "reach": await reach(search, entry, p.reader, p.s, p.vectors, p.keys),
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
                "page": AGENT_PAGE,
                "max_seconds": args.agent_seconds,
                "max_calls": args.agent_calls,
            },
        },
        DISTRACTOR: {},
    }


async def h1_agents(
    args: argparse.Namespace,
    entry: content_directory.Entry,
    placed: Mapping[str, H1Set],
    results: dict[str, Any],
    save: Callable[[dict[str, Any]], None],
) -> None:
    """The agents' tasks, the shard path's tool served on this process, today's on
    `--today-url`; the model dollars in the results' spend, saved as they arrive."""
    entry_spend = {
        "what": "rung H1's answers: the agents' model calls",
        "hours": 0.0,
        "dollars": 0.0,
    }
    results["spend"] = [entry_spend]

    def spent(usd: float) -> None:
        entry_spend["dollars"] += usd
        save(results)

    readers = {name: p.reader for name, p in placed.items() if p.reader is not None}
    names = {name: hit_name(name, p.uris) for name, p in placed.items()}
    token = secrets.token_urlsafe(24)
    tasks = agent_tasks([p.s for p in placed.values()], args.agent_tasks, args.seed)
    qrels = {name: p.s.qrels for name, p in placed.items()}
    with hosted.overridden("knowledge_content_fusion_depth", fused_rows(AGENT_PAGE)):
        async with serving(tool_app(shard_tool(entry, readers, names), token)) as url:
            paths = {
                "shard": Served(url, token),
                "today": Served(args.today_url.rstrip("/"), os.environ[AGENT_TOKEN]),
            }
            try:
                results["answers"][AGENTS] = await agents(tasks, qrels, paths, args, spent)
            except Unpriced as e:
                raise SystemExit(str(e)) from e
            finally:
                save(results)
    print(f"agents: {results['answers'][AGENTS]['detail']}", flush=True)


async def run(args: argparse.Namespace) -> dict[str, Any]:
    """The answers section of every `--set`, on the ClickHouse and Postgres the settings
    name: the cell that holds today's namespaces, and a content directory that holds the
    ladder's orgs alone. With `--rung H1`, rung H1's three ways on its kept services."""
    twice = [name for name, n in Counter(name for name, _ in args.set).items() if n > 1]
    if twice:
        raise SystemExit(f"--set names each set once: {', '.join(twice)}")
    if args.rung == "H1":
        why = h1_refusal(args)
        if why is not None:
            raise SystemExit(why)
    if not pg.enabled():
        raise SystemExit("content shards need the Postgres authority: set LOOM_PG_DSN")
    if args.rung == "H1":
        return await run_h1(args)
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
        help="tasks drawn from the sets' test queries, each run on both paths",
    )
    h1.add_argument("--agent-concurrency", type=int, default=4, help="tasks run at once")
    h1.add_argument("--agent-seconds", type=float, default=300.0, help="an agent run's budget")
    h1.add_argument("--agent-calls", type=int, default=8, help="an agent run's search calls")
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

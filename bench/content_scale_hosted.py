"""The hosted rungs' runs (`bench/content_scale.py run --rung H1` or `H2`): the corpus
loaded through the ladder's loader (`content_scale_load`) onto a ClickHouse Cloud warehouse
of the ladder's own, an inserting service and a search service, under a Postgres of its
own, then the rung's legs on the shard search path. Main still serves documents from its
own paths: no caller's namespace is on the shards.

H1 places every namespace on one shard. H2 places each namespace on a shard of its own, so
the first namespace's slice reaches a full shard's 10^9 rows and a whole-org search reaches
every shard. A namespace's documents past a full shard's rows are left out before they are
embedded: the first namespace, dealt 3 documents in 10, would reach about 2.6 full shards.
For its victim case H2 also places neighbour orgs of the ladder's own on the same shards,
each holding the first `--neighbour-documents` documents the load writes. The cap counts the
ladder's own rows, so the slice still reaches a full shard, and the neighbours' copies sit
beside them: at the default, the eight neighbours' copies of the first namespace add about
2% of a full shard to its shard.

The corpus is real text (`--texts`, a JSONL file of `{"text": ..., "path": ...}` documents),
chunked as a write chunks it and embedded by the content embedder the settings name, the
self-hosted one; or, at H1 alone and on the growth leg alone, the generator at the spec the
rig calibrated (`--rig`), as load whether its check passed or not, for its slope and its
bytes a row against the real corpus's: H2 runs on real vectors. Its first `--queries`
documents are held out as the queries: each one's first chunk, its vector and its first
words. The documents are dealt over the ladder's namespaces as at rung L
(`load.namespace_of`), one in 2,000 of them namespace-wide; the last namespace deals the
others into groups in proportion to its size (`corpus.proportional_layout`), the one before
it into as many groups by each document's directory (`corpus.directory_layout`): its path's
parent for a real text, its topic for the generator's. The rest deal them into the corpus's
fixed count.

The load writes `--in-flight` batches at once, each batch's namespaces at once, and draws
and embeds the next batches while those write (`load_corpus`). At H1 it runs over
`--loaders` processes (`load_over_processes`): each namespace takes enough writer buckets
that none holds more than a loader's share, the corpus is dealt into a file for each
namespace and bucket (the generator's by index), and each loader writes its buckets as
`load_corpus` writes, embedding its own batches, each namespace's as text stored in it, so
the org's content embedding route carries them. A growth or sweep mark is a barrier: each
loader with documents of the first namespace stops at its share of the mark, and the mark
runs once they all have. Each bucket's record of its documents sent and written lets
`--resume` continue a run that stopped.

The legs (`--leg`, every one of the rung's by default):
- growth: as the load passes each checkpoint (the first namespace's rows at 10^5 to 10^8 at
  H1, 10^6 to 10^9 at H2), and once more when the whole corpus is in, the load's writes
  drain, the slice is trained on the rows it holds (`trained_at_rows`), as the rig's lists
  are trained at each size, and the IVF path's records over its own lists are recorded
  (`content_scale_slices`), at every readable row, with the active parts of the slice's
  partition beside them, and each content table's live rows of the slice with their
  compressed bytes. The load runs with `content_exhaustive_rows` at 0, so a slice below the
  exhaustive threshold has lists to measure. The records are the run's points, saved as
  each is measured, which `content_scale.py growth` fits with the rig's.
- filtered: on the first namespace (groups at a fixed count), the last (in proportion) and
  the one before it (by directory), each trained on its rows once the load is in, at each
  share of `gates.FILTERED_SHARES`, readers granted groups beside the namespace-wide
  documents until their rows are within 5% of f, as many draws as the share needs (rung L's
  count at the narrowest, from the model file); each draw's readable share as the server
  counts it, and the rows its IVF records scan for recall 0.95. A share that no grant of
  whole groups reaches is recorded as such and the leg goes on. Each share's draws are saved
  as they are measured, and how far the directory deal follows topic is recorded beside them
  (`directory_deal`).
- latency, at H1: whole-org searches at each thread count of `gates.HOSTED_THREADS`; each
  keyed round's GETs and times with the shards' caches dropped and warm, read from every
  replica's query log by the tables each statement reads, the postings ranges from searches
  of one and three terms that lose their vector leg; a replica's GET rate over rounds of
  cold searches at the I/O pool's width (`cold_gets`); each class fully cold, as a replica
  just started finds it; a burst of searches while the search service's replicas are
  counted; and the hedges that landed on the replica already running their statement. The
  passes whose statements are timed run with every class's budget raised and send no hedge
  (`uncut`, `unhedged`), so no statement is cut, duplicated or cancelled; a statement that
  failed is left out of the times and counted, and so is a search whose answer lost a part.
  The burst runs as the server does, from no answer or stage times: its p99 is judged
  beside the answers its deadline cut or a failure left partial, and the hedges are read
  from it. The leg's searches run on a search client of their own with no slot gate
  (`ungated`), so this process stands in for the fleet's.
- org, at H2: at each checkpoint, each class searched warm and fully cold, at the
  exhaustive threshold the settings give and as the server runs it: each search's time,
  whether it came back complete, the shards in its scope and its candidate statements' CPU
  over the shards that answered, beside the org's chunks then.
- latency, at H2: searches arriving at `--peak-rate` a second for `--peak-seconds`, each
  class drawn by a mix of `gates.MIXES`, a one- or five-namespace search over namespaces
  drawn uniformly from those the reader reads whole, and its query at random from every
  held-out one: each class's p50 and p99 and its answers that came back incomplete, the
  rate offered and the rate answered, how late the arrivals left this process's loop, the
  searches that failed, the search service's replicas and its busiest replica's CPU a
  second. Then the victim case: the ladder's own org's classes, one search at a time, each
  query drawn the same way, beside K neighbour orgs, each in a process of its own keeping
  `--neighbour-concurrency` whole-org searches running over a share of the held-out
  queries of its own (`share`), for K = 0 and each of `gates.NEIGHBOUR_COUNTS`.
- exhaustive, at H1: as the load passes each of the first namespace's sizes around
  `content_exhaustive_rows` and each of `DECADES` (`sweep_rows`), its slice is trained on
  the rows it holds and searched in the one-namespace class through each path, every code
  row read and its lists as the server plans them: warm after a pass that warms it, uncut,
  unhedged and with no query term, so each candidate statement is the code scan alone. Each
  path's candidate statements' mean CPU and p50 and p99 come from every replica's query log,
  and its recall@10 is counted as the recall check counts it, against each query's exact top
  10 on the shard (`exact_top`). The setting in force is recorded beside the sweep, which
  the gate holds to the largest size its rule picks.
- cost, at H2, after all legs but lexical: each class searched one search at a time as the
  server runs it, deadlines included, its namespaces drawn as the latency leg draws them, by
  a reader of `gates.COST_SHARE` of each namespace read whole. An uncut, unhedged pass by
  that reader and by the latency legs' reader, which rescores and pages rows the first never
  reads, fills the caches; then warm searches by both fill each shard's answer times with
  warm answers alone, so the warm passes hedge as a warm server does (`warmed`). Every class
  is then searched warm by each reader, and last by the first with the shards' caches
  dropped, each search hedging and setting its cut-offs on the warm times as a cold search
  among a warm server's many warm ones does, so a cold search's GETs include its hedge's
  (`warm_times`). Each search's statements give its CPU by what it did, its GETs and the
  bytes they returned, from every replica's query log (`spent`); beside them the search
  service's vCPU read before the load (`Run.floor_vcpu`), the writer service's CPU over the
  load from every replica's metric log, and the codes' bytes a chunk of the first namespace.
  Each of `gates.COST_COMPONENTS` is priced a PB-month at the reference mix from those, at
  the model's `cost_rates` (`priced`).
- visibility, statements and erasure, at H1, after the others, each writing the section its
  gate reads; before the visibility or erasure leg the embedding queue the load filled is
  emptied, as the load lands its vectors itself (`settle_queue`). Their own documents go
  to the `INGEST` namespace in a group no reader is granted. Visibility: with the drain in
  a process of its own, documents written a synchronous write each, their chunks queued,
  each timed from its write's answer until a read of the search service finds a code row
  of each chunk, and its write's batch timed; then a write to a bucket whose holder was
  killed (`visibility_leg`). Statements: rung L's counter over every replica of the
  shard's services and the cell (`statement_leg`). Erasure: the shard's masking
  watermarks moved to the leg's start, one directory document in `ENDED_EVERY` ended,
  half deleted and half superseded, then the masking and compaction passes, the hourly
  masking run and the daily posting step timed apart (`erasure_leg`).
- lexical, at H2, last, on the first namespace's full shard: the lexical leg's recall and
  cost with the query's pairs and without, and the labelled check the pairs were adopted
  on (`content_scale_lexical`).
A search's reader, the cost leg's reference reader aside, is granted groups 0 to N - 1, N
the fixed layout's group count or `gates.NARROWEST` of a granted namespace's groups,
whichever is larger: every group of a fixed namespace and a narrow slice of the proportional
and directory ones (`Run.caller`).

The results are saved after the load, each checkpoint and each leg, so a run that fails
keeps what it measured. On the way out, whether the run ended or failed, it logs its spend,
the hours it ran at `--hourly-usd`, and stops and deletes the services it names
(`--service`) through the ClickHouse Cloud API, with the key in `LOOM_LADDER_CLOUD_KEY_ID`
and `LOOM_LADDER_CLOUD_KEY_SECRET`. With `--keep-services` it keeps them, so the rung's
suites that act on them run there, and `content_scale.py drop` later stops and deletes
them and logs the hours they were kept (`drop_kept`). It refuses to start without what
those need (`refusal`). A resumed H1 run keeps what the run it resumes measured, and adds
the hours that run kept its services to the spend.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import ctypes
import functools
import hashlib
import heapq
import itertools
import json
import math
import multiprocessing
import os
import posixpath
import queue
import re
import secrets
import sys
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta
from multiprocessing.sharedctypes import Synchronized
from pathlib import Path
from typing import Any, Protocol
from unittest import mock

import httpx
import numpy as np

from bench import beir_knowledge as beir
from bench import content_scale_corpus as corpus
from bench import content_scale_fit as fits
from bench import content_scale_gates as gates
from bench import content_scale_load as load
from bench import content_scale_rig as rig
from bench import content_scale_slices as slices
from bench.content_scale_run import (
    INGEST,
    SCOPES,
    STATEMENT_CALLS,
    ChainTimed,
    Told,
    masking_pass,
    rig_generator,
    statement_counts,
    timed_chain,
    timing,
)
from server.core import ch, ch_params, content_directory, pg
from server.embedding import content as content_embedding
from server.erasure.app import content_compaction, content_masking
from server.erasure.store import content_passes
from server.erasure.store.census import CONTENT_MASKS
from server.knowledge.app import (
    content_bm25,
    content_search,
    embed_drain,
    vector_leg,
    vector_training,
    window_settings,
    writer_client,
    writer_listener,
)
from server.knowledge.app import content_writer as cw
from server.knowledge.domain import chunking, vector_lists
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.access_groups import AccessScope, Group
from server.knowledge.domain.content_postings import POSTING_TABLES
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.content_search import HEDGE_AT, AnswerTimes
from server.knowledge.domain.vector_lists import Candidate, Key, Rescored
from server.knowledge.store import vector_codes
from server.llm import embedding_route
from server.settings import settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS

# The growth slice's rows. The first namespace holds 3 documents in 10, so H1's are the
# corpus at about 3.3 x 10^5 to 3.3 x 10^8 chunks: three decades over which the generator's
# slope is compared with the self-hosted vectors', up to a 10^8-row slice. H2's reach a
# full shard's 10^9 rows. The load ends with one more point at the whole corpus; the slope
# check reads only the sizes both sources were measured at.
CHECKPOINTS = {"H1": (10**5, 10**6, 10**7, 10**8), "H2": (10**6, 10**7, 10**8, 10**9)}
SHARDS = {"H1": 1, "H2": len(load.NAMESPACES)}  # H2: a shard a namespace
FIXED, DIRECTORY, PROPORTIONAL = load.NAMESPACES[0], load.NAMESPACES[-2], load.NAMESPACES[-1]
FILTERED = {"fixed": FIXED, "proportional": PROPORTIONAL, "directory": DIRECTORY}
REPLICAS_POLL_S = 5.0
# The namespaces a reader reads through its grants alone, and those whose groups are at the
# fixed count, which it reads whole.
GRANTED = (DIRECTORY, PROPORTIONAL)
WHOLE_READ = tuple(ns for ns in load.NAMESPACES if ns not in GRANTED)
# How many of the directory namespace's groups have their documents counted by directory:
# the lowest-numbered to take a document. A group's number is a digest of its directory, so
# they are a uniform sample of the groups that hold documents in any file order, and a
# namespace of a few large directories is recorded too (`directory_deal`).
DEAL_SAMPLE = 4096
FAILED_PAUSE_S = 1.0  # a neighbour's wait after a failed search
NEIGHBOUR_POLL_S = 0.5  # how often the victim checks its neighbours have started
PROGRESS_S = 60.0
# `content_retrain_growth` while a slice is trained on its rows: one that grew by a row
# since its training is due, and one trained at the rows it holds is not.
AT_ITS_ROWS = 1 + 1e-9
# `content_writer_idle_release_seconds` while the corpus loads and its slices train: a
# checkpoint measured for hours leaves each writer holding the bucket its next training
# starts under.
HOLD_S = 30 * 24 * 3600
# A timed search's budget and its statements' bound: no stage or statement is cut.
UNCUT_S = 600.0
# Coverage reasons of an answer that lost no part: a page short after its refill rounds and
# a lexical read cut at a namespace's boundary. Every other partial entry is a part the
# deadline cut or a failure lost.
CAPPED = frozenset({content_search.PAGE_SHORT, "lexical_capped"})
CLOUD_API = "https://api.clickhouse.cloud/v1"
CLOUD_KEY = ("LOOM_LADDER_CLOUD_KEY_ID", "LOOM_LADDER_CLOUD_KEY_SECRET")
STOP_WAIT_S = 1800.0
DELETE_WAIT_S = 1800.0
STATE_POLL_S = 15.0


def refusal(args: argparse.Namespace) -> str | None:
    """Why a hosted run may not start, past its endpoints and its approval: the Postgres
    it runs under, the services it drops and the key it drops them with, the price its
    spend is logged at, its corpus, its legs, for the filtered leg the model file that
    gives rung L's draw count at the narrowest share, for H2's latency leg the model's 3x
    peak and a query for each neighbour, for the cost leg the model's rates, for the
    exhaustive leg a threshold to sweep around, and for the lexical leg a labelled set. It
    starts on services of its own: only H1's load resumes, on the services, deal and corpus
    of the run it resumes (`resume_refusal`), and a fresh H1 run deals into a folder no
    earlier one left."""
    other = [leg for leg in legs(args) if leg not in gates.LEGS[args.rung]]
    if other:
        return f"rung {args.rung} has no {', '.join(other)} leg"
    if args.rung == "H2" and args.corpus != "real":
        return "rung H2 runs on real vectors: --corpus real"
    if args.rung == "H2" and "latency" in legs(args) and (why := peak_refusal(args)):
        return why
    if "cost" in legs(args):
        rates = gates.Model.read(args.model).cost_rates
        if missing := [name for name in gates.COST_RATES if name not in rates]:
            return f"the cost leg prices at the model's rates: --model with {', '.join(missing)}"
    if "exhaustive" in legs(args) and not settings.content_exhaustive_rows:
        return "the exhaustive leg sweeps sizes around content_exhaustive_rows, which is 0"
    if "lexical" in legs(args) and (why := labelled_refusal(args)):
        return why
    if not pg.enabled():
        return "the content shards run under the Postgres authority: set LOOM_PG_DSN"
    if args.resume and args.rung != "H1":
        return f"rung {args.rung} starts on services of its own: it does not resume"
    if args.rung == "H1" and (why := deal_refusal(args)):
        return why
    if not (args.cloud_org and args.service):
        return "name the services it drops: --cloud-org and --service"
    if why := key_refusal():
        return why
    if not args.hourly_usd:
        return "its spend is logged at the services' price: --hourly-usd"
    if args.corpus == "real" and not args.texts:
        return "a real corpus is read from --texts"
    if args.corpus == "generator":
        if not args.rig:
            return "the generator runs at the spec the rig calibrated: --rig"
        try:
            rig_generator(args.rig)
        except ValueError as e:
            return str(e)
        # No gate reads which corpus a section came from: a generator's filtered or
        # latency cells would be merged with the real corpus's.
        if set(legs(args)) != {"growth"}:
            return "the generator is load: at H1 it runs the growth leg alone (--leg growth)"
    if "filtered" in legs(args) and gates.Model.read(args.model).narrowest_draws is None:
        return "the filtered leg draws rung L's count at f = 0.001 from the model file: --model"
    # Last, as it reads the whole corpus. The load deals the directory namespace for every
    # leg, by each document's path: a line it cannot read refuses the run here rather than
    # stopping its load partway.
    if args.corpus == "real":
        try:
            for _ in texts(Path(args.texts)):
                pass
        except (OSError, ValueError) as e:
            return str(e)
    # A resumed run's corpus is checked by its digest, one more pass over a real one.
    return resume_refusal(args) if args.resume else None


def deal_refusal(args: argparse.Namespace) -> str | None:
    """Why H1's load over processes may not start: no loader, a resumed run with no deal
    to resume from, or a fresh one whose folder holds an earlier run's."""
    if args.loaders < 1:
        return "the load runs in one loader process or more: --loaders"
    folder = deal_folder(args)
    if args.resume and not folder.is_dir():
        return f"the load resumes from its deal in {folder}: --deal-dir"
    if not args.resume and folder.exists() and (folder.is_file() or any(folder.iterdir())):
        return f"{folder} holds an earlier run's deal: --resume it or name another --deal-dir"
    return None


def peak_refusal(args: argparse.Namespace) -> str | None:
    """Why H2's latency leg may not start: no rate, a rate below the model's 3x peak, which
    its gate line holds it to, or fewer queries than neighbours to share them."""
    line, neighbours = gates.Model.read(args.model).peak_rate, max(gates.NEIGHBOUR_COUNTS)
    if line is None:
        return "rung H2's latency leg runs at the model's 3x peak: --model with peak_rate"
    if not args.peak_rate or args.peak_rate < line:
        return f"rung H2's latency leg runs at the model's 3x peak: --peak-rate {line:g}"
    if args.queries < neighbours:
        return f"each neighbour searches a share of the queries: --queries {neighbours} or more"
    return None


def labelled_refusal(args: argparse.Namespace) -> str | None:
    """Why H2's lexical leg may not start: no labelled set, a directory that holds no BEIR
    set's corpus, questions and test judgements, or no question to draw from it."""
    if not args.labelled:
        return "rung H2's lexical leg writes a labelled set into its slice: --labelled"
    missing = [name for name in beir.KEPT if not (Path(args.labelled) / name).is_file()]
    if missing:
        return f"{args.labelled} holds no labelled set: it lacks {', '.join(missing)}"
    if args.labelled_questions < 1:
        return "rung H2's lexical leg draws at least one question: --labelled-questions"
    return None


def key_refusal() -> str | None:
    if not all(os.environ.get(name) for name in CLOUD_KEY):
        return f"the services are dropped with a key: set {' and '.join(CLOUD_KEY)}"
    return None


def legs(args: argparse.Namespace) -> tuple[str, ...]:
    return tuple(args.leg or gates.LEGS[args.rung])


# --- the corpus ---------------------------------------------------------------------------
Wanted = Callable[[int], bool]  # whether the load still wants the document of an index


@dataclass(frozen=True)
class Batch:
    """A batch of the corpus: each document's index and chunks, `documents`, which gives
    the documents with their vectors, embedded only when it is awaited, and `landed`,
    called once its writes are done."""

    chunks: list[tuple[int, list[str]]]
    documents: Callable[[], Awaitable[list[corpus.Document]]]
    landed: Callable[[], None] = lambda: None

    def rows(self, namespace: str) -> int:
        """The chunks of the batch's documents that `namespace` holds."""
        return sum(len(c) for i, c in self.chunks if load.namespace_of(i) == namespace)


@dataclass(frozen=True)
class Source:
    """The run's documents, a batch at a time, and its held-out queries: `name` is the
    vector source its points are fitted under, and `spec` the generator's, recorded with
    each growth point so `content_scale.py growth` ties the points to the rig that checked
    it. `batches` leaves out the documents the load no longer wants (`Wanted`), the real
    corpus's before it chunks or embeds them."""

    name: str
    queries: list[corpus.Query]
    batches: Callable[[Wanted], Iterator[Batch]]
    spec: corpus.Spec | None = None


async def _drawn(docs: list[corpus.Document]) -> list[corpus.Document]:
    return docs


def generator_source(spec: corpus.Spec, total: int, count: int, batch: int) -> Source:
    def batches(wanted: Wanted) -> Iterator[Batch]:
        for docs in corpus.batches(spec, total, batch):
            if kept := [d for d in docs if wanted(d.index)]:
                chunks = [(d.index, list(d.texts)) for d in kept]
                yield Batch(chunks, functools.partial(_drawn, kept))

    return Source(fits.GENERATOR, corpus.queries(spec, count), batches, spec)


def texts(path: Path) -> Iterator[tuple[int, str, str]]:
    """Each document of a JSONL file with its line's index and the directory of its path,
    blank lines and documents with no text left out. ValueError at a line that is not UTF-8
    or not a JSON object, or a document that names no path: the directory layout deals it
    by that directory."""
    with path.open("rb") as f:
        for i, line in enumerate(f):
            if not line.strip():
                continue
            try:
                # Strict, as json.loads lets bytes through that spell a surrogate; utf-8-sig
                # takes a byte order mark at the start of the file.
                row = json.loads(line.decode("utf-8-sig"))
            except UnicodeDecodeError as e:
                raise ValueError(f"{path}, line {i + 1}: not UTF-8") from e
            except ValueError as e:
                raise ValueError(f"{path}, line {i + 1}: not a JSON object") from e
            if not isinstance(row, dict):
                raise ValueError(f"{path}, line {i + 1}: not a JSON object")
            text = str(row.get("text") or "")
            if not text.strip():
                continue
            if not row.get("path"):
                raise ValueError(f"{path}, line {i + 1}: a document names its path")
            directory = posixpath.dirname(str(row["path"]))
            try:
                # A JSON escape can spell a lone surrogate, which the embedder's request and
                # the directory's digest cannot encode.
                text.encode()
                directory.encode()
            except UnicodeEncodeError as e:
                raise ValueError(f"{path}, line {i + 1}: a lone surrogate, not UTF-8") from e
            yield i, text, directory


def chunk_texts(text: str, counter: Any) -> list[str]:
    """`text`'s chunks as a write cuts them, under the embedder's count."""
    spec = window_settings.window_spec(text, chunking.TextShape(), counter)
    return [c.text for c in chunking.chunk_document(text, spec=spec) if c.text.strip()]


async def embedded(embedder: Any, inputs: Sequence[str], concurrency: int) -> np.ndarray:
    """`inputs`' unit vectors, embedded in `concurrency` calls at once."""
    step = max(1, math.ceil(len(inputs) / concurrency))
    parts = [list(inputs[i : i + step]) for i in range(0, len(inputs), step)]
    found = await asyncio.gather(*(embedder.embed_many(p) for p in parts))
    return corpus.unit(np.asarray([v for part in found for v in part], dtype=np.float32))


async def real_source(
    path: Path, model: str, total: int, count: int, batch: int, concurrency: int
) -> Source:
    """The real corpus of `path`: its first `count` documents of distinct first words held
    out as the queries, then `total` documents chunked a batch at a time, those the load
    wants alone, each batch's chunks embedded in `concurrency` calls at once when its
    documents are awaited."""
    embedder = content_embedding.content_embedder(model)
    lines = texts(path)
    queries: list[corpus.Query] = []
    seen: set[str] = set()
    for i, text, _ in lines:
        first = next(iter(chunk_texts(text, embedder)), "")
        words = " ".join(first.split()[: corpus.QUERY_WORDS])
        if not words or words in seen:
            continue
        seen.add(words)
        [vector] = await embedded(embedder, [first], 1)
        queries.append(corpus.Query(i, -1, vector, words))
        if len(queries) == count:
            break
    if len(queries) < count:
        raise SystemExit(f"{path} holds {len(queries)} documents to hold out, {count} needed")

    def batches(wanted: Wanted) -> Iterator[Batch]:
        left = total
        while left:
            read = _take(lines, min(batch, left))
            if not read:
                raise SystemExit(f"{path} ran out with {left:,} documents to load")
            left -= len(read)
            if kept := [line for line in read if wanted(line[0])]:
                yield text_batch(embedder, kept, concurrency, load.ORG)

    return Source(fits.SELF_HOSTED, queries, batches)


def text_batch(
    embedder: Any, lines: Sequence[tuple[int, str, str | None]], concurrency: int, org: str
) -> Batch:
    """Real documents, each an index, a text and a directory, chunked as a write chunks
    them, as a batch of `org`'s."""
    taken = [(i, chunk_texts(t, embedder), d) for i, t, d in lines]
    chunks = [(i, c) for i, c, _ in taken]
    return Batch(chunks, functools.partial(text_documents, embedder, taken, concurrency, org))


async def text_documents(
    embedder: Any, taken: Sequence[tuple[int, list[str], str | None]], concurrency: int, org: str
) -> list[corpus.Document]:
    """`taken`'s documents, each an index with its chunks and directory, in its order, their
    chunks embedded in `concurrency` calls at once, a namespace at a time as text stored in
    `org`'s namespace (`embedding_route.storing`), so the org's content route carries them
    as it carries a product write's."""
    by: dict[str, list[tuple[int, list[str], str | None]]] = defaultdict(list)
    for t in taken:
        by[load.namespace_of(t[0])].append(t)
    docs: dict[int, corpus.Document] = {}
    for ns, part in by.items():
        with embedding_route.storing(org, ns):
            vectors = await embedded(embedder, [c for _, cs, _ in part for c in cs], concurrency)
        at = 0
        for i, chunks, directory in part:
            found = vectors[at : at + len(chunks)]
            docs[i] = corpus.Document(i, -1, found, tuple(chunks), directory=directory)
            at += len(chunks)
    return [docs[i] for i, _, _ in taken]


def _take[T](lines: Iterator[T], n: int) -> list[T]:
    return [line for _, line in zip(range(n), lines, strict=False)]


# --- the run ------------------------------------------------------------------------------
Points = list[tuple[fits.Point, dict[str, Any]]]


@dataclass
class Run:
    """A run on its stack: what it measured so far (`results`, `points`) and how each is
    saved (`save`, `keep`)."""

    args: argparse.Namespace
    entries: Mapping[str, content_directory.Entry]
    layouts: Mapping[str, corpus.Layout]
    source: Source
    model: gates.Model = field(default_factory=gates.Model)
    results: dict[str, Any] = field(default_factory=dict)
    save: Callable[[dict[str, Any]], None] = lambda _: None
    keep: Callable[[Points], None] = lambda _: None
    # Rung H2's neighbour orgs' namespaces, by org.
    neighbours: Mapping[str, Mapping[str, content_directory.Entry]] = field(default_factory=dict)
    # The threshold the settings give, read before a growth or exhaustive load sets it to
    # 0: the org leg's searches run at it and the exhaustive leg sweeps around it.
    exhaustive_rows: int = field(kw_only=True)
    # Each namespace's chunk rows by access group, and its namespace-wide documents' rows,
    # as loaded; and its rows that landed.
    group_rows: dict[str, Counter[int]] = field(default_factory=lambda: defaultdict(Counter))
    wide_rows: Counter[str] = field(default_factory=Counter)
    # The directory namespace's documents by directory, in each of the `DEAL_SAMPLE`
    # lowest-numbered of its groups to take a document.
    directories: dict[int, Counter[str | None]] = field(
        default_factory=lambda: defaultdict(Counter)
    )
    # The sampled groups' numbers negated, a heap whose first entry is the largest group.
    sampled: list[int] = field(default_factory=list)
    rows: Counter[str] = field(default_factory=Counter)
    points: Points = field(default_factory=list)
    io_pool: int = 0  # the search service's `max_io_thread_pool_size`, for the latency leg
    # The search service's vCPU before the load, idle, for the cost leg: read after the
    # peaks, it would count the replicas they added (`service_vcpu`).
    floor_vcpu: float | None = None
    chunks: int = 0  # the ladder's own org's chunk rows loaded so far
    mirrored: Counter[str] = field(default_factory=Counter)  # each neighbour's documents
    copies: int = 0  # the neighbours' chunk rows
    org_points: list[dict[str, Any]] = field(default_factory=list)
    # When the load started and ended, Unix seconds: the cost leg reads the writer's CPU over
    # it.
    load_window: tuple[float, float] | None = None
    # The first namespace's first `STATEMENT_CALLS` documents the load wrote, of which the
    # statements leg gets those that landed; and the directory namespace's documents the
    # erasure leg ends, one in `ENDED_EVERY` by index, each with its directory.
    gets: list[int] = field(default_factory=list)
    ended: list[tuple[int, str | None]] = field(default_factory=list)

    def count(self, ns: str, d: int, directory: str | None, chunks: int) -> None:
        """Count document `d` of namespace `ns`, of `chunks` chunks, as the legs read the
        load: its rows (`count_chunks`) and the documents the statements and erasure legs
        read."""
        self.count_chunks(ns, d, directory, chunks)
        if ns == FIXED and len(self.gets) < STATEMENT_CALLS:
            self.gets.append(d)
        if ns == DIRECTORY and d // len(load.DEAL) % ENDED_EVERY == 0:
            self.ended.append((d, directory))

    def count_directory(self, g: int, directory: str | None) -> None:
        """Count a document of the directory namespace's group `g` by its directory, if `g`
        is among the `DEAL_SAMPLE` lowest-numbered groups to take one so far. A group turned
        away is above the sample's largest, which only falls, so it never comes in later and
        each group kept is counted from its first document."""
        if g not in self.directories:
            if len(self.sampled) < DEAL_SAMPLE:
                heapq.heappush(self.sampled, -g)
            elif g < -self.sampled[0]:
                del self.directories[-heapq.heappushpop(self.sampled, -g)]
            else:
                return
        self.directories[g][directory] += 1

    def count_rows(self, ns: str, docs: Sequence[corpus.Document]) -> None:
        """Count `docs`, written into `ns`, by the group its layout deals each into, the
        namespace-wide ones apart."""
        for d in docs:
            self.count_chunks(ns, d.index, d.directory, len(d.texts))

    def count_chunks(self, ns: str, d: int, directory: str | None, chunks: int) -> None:
        """Count document `d`'s `chunks` rows of `ns` in the group its layout deals it
        into, or namespace-wide, and a directory namespace's document by its directory."""
        g = self.layouts[ns].group_of(d, directory)
        if g is None:
            self.wide_rows[ns] += chunks
        else:
            self.group_rows[ns][g] += chunks
            if ns == DIRECTORY:
                self.count_directory(g, directory)

    @functools.cached_property
    def caller(self) -> frozenset[bytes]:
        """The latency, org, exhaustive and cost legs' reader: groups 0 to N - 1, N the fixed
        layout's group count or `gates.NARROWEST` of a granted namespace's groups, whichever
        is larger. That is every group of a fixed namespace and a narrow slice of the
        proportional and directory ones, beside their namespace-wide documents. In the
        proportional namespace the slice holds about that share of the rows; the directory
        namespace's groups differ in size, so there it holds what their directories do. All
        of a granted namespace's groups would be a principal a group, ten million at H2."""
        narrow = max(math.ceil(self.layouts[ns].groups * gates.NARROWEST) for ns in GRANTED)
        return load.reader(range(max(self.layouts[FIXED].groups, narrow)))

    @property
    def vectors(self) -> np.ndarray:
        return np.asarray([q.vector for q in self.source.queries], dtype=np.float32)

    @property
    def query_texts(self) -> list[str]:
        """The timed passes' queries, H1's latency leg's and the org leg's, and the lexical
        leg's recall's: the first `--latency-queries`."""
        return [q.text for q in self.source.queries[: self.args.latency_queries]]

    @property
    def texts(self) -> list[str]:
        """Every held-out query's text, which H2's peak and victim searches draw from."""
        return [q.text for q in self.source.queries]


def dealt(documents: int) -> Counter[str]:
    """Each namespace's documents of the corpus's first `documents`, as `load.namespace_of`
    deals them."""
    full, rest = divmod(documents, len(load.DEAL))
    out: Counter[str] = Counter()
    for j, i in enumerate(load.DEAL):
        out[load.NAMESPACES[i]] += full + (j < rest)
    return out


def layouts(documents: int) -> dict[str, corpus.Layout]:
    """Each namespace's groups: the corpus's fixed count, and in the last two namespaces one
    a `corpus.PER_GROUP` of its documents, dealt by index in the last and by directory in
    the one before it. The deal gives both a tenth of the documents, so they hold like
    corpora."""
    fixed = corpus.Layout(documents)
    by = {PROPORTIONAL: corpus.proportional_layout, DIRECTORY: corpus.directory_layout}
    return {ns: by[ns](n) if ns in by else fixed for ns, n in dealt(documents).items()}


@contextlib.contextmanager
def overridden(name: str, value: Any) -> Iterator[None]:
    """A live setting at `value` in this process, then back."""
    before = getattr(settings, name)
    setattr(settings, name, value)
    try:
        yield
    finally:
        setattr(settings, name, before)


def _spend(what: str, hours: float, hourly_usd: float) -> dict[str, Any]:
    return {"what": what, "hours": round(hours, 3), "dollars": round(hours * hourly_usd, 2)}


async def rung(
    args: argparse.Namespace,
    save: Callable[[dict[str, Any]], None],
    keep: Callable[[Points], None],
    *,
    earlier: Mapping[str, Any] | None = None,
    points: Sequence[tuple[fits.Point, dict[str, Any]]] = (),
) -> dict[str, Any]:
    """The hosted rung `args` names, on the services it names, under the Postgres this
    process's settings name; `save` takes the results and `keep` the points as each is
    measured. A resumed run of rung H1 starts from the results and points of the run it
    resumes (`earlier`, `points`), with the hours that run kept its services added to its
    spend. On the way out, whether it ended or failed, its spend is logged, the results
    are saved, and its services are dropped, or kept for the rung's suites."""
    started = time.monotonic()
    results: dict[str, Any] = {**(earlier or {}), "rung": args.rung}
    if kept := results.pop("kept", None):
        hours = (time.time() - kept["at"]) / 3600
        spent = _spend("services kept until the run resumed", hours, kept["hourly_usd"])
        results["spend"] = [*results.get("spend", []), spent]
    try:
        await _connected(args, results, save, keep, list(points))
    finally:
        hours = (time.monotonic() - started) / 3600
        spent = _spend(
            f"rung {args.rung}, {args.corpus} corpus, {', '.join(legs(args))}",
            hours,
            args.hourly_usd,
        )
        results["spend"] = [*results.get("spend", []), spent]
        print(f"spend: {spent['dollars']:,.2f} dollars over {hours:.2f} h", file=sys.stderr)
        if args.keep_services:
            # The suites on the kept services (`content_scale_suites`) reach the shard at its
            # endpoints and database.
            results["kept"] = {
                "cloud_org": args.cloud_org,
                "services": list(args.service),
                "hourly_usd": args.hourly_usd,
                "at": time.time(),
                "writer": args.writer,
                "search": args.search,
                "database": args.database,
            }
            print("services kept: drop them with `content_scale.py drop`", file=sys.stderr)
        save(results)  # before the drop, so a drop that raises leaves them saved
        if not args.keep_services:
            left = await drop_services(args.cloud_org, args.service)
            if left:
                print(
                    f"services NOT dropped, drop them by hand: {', '.join(left)}", file=sys.stderr
                )
    return results


async def _connected(
    args: argparse.Namespace,
    results: dict[str, Any],
    save: Callable[[dict[str, Any]], None],
    keep: Callable[[Points], None],
    points: Points,
) -> None:
    await pg.open_pool()
    cell = ch.get_client()
    try:
        await cell.connect()
        stack = load.Stack(args.writer, args.search, args.database, args.target_bytes)
        shards = await load.register(stack, SHARDS[args.rung], resume=args.resume)
        async with load.writing():
            await _on_stack(args, shards, results, save, keep, points=points)
    finally:
        await ch.disconnect_content_shard_clients()
        await cell.disconnect()
        await pg.close_pool()


async def placed(
    shards: Sequence[int], org: str | None = None
) -> dict[str, content_directory.Entry]:
    """The ladder's namespaces of its own org, or of `org`, placed: all on the one shard, or
    each on a shard of its own."""
    if len(shards) == 1:
        return await load.place(shards[0], org=org)
    out: dict[str, content_directory.Entry] = {}
    for ns, shard in zip(load.NAMESPACES, shards, strict=True):
        out.update(await load.place(shard, [ns], org))
    return out


async def _on_stack(
    args: argparse.Namespace,
    shards: Sequence[int],
    results: dict[str, Any],
    save: Callable[[dict[str, Any]], None],
    keep: Callable[[Points], None],
    *,
    points: Sequence[tuple[fits.Point, dict[str, Any]]] = (),
) -> None:
    total = total_documents(args)
    chosen = legs(args)
    entries = await placed(shards)
    neighbours = {}
    if args.rung == "H2" and "latency" in chosen:
        for k in range(1, max(gates.NEIGHBOUR_COUNTS) + 1):
            neighbours[load.neighbour(k)] = await placed(shards, load.neighbour(k))
    model = entries[FIXED].models[0]
    if args.corpus == "real":
        source = await real_source(
            Path(args.texts), model, total, args.queries, args.batch, args.embed_concurrency
        )
    else:
        spec, _ = rig_generator(args.rig)
        if spec.dims != load.width(entries[FIXED]):
            raise SystemExit(f"the rig's generator is {spec.dims} wide, the namespaces are not")
        source = generator_source(spec, total, args.queries, args.batch)
    results["corpus"] = source.name
    results["shards"] = len(shards)
    run = Run(
        args,
        entries,
        layouts(total),
        source,
        model=gates.Model.read(args.model),
        results=results,
        save=save,
        keep=keep,
        neighbours=neighbours,
        points=list(points),
        exhaustive_rows=settings.content_exhaustive_rows,
    )
    if args.rung == "H1" and "latency" in chosen:  # read before the load, which takes days
        run.io_pool = await io_pool_width((await _clients(run))[0])
    if "cost" in chosen:
        run.floor_vcpu = await service_vcpu((await _clients(run))[0])
    growth = "growth" in chosen
    # What each leg measures as the first namespace's rows pass each of its marks.
    marking: dict[int, list[Callable[[Run, int], Awaitable[None]]]] = defaultdict(list)
    for leg, point in (("growth", checkpoint), ("org", org_point)):
        if leg in chosen:
            for n in args.checkpoints or CHECKPOINTS[args.rung]:
                marking[n].append(point)
    if "exhaustive" in chosen:
        for n in sweep_rows(run.exhaustive_rows):
            marking[n].append(sweep_point)

    async def at_mark(n: int) -> None:
        for point in marking[n]:
            await point(run, n)

    # A slice below the settings' threshold trains too, so the growth leg has lists to
    # measure and the exhaustive leg lists to time beside its scan.
    trains = growth or "exhaustive" in chosen
    exhaustive = overridden("content_exhaustive_rows", 0) if trains else contextlib.nullcontext()
    with exhaustive, overridden("content_writer_idle_release_seconds", HOLD_S):
        started = time.time()
        if args.rung == "H1":
            results["loaded"] = await load_over_processes(run, total, sorted(marking), at_mark)
        else:
            results["loaded"] = await load_corpus(run, sorted(marking), at_mark)
        run.load_window = (started, time.time())
        # Every slice a later leg reads, trained on its rows while the load's writers hold
        # their buckets; then the whole corpus's point, unless the last checkpoint already
        # measured every row.
        read = {FIXED} if growth or "lexical" in chosen else set()
        if "filtered" in chosen:
            read |= set(FILTERED.values())
        if read:
            await trained_at_rows(run, sorted(read))
        if growth and (not run.points or run.points[-1][1]["loaded"] < run.rows[FIXED]):
            await growth_point(run, run.rows[FIXED])
    if neighbours:
        results["neighbours"] = dict(run.mirrored)
    save(results)
    rng = np.random.default_rng(args.seed)
    if "filtered" in chosen:
        await filtered(run, rng)
    if "latency" in chosen:
        results["latency"] = await (latency(run) if args.rung == "H1" else peak(run, rng))
    if "cost" in chosen:
        save(results)
        results["cost"] = await cost(run, rng)
    if {"visibility", "erasure"} & set(chosen):
        save(results)
        await settle_queue(run)
    if "visibility" in chosen:
        results["visibility"] = await visibility_leg(run)
        save(results)
    # Before the erasure leg: the versions it ends would add to a search's statements.
    if "statements" in chosen:
        results["statements"] = await statement_leg(run)
        save(results)
    if "erasure" in chosen:
        results["erasure_passes"] = await erasure_leg(run)
        save(results)
    # Last: it writes its labelled set into the first namespace.
    if "lexical" in chosen:
        from bench import content_scale_lexical  # it reads this module's run and helpers

        await content_scale_lexical.leg(run, rng)


def _by_namespace(docs: Sequence[corpus.Document]) -> dict[str, list[corpus.Document]]:
    by: dict[str, list[corpus.Document]] = defaultdict(list)
    for d in docs:
        by[load.namespace_of(d.index)].append(d)
    return by


async def load_corpus(
    run: Run, marks: Sequence[int], at_mark: Callable[[int], Awaitable[None]]
) -> dict[str, Any]:
    """The source's documents written, each into its namespace in its layout's group:
    `--in-flight` batches at once (`load.bounded`), each batch's namespaces at once, the
    next batch drawn and embedded while those write, and the first `--neighbour-documents`
    into each neighbour org's namespace of the same name. Once the batches sent take the
    first namespace's rows past each of `marks`, the writes in flight drain and `at_mark`
    runs with the mark, the load waiting. A mark the load never reaches is left out, and
    said so. Where each namespace has a shard of its own, a namespace takes no documents
    once the batches sent hold `gates.FULL_SHARD_ROWS` of its rows, and those left out are
    counted. The cap counts the ladder's own rows: the neighbours' copies of a namespace are
    on its shard beside them."""
    pending = sorted(marks)
    done, started = load.Loaded(), time.monotonic()
    shown = started
    # Each namespace's rows in the batches sent, from the rows the run holds already: a
    # loader process's of rung H1 resumes with its buckets' rows.
    sent: Counter[str] = Counter(run.rows)
    full = gates.FULL_SHARD_ROWS if SHARDS[run.args.rung] > 1 else math.inf
    left_out = copied = 0
    ended = False

    def wanted(d: int) -> bool:
        nonlocal left_out
        if sent[load.namespace_of(d)] < full:
            return True
        left_out += 1
        return False

    batches = run.source.batches(wanted)

    async def write(batch: Batch, copies: int) -> None:
        nonlocal shown
        docs = await batch.documents()
        by = _by_namespace(docs)
        found = await asyncio.gather(
            *(load.write_batch(run.entries[ns], d, run.layouts[ns]) for ns, d in by.items())
        )
        for (ns, written), got in zip(by.items(), found, strict=True):
            done.add(got)
            run.rows[ns] += got.chunks
            for d in written:
                run.count(ns, d.index, d.directory, len(d.texts))
        run.chunks = done.chunks
        await mirror(run, docs[:copies])
        batch.landed()
        done.seconds = time.monotonic() - started
        if time.monotonic() - shown > PROGRESS_S:
            shown = time.monotonic()
            print(f"loaded {done.documents:,} documents, {done.chunks:,} chunks", flush=True)

    def writes() -> Iterator[Awaitable[None]]:
        """The next batches' writes, up to the one that takes the first namespace's rows
        sent past the next mark, each copying its first documents to the neighbours until
        the batches sent hold `--neighbour-documents`."""
        nonlocal copied, ended
        for batch in batches:
            for ns in load.NAMESPACES:
                sent[ns] += batch.rows(ns)
            copies = min(len(batch.chunks), max(0, run.args.neighbour_documents - copied))
            copied += copies
            yield write(batch, copies)
            if pending and sent[FIXED] >= pending[0]:
                return
        ended = True

    while not ended:
        await load.bounded(writes(), run.args.in_flight)
        while pending and run.rows[FIXED] >= pending[0]:
            await at_mark(pending.pop(0))
    if pending:
        print(f"checkpoints not reached: {pending}", file=sys.stderr)
    return {**{k: v for k, v in vars(done).items() if k != "counts"}, "left_out": left_out}


async def mirror(run: Run, docs: Sequence[corpus.Document]) -> None:
    """`docs` written into each neighbour org, each into the namespace and group of its own
    org's copy."""
    for org, entries in run.neighbours.items():
        for ns, taken in _by_namespace(docs).items():
            got = await load.write_batch(entries[ns], taken, run.layouts[ns])
            run.mirrored[org] += got.documents
            run.copies += got.chunks


# --- the load over processes (H1) ---------------------------------------------------------
BucketKey = tuple[str, int]  # a namespace and one of its writer buckets
REPORT_POLL_S = 1.0  # how often the coordinator looks for a loader that exited
GO_POLL_S = 0.5  # how often a loader at a mark looks whether it may go on


def total_documents(args: argparse.Namespace) -> int:
    return args.documents or gates.RUNGS[args.rung].documents


def deal_folder(args: argparse.Namespace) -> Path:
    """Where a load over processes keeps its deal's files and its buckets' records."""
    return Path(args.deal_dir) if args.deal_dir else Path(args.out).with_suffix(".deal")


def texts_digest(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def deal_record(args: argparse.Namespace) -> dict[str, Any]:
    """What a resumed run shares with the run it resumes: its stack, its corpus, the real
    one by its file's digest and the generator by its spec, its documents, queries and
    seed."""
    if args.corpus == "real":
        source: dict[str, Any] = {"texts_sha256": texts_digest(Path(args.texts))}
    else:
        source = {"spec": asdict(rig_generator(args.rig)[0])}
    return {
        "corpus": args.corpus,
        **source,
        "documents": total_documents(args),
        "queries": args.queries,
        "seed": args.seed,
        "writer": args.writer,
        "search": args.search,
        "database": args.database,
    }


def resume_refusal(args: argparse.Namespace) -> str | None:
    """Why a run of rung H1 may not resume the one `--out` holds: it dealt no load, or one
    of another stack, corpus, documents, queries or seed (`deal_record`)."""
    out = Path(args.out)
    deal = (json.loads(out.read_text()) if out.exists() else {}).get("deal")
    if deal is None:
        return f"{args.out} holds no dealt load to resume"
    changed = [k for k, v in deal_record(args).items() if deal.get(k) != v]
    if changed:
        return f"{args.out} holds a load of another {', '.join(changed)}"
    return None


def bucket_counts(documents: int, loaders: int) -> dict[str, int]:
    """Each namespace's writer buckets for a load over `loaders` processes: enough that no
    bucket holds more than 1/`loaders` of the corpus's `documents`, up to the most a
    namespace on one shard takes."""
    most = content_directory.ONE_SHARD_BUCKETS
    return {
        ns: min(most, max(1, -(-n * loaders // documents))) for ns, n in dealt(documents).items()
    }


async def with_buckets(
    entries: Mapping[str, content_directory.Entry], counts: Mapping[str, int]
) -> dict[str, content_directory.Entry]:
    """`entries` with each namespace's writer-bucket count changed to its count in
    `counts` (`content_writer.change_buckets`), before anything is written to them."""
    out = dict(entries)
    for ns, entry in entries.items():
        if entry.writer_buckets != counts[ns]:
            out[ns] = await cw.change_buckets(entry.org, ns, counts[ns])
    return out


def deal_path(folder: Path, key: BucketKey) -> Path:
    return folder / f"{key[0]}-{key[1]}.jsonl"


def deal_texts(
    path: Path,
    after: int,
    total: int,
    entries: Mapping[str, content_directory.Entry],
    folder: Path,
) -> Counter[BucketKey]:
    """The `total` documents of the real corpus past line `after`, the last held out, each
    written in one pass to the file of its namespace and writer bucket in `folder`, as a
    JSON array of its index, text and directory: each bucket's documents in the corpus's
    order. SystemExit when the file runs out."""
    sizes: Counter[BucketKey] = Counter()
    with contextlib.ExitStack() as stack:
        files: dict[BucketKey, Any] = {}
        lines = (line for line in texts(path) if line[0] > after)
        for i, text, directory in itertools.islice(lines, total):
            ns = load.namespace_of(i)
            key = (ns, _bucket(entries[ns], i))
            if key not in files:
                files[key] = stack.enter_context(deal_path(folder, key).open("w", encoding="utf-8"))
            files[key].write(json.dumps([i, text, directory], ensure_ascii=False) + "\n")
            sizes[key] += 1
    if sizes.total() < total:
        raise SystemExit(f"{path} ran out with {total - sizes.total():,} documents to load")
    return sizes


def deal_indices(total: int, entries: Mapping[str, content_directory.Entry]) -> Counter[BucketKey]:
    """Each namespace and writer bucket's documents among the generator's first `total`."""
    sizes: Counter[BucketKey] = Counter()
    for d in range(total):
        ns = load.namespace_of(d)
        sizes[ns, _bucket(entries[ns], d)] += 1
    return sizes


def assigned(sizes: Mapping[BucketKey, int], loaders: int) -> list[tuple[BucketKey, ...]]:
    """The buckets dealt over at most `loaders` processes, the largest first, each to the
    process with the fewest documents so far: each process's buckets, in order."""
    held: list[tuple[int, int, list[BucketKey]]] = [
        (0, k, []) for k in range(min(loaders, len(sizes)))
    ]
    for key in sorted(sizes, key=lambda k: (-sizes[k], k)):
        n, k, keys = heapq.heappop(held)
        keys.append(key)
        heapq.heappush(held, (n + sizes[key], k, keys))
    return [tuple(sorted(keys)) for _, _, keys in sorted(held, key=lambda h: h[1])]


def shares(marks: Sequence[int], mine: int, fixed: int) -> tuple[int, ...]:
    """A loader's share of each mark of the first namespace's rows, as its `mine` of the
    namespace's `fixed` documents: rounded up, so the shares reach each mark together.
    None for a loader that holds none of them."""
    return tuple(-(-n * mine // fixed) for n in marks) if mine else ()


@dataclass
class Record:
    """A writer bucket's load: its first `written` documents landed, with `rows` chunks,
    and none past its first `sent` handed to a write."""

    written: int = 0
    rows: int = 0
    sent: int = 0


def record_path(folder: Path, key: BucketKey) -> Path:
    return folder / f"{key[0]}-{key[1]}.json"


def read_record(folder: Path, key: BucketKey) -> Record:
    path = record_path(folder, key)
    return Record(**json.loads(path.read_text())) if path.exists() else Record()


@dataclass
class _Sent:
    end: int  # the bucket's documents sent once this batch was
    rows: int
    landed: bool = False


class Progress:
    """A bucket's record as its batches are sent and land, saved at each change: `sent`
    moves as a batch is sent, and `written` and `rows` as it lands once every batch sent
    before it has too, so the record never counts a document a write may still hold."""

    def __init__(self, folder: Path, key: BucketKey) -> None:
        self.path = record_path(folder, key)
        self.record = read_record(folder, key)
        self.open: list[_Sent] = []

    def send(self, documents: int, rows: int) -> _Sent:
        self.record.sent += documents
        sent = _Sent(self.record.sent, rows)
        self.open.append(sent)
        self.save()
        return sent

    def land(self, sent: _Sent) -> None:
        sent.landed = True
        while self.open and self.open[0].landed:
            done = self.open.pop(0)
            self.record.written, self.record.rows = done.end, self.record.rows + done.rows
        self.save()

    def caught_up(self, rows: int) -> None:
        """The documents sent before this process took the bucket, written now."""
        self.record.written, self.record.rows = self.record.sent, self.record.rows + rows
        self.save()

    def save(self) -> None:
        part = self.path.with_name(self.path.name + ".part")
        part.write_text(json.dumps(asdict(self.record)))
        part.replace(self.path)


async def resumed(entry: content_directory.Entry, bucket: int, record: Record) -> None:
    """Refuse to resume bucket `bucket` of `entry`'s namespace when its documents with a
    live version are fewer than its record says landed, or more than it says were sent."""
    live = await load.live_heads(entry, bucket)
    if not record.written <= live <= record.sent:
        raise RuntimeError(
            f"bucket {bucket} of {entry.namespace} holds {live:,} live documents, its record"
            f" {record.written:,} written and {record.sent:,} sent: another run wrote it"
        )


@dataclass(frozen=True)
class Job:
    """What one loader process writes: its writer buckets and the corpus they are dealt
    from, its share of each mark (`shares`), and how it writes."""

    number: int
    buckets: tuple[BucketKey, ...]
    entries: dict[str, content_directory.Entry]
    total: int  # the corpus's documents, which give each namespace's layout
    folder: str  # the deal's files and the buckets' records
    shares: tuple[int, ...]
    batch: int
    in_flight: int
    training_wait: float
    spec: corpus.Spec | None = None  # the generator's; None for the real corpus's files
    model: str = ""  # the real corpus's content model
    concurrency: int = 1  # the real corpus's embedding calls at once a batch


def _bucket_documents(job: Job, key: BucketKey) -> Iterator[tuple[int, str, str | None]]:
    """Bucket `key`'s documents in the corpus's order, each an index, a text and a
    directory: its file's lines, or the indices of the generator's documents the deal gives
    it, drawn once they are batched."""
    ns, bucket = key
    if job.spec is not None:
        entry = job.entries[ns]
        for d in range(job.total):
            if load.namespace_of(d) == ns and _bucket(entry, d) == bucket:
                yield d, "", None
        return
    with deal_path(Path(job.folder), key).open(encoding="utf-8") as f:
        for line in f:
            i, text, directory = json.loads(line)
            yield i, text, directory


def _job_batch(job: Job, embedder: Any, lines: Sequence[tuple[int, str, str | None]]) -> Batch:
    if job.spec is None:
        return text_batch(embedder, lines, job.concurrency, job.entries[FIXED].org)
    docs = [corpus.document(job.spec, i) for i, _, _ in lines]
    return Batch([(d.index, list(d.texts)) for d in docs], functools.partial(_drawn, docs))


def _counted(
    job: Job, embedder: Any, lines: Iterable[tuple[int, str, str | None]]
) -> Iterator[tuple[int, str | None, int]]:
    """Each document's index, directory and chunks, with no vector drawn or embedded."""
    for i, text, directory in lines:
        if job.spec is None:
            yield i, directory, len(chunk_texts(text, embedder))
        else:
            doc = corpus.document(job.spec, i)
            yield i, doc.directory, len(doc.texts)


def _landed(sent: Sequence[tuple[Progress, _Sent]]) -> None:
    for progress, one in sent:
        progress.land(one)


def _job_batches(
    job: Job,
    embedder: Any,
    streams: Mapping[BucketKey, Iterator[tuple[int, str, str | None]]],
    progress: Mapping[BucketKey, Progress],
    wanted: Wanted,
) -> Iterator[Batch]:
    """The job's buckets' documents left to write, in the corpus's order, `--batch` at a
    time, each batch's recorded as sent as it is drawn and as written once it landed. At H1
    one shard holds every namespace, so the load wants every document (`wanted`)."""
    merged = heapq.merge(*(zip(s, itertools.repeat(key)) for key, s in streams.items()))
    while taken := _take(merged, job.batch):
        batch = _job_batch(job, embedder, [line for line, _ in taken])
        chunks = dict(batch.chunks)
        rows: dict[BucketKey, list[int]] = defaultdict(list)
        for (i, _, _), key in taken:
            rows[key].append(len(chunks[i]))
        sent = [(progress[key], progress[key].send(len(n), sum(n))) for key, n in rows.items()]
        yield replace(batch, landed=functools.partial(_landed, sent))


async def _let_trainer_go(entry: content_directory.Entry) -> None:
    """The bucket whose writer trains `entry`'s slice released, if this process holds it."""
    held = _trainer_bucket(entry)
    if held is not None:
        await cw.release(held)


async def load_buckets(job: Job, at_mark: Callable[[int, int], Awaitable[None]]) -> dict[str, Any]:
    """The job's buckets written, each from where its record says an earlier run stopped,
    as `load_corpus` writes them, and what the legs read of them (`Run.count`): a bucket's
    documents that landed before are counted, not written again; those sent and not known
    to have landed are written again, only what did not land (`load.write_again`); then the
    rest. At each of the job's shares, once its writes drained, the first namespace's
    trainer bucket is let go if this process holds it, for the coordinator's checkpoint,
    and `at_mark` runs with the mark's number and the namespace's rows."""
    folder = Path(job.folder)
    progress = {key: Progress(folder, key) for key in job.buckets}
    streams = {key: _bucket_documents(job, key) for key in job.buckets}
    embedder = None if job.spec else content_embedding.content_embedder(job.model)
    args = argparse.Namespace(rung="H1", in_flight=job.in_flight, neighbour_documents=0)
    name = fits.SELF_HOSTED if job.spec is None else fits.GENERATOR
    source = Source(name, [], functools.partial(_job_batches, job, embedder, streams, progress))
    run = Run(args, job.entries, layouts(job.total), source, exhaustive_rows=0)
    cpu, counted, again = time.process_time(), 0, load.Loaded()
    for key, stream in streams.items():
        ns, record = key[0], progress[key].record
        written = itertools.islice(stream, record.written)
        for d, directory, chunks in _counted(job, embedder, written):
            run.count(ns, d, directory, chunks)
            run.rows[ns] += chunks
            counted += 1
        rows = 0
        unknown = itertools.islice(stream, record.sent - record.written)
        for part in itertools.batched(unknown, job.batch):
            docs = await _job_batch(job, embedder, part).documents()
            got = await load.write_again(job.entries[ns], docs, run.layouts[ns])
            for doc in docs:
                run.count(ns, doc.index, doc.directory, len(doc.texts))
            run.rows[ns] += got.chunks
            rows += got.chunks
            again.add(got)
        progress[key].caught_up(rows)
    reached = itertools.count()

    async def at_share(_: int) -> None:
        if (FIXED, _trainer_number(job.entries[FIXED])) in job.buckets:
            await checks_ended([job.entries[FIXED]], job.training_wait)
            await _let_trainer_go(job.entries[FIXED])
        await at_mark(next(reached), run.rows[FIXED])

    fresh = await load_corpus(run, job.shares, at_share)
    # The checks its writers started, at the catalog's growth, end before it lets them go.
    await checks_ended(list(job.entries.values()), job.training_wait)
    return {
        "loaded": {
            "documents": counted + again.documents + fresh["documents"],
            "chunks": sum(run.rows.values()),
            "refused": again.refused + fresh["refused"],
            "vectors_dropped": again.vectors_dropped + fresh["vectors_dropped"],
            "written": again.documents + fresh["documents"],
            "cpu_s": time.process_time() - cpu,
        },
        "rows": dict(run.rows),
        "group_rows": {ns: dict(found) for ns, found in run.group_rows.items()},
        "wide_rows": dict(run.wide_rows),
        "directories": {g: dict(found) for g, found in run.directories.items()},
        "gets": run.gets,
        "ended": run.ended,
    }


def loader_process(
    job: Job, *, configured: Mapping[str, Any], reports: Any, go: Synchronized[int]
) -> None:
    """Loader `job` in a process of its own, under the settings of the process that
    started it (`configured`): each mark it reaches reported on `reports` with the first
    namespace's rows, then waiting until `go` has passed it, and once it is done what it
    loaded; or why it failed."""
    for name, value in configured.items():
        setattr(settings, name, value)
    try:
        found = asyncio.run(_loader(job, reports, go))
    except BaseException as e:
        reports.put(("failed", job.number, f"{type(e).__name__}: {e}"))
        raise
    reports.put(("done", job.number, found))


async def _loader(job: Job, reports: Any, go: Synchronized[int]) -> dict[str, Any]:
    async def at_mark(i: int, rows: int) -> None:
        reports.put(("mark", job.number, (i, rows)))
        while go.value <= i:  # noqa: ASYNC110 — a value shared with the coordinator's process
            await asyncio.sleep(GO_POLL_S)

    await pg.open_pool()
    cell = ch.get_client()
    try:
        await cell.connect()
        async with load.writing():
            return await load_buckets(job, at_mark)
    finally:
        await ch.disconnect_content_shard_clients()
        await cell.disconnect()
        await pg.close_pool()


Report = tuple[str, int, Any]  # its kind, the loader's number and what it says


async def barriers(
    run: Run,
    jobs: Sequence[Job],
    report: Callable[[Collection[int]], Awaitable[Report]],
    go: Synchronized[int],
    marks: Sequence[int],
    at_mark: Callable[[int], Awaitable[None]],
) -> list[dict[str, Any]]:
    """The loaders' reports (`report`, given the loaders done) until each is done: each
    mark once every loader with a share of it reported it or is done, with the first
    namespace's rows then, and `go` moved past it. A mark their rows do not reach is left
    out, and said so. What each loader loaded, in the jobs' order. RuntimeError for a loader
    that failed."""
    holders = {job.number for job in jobs if job.shares}
    at: dict[int, dict[int, int]] = defaultdict(dict)
    done: dict[int, dict[str, Any]] = {}
    missed = []

    async def take() -> None:
        kind, number, value = await report(done.keys())
        if kind == "failed":
            raise RuntimeError(f"loader {number} failed: {value}")
        if kind == "mark":
            at[value[0]][number] = value[1]
        else:
            done[number] = value

    for i, n in enumerate(marks):
        while not holders <= at[i].keys() | done.keys():
            await take()
        run.rows[FIXED] = sum(
            at[i][k] if k in at[i] else done[k]["rows"].get(FIXED, 0) for k in holders
        )
        if run.rows[FIXED] >= n:
            await at_mark(n)
            # The checkpoint took the trainer bucket: its loader takes it again.
            await _let_trainer_go(run.entries[FIXED])
        else:
            missed.append(n)
        go.value = i + 1
    while len(done) < len(jobs):
        await take()
    if missed:
        print(f"checkpoints not reached: {missed}", file=sys.stderr)
    return [done[job.number] for job in jobs]


async def _report(reports: Any, processes: Mapping[int, Any], done: Collection[int]) -> Report:
    """The loaders' next report. RuntimeError once one that is not done has exited and left
    nothing to read: it failed before it could say so, or was killed."""
    while True:
        exited = [n for n, p in processes.items() if n not in done and p.exitcode is not None]
        try:
            return await asyncio.to_thread(reports.get, True, REPORT_POLL_S)
        except queue.Empty:
            if exited:
                code = processes[exited[0]].exitcode
                raise RuntimeError(f"loader {exited[0]} exited with {code}") from None


async def loaders(
    run: Run,
    jobs: Sequence[Job],
    marks: Sequence[int],
    at_mark: Callable[[int], Awaitable[None]],
    target: Callable[..., None] = loader_process,
) -> list[dict[str, Any]]:
    """`jobs`, each in a process of its own (`target`) under this process's settings, with
    each mark run as `barriers` runs it: what each loaded. A loader left running when it
    fails is stopped."""
    ctx = multiprocessing.get_context("spawn")
    reports, go = ctx.Queue(), ctx.Value(ctypes.c_int, 0)
    configured = dict(settings)
    processes: dict[int, Any] = {}
    try:
        for job in jobs:
            processes[job.number] = ctx.Process(
                target=target,
                args=(job,),
                kwargs={"configured": configured, "reports": reports, "go": go},
                daemon=True,
            )
            processes[job.number].start()
        report = functools.partial(_report, reports, processes)
        found = await barriers(run, jobs, report, go, marks, at_mark)
        for process in processes.values():
            await asyncio.to_thread(process.join)
        return found
    finally:
        for process in processes.values():
            if process.is_alive():
                process.terminate()
                await asyncio.to_thread(process.join)


def tallied(run: Run, found: Sequence[Mapping[str, Any]], seconds: float) -> dict[str, Any]:
    """What the loaders loaded, in `run` as the legs read it and as the load's figures."""
    loaded: Counter[str] = Counter()
    run.rows = Counter()
    for f in found:
        loaded.update(f["loaded"])
        run.rows.update(f["rows"])
        run.wide_rows.update(f["wide_rows"])
        for ns, rows in f["group_rows"].items():
            run.group_rows[ns].update(rows)
        for g, directories in f["directories"].items():
            run.directories[g].update(directories)
        run.gets += f["gets"]
        run.ended += f["ended"]
    # Each loader kept the lowest-numbered groups it saw, so these are counted whole.
    for g in sorted(run.directories)[DEAL_SAMPLE:]:
        del run.directories[g]
    run.sampled = [-g for g in run.directories]
    heapq.heapify(run.sampled)
    run.gets = sorted(run.gets)[:STATEMENT_CALLS]
    run.ended.sort()
    run.chunks = loaded["chunks"]
    cpu_s, written = loaded.pop("cpu_s"), loaded.pop("written")
    return {
        **loaded,
        "seconds": seconds,
        "left_out": 0,
        "loaders": len(found),
        "cpu_s_a_document": round(cpu_s / written, 4) if written else None,
    }


async def load_over_processes(
    run: Run,
    total: int,
    marks: Sequence[int],
    at_mark: Callable[[int], Awaitable[None]],
) -> dict[str, Any]:
    """Rung H1's load, over `--loaders` processes. Each namespace first gets enough writer
    buckets that none holds more than a loader's share (`bucket_counts`); the corpus is
    dealt in one pass into a file for each namespace and bucket (`deal_texts`), or the
    generator's by index (`deal_indices`), and recorded in the results (`deal_record`);
    the buckets are dealt over the loaders (`assigned`), and each loader writes its own
    (`load_buckets`). A mark of the first namespace's rows is a barrier: each loader
    holding documents of it stops at its share, and `at_mark` runs once they all have
    (`barriers`). A resumed run keeps the deal it recorded, refuses a bucket whose live
    documents its record cannot account for (`resumed`), and leaves out the marks the
    records' rows passed. What the loaders loaded is in `run`, and the figures returned
    (`tallied`)."""
    args, folder = run.args, deal_folder(run.args)
    if args.resume:
        deal = run.results["deal"]
        changed = [ns for ns, e in run.entries.items() if e.writer_buckets != deal["buckets"][ns]]
        if changed:
            raise RuntimeError(f"{', '.join(changed)} changed writer buckets since the deal")
        sizes = {(ns, int(b)): n for ns, b, n in deal["sizes"]}
        for key in sizes:
            await resumed(run.entries[key[0]], key[1], read_record(folder, key))
    else:
        counts = bucket_counts(total, args.loaders)
        run.entries = await with_buckets(run.entries, counts)
        folder.mkdir(parents=True, exist_ok=True)
        if run.source.spec is None:
            after = run.source.queries[-1].index if run.source.queries else -1
            sizes = await asyncio.to_thread(
                deal_texts, Path(args.texts), after, total, run.entries, folder
            )
        else:
            sizes = await asyncio.to_thread(deal_indices, total, run.entries)
        run.results["deal"] = {
            **await asyncio.to_thread(deal_record, args),
            "buckets": counts,
            "sizes": [[ns, b, n] for (ns, b), n in sorted(sizes.items())],
        }
        run.save(run.results)
    start = sum(read_record(folder, key).rows for key in sizes if key[0] == FIXED)
    if passed := [n for n in marks if n <= start]:
        print(f"checkpoints passed before the resume: {passed}", file=sys.stderr)
    marks = [n for n in marks if n > start]
    fixed = sum(n for (ns, _), n in sizes.items() if ns == FIXED)
    model = run.entries[FIXED].models[0]
    jobs = [
        Job(
            number,
            keys,
            dict(run.entries),
            total,
            str(folder),
            shares(marks, sum(sizes[k] for k in keys if k[0] == FIXED), fixed),
            args.batch,
            args.in_flight,
            args.training_wait,
            spec=run.source.spec,
            model=model,
            concurrency=args.embed_concurrency,
        )
        for number, keys in enumerate(assigned(sizes, args.loaders))
    ]
    started = time.monotonic()
    found = await loaders(run, jobs, marks, at_mark)
    return tallied(run, found, time.monotonic() - started)


async def _clients(
    run: Run, ns: str = FIXED
) -> tuple[ch.ContentShardClient, ch.ContentShardClient]:
    """The search and writer clients of the shard that holds `ns`."""
    shard = run.entries[ns].shard_ids()[0]
    return (
        await content_directory.search_client(shard),
        await content_directory.writer_client(shard),
    )


async def _lists(run: Run, ns: str) -> tuple[content_directory.Entry, slices.Lists]:
    """A namespace's slice, its training settled, and its lists."""
    entry = run.entries[ns]
    search, writer = await _clients(run, ns)
    model = entry.models[0]
    generation = await slices.settled(
        writer, entry.org_id, entry.ns_id, model, run.args.training_wait
    )
    return entry, await slices.lists_of(search, entry.org_id, entry.ns_id, model, generation)


async def trained_at_rows(run: Run, namespaces: Sequence[str]) -> None:
    """Train the slices of `namespaces` on the rows they hold, as the rig trains its lists
    at each size, and wait for their training to settle. The bucket whose writer trains a
    slice is taken when this process does not hold it, as after a load over processes.
    RuntimeError when a check ran past `--training-wait`."""
    orgs = (run.entries, *run.neighbours.values())
    # Let the checks the load left, in the neighbour orgs too, run at the catalog's growth
    # first, so only the named slices train at their rows.
    await checks_ended([e for entries in orgs for e in entries.values()], run.args.training_wait)
    with overridden("content_retrain_growth", AT_ITS_ROWS):
        for ns in namespaces:
            _, writer = await _clients(run, ns)
            b = await _trainer(run.entries[ns])
            b.training_checked = float("-inf")
            cw._check_training(b, writer)
        for ns in namespaces:
            entry = run.entries[ns]
            _, writer = await _clients(run, ns)
            await slices.settled(
                writer, entry.org_id, entry.ns_id, entry.models[0], run.args.training_wait
            )


async def checks_ended(entries: Sequence[content_directory.Entry], wait_s: float) -> None:
    """Wait for the training checks this process's writers left waiting or running on the
    slices of `entries`. RuntimeError when some are still running after `wait_s`."""
    held = [_trainer_bucket(entry) for entry in entries]
    pending = {b.training for b in held if b is not None and b.training is not None}
    if pending:
        _, left = await asyncio.wait(pending, timeout=wait_s)
        if left:
            raise RuntimeError(f"{len(left)} training checks did not end in {wait_s:.0f} s")


def _trainer_number(entry: content_directory.Entry) -> int:
    """The bucket whose writer trains `entry`'s slice."""
    return vector_training.lowest_bucket(entry, entry.shard_ids()[0])


def _trainer_bucket(entry: content_directory.Entry) -> cw.Bucket | None:
    """The bucket whose writer trains `entry`'s slice, None when this process does not
    hold it."""
    return cw.held_bucket(entry.org, entry.namespace, _trainer_number(entry))


async def _trainer(entry: content_directory.Entry) -> cw.Bucket:
    """The bucket whose writer trains `entry`'s slice, taken when this process does not
    hold it."""
    held = _trainer_bucket(entry)
    return held if held is not None else await load.holding(entry, _trainer_number(entry))


async def checkpoint(run: Run, n: int) -> None:
    """The growth point of size `n`, its slice trained on the rows it holds."""
    await trained_at_rows(run, [FIXED])
    await growth_point(run, n)


async def growth_point(run: Run, n: int) -> None:
    """The first namespace's IVF records at every readable row, as the point of size `n`,
    with the active parts of its partition beside them, and each content table's live rows
    of the slice with their compressed bytes; the points and the results saved."""
    entry, lists = await _lists(run, FIXED)
    search, _ = await _clients(run)
    ranked = await slices.top_rows(search, entry, lists, run.vectors, rig.TOP)
    records = slices.records(lists, slices.orders(lists, run.vectors), ranked, None)
    if records is None:
        raise RuntimeError(f"the checkpoint at {n:,} rows ranked too few rows")
    meta = {
        "rung": run.args.rung,
        "rows": lists.total,
        "loaded": run.rows[FIXED],
        "lists": len(lists.centres.lists),
        "trained_rows": lists.generation.rows,
        "parts": await slices.parts(search, entry.ns_id),
        "tables": await slices.table_bytes(search, entry.org_id, entry.ns_id),
    }
    if run.source.spec is not None:
        meta["spec"] = asdict(run.source.spec)
    run.points.append((fits.Point(run.source.name, float(n), records), meta))
    run.keep(run.points)
    run.results["checkpoints"] = [m for _, m in run.points]
    run.save(run.results)
    print(f"checkpoint {n:,}: {meta}", flush=True)


def reader_scope(entry: content_directory.Entry, groups: Sequence[int]) -> AccessScope:
    return AccessScope(load.reader(groups), ordinary=frozenset({entry.ns_id}))


def directory_deal(run: Run) -> dict[str, float]:
    """How far the directory namespace's groups follow topic, over the `DEAL_SAMPLE`
    lowest-numbered of them to take a document: its documents a directory, its directories a
    group, and the share of a group's documents its largest directory holds. A group of one
    directory follows topic as far as the directory does; one of many single-document
    directories is near the index deal's."""
    groups = [found for found in run.directories.values() if found]
    documents = sum(sum(found.values()) for found in groups)
    if not documents:
        return {}
    directories = sum(len(found) for found in groups)
    return {
        "groups": len(groups),
        "documents_a_directory": documents / directories,
        "directories_a_group": directories / len(groups),
        "largest_directory_share": sum(max(found.values()) for found in groups) / documents,
    }


async def filtered(run: Run, rng: np.random.Generator) -> None:
    """Each layout's draws at each filtered share, in the results and saved as each share's
    are measured, beside the directory deal: the share the server reads for the draw, and
    the rows its records scan for recall 0.95, None where it never reaches it or, said by
    `past_ranking`, where its top 10 lies past the rows ranked. A share no grant of the
    layout's whole groups reaches is recorded with `granted` false, and the leg goes on."""
    run.results["directory_deal"] = directory_deal(run)
    rows: list[dict[str, Any]] = []
    run.results["filtered_rows"] = rows
    target = fits.rows_for_recall(gates.RECALL)
    for layout, ns in FILTERED.items():
        entry, lists = await _lists(run, ns)
        search, _ = await _clients(run, ns)
        model = entry.models[0]
        depth = slices.depth_for(gates.NARROWEST)
        ranked = await slices.top_rows(search, entry, lists, run.vectors, depth)
        orders = slices.orders(lists, run.vectors)
        for share in gates.FILTERED_SHARES:
            draws, granted = [], True
            for _ in range(gates.filtered_draws(share, run.model) or 0):
                grant = corpus.grant(run.group_rows[ns], share, rng, held=run.wide_rows[ns])
                if grant is None:
                    granted = False
                    break
                scope = reader_scope(entry, grant)
                stats = await vector_codes.slice_stats(
                    search, entry.org_id, {entry.ns_id: model}, scope
                )
                groups = await slices.readable_groups(search, entry.org_id, entry.ns_id, scope)
                found = slices.records(lists, orders, ranked, groups)
                scanned = None if found is None else target(found)
                draws.append(
                    {
                        "groups": len(grant),
                        "share_read": stats[entry.ns_id].share,
                        "rows": scanned if scanned is not None and math.isfinite(scanned) else None,
                        "past_ranking": found is None,
                    }
                )
            rows.append({"layout": layout, "share": share, "draws": draws, "granted": granted})
            run.save(run.results)
            got = [d["rows"] for d in draws] if granted else "no grant reaches f"
            print(f"filtered {layout} f={share:g}: {got}", flush=True)


# --- latency ------------------------------------------------------------------------------
def _cluster(table: str) -> str:
    return f"clusterAllReplicas('{settings.ch_cluster}', {table})"


# The statements of a pass of searches, each tagged `<pass>:<search>`, from every replica.
_STATEMENTS = (
    "SELECT toUInt32(extract(log_comment, {{pattern:String}})) AS search, "
    "hostName() AS host, tables, query_duration_ms AS ms, "
    "ProfileEvents['DiskS3GetObject'] AS gets, "
    "toUnixTimestamp64Micro(query_start_time_microseconds) AS start_us, "
    "(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds']) / 1e6 "
    "AS cpu_s, type = 'ExceptionWhileProcessing' AS failed, read_rows AS rows FROM {log} "
    "WHERE event_date >= yesterday() AND type IN ('QueryFinish', 'ExceptionWhileProcessing') "
    "AND is_initial_query AND position(log_comment, {{prefix:String}}) > 0"
)
# The threads a replica reads its object store with, which a burst of cold searches fills.
_IO_POOL = (
    "SELECT toUInt64(value) AS width FROM system.server_settings "
    "WHERE name = 'max_io_thread_pool_size'"
)


def tag_of(pass_id: str, search: int) -> str:
    return f"content-ladder:{pass_id}:{search}"


async def _pass_rows(
    client: ch.ContentShardClient, pass_id: str, sql: str
) -> dict[int, list[dict[str, Any]]]:
    """The rows of `sql`, a read of the query log by a pass's tags, in pass `pass_id`, by
    search, from every replica, read once the pass is done."""
    await client.execute(f"SYSTEM FLUSH LOGS ON CLUSTER '{settings.ch_cluster}'")
    prefix = tag_of(pass_id, 0)[:-1]
    params = {"prefix": prefix, "pattern": f"{prefix}([0-9]+)"}
    out: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in await client.query_all(sql.format(log=_cluster("system.query_log")), params):
        out[int(r["search"])].append(r)
    return out


async def statements(
    client: ch.ContentShardClient, pass_id: str
) -> dict[int, list[load.Statement]]:
    """Each search's statements in pass `pass_id`, by search, from every replica's query
    log, read once the pass is done."""
    rows = await _pass_rows(client, pass_id, _STATEMENTS)
    return {search: [load.statement_of(r) for r in found] for search, found in rows.items()}


async def io_pool_width(client: ch.ContentShardClient) -> int:
    """`max_io_thread_pool_size` as the search service reads it."""
    [row] = await client.query_all(_IO_POOL)
    return int(row["width"])


async def drop_caches(run: Run, cache: load.Cache) -> None:
    """`cache`'s drops on every replica of both services."""
    for client in await _clients(run):
        for statement in load.drops(cache):
            await client.execute(f"{statement} ON CLUSTER '{settings.ch_cluster}'")
    if cache is load.Cache.COLD:
        load.forget_process_caches()


def partial_of(answer: content_search.ContentAnswer) -> str | None:
    """Why `answer` lost a part: the reason of its first partial coverage entry but a cap
    (`CAPPED`), such as `deadline` or `input_unavailable`; None when it is whole."""
    return next(
        (
            c.reason or c.state
            for c in answer.coverage
            if c.state == "partial" and c.reason not in CAPPED
        ),
        None,
    )


@dataclass(frozen=True)
class Answered:
    """A search's wall time in ms, why its answer lost a part (`partial_of`), the shards in
    its scope and those that answered."""

    ms: float
    partial: str | None
    shards: int
    answered: int

    @property
    def complete(self) -> bool:
        """Every shard in scope answered and no part was lost."""
        return self.partial is None and self.answered == self.shards


async def search_once(
    org: str,
    namespaces: Sequence[str],
    text: str,
    caller: frozenset[bytes],
    *,
    whole_org: bool,
    tag: str,
) -> Answered:
    """One complete search of `namespaces` of `org` (all of them with `whole_org`) under
    `tag`, read by `caller`."""
    started = time.monotonic()
    with ch.query_tag(tag):
        answer = await content_search.search(
            org,
            list(namespaces),
            text,
            caller,
            limit=rig.TOP,
            lexical_weight=rig.LEXICAL_WEIGHT,
            whole_org=whole_org,
        )
    ms = (time.monotonic() - started) * 1000
    return Answered(ms, partial_of(answer), answer.shards, answer.answered)


async def searched(run: Run, cls: str, text: str, tag: str) -> Answered:
    """One search of class `cls` of the ladder's own org under `tag`, read by `run.caller`."""
    return await search_once(
        load.ORG, SCOPES[cls], text, run.caller, whole_org=cls == "org", tag=tag
    )


@contextlib.contextmanager
def unhedged() -> Iterator[None]:
    """No statement of this process's searches hedged: a pass whose statements are timed
    would count a hedge's duplicate and the loser it cancels."""
    with mock.patch.object(content_search, "_percentile", lambda *_: None):
        yield


@contextlib.contextmanager
def warm_times() -> Iterator[None]:
    """This process's answer and stage times kept as they stand: each search of the block
    hedges and sets its cut-offs on them and adds none of its own, as a cold search among a
    warm server's many warm ones does."""
    with mock.patch.object(AnswerTimes, "add", lambda *_: None):
        yield


@contextlib.contextmanager
def uncut() -> Iterator[None]:
    """Every search class's budget, and its statements' bound, at `UNCUT_S`: a timed pass's
    statements run to their end, where the class's deadline would cut them, at or below
    its warm target, and the read class's bound would end them at 30 s."""
    shapes = (content_search.ONE, content_search.SOME, content_search.ORG)
    raised = {shape: int(UNCUT_S * 1000) for shape in shapes}
    with mock.patch.dict(OP_SHAPE_BUDGETS_P99_MS[content_search.OP], raised):
        with ch.statement_timeout(UNCUT_S):
            yield


@contextlib.asynccontextmanager
async def ungated(run: Run) -> AsyncIterator[None]:
    """The searches of this block on a search client of their own with no slot gate and no
    connection limit (`ch_pool_maxsize` at 0 while the block runs): a round sends all its
    searches at once, as the fleet's processes would, where the server's client holds a
    statement past its `ch_pool_maxsize` slots back. The client is the shard's that holds
    every namespace, as at rung H1."""
    found = await content_directory.get_shard(run.entries[FIXED].shard_ids()[0])
    warehouse = await content_directory.get_warehouse(found.warehouse)
    with overridden("ch_pool_maxsize", 0):
        client = ch.ContentShardClient(*content_directory.search_route(found, warehouse))
        await client.connect_once()

        async def search_client(shard: int) -> ch.ContentShardClient:
            return client

        try:
            with mock.patch.object(content_directory, "search_client", search_client):
                yield
        finally:
            await client.disconnect()


@dataclass(frozen=True)
class Timed:
    """A search of a timed pass: its answer and the statements it sent."""

    answer: Answered
    statements: list[load.Statement]


async def timed(run: Run, cls: str, texts: Sequence[str], cache: load.Cache) -> list[Timed]:
    """Each of `texts` searched once in `cache`'s state, with its statements."""
    pass_id = uuid.uuid4().hex
    found = []
    for i, text in enumerate(texts):
        await drop_caches(run, cache)
        found.append(await searched(run, cls, text, tag_of(pass_id, i)))
    search, _ = await _clients(run)
    by = await statements(search, pass_id)
    return [Timed(a, by.get(i, [])) for i, a in enumerate(found)]


def of_round(found: Sequence[Timed], name: str) -> list[load.Statement]:
    """The statements of round `name` the searches of `found` sent (`load.of_round`)."""
    return load.of_round((s for t in found for s in t.statements), name)


def hedges(found: Sequence[Sequence[load.Statement]]) -> dict[str, int]:
    """Of each search's statements, those of a round that started while another of the
    same round still ran, the hedges, and how many ran on that statement's replica."""
    sent = same = 0
    for search in found:
        by: dict[str | None, list[load.Statement]] = defaultdict(list)
        for s in search:
            by[s.round].append(s)
        for runs in by.values():
            runs.sort(key=lambda s: s.start_us)
            for i, s in enumerate(runs):
                first = next((r for r in runs[:i] if r.end_us > s.start_us), None)
                if first is not None:
                    sent += 1
                    same += first.host == s.host
    return {"sent": sent, "same_replica": same}


def busiest_rate(found: Mapping[int, Sequence[load.Statement]], seconds: float) -> float | None:
    """The GETs a second of the replica that ran the most over `seconds`."""
    by_host: Counter[str] = Counter()
    for s in (s for f in found.values() for s in f):
        by_host[s.host] += s.gets
    return max(by_host.values()) / seconds if by_host and seconds > 0 else None


async def latency(run: Run) -> dict[str, Any]:
    """Rung H1's latency leg (the module docstring), on the first `--latency-queries`
    queries."""
    texts = run.query_texts
    async with ungated(run):
        with load.generator_embeds(run.source.queries):
            with unhedged(), uncut():
                out, found = await statement_times(run, texts)
                out["gets_a_second"], partial = await cold_gets(run, texts)
                out["io_pool_width"] = run.io_pool
                cold_start = {
                    cls: await timed(run, cls, texts, load.Cache.COLD) for cls in gates.CLASSES
                }
            # The burst starts with no answer or stage times, as a process just started,
            # so the uncut passes' times set none of its hedges or cut-offs.
            content_search.reset()
            out["burst"], during = await burst(run, texts)
    out["cold_start"] = {
        "p99_ms": {c: load.quantile([t.answer.ms for t in f], 0.99) for c, f in cold_start.items()}
    }
    found += [t for f in cold_start.values() for t in f]
    out["partial_answers"] = partial + sum(t.answer.partial is not None for t in found)
    out["failed_statements"] = sum(s.failed for t in found for s in t.statements)
    out["hedges"] = hedges(during)
    return out


async def statement_times(run: Run, texts: Sequence[str]) -> tuple[dict[str, Any], list[Timed]]:
    """After a pass that leaves the caches warm: the candidate statement's p50 at each
    thread count, each keyed round's statements cold and warm, the head check's p50 and the
    candidate statement's p99 over the shards; and every search it timed."""
    out: dict[str, Any] = {"threads": {}}
    ran: list[Timed] = []

    async def timed_pass(cls: str, found: Sequence[str], cache: load.Cache) -> list[Timed]:
        answers = await timed(run, cls, found, cache)
        ran.extend(answers)
        return answers

    await timed_pass("org", texts, load.Cache.WARM)
    for threads in gates.HOSTED_THREADS:
        with overridden("content_candidate_threads", threads):
            found = await timed_pass("org", texts, load.Cache.WARM)
        out["threads"][str(threads)] = load.quantile(
            [s.ms for s in of_round(found, "candidates")], 0.5
        )
    cold = await timed_pass("one", texts, load.Cache.COLD_DATA)
    warm = await timed_pass("one", texts, load.Cache.WARM)
    rounds = [load.summary(n, of_round(cold, n), of_round(warm, n)) for n in ("vectors", "heads")]
    for terms, label in ((1, "postings, 1 term"), (3, "postings, 3 terms")):
        # A text no query holds loses its vector leg, so the candidate statement reads the
        # postings ranges alone.
        lexical = [" ".join(t.split()[:terms]) for t in texts if len(t.split()) > terms]
        cold_l = await timed_pass("one", lexical, load.Cache.COLD_DATA)
        warm_l = await timed_pass("one", lexical, load.Cache.WARM)
        rounds.append(
            load.summary(label, of_round(cold_l, "candidates"), of_round(warm_l, "candidates"))
        )
    out["rounds"] = rounds
    out["head_check_ms"] = load.quantile([s.ms for s in of_round(warm, "heads")], 0.5)
    out["spread_p99_ms"] = load.quantile([s.ms for s in of_round(warm, "candidates")], 0.99)
    return out, ran


async def cold_gets(run: Run, texts: Sequence[str]) -> tuple[float | None, int]:
    """A replica's object-store GETs a second over cold searches at the I/O pool's width
    (`Run.io_pool`): rounds of that many whole-org searches at once, the shards' caches
    dropped before each, for `--burst-seconds`; the busiest replica's GETs over the rounds'
    own time, the drops left out; and the searches whose answer lost a part."""
    search, _ = await _clients(run)
    width = run.io_pool
    pass_id = uuid.uuid4().hex
    deadline = time.monotonic() + run.args.burst_seconds
    seconds, sent, partial = 0.0, 0, 0
    while time.monotonic() < deadline:
        await drop_caches(run, load.Cache.COLD_DATA)
        started = time.monotonic()
        answers = await asyncio.gather(
            *(
                searched(run, "org", texts[(sent + i) % len(texts)], tag_of(pass_id, sent + i))
                for i in range(width)
            )
        )
        seconds += time.monotonic() - started
        sent += width
        partial += sum(a.partial is not None for a in answers)
    return busiest_rate(await statements(search, pass_id), seconds), partial


async def replicas(client: ch.ContentShardClient) -> int:
    [row] = await client.query_all(f"SELECT count() AS n FROM {_cluster('system.one')}")
    return int(row["n"])


async def burst(
    run: Run, texts: Sequence[str]
) -> tuple[dict[str, Any], list[list[load.Statement]]]:
    """`--burst-concurrency` searches at once for `--burst-seconds`, every class in turn,
    after the shards' caches are dropped, with the search service's replicas counted: each
    class's p99, searches and answers that lost a part, how long added replicas took to
    serve, and each search's statements."""
    search, _ = await _clients(run)
    await drop_caches(run, load.Cache.COLD_DATA)
    pass_id = uuid.uuid4().hex
    start_count, started = await replicas(search), time.monotonic()
    deadline = started + run.args.burst_seconds
    done: list[tuple[str, Answered]] = []
    added: float | None = None

    async def searcher(first: int) -> None:
        n = first
        while time.monotonic() < deadline:
            cls = gates.CLASSES[n % len(gates.CLASSES)]
            got = await searched(run, cls, texts[n % len(texts)], tag_of(pass_id, n))
            done.append((cls, got))
            n += run.args.burst_concurrency

    async def counter() -> None:
        nonlocal added
        while time.monotonic() < deadline and added is None:
            if await replicas(search) > start_count:
                added = time.monotonic() - started
            await asyncio.sleep(REPLICAS_POLL_S)

    await asyncio.gather(counter(), *(searcher(i) for i in range(run.args.burst_concurrency)))
    found = await statements(search, pass_id)
    section: dict[str, Any] = {"p99_ms": {}, "searches": {}, "partial": {}, "to_serve_s": added}
    for c in gates.CLASSES:
        answers = [a for k, a in done if k == c]
        section["p99_ms"][c] = load.quantile([a.ms for a in answers], 0.99)
        section["searches"][c] = len(answers)
        section["partial"][c] = sum(a.partial is not None for a in answers)
    return section, list(found.values())


# --- the exhaustive threshold (H1) --------------------------------------------------------
# The sweep's sizes, `content_exhaustive_rows` times each, and the decades beside them, so a
# setting far off still leaves a measured size that fits and a larger one that does not:
# the gate's rule takes the largest that fits once a larger one was measured.
SWEEP = (0.25, 0.5, 1.0, 2.0, 4.0)
DECADES = (10**5, 10**7)
# `content_exhaustive_rows` while the sweep times the exhaustive path: a slice the load took
# past its mark is read whole too.
EVERY_ROW = 2**62


def sweep_rows(setting: int) -> list[int]:
    """The first namespace's rows at which the exhaustive leg times both paths, smallest
    first."""
    return sorted({round(setting * f) for f in SWEEP} | set(DECADES))


@contextlib.contextmanager
def vector_alone() -> Iterator[None]:
    """This block's searches with no query term: each shard is sent its vector leg alone, so
    a candidate statement's time and CPU are its code scan's."""
    with mock.patch.object(content_bm25, "query_terms", lambda text: []):
        yield


@dataclass
class Watched:
    """What a search did, counted around the server's functions: its rescoring rounds and
    the candidates they rescored (`vector_leg.rescore_round`), and the query ids of the
    hedges it sent, each the statement `content_search.hedged` sends on a new connection
    (`_fresh_client`)."""

    rounds: int = 0
    rescored: list[Rescored] = field(default_factory=list)
    hedges: set[str] = field(default_factory=set)


@contextlib.contextmanager
def watching(found: Watched) -> Iterator[None]:
    """The search this block runs, counted into `found`."""
    rescore_round = vector_leg.rescore_round
    fresh_client, query_id = content_search._fresh_client, content_search._query_id
    # `hedged` takes the hedge's query id right after its new connection, with no await
    # between them.
    hedging = False

    async def rescored(batch: Sequence[Candidate], send: vector_leg.Send) -> list[Rescored]:
        found.rounds += 1
        got = await rescore_round(batch, send)
        found.rescored.extend(got)
        return got

    async def fresh(shard: int) -> ch.ContentShardClient:
        nonlocal hedging
        client = await fresh_client(shard)
        hedging = True
        return client

    def next_id() -> str:
        nonlocal hedging
        taken = query_id()
        if hedging:
            found.hedges.add(taken)
            hedging = False
        return taken

    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(vector_leg, "rescore_round", rescored))
        stack.enter_context(mock.patch.object(content_search, "_fresh_client", fresh))
        stack.enter_context(mock.patch.object(content_search, "_query_id", next_id))
        yield


async def exact_top(
    client: ch.ContentShardClient,
    entry: content_directory.Entry,
    vector: np.ndarray,
    caller: frozenset[bytes],
) -> list[tuple[Key, float]]:
    """The slice's exact top 10 for `vector` as `caller` reads it, ranked as the recall
    check ranks it (`vector_codes.truth_sql`, over `content_recall_truth_rows` rows) and
    bounded by `slices.SCAN_S`: none where fewer than 10 of those rows are readable and the
    slice may hold more, a query the recall check leaves out."""
    depth, rows = vector_lists.RESCORE_DEPTH, settings.content_recall_truth_rows
    scope = AccessScope(caller, ordinary=frozenset({entry.ns_id}))
    sql, params = vector_codes.truth_sql(
        entry.org_id, entry.ns_id, entry.models[0], vector, scope, rows=rows, depth=depth
    )
    with ch.statement_timeout(slices.SCAN_S):
        found, ranked = await vector_codes.truth(
            client, sql, params, ns_id=entry.ns_id, threads=slices.TRUTH_THREADS
        )
    return [] if len(found) < depth and ranked >= rows else found


@dataclass(frozen=True)
class Swept:
    """A search of the sweep: the statements it sent and the candidates it rescored."""

    statements: list[load.Statement]
    rescored: list[Rescored]


async def swept(run: Run, texts: Sequence[str]) -> list[Swept]:
    """Each of `texts` searched once in the one-namespace class, warm after a pass that
    warms it, uncut, unhedged and with its vector leg alone: its statements and the
    candidates it rescored."""
    warm, pass_id = uuid.uuid4().hex, uuid.uuid4().hex
    watched = []
    with load.generator_embeds(run.source.queries), vector_alone(), unhedged(), uncut():
        for i, text in enumerate(texts):
            await searched(run, "one", text, tag_of(warm, i))
        for i, text in enumerate(texts):
            found = Watched()
            with watching(found):
                await searched(run, "one", text, tag_of(pass_id, i))
            watched.append(found)
    search, _ = await _clients(run)
    by = await statements(search, pass_id)
    return [Swept(by.get(i, []), w.rescored) for i, w in enumerate(watched)]


def sweep_figures(
    found: Sequence[Swept], truth: Sequence[Sequence[tuple[Key, float]]]
) -> dict[str, float]:
    """A path's figures: the mean CPU-seconds and the p50 and p99 of its candidate
    statements that ran to their end, and its recall@10 as the recall check counts it, the
    rows of each query's exact top 10 it rescored. A search that lost its statement rescored
    none, so it counts against the recall. RuntimeError when no candidate statement ran to
    its end, or no query has an exact top."""
    ran = [s for f in found for s in f.statements if s.round == "candidates" and not s.failed]
    if not ran:
        raise RuntimeError("no candidate statement of the sweep ran to its end")
    wanted = hits = 0
    for f, top in zip(found, truth, strict=True):
        kth = vector_lists.kth_score(r.score for r in f.rescored)
        w, h = vector_lists.recall_counts(top, {r.candidate.key for r in f.rescored}, kth)
        wanted, hits = wanted + w, hits + h
    if not wanted:
        raise RuntimeError("the sweep's slice holds no exact top for its queries")
    ms = [s.ms for s in ran]
    return {
        "cpu_s": float(np.mean([s.cpu_s for s in ran])),
        "p50_ms": float(np.quantile(ms, 0.5)),
        "p99_ms": float(np.quantile(ms, 0.99)),
        "recall": hits / wanted,
    }


async def sweep_point(run: Run, n: int) -> None:
    """The exhaustive leg at `n` rows of the first namespace: its slice trained on the rows
    it holds, each of the first `--latency-queries` queries' exact top 10 ranked, then each
    path's row, the exhaustive path's with every code row read and the lists' as the server
    plans them, saved as each is measured beside the setting in force."""
    await trained_at_rows(run, [FIXED])
    entry = run.entries[FIXED]
    search, _ = await _clients(run)
    texts = run.query_texts
    truth = [
        await exact_top(search, entry, q.vector, run.caller)
        for q in run.source.queries[: len(texts)]
    ]
    section = run.results.setdefault("exhaustive", {"sweep": [], "setting": run.exhaustive_rows})
    for path, threshold in (("exhaustive", EVERY_ROW), ("lists", 0)):
        with overridden("content_exhaustive_rows", threshold):
            figures = sweep_figures(await swept(run, texts), truth)
        row = {"path": path, "rows": n, "slice_rows": run.rows[FIXED], **figures}
        section["sweep"].append(row)
        run.save(run.results)
        print(f"exhaustive sweep: {row}", flush=True)


# --- rung H2 ------------------------------------------------------------------------------
async def org_point(run: Run, n: int) -> None:
    """Each class searched warm, after a pass that warms it, and fully cold, at the
    checkpoint of `n` rows and the exhaustive threshold the settings give (`org_searches`),
    with the org's chunks; the results saved."""
    classes: dict[str, dict[str, Any]] = {}
    with (
        overridden("content_exhaustive_rows", run.exhaustive_rows),
        load.generator_embeds(run.source.queries),
    ):
        for cls in gates.CLASSES:
            await timed(run, cls, run.query_texts, load.Cache.WARM)
            classes[cls] = {
                str(cache): org_searches(await timed(run, cls, run.query_texts, cache))
                for cache in (load.Cache.WARM, load.Cache.COLD)
            }
    run.org_points.append({"rows": n, "chunks": run.chunks, "classes": classes})
    run.results["org_fanout"] = {"shards": run.results.get("shards"), "points": run.org_points}
    run.save(run.results)
    print(f"org at {n:,} rows: {run.chunks:,} chunks", flush=True)


def org_searches(found: Sequence[Timed]) -> dict[str, Any]:
    """A pass's searches: each one's time and its candidate statements' CPU-seconds over
    the shards that answered (None where the query log holds none or none answered), hedged
    and refill statements included, as the shards ran them; how many came back complete;
    and the shards in scope."""
    cpu = []
    for t in found:
        candidates = [s.cpu_s for s in t.statements if s.round == "candidates"]
        cpu.append(
            sum(candidates) / t.answer.answered if candidates and t.answer.answered else None
        )
    return {
        "ms": [t.answer.ms for t in found],
        "cpu_s": cpu,
        "complete": sum(t.answer.complete for t in found),
        "shards": max((t.answer.shards for t in found), default=0),
    }


def drawn(cls: str, rng: np.random.Generator) -> list[str]:
    """A search's namespaces as the classes draw them: one or five, uniformly, of the
    namespaces whose groups are at the fixed count, which the reader reads whole; or all."""
    if cls == "org":
        return list(load.NAMESPACES)
    return [str(ns) for ns in rng.choice(WHOLE_READ, len(SCOPES[cls]), replace=False)]


async def attempted(
    org: str, cls: str, namespaces: Sequence[str], text: str, caller: frozenset[bytes], tag: str
) -> Answered | None:
    """`search_once` for a search of class `cls`, or None when it failed: under load a
    failure is counted, not raised."""
    try:
        return await search_once(org, namespaces, text, caller, whole_org=cls == "org", tag=tag)
    except Exception as e:  # noqa: BLE001 — a failed search under load is counted
        print(f"a search of {org} failed: {type(e).__name__}: {e}", file=sys.stderr)
        return None


@dataclass
class ByClass:
    """A pass's answered searches by class: their times and how many came back
    incomplete."""

    times: dict[str, list[float]] = field(default_factory=lambda: {c: [] for c in gates.CLASSES})
    incomplete: Counter[str] = field(default_factory=Counter)

    def add(self, cls: str, got: Answered) -> None:
        self.times[cls].append(got.ms)
        self.incomplete[cls] += not got.complete


async def peak(run: Run, rng: np.random.Generator) -> dict[str, Any]:
    """Rung H2's latency leg (the module docstring)."""
    search, _ = await _clients(run)
    out: dict[str, Any] = {"parts": await slices.parts(search, run.entries[FIXED].ns_id)}
    with load.generator_embeds(run.source.queries):
        out["mixes"] = [await at_peak(run, name, mix, rng) for name, mix in gates.MIXES.items()]
        out["victim"] = await victim(run, rng)
    return out


async def at_peak(
    run: Run, name: str, mix: Mapping[str, float], rng: np.random.Generator
) -> dict[str, Any]:
    """Searches of the ladder's own org arriving at `--peak-rate` a second, at random, for
    `--peak-seconds`, each class drawn by `mix` and each query from every held-out one
    (`Run.texts`), so the caches meet as many distinct queries as the run holds: the rate
    offered and the searches sent, the rate they were answered at over the pass, its drain
    included, and how late the arrivals left this process's loop (p99); each class's p50
    and p99 and its answers that came back incomplete; the searches that failed; the search
    service's replicas counted over the pass and its busiest replica's CPU a second."""
    search, _ = await _clients(run)
    pass_id, texts = uuid.uuid4().hex, run.texts
    shares = [mix[c] for c in gates.CLASSES]
    found = ByClass()
    counts: list[int] = []
    late: list[float] = []
    failed = 0
    started, since = time.monotonic(), time.time()
    deadline = started + run.args.peak_seconds

    async def one(n: int, cls: str, namespaces: list[str], text: str) -> None:
        nonlocal failed
        got = await attempted(load.ORG, cls, namespaces, text, run.caller, tag_of(pass_id, n))
        if got is None:
            failed += 1
        else:
            found.add(cls, got)

    async def counter() -> None:
        while time.monotonic() < deadline:
            counts.append(await replicas(search))
            await asyncio.sleep(REPLICAS_POLL_S)

    tasks = [asyncio.create_task(counter())]
    at, n = started, 0
    while at < deadline:
        late.append((time.monotonic() - at) * 1000)
        cls = str(rng.choice(gates.CLASSES, p=shares))
        text = texts[int(rng.integers(len(texts)))]
        tasks.append(asyncio.create_task(one(n, cls, drawn(cls, rng), text)))
        n += 1
        at += float(rng.exponential(1 / run.args.peak_rate))
        await asyncio.sleep(max(0.0, at - time.monotonic()))
    await asyncio.gather(*tasks)
    seconds = time.monotonic() - started
    cpu = await replica_cpu(search, since, time.time())
    print(f"{name} at {run.args.peak_rate:g} a second: {failed} failed", flush=True)
    return {
        "mix": name,
        "offered_rate": run.args.peak_rate,
        "sent": n,
        "answered_rate": sum(len(t) for t in found.times.values()) / seconds,
        "late_p99_ms": load.quantile(late, 0.99),
        "errors": failed,
        "classes": {
            c: {
                "p50_ms": load.quantile(t, 0.5),
                "p99_ms": load.quantile(t, 0.99),
                "searches": len(t),
                "incomplete": found.incomplete[c],
            }
            for c, t in found.times.items()
            if t
        },
        "replicas": counts,
        "replica_cpu_s": max(cpu.values(), default=None),
    }


# Each replica's CPU over a window, from every replica's metric log.
_REPLICA_CPU = (
    "SELECT hostName() AS host, "
    "sum(ProfileEvent_UserTimeMicroseconds + ProfileEvent_SystemTimeMicroseconds) / 1e6 "
    "AS cpu_s FROM {log} WHERE event_date >= yesterday() "
    "AND event_time >= toDateTime({{since:UInt32}}) AND event_time < toDateTime({{until:UInt32}}) "
    "GROUP BY host"
)


async def replica_cpu(
    client: ch.ContentShardClient, since: float, until: float
) -> dict[str, float]:
    """Each replica's vCPU-seconds a second between `since` and `until`, Unix seconds."""
    await client.execute(f"SYSTEM FLUSH LOGS ON CLUSTER '{settings.ch_cluster}'")
    params = {"since": int(since), "until": math.ceil(until)}
    seconds = max(params["until"] - params["since"], 1)
    rows = await client.query_all(_REPLICA_CPU.format(log=_cluster("system.metric_log")), params)
    return {str(r["host"]): float(r["cpu_s"]) / seconds for r in rows}


async def victim(run: Run, rng: np.random.Generator) -> list[dict[str, Any]]:
    """The ladder's own org's classes searched one search at a time beside the first K
    neighbour orgs (`neighbours`), for K = 0 and each of `gates.NEIGHBOUR_COUNTS`,
    `--latency-queries` searches a class, each query drawn from every held-out one
    (`Run.texts`): each class's p50 and p99 and its answers that came back incomplete, the
    victim's searches that failed and the neighbours'. The neighbours run in processes of
    their own, so only the victim's searches run on the loop that times them."""
    rows = []
    texts, count = run.texts, run.args.latency_queries
    for k in (0, *gates.NEIGHBOUR_COUNTS):
        pass_id, failed, found = uuid.uuid4().hex, 0, ByClass()
        async with neighbours(run, k, int(rng.integers(2**32))) as neighbours_failed:
            for j, cls in enumerate(gates.CLASSES):
                for i in range(count):
                    text, tag = texts[int(rng.integers(len(texts)))], tag_of(pass_id, count * j + i)
                    got = await attempted(load.ORG, cls, SCOPES[cls], text, run.caller, tag)
                    if got is None:
                        failed += 1
                    else:
                        found.add(cls, got)
        rows.append(
            {
                "neighbours": k,
                "p50_ms": {c: load.quantile(t, 0.5) for c, t in found.times.items()},
                "p99_ms": {c: load.quantile(t, 0.99) for c, t in found.times.items()},
                "incomplete": {c: found.incomplete[c] for c in gates.CLASSES},
                "errors": failed,
                "neighbour_errors": sum(neighbours_failed),
            }
        )
        print(f"victim beside {k}: {rows[-1]['p99_ms']}", flush=True)
    return rows


class Flag(Protocol):
    """An event a neighbour's load reads or sets: shared with its process, or an
    `asyncio.Event` where the load runs on the caller's loop."""

    def is_set(self) -> bool: ...

    def set(self) -> None: ...


def share(queries: Sequence[corpus.Query], i: int) -> list[corpus.Query]:
    """Neighbour `i`'s own share of the held-out queries: one in `max(NEIGHBOUR_COUNTS)`,
    from its own offset, so no two neighbours search the same text."""
    return list(queries[i - 1 :: max(gates.NEIGHBOUR_COUNTS)])


def apply_settings(values: Mapping[str, Any]) -> None:
    """A child process's settings set to `values`, those of the process that started it."""
    for name, value in values.items():
        setattr(settings, name, value)


def neighbour_process(
    org: str,
    queries: Sequence[corpus.Query],
    caller: frozenset[bytes],
    concurrency: int,
    *,
    configured: Mapping[str, Any],
    seed: Sequence[int],
    stop: Flag,
    ready: Flag,
    failed: Synchronized[int],
) -> None:
    """A neighbour org's whole-org load in a process of its own, under the settings of the
    process that started it (`configured`): `concurrency` searches at once, each query
    drawn at random from `queries` by a generator seeded from `seed`, until `stop` is set,
    `ready` set once it searches; the searches that failed left in `failed`."""
    apply_settings(configured)
    failed.value = asyncio.run(_neighbour(org, queries, caller, concurrency, seed, stop, ready))


async def _neighbour(
    org: str,
    queries: Sequence[corpus.Query],
    caller: frozenset[bytes],
    concurrency: int,
    seed: Sequence[int],
    stop: Flag,
    ready: Flag,
) -> int:
    await pg.open_pool()
    cell = ch.get_client()
    try:
        await cell.connect()
        texts = [q.text for q in queries]
        rngs = np.random.default_rng(seed).spawn(concurrency)
        with load.generator_embeds(queries):
            ready.set()
            found = await asyncio.gather(
                *(neighbour_load(org, texts, caller, stop, rng) for rng in rngs)
            )
        return sum(found)
    finally:
        await ch.disconnect_content_shard_clients()
        await cell.disconnect()
        await pg.close_pool()


async def neighbour_load(
    org: str, texts: Sequence[str], caller: frozenset[bytes], stop: Flag, rng: np.random.Generator
) -> int:
    """Whole-org searches of neighbour `org`, one after another, each of a text drawn at
    random from `texts`, until `stop` is set; the ones that failed."""
    pass_id, n, failed = uuid.uuid4().hex, 0, 0
    while not stop.is_set():
        text, tag = texts[int(rng.integers(len(texts)))], tag_of(pass_id, n)
        if await attempted(org, "org", load.NAMESPACES, text, caller, tag) is None:
            failed += 1
            await asyncio.sleep(FAILED_PAUSE_S)
        n += 1
    return failed


async def _started(process: Any, ready: Flag, what: str) -> None:
    """Back once `process` set `ready`; RuntimeError, naming it as `what`, if it exited
    first."""
    while not ready.is_set():
        if not process.is_alive():
            raise RuntimeError(f"{what}'s process exited with {process.exitcode}")
        await asyncio.sleep(NEIGHBOUR_POLL_S)


@contextlib.asynccontextmanager
async def neighbours(
    run: Run, k: int, seed: int, target: Callable[..., None] = neighbour_process
) -> AsyncIterator[list[int]]:
    """The first `k` neighbour orgs' whole-org load while the block runs, each in a
    process of its own (`target`) under this process's settings, keeping
    `--neighbour-concurrency` searches running over its own `share` of the held-out
    queries, its draws seeded from `seed` and its number. The block starts once each is
    searching; when it ends each is stopped, and the list it was given holds the searches
    of each that failed."""
    ctx = multiprocessing.get_context("spawn")
    stop = ctx.Event()
    configured = dict(settings)
    started = []
    try:
        for i in range(1, k + 1):
            ready, failed = ctx.Event(), ctx.Value(ctypes.c_longlong, 0)
            process = ctx.Process(
                target=target,
                args=(
                    load.neighbour(i),
                    share(run.source.queries, i),
                    run.caller,
                    run.args.neighbour_concurrency,
                ),
                kwargs={
                    "configured": configured,
                    "seed": (seed, i),
                    "stop": stop,
                    "ready": ready,
                    "failed": failed,
                },
                daemon=True,
            )
            process.start()
            started.append((process, ready, failed))
        for process, ready, _ in started:
            await _started(process, ready, "a neighbour")
        found: list[int] = []
        yield found
        stop.set()
        for process, _, failed in started:
            await asyncio.to_thread(process.join)
            if process.exitcode != 0:
                raise RuntimeError(f"a neighbour's process exited with {process.exitcode}")
            found.append(int(failed.value))
    finally:
        stop.set()
        for process, _, _ in started:
            if process.is_alive():
                process.terminate()
                await asyncio.to_thread(process.join)


# --- the cost (H2) ------------------------------------------------------------------------
HOURS_A_MONTH = 730.0
# How far past a window's start a service's metric log may begin and still hold the window's
# CPU: it takes a row a second.
METRIC_SLACK_S = 60.0
# Each statement of a pass of searches, tagged `<pass>:<search>`, from every replica, with
# what the cost leg prices it by.
_SPENT = (
    "SELECT toUInt32(extract(log_comment, {{pattern:String}})) AS search, tables, query_id, "
    "(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds']) / 1e6 "
    "AS cpu_s, ProfileEvents['DiskS3GetObject'] AS gets, result_bytes, "
    "ProfileEvents['CachedReadBufferReadFromSourceBytes'] AS fetched_bytes FROM {log} "
    "WHERE event_date >= yesterday() AND type IN ('QueryFinish', 'ExceptionWhileProcessing') "
    "AND is_initial_query AND position(log_comment, {{prefix:String}}) > 0"
)
# A service's vCPU, each replica's as its cgroup limits it.
_VCPU = "SELECT sum(value) AS vcpu FROM {log} WHERE metric = 'CGroupMaxCPU'"
# A service's CPU over a window, from every replica's metric log, with the window's first
# row there: a log that no longer holds the window's start misses its CPU.
_SERVICE_CPU = (
    "SELECT count() AS n, toUnixTimestamp(min(event_time)) AS first, "
    "sum(ProfileEvent_UserTimeMicroseconds + ProfileEvent_SystemTimeMicroseconds) / 1e6 "
    "AS cpu_s FROM {log} WHERE event_date >= toDate(toDateTime({{since:UInt32}})) "
    "AND event_time >= toDateTime({{since:UInt32}}) AND event_time < toDateTime({{until:UInt32}})"
)


@dataclass(frozen=True)
class Spent:
    """What a search's statements spent, from every replica's query log: the candidate
    statements' CPU-seconds and the rescoring statements', the hedges left out of both, the
    hedges', and every statement's; their GETs, the bytes they returned and the bytes the
    caches read from the object store; and the search's rescoring rounds."""

    candidates_cpu_s: float = 0.0
    rescoring_cpu_s: float = 0.0
    hedged_cpu_s: float = 0.0
    cpu_s: float = 0.0
    gets: int = 0
    result_bytes: int = 0
    fetched_bytes: int = 0
    rounds: int = 0

    @property
    def extra_rounds_cpu_s(self) -> float:
        """The rescoring past the first round, each round rescoring as many candidates."""
        return self.rescoring_cpu_s * (self.rounds - 1) / self.rounds if self.rounds else 0.0


async def spent(
    client: ch.ContentShardClient, pass_id: str, watched: Sequence[Watched]
) -> list[Spent]:
    """What each search of pass `pass_id` spent, in order, `watched` saying what each did."""
    rows = await _pass_rows(client, pass_id, _SPENT)
    out = []
    for i, w in enumerate(watched):
        candidates = rescoring = hedged = cpu = 0.0
        gets = result = fetched = 0
        for r in rows.get(i, []):
            cpu_s = float(r["cpu_s"])
            cpu += cpu_s
            gets += int(r["gets"])
            result += int(r["result_bytes"])
            fetched += int(r["fetched_bytes"])
            if r["query_id"] in w.hedges:
                hedged += cpu_s
            elif (kind := load.round_of(r["tables"])) == "candidates":
                candidates += cpu_s
            elif kind == "vectors":
                rescoring += cpu_s
        out.append(
            Spent(
                candidates_cpu_s=candidates,
                rescoring_cpu_s=rescoring,
                hedged_cpu_s=hedged,
                cpu_s=cpu,
                gets=gets,
                result_bytes=result,
                fetched_bytes=fetched,
                rounds=w.rounds,
            )
        )
    return out


async def cost_pass(
    run: Run,
    cls: str,
    scopes: Sequence[Sequence[str]],
    caller: frozenset[bytes],
    cache: load.Cache,
) -> list[Spent]:
    """Each of the first `--latency-queries` queries searched once in class `cls`, over its
    namespaces in `scopes`, by `caller`, in `cache`'s state, as the server runs it: what
    each spent."""
    pass_id, watched = uuid.uuid4().hex, []
    for i, (namespaces, text) in enumerate(zip(scopes, run.query_texts, strict=True)):
        await drop_caches(run, cache)
        found = Watched()
        with watching(found):
            await search_once(
                load.ORG, namespaces, text, caller, whole_org=cls == "org", tag=tag_of(pass_id, i)
            )
        watched.append(found)
    search, _ = await _clients(run)
    return await spent(search, pass_id, watched)


async def warmed(
    run: Run,
    scopes: Mapping[str, Sequence[Sequence[str]]],
    callers: Sequence[frozenset[bytes]],
) -> None:
    """One uncut, unhedged pass of each class's searches over its namespaces in `scopes`, by
    each of `callers`, to fill the caches, its times then forgotten; then warm passes by
    each until every shard they reach has timed `content_hedge_min_samples` candidate
    answers. RuntimeError when that many passes leave one short."""
    shards = {
        shard
        for found in scopes.values()
        for namespaces in found
        for ns in namespaces
        for shard in run.entries[ns].shard_ids()
    }

    def short() -> list[int]:
        candidates = content_search.CANDIDATES
        return sorted(
            s for s in shards if content_search._percentile(s, candidates, HEDGE_AT) is None
        )

    pass_id = uuid.uuid4().hex

    async def one_pass() -> None:
        for caller in callers:
            for cls, found in scopes.items():
                for i, (namespaces, text) in enumerate(zip(found, run.query_texts, strict=True)):
                    tag = tag_of(pass_id, i)
                    await search_once(
                        load.ORG, namespaces, text, caller, whole_org=cls == "org", tag=tag
                    )

    # The first search of each query may read what no cache holds: no warm answer time, and
    # a deadline would cut its statements before they read every list.
    with unhedged(), uncut():
        await one_pass()
    content_search.reset()
    for _ in range(settings.content_hedge_min_samples):
        await one_pass()
        if not short():
            return
    raise RuntimeError(f"shards {short()} timed too few answers to hedge after the warm passes")


async def service_vcpu(client: ch.ContentShardClient) -> float | None:
    """The vCPU of the service `client` reaches; None where its replicas publish none."""
    [row] = await client.query_all(_VCPU.format(log=_cluster("system.asynchronous_metrics")))
    return float(row["vcpu"]) or None


async def ingest_cpu_s_a_chunk(run: Run, client: ch.ContentShardClient) -> float | None:
    """The writer service's CPU-seconds a chunk row the load wrote, the neighbours' copies
    included, with its merges and trainings, from every replica's metric log over the load;
    None when the log no longer holds the load's start."""
    if run.load_window is None or not run.chunks + run.copies:
        return None
    since, until = run.load_window
    await client.execute(f"SYSTEM FLUSH LOGS ON CLUSTER '{settings.ch_cluster}'")
    params = {"since": int(since), "until": math.ceil(until)}
    [row] = await client.query_all(_SERVICE_CPU.format(log=_cluster("system.metric_log")), params)
    if not int(row["n"]) or int(row["first"]) > since + METRIC_SLACK_S:
        print("the writer's metric log no longer holds the load's start", file=sys.stderr)
        return None
    return float(row["cpu_s"]) / (run.chunks + run.copies)


@dataclass(frozen=True)
class CostFigures:
    """What the cost leg measured, a search at the reference mix by the reference reader
    unless named otherwise: its candidate statements' CPU-seconds, and a whole reader's; its
    hedges'; its rescoring past the first round; every statement's; a cold search's GETs,
    its hedge's included, and a cold GET's bytes (None: no GET); the bytes its statements
    returned; the codes' bytes a chunk (None: no code row); the search service's vCPU before
    the load (None: none published); and the writer service's CPU-seconds a chunk over the
    load (None: not read)."""

    candidate_cpu_s: float
    whole_candidate_cpu_s: float
    hedged_cpu_s: float
    extra_rounds_cpu_s: float
    cpu_s: float
    cold_gets: float
    bytes_a_get: float | None
    result_bytes: float
    scanned_bytes_a_chunk: float | None
    floor_vcpu: float | None
    ingest_cpu_s_a_chunk: float | None


def priced(f: CostFigures, rates: Mapping[str, float]) -> dict[str, float]:
    """Each of `gates.COST_COMPONENTS`' dollars a PB-month from `f` at the model's `rates`
    (`gates.COST_RATES`). A busy vCPU is provisioned `vcpu_a_busy_vcpu` times over; the
    search service keeps its idle vCPU in each of a PB's warehouses where the searches keep
    fewer busy; the warm set is the codes of the chunks searched within the warm window,
    read in again at a cold GET's bytes `warm_refills_a_day` times a day. A component whose
    figure was not measured is left out, so the gate fails it as not measured."""
    searches = rates["searches_a_pb_second"]
    provisioned = rates["vcpu_a_busy_vcpu"]
    vcpu_month = rates["vcpu_hour_usd"] * HOURS_A_MONTH

    def cpu(cpu_s: float) -> float:
        """A search's CPU-seconds as the vCPU provisioned for them, a month."""
        return cpu_s * searches * provisioned * vcpu_month

    def each_search(amount: float, price: float) -> float:
        """`amount` a search, at `price` each, over a month's searches."""
        return amount * searches * HOURS_A_MONTH * 3600 * price

    out = {
        "candidate-scan CPU": cpu(f.whole_candidate_cpu_s),
        "restricted readers' extra probing": cpu(
            max(0.0, f.candidate_cpu_s - f.whole_candidate_cpu_s)
        ),
        "hedged statements": cpu(f.hedged_cpu_s),
        "extra rescoring rounds": cpu(f.extra_rounds_cpu_s),
        "object-storage requests": each_search(f.cold_gets * rates["cold_share"], rates["get_usd"]),
        "bytes transferred": each_search(f.result_bytes / 1e9, rates["transfer_gb_usd"]),
    }
    if f.scanned_bytes_a_chunk is not None:
        warm = f.scanned_bytes_a_chunk * rates["chunks_a_pb"] * rates["active_share"]
        out["warm-set cache"] = warm / 1e9 * rates["cache_gb_month_usd"]
        if f.bytes_a_get:
            fills = rates["warm_refills_a_day"] * HOURS_A_MONTH / 24
            out["replica starts and recovery"] = fills * warm / f.bytes_a_get * rates["get_usd"]
    if f.floor_vcpu is not None:
        idle = f.floor_vcpu * rates["warehouses_a_pb"] - f.cpu_s * searches * provisioned
        out["idle elastic replicas"] = max(0.0, idle) * vcpu_month
    if f.ingest_cpu_s_a_chunk is not None:
        chunks = rates["ingest_chunks_a_pb_second"]
        out["ingestion and merges"] = f.ingest_cpu_s_a_chunk * chunks * provisioned * vcpu_month
    return out


def mixed(by_class: Mapping[str, Sequence[Spent]], figure: Callable[[Spent], float]) -> float:
    """The mean `figure` a search over each class's searches, weighed by the reference
    mix."""
    mix = gates.MIXES[gates.COST_MIX]
    return sum(share * float(np.mean([figure(s) for s in by_class[c]])) for c, share in mix.items())


async def cost(run: Run, rng: np.random.Generator) -> dict[str, Any]:
    """Rung H2's cost leg (the module docstring): each component's dollars a PB-month, the
    codes' bytes a chunk, and the figures they were priced from."""
    search, writer = await _clients(run)
    ingest = await ingest_cpu_s_a_chunk(run, writer)
    entry = run.entries[FIXED]
    [codes] = (
        await slices.table_bytes(search, entry.org_id, entry.ns_id, ("vector_codes",))
    ).values()
    reference = load.reader(range(math.ceil(run.layouts[FIXED].groups * gates.COST_SHARE)))
    scopes = {cls: [drawn(cls, rng) for _ in run.query_texts] for cls in gates.CLASSES}
    passes: dict[str, dict[str, list[Spent]]] = {"reference": {}, "whole": {}, "cold": {}}
    with load.generator_embeds(run.source.queries):
        # The latency legs' reader rescores the vectors and pages the passages of groups the
        # reference reader never reads, so the caches are filled for both: its pass below
        # reads warm, and the times the cold pass hedges and cuts on are warm times alone.
        await warmed(run, scopes, (reference, run.caller))
        for name, caller in (("reference", reference), ("whole", run.caller)):
            for cls in gates.CLASSES:
                passes[name][cls] = await cost_pass(run, cls, scopes[cls], caller, load.Cache.WARM)
        # A hedge of a cold statement repeats its GETs on another replica. Past a cold share
        # of 1 - SET_ASIDE_AT a server would set aside cold stage times and cut a cold
        # search's candidates sooner, and past 1 - HEDGE_AT its p95 would sit among cold
        # answers, so the GETs and the hedged statements are priced above what it would
        # send.
        with warm_times():
            for cls in gates.CLASSES:
                passes["cold"][cls] = await cost_pass(
                    run, cls, scopes[cls], reference, load.Cache.COLD_DATA
                )
    warm, cold = passes["reference"], passes["cold"]
    gets = sum(s.gets for found in cold.values() for s in found)
    fetched = sum(s.fetched_bytes for found in cold.values() for s in found)
    figures = CostFigures(
        candidate_cpu_s=mixed(warm, lambda s: s.candidates_cpu_s),
        whole_candidate_cpu_s=mixed(passes["whole"], lambda s: s.candidates_cpu_s),
        hedged_cpu_s=mixed(warm, lambda s: s.hedged_cpu_s),
        extra_rounds_cpu_s=mixed(warm, lambda s: s.extra_rounds_cpu_s),
        cpu_s=mixed(warm, lambda s: s.cpu_s),
        cold_gets=mixed(cold, lambda s: s.gets),
        bytes_a_get=fetched / gets if gets else None,
        result_bytes=mixed(warm, lambda s: s.result_bytes),
        scanned_bytes_a_chunk=codes["bytes"] / codes["rows"] if codes["rows"] else None,
        floor_vcpu=run.floor_vcpu,
        ingest_cpu_s_a_chunk=ingest,
    )
    return {
        "components": priced(figures, run.model.cost_rates),
        "scanned_bytes_a_chunk": figures.scanned_bytes_a_chunk,
        "figures": asdict(figures),
    }


# --- the run's own sections ---------------------------------------------------------------
# The visibility leg's documents, how many of their writes run at once, and how often it
# reads which have their vectors' code rows, a poll's keys at most.
VISIBLE_DOCUMENTS = 2000
VISIBLE_IN_FLIGHT = 8
VISIBLE_POLL_S = 1.0
POLL_KEYS = 1000
# How long past the time a take of a dead holder's lease runs (`holder_retry_s`) the write
# to the killed holder's bucket is sent again.
HOLDER_RETRY_MARGIN_S = 60.0
DRAIN_STOP_S = 120.0  # how long the drain's process is waited for once told to stop
# The directory namespace's documents the erasure leg ends: one in this many by index.
ENDED_EVERY = 1000
# After the compaction, how long past `old_parts_lifetime` the replaced parts' cached
# keys are given to go.
CACHE_MARGIN_S = 60.0
CACHE_DROP_TRIES = 10
# The legs' own documents' indices, each far past any corpus's: no two meet.
VISIBLE_BASE = 1 << 41
HOLDER_BASE = 3 << 40
STATEMENT_BASE = 1 << 42
SUPERSEDING_BASE = 5 << 40  # the content of a superseded document's new version
PASS_TAGS = (load.MASKING_TAG, "content_compaction")
# The tables of `content_passes.PATCHED` that lose a superseded version's rows to the
# masking pass as a patch part: `heads` keeps them (`census.CONTENT_MASKS`).
MASKED_PATCHED = tuple(
    t for t in sorted(content_passes.PATCHED) if "superseded" in CONTENT_MASKS[f"content.{t}"]
)
MERGE_TABLES = ("heads", "postings")  # the tables whose merge rates the gate reads


def own_spec(run: Run) -> corpus.Spec:
    """The generator the legs' own documents are drawn from: the run's, or for a real
    corpus one as wide as its namespaces."""
    return run.source.spec or corpus.Spec(dims=load.width(run.entries[FIXED]))


async def ingest_entry(run: Run) -> content_directory.Entry:
    """The namespace the legs write their own documents into (`INGEST`), placed on the
    first namespace's shard once the latency leg is done, whose whole-org searches would
    read it."""
    shard = run.entries[FIXED].shard_ids()[0]
    return (await load.place(shard, [INGEST]))[INGEST]


async def settle_queue(run: Run) -> None:
    """The embedding queue the load left emptied. The load lands each document's vectors
    itself, so its chunks' queue rows are answered already: a drain would embed the corpus
    again, and the masking pass's delete on the queue would read rows a drained queue no
    longer holds. The shard holds the ladder's org alone."""
    _, writer = await _clients(run)
    await writer.execute("TRUNCATE TABLE embed_queue")


async def submitted(
    entry: content_directory.Entry, entries: Sequence[cb.Entry]
) -> list[cb.Refusal | None]:
    """`entries` written as a synchronous product write (`content_writer.submit`), waiting
    out their writer's start."""
    return await load.past_start(lambda: cw.submit(entry, entries))


@dataclass
class Visible:
    """The visibility leg's writes: each document's chunks and when its write answered
    (`time.monotonic`), by key; the batches the writer timed; the writes refused."""

    acked: dict[bytes, tuple[int, float]] = field(default_factory=dict)
    timed: list[ChainTimed] = field(default_factory=list)
    refused: int = 0


async def visible_writes(
    entry: content_directory.Entry,
    docs: Sequence[corpus.Document],
    group: Group,
    found: Visible,
) -> None:
    """`docs` written into `group` of `entry`'s namespace, a synchronous write each,
    `VISIBLE_IN_FLIGHT` at once, each with its chunks queued for embedding as a product
    write queues them; each write's batch timed as rung L's write chain times one
    (`timed_chain`), from once it holds its bucket's lock."""

    def told(t: Told) -> None:
        if isinstance(t, ChainTimed):
            found.timed.append(t)

    async def write(doc: corpus.Document) -> None:
        with timing():
            [refused] = await submitted(entry, [load.entry_of(doc, group)])
        if refused is None:
            found.acked[doc_address(doc.uri)] = (len(doc.texts), time.monotonic())
        else:
            found.refused += 1

    with timed_chain(told):
        await load.bounded((write(d) for d in docs), VISIBLE_IN_FLIGHT)


# Each document's chunks with a code row, of the keys given.
_CODED = (
    "SELECT doc_key, uniqExact(chunk) AS chunks FROM vector_codes "
    "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
    "AND doc_key IN {keys:Array(FixedString(16))} GROUP BY doc_key"
)


async def coded(
    client: ch.ContentShardClient, entry: content_directory.Entry, keys: Sequence[bytes]
) -> dict[bytes, int]:
    """Each of `keys`' chunks a search reads a code row of, by key."""
    params = {"org_id": entry.org_id, "ns_id": entry.ns_id, "keys": sorted(keys)}
    return {bytes(r["doc_key"]): int(r["chunks"]) for r in await client.query_all(_CODED, params)}


async def vector_times(
    found: Visible,
    writes: asyncio.Task[None],
    seen: Callable[[Sequence[bytes]], Awaitable[Mapping[bytes, int]]],
) -> tuple[list[float], int]:
    """Each written document's time from its write's answer to a read of every chunk's code
    row (`seen`), read every `VISIBLE_POLL_S` while `writes` runs and after it, until each
    was read or `gates.VECTOR_VISIBLE_S` passed since the last answer. A document never
    read counts the time it was waited for, and how many were not is given beside."""
    times: list[float] = []
    done: set[bytes] = set()
    while True:
        finished = writes.done()
        await asyncio.sleep(VISIBLE_POLL_S)
        pending = [k for k in found.acked if k not in done]
        for part in itertools.batched(pending, POLL_KEYS):
            got = await seen(part)
            now = time.monotonic()
            for k in part:
                chunks, at = found.acked[k]
                if got.get(k, 0) >= chunks:
                    done.add(k)
                    times.append(now - at)
        if finished:
            writes.result()  # a write that failed ends the leg
            now = time.monotonic()
            left = [at for k, (_, at) in found.acked.items() if k not in done]
            last = max((at for _, at in found.acked.values()), default=now)
            if not left or now - last >= gates.VECTOR_VISIBLE_S:
                return [*times, *(now - at for at in left)], len(left)


def drain_process(*, configured: Mapping[str, Any], stop: Flag, ready: Flag) -> None:
    """The embedding drain in a process of its own, under the settings of the process that
    started it (`configured`), a pass every `content_embed_drain_interval_seconds` as its
    worker runs, until `stop` is set; `ready` set once it drains."""
    apply_settings(configured)
    asyncio.run(_drain(stop, ready))


async def _drain(stop: Flag, ready: Flag) -> None:
    await pg.open_pool()
    cell = ch.get_client()
    try:
        await cell.connect()
        ready.set()
        while not stop.is_set():
            await embed_drain.drain()
            await asyncio.sleep(settings.content_embed_drain_interval_seconds)
    finally:
        await ch.disconnect_content_shard_clients()
        await cell.disconnect()
        await pg.close_pool()


@contextlib.asynccontextmanager
async def draining(target: Callable[..., None] = drain_process) -> AsyncIterator[None]:
    """The embedding drain running in a process of its own (`target`) under this
    process's settings while the block runs, the block started once it drains."""
    ctx = multiprocessing.get_context("spawn")
    stop, ready = ctx.Event(), ctx.Event()
    kwargs = {"configured": dict(settings), "stop": stop, "ready": ready}
    process = ctx.Process(target=target, kwargs=kwargs, daemon=True)
    process.start()
    try:
        await _started(process, ready, "the drain")
        yield
    finally:
        stop.set()
        await asyncio.to_thread(process.join, DRAIN_STOP_S)
        if process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join)


@contextlib.asynccontextmanager
async def listening() -> AsyncIterator[None]:
    """This process's writer listener on a free port while the block runs, so the batches
    another process's drain sends the writers here are forwarded to them. The load's leases
    are given up first, as they name an address no process listens on, and every lease is
    given up after. A listener needs `content_writer_secret`: one of the run's own when the
    settings give none."""
    secret = settings.content_writer_secret or secrets.token_urlsafe(32)
    with overridden("content_writer_secret", secret):
        await cw.shut_down()
        listener = writer_listener.Listener(writer_listener.bind(0, 1))
        cw.set_pod_address(f"127.0.0.1:{listener.port}")
        try:
            yield
        finally:
            await listener.stop()
            cw.set_pod_address(load.LOADER_ADDRESS)


def holder_process(
    org: str,
    namespace: str,
    spec: corpus.Spec,
    index: int,
    group: int,
    *,
    configured: Mapping[str, Any],
    ready: Flag,
) -> None:
    """A writer bucket's holder in a process of its own, under the settings of the process
    that started it (`configured`): it writes document `index` into group `group` of
    `namespace`, which takes the lease of the document's bucket under
    `load.LOADER_ADDRESS`, where no listener answers; then sets `ready` and waits to be
    killed."""
    apply_settings(configured)
    asyncio.run(_holder(org, namespace, spec, index, group, ready))


async def _holder(
    org: str, namespace: str, spec: corpus.Spec, index: int, group: int, ready: Flag
) -> None:
    await pg.open_pool()
    await ch.get_client().connect()
    cw.set_pod_address(load.LOADER_ADDRESS)
    entry = (await content_directory.resolve(org, [namespace])).placed[namespace]
    write = load.entry_of(corpus.document(spec, index), load.access_group(entry, group))
    if await submitted(entry, [write]) != [None]:
        raise RuntimeError("the holder's write was refused")
    ready.set()
    await asyncio.Event().wait()


def _bucket(entry: content_directory.Entry, index: int) -> int:
    return content_directory.doc_bucket(doc_address(corpus.uri_of(index)), entry.writer_buckets)


async def holder_killed(run: Run, target: Callable[..., None] = holder_process) -> dict[str, Any]:
    """A write to a bucket of the directory namespace whose holder, a process of its own
    (`target`), was killed with SIGKILL: its time to its first answer, the code that answer
    names, and whether it was taken on retry within `holder_retry_s`. A first answer that
    took the write is `written`, not retried."""
    entry, spec = run.entries[DIRECTORY], own_spec(run)
    hidden = run.layouts[DIRECTORY].groups  # a group no reader is granted
    bucket = _bucket(entry, HOLDER_BASE)
    second = next(i for i in itertools.count(HOLDER_BASE + 1) if _bucket(entry, i) == bucket)
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    process = ctx.Process(
        target=target,
        args=(entry.org, entry.namespace, spec, HOLDER_BASE, hidden),
        kwargs={"configured": dict(settings), "ready": ready},
        daemon=True,
    )
    process.start()
    try:
        await _started(process, ready, "the holder")
    finally:
        process.kill()
        await asyncio.to_thread(process.join)
    doc = await asyncio.to_thread(corpus.document, spec, second)
    return await killed_write(entry, [load.entry_of(doc, load.access_group(entry, hidden))])


def holder_retry_s() -> float:
    """How long the write to a killed holder's bucket is sent again: a take of a lease
    whose holder stopped runs a TTL, then the wait it owes (`operation_take_bound_s`)."""
    return cw.operation_take_bound_s() + HOLDER_RETRY_MARGIN_S


async def killed_write(entry: content_directory.Entry, write: Sequence[cb.Entry]) -> dict[str, Any]:
    """`write` sent until it is taken or `holder_retry_s` passed: the first answer's code
    and time, and whether a retry took it."""
    started, deadline = time.monotonic(), time.monotonic() + holder_retry_s()
    first: tuple[str, float] | None = None  # a refused first answer's code and time
    while True:
        try:
            answer = await cw.submit(entry, write)
        except writer_client.WriterStarting as e:
            first = first or (str(e.extra.get("reason")), time.monotonic() - started)
            if time.monotonic() >= deadline:
                return {"code": first[0], "refused_s": first[1], "retried": False}
            await asyncio.sleep(float(e.extra.get("retry_after_s", 1)))
            continue
        if first is None:
            code = "written" if answer == [None] else "refused"
            return {"code": code, "refused_s": time.monotonic() - started, "retried": False}
        return {"code": first[0], "refused_s": first[1], "retried": answer == [None]}


async def visibility_leg(run: Run) -> dict[str, Any]:
    """The visibility section. With the embedding drain running in a process of its own,
    `VISIBLE_DOCUMENTS` documents are written into the `INGEST` namespace, in a group no
    reader is granted, with their chunks queued for embedding: each one's time from its
    write's answer until a read of the search service finds a code row of each of its
    chunks, and its write's time (`visible_writes`). Then the write to a bucket whose
    holder was killed (`holder_killed`). RuntimeError when no write was timed."""
    entry, spec = await ingest_entry(run), own_spec(run)
    group = load.access_group(entry, run.layouts[FIXED].groups)
    docs = await asyncio.to_thread(
        lambda: list(corpus.documents(spec, VISIBLE_BASE, VISIBLE_DOCUMENTS))
    )
    search, _ = await _clients(run)
    found = Visible()
    async with listening():
        async with draining():
            writes = asyncio.create_task(visible_writes(entry, docs, group, found))
            try:
                times, unseen = await vector_times(
                    found, writes, functools.partial(coded, search, entry)
                )
            finally:
                writes.cancel()
        held = await holder_killed(run)
    write_ms = [t.ms for t in found.timed]
    if not write_ms or not times:
        raise RuntimeError(f"the visibility leg timed no write: {found.refused} refused")
    print(f"visibility: {len(times)} documents, {unseen} not seen, holder {held}", flush=True)
    return {
        "vector_p50_s": load.quantile(times, 0.5),
        "vector_p99_s": load.quantile(times, 0.99),
        "documents": len(times),
        "unseen": unseen,
        "refused": found.refused,
        "write_p50_ms": load.quantile(write_ms, 0.5),
        "write_p99_ms": load.quantile(write_ms, 0.99),
        "writes_timed": len(write_ms),
        "holder_killed": held,
    }


# The replicas of the service a client reaches, by host name.
_REPLICAS = "SELECT arraySort(groupUniqArray(hostName())) AS hosts FROM {one}"
# The initial statements logged under a tag.
_TAGGED = (
    "SELECT count() AS statements FROM {log} WHERE event_date >= yesterday() "
    "AND type IN ('QueryFinish', 'ExceptionWhileProcessing') AND is_initial_query "
    "AND position(log_comment, {{tag:String}}) > 0"
)


async def services(clients: Sequence[ch.CHClient]) -> list[ch.CHClient]:
    """`clients`, each service once by its replicas' host names: two endpoints may reach
    one service, whose logs would otherwise be read twice."""
    found: dict[tuple[str, ...], ch.CHClient] = {}
    for client in clients:
        [row] = await client.query_all(_REPLICAS.format(one=_cluster("system.one")))
        found.setdefault(tuple(row["hosts"]), client)
    return list(found.values())


async def tagged_statements(clients: Sequence[ch.CHClient], tag: str) -> int:
    """The initial statements under `tag` every replica of each of `clients`' services
    logged, read once each has flushed its logs."""
    total = 0
    for client in clients:
        [row] = await flushed_rows(
            client, _TAGGED.format(log=_cluster("system.query_log")), {"tag": tag}
        )
        total += int(row["statements"])
    return total


async def statement_leg(run: Run) -> dict[str, int]:
    """The statements section, by rung L's counter (`statement_counts`) on the rung's
    shard: its searches in the fixed layout's groups, gets of documents of the first
    namespace the load wrote that landed, and its writes into the `INGEST` namespace. A
    call's statements are those every replica of the shard's services and of the cell's
    logged."""
    entry = await ingest_entry(run)
    clients = await services([*await _clients(run), ch.get_client()])
    counted = functools.partial(tagged_statements, clients)
    landed = await load.live_versions(run.entries[FIXED], run.gets)
    with load.generator_embeds(run.source.queries):
        return await statement_counts(
            entry,
            own_spec(run),
            run.layouts[FIXED],
            STATEMENT_BASE,
            run.source.queries,
            [d for d in run.gets if d in landed],
            counted,
        )


# Each statement the passes' tags sent from a time on, from every replica of a service.
_PASS_STATEMENTS = (
    "SELECT log_comment AS tag, query_kind AS kind, query, query_duration_ms AS ms, "
    "toUnixTimestamp64Micro(query_start_time_microseconds) AS start_us, "
    "toUnixTimestamp64Micro(event_time_microseconds) AS end_us, "
    "(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds']) / 1e6 "
    "AS cpu_s FROM {log} WHERE event_date >= yesterday() AND type = 'QueryFinish' "
    "AND is_initial_query AND multiSearchAny(log_comment, {{tags:Array(String)}}) "
    "AND toUnixTimestamp64Micro(query_start_time_microseconds) >= {{since:Int64}}"
)
# Each part, and part version, the shard's tables gained from a time on, with the CPU a
# mutation's rewrite of it took.
_PASS_PARTS = (
    "SELECT table, event_type AS event, part_name AS part, "
    "toUnixTimestamp64Micro(event_time_microseconds) AS at_us, "
    "(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds']) / 1e6 "
    "AS cpu_s FROM {log} WHERE event_date >= yesterday() AND database = {{database:String}} "
    "AND event_type IN ('NewPart', 'MutatePart') "
    "AND toUnixTimestamp64Micro(event_time_microseconds) >= {{since:Int64}}"
)
# Each table's merges over every row the part log holds of the shard: rows read, seconds.
_MERGES = (
    "SELECT table, sum(read_rows) AS rows, sum(duration_ms) / 1000 AS seconds FROM {log} "
    "WHERE database = {{database:String}} AND event_type = 'MergeParts' "
    "AND table IN {{tables:Array(String)}} GROUP BY table"
)
# A superseded version's rows left in a table.
_VERSION_ROWS = (
    "SELECT count() AS n FROM {table} WHERE content_version IN {{versions:Array(UInt64)}} "
    "AND org_id = {{org_id:UInt64}} AND ns_id = {{ns_id:UInt64}}"
)
# On each replica, the cached keys whose file segments no object on a disk names: keys of
# parts gone.
_STALE_KEYS = "SELECT sum(stale) AS stale FROM {replicas}"
_STALE_ON_REPLICA = (
    "SELECT count() AS stale FROM (SELECT DISTINCT key FROM system.filesystem_cache "
    "WHERE cache_path NOT IN (SELECT arrayJoin(cache_paths) FROM system.remote_data_paths))"
)
_CACHED = "SELECT cache_name, key FROM system.filesystem_cache LIMIT 1"
_LIFETIME = (
    "SELECT toFloat64(value) AS s FROM system.merge_tree_settings WHERE name = 'old_parts_lifetime'"
)
_NAME = re.compile(r"[A-Za-z0-9_-]+")


@dataclass(frozen=True)
class PassStatement:
    """A statement of the masking or compaction pass: its tag, the table it deletes from
    when it is a lightweight delete (None for any other), its span on the server's clock,
    its time and its CPU."""

    tag: str
    table: str | None
    start_us: int
    end_us: int
    seconds: float
    cpu_s: float


@dataclass(frozen=True)
class PartEvent:
    """A part a table gained (`NewPart`) or a part version a mutation wrote (`MutatePart`),
    when, and the CPU the mutation's rewrite took."""

    table: str
    event: str
    part: str
    at_us: int
    cpu_s: float


def pass_statement(row: Mapping[str, Any]) -> PassStatement:
    table = load.deleted_table(str(row["query"])) if row["kind"] == "Delete" else None
    return PassStatement(
        str(row["tag"]),
        table,
        int(row["start_us"]),
        int(row["end_us"]),
        float(row["ms"]) / 1000,
        float(row["cpu_s"]),
    )


def part_event(row: Mapping[str, Any]) -> PartEvent:
    table, event, part = str(row["table"]), str(row["event"]), str(row["part"])
    return PartEvent(table, event, part, int(row["at_us"]), float(row["cpu_s"]))


def mask_figures(
    statements: Sequence[PassStatement], parts: Sequence[PartEvent], masking_s: float
) -> dict[str, Any]:
    """The erasure_passes section's masking figures, the hourly run's and the daily posting
    step's apart. A delete on a posting table (`content_postings.POSTING_TABLES`) under
    either pass's tag is the daily step's, as that step runs first in the compaction run;
    every other statement of the masking pass is the hourly run's. A delete's CPU is its
    statement's and its mutation's rewrites', the part versions it wrote those the table
    gained in its span. The hourly run's CPU a (shard, table)-hour is its CPU over the
    tables it deleted from, and its wall time the masking pass's (`masking_s`) less its
    posting deletes'; the daily step's are its deletes' CPU and time summed."""
    by_table: dict[str, list[PartEvent]] = defaultdict(list)
    hourly_cpu = daily_cpu = daily_s = masking_posting_s = 0.0
    daily = 0
    rewritten = written = 0
    for s in statements:
        masking = load.MASKING_TAG in s.tag
        events = [p for p in parts if p.table == s.table and s.start_us <= p.at_us <= s.end_us]
        cpu = s.cpu_s + sum(p.cpu_s for p in events if p.event == "MutatePart")
        if s.table in POSTING_TABLES:
            daily += 1
            daily_cpu += cpu
            daily_s += s.seconds
            masking_posting_s += s.seconds if masking else 0.0
            continue
        if not masking:
            continue
        hourly_cpu += cpu
        if s.table is None:
            continue
        by_table[s.table] += events
        if s.table in MASKED_PATCHED:
            written += sum(p.event == "NewPart" and p.part.startswith("patch") for p in events)
            rewritten += sum(p.event == "MutatePart" for p in events)
    hours = [
        {"table": t, "part_versions": len({p.part for p in events})}
        for t, events in sorted(by_table.items())
    ]
    return {
        "hours": hours,
        "masking_cpu_s": hourly_cpu / len(hours) if hours else None,
        "masking_s": masking_s - masking_posting_s,
        "daily_mask_cpu_s": daily_cpu if daily else None,
        "daily_mask_s": daily_s if daily else None,
        "patch_parts": {
            "tables": list(MASKED_PATCHED),
            "written": written,
            "rewritten_parts": rewritten,
        },
    }


async def pass_logs(
    writer: ch.ContentShardClient, clients: Sequence[ch.CHClient], database: str, since_us: int
) -> tuple[list[PassStatement], list[PartEvent]]:
    """The passes' statements from `since_us` on, logged by every replica of the writer
    service, which runs them, and the parts the shard's tables gained since, from every
    replica of each of `clients`' services."""
    sql = _PASS_STATEMENTS.format(log=_cluster("system.query_log"))
    statements = await flushed_rows(writer, sql, {"tags": list(PASS_TAGS), "since": since_us})
    parts: list[PartEvent] = []
    sql = _PASS_PARTS.format(log=_cluster("system.part_log"))
    for client in clients:
        rows = await flushed_rows(client, sql, {"database": database, "since": since_us})
        parts += [part_event(r) for r in rows]
    return sorted(map(pass_statement, statements), key=lambda s: s.start_us), parts


async def flushed_rows(
    client: ch.CHClient, sql: str, params: dict[str, Any]
) -> list[dict[str, Any]]:
    """`sql`'s rows once every replica of `client`'s service flushed its logs."""
    await client.execute(f"SYSTEM FLUSH LOGS ON CLUSTER '{settings.ch_cluster}'")
    return await client.query_all(sql, params)


async def version_rows(
    client: ch.ContentShardClient,
    entry: content_directory.Entry,
    versions: Sequence[int],
    *,
    patched: bool = True,
) -> int:
    """The rows of `versions` in the tables of `MASKED_PATCHED`, read applying their patch
    parts, or with `patched` false as a read that applies none reads them; as many versions
    a read as fit one form field."""
    total = 0
    for part in ch_params.chunks(sorted(versions)):
        params = {"versions": part, "org_id": entry.org_id, "ns_id": entry.ns_id}
        for table in MASKED_PATCHED:
            [row] = await client.query_all(
                _VERSION_ROWS.format(table=table),
                params,
                settings={"apply_patch_parts": int(patched)},
            )
            total += int(row["n"])
    return total


async def merge_rates(clients: Sequence[ch.CHClient], database: str) -> dict[str, float]:
    """The merges of each of `MERGE_TABLES` in rows read a thread-second, over every merge
    the part logs of `clients`' services' replicas hold of the shard: a merge runs on one
    thread. A table with no merge logged has none."""
    rows: Counter[str] = Counter()
    seconds: defaultdict[str, float] = defaultdict(float)
    for client in clients:
        sql = _MERGES.format(log=_cluster("system.part_log"))
        params = {"database": database, "tables": list(MERGE_TABLES)}
        for r in await flushed_rows(client, sql, params):
            rows[str(r["table"])] += int(r["rows"])
            seconds[str(r["table"])] += float(r["seconds"])
    return {t: rows[t] / seconds[t] for t in MERGE_TABLES if seconds[t] > 0}


async def parts_lifetime_s(client: ch.CHClient) -> float:
    """`old_parts_lifetime` as the service reads it: how long a replaced part stays."""
    [row] = await client.query_all(_LIFETIME)
    return float(row["s"])


async def cache_keys(clients: Sequence[ch.CHClient]) -> tuple[int, bool | None]:
    """The cached keys of parts gone, over every replica of each of `clients`' services,
    read before any drop; then whether a drop of a cached key is accepted, None when no
    read found a cached key. A read and a drop each run on the replica the endpoint sends
    them to: a read may find no key on one replica while another caches some, and a drop
    refuses a key its replica does not hold. Each service is tried up to
    `CACHE_DROP_TRIES` times, each with a key read again."""
    stale = 0
    replicas = _cluster(f"view({_STALE_ON_REPLICA})")
    for client in clients:
        [row] = await client.query_all(_STALE_KEYS.format(replicas=replicas))
        stale += int(row["stale"] or 0)
    refused: Exception | None = None
    for client in clients:
        for _ in range(CACHE_DROP_TRIES):
            found = await client.query_all(_CACHED)
            if not found:
                continue
            cache, key = str(found[0]["cache_name"]), str(found[0]["key"])
            if not (_NAME.fullmatch(cache) and _NAME.fullmatch(key)):
                raise ValueError(f"a cache key the drop cannot name: {cache!r} {key!r}")
            try:
                await client.execute(f"SYSTEM DROP FILESYSTEM CACHE '{cache}' KEY `{key}`")
            except Exception as e:  # noqa: BLE001 — a refused drop is the figure, not a failed leg
                refused = e
                continue
            return stale, True
    if refused is None:
        return stale, None
    print(f"the cache-key drop was refused: {refused}", file=sys.stderr)
    return stale, False


async def masking_from_now(writer: ch.ContentShardClient, shard: int) -> None:
    """Each active namespace of `shard` with its masking watermark at the recount's settle
    time ago, where a masking run that had just run would leave it: the leg's timed run then
    stages the versions whose head rows were inserted since, as an hourly run stages its
    hour, not every version of the load. Each mark keeps the nonce a run would
    (`content_masking.starts_from`), so the run does not go back to where a training of the
    load began."""
    found = await content_masking.placements(writer, shard)
    marks = await content_passes.marks(writer, [content_passes.MASKING, content_passes.TRAINING])
    settle = timedelta(seconds=settings.knowledge_content_recount_settle_s)
    upto = await content_passes.now(writer) - settle
    rows = []
    for e in found.active:
        since, nonce = content_masking.starts_from(marks, (e.org_id, e.ns_id))
        names = {"org": e.org, "namespace": e.namespace}
        at = max(upto, since)
        rows.append(
            content_passes.mark_row(e.org_id, e.ns_id, names, content_passes.MASKING, at, nonce)
        )
    await content_passes.write_marks(writer, rows)


async def erasure_leg(run: Run) -> dict[str, Any]:
    """The erasure_passes section. The shard's masking watermarks are moved to the leg's
    start (`masking_from_now`), then one document in `ENDED_EVERY` of the directory
    namespace the load wrote has its live version ended, half deleted and half superseded
    by a new version; once they are past the recount's settle time, up to which the pass
    stages heads, the masking pass runs on the shard, then the compaction pass. Its figures
    come from the passes' statements and the parts the tables gained (`mask_figures`); the
    superseded versions' rows in the patched tables read before the masking pass, after it
    and after the compaction with no patch part applied; whether a patch part still masks a
    part; once `old_parts_lifetime` and `CACHE_MARGIN_S` passed, the cached keys of parts
    gone and a cache-key drop (`cache_keys`); and the merge rates (`merge_rates`)."""
    entry, spec = run.entries[DIRECTORY], own_spec(run)
    shard = entry.shard_ids()[0]
    search, writer = await _clients(run, DIRECTORY)
    clients = await services([search, writer])
    [row] = await writer.query_all("SELECT currentDatabase() AS db")
    database = str(row["db"])
    live = await load.live_versions(entry, [d for d, _ in run.ended[1::2]])

    def drawn() -> list[corpus.Document]:
        return [
            replace(corpus.document(spec, SUPERSEDING_BASE + d), index=d, directory=directory)
            for d, directory in run.ended[1::2]
            if d in live
        ]

    superseding = await asyncio.to_thread(drawn)
    if not superseding:
        raise RuntimeError("the erasure leg found no live version to supersede")
    await masking_from_now(writer, shard)
    ended = await load.end_versions(entry, {corpus.uri_of(d) for d, _ in run.ended[::2]})
    if not ended:
        raise RuntimeError("the erasure leg deleted no version")
    for part in itertools.batched(superseding, run.args.batch):
        await load.write_batch(entry, part, run.layouts[DIRECTORY], upserts=True)
    old = [live[d.index] for d in superseding]
    # A second past the settle time, so the servers' clock puts the heads before the cutoff.
    await asyncio.sleep(settings.knowledge_content_recount_settle_s + 1)
    before = await version_rows(search, entry, old)
    since = await load.server_now_us(writer)
    started = time.monotonic()
    await masking_pass(shard)
    masking_s = time.monotonic() - started
    after = await version_rows(search, entry, old)
    # A task of its own: the pass sets its query tag on the context it runs in. The shortest
    # bound makes the shard's rewrite due.
    bound = settings.content_compaction_interval_hours
    await asyncio.create_task(
        content_compaction.compact_shard(shard, content_compaction.Result(), bound)
    )
    left = await version_rows(search, entry, old, patched=False)
    folded = not any([await content_passes.patched_parts(writer, t) for t in MASKED_PATCHED])
    statements, parts = await pass_logs(writer, clients, database, since)
    section = mask_figures(statements, parts, masking_s)
    section["patch_parts"] |= {"applied": before > 0 and after == 0, "folded": folded}
    section |= {
        "ended": {"deleted": ended, "superseded": len(superseding)},
        "compacted_left": left,
        "merge_rates": await merge_rates(clients, database),
    }
    await asyncio.sleep(await parts_lifetime_s(writer) + CACHE_MARGIN_S)
    section["stale_cache_keys"], section["cache_drop_accepted"] = await cache_keys(clients)
    print(f"erasure passes: {section}", flush=True)
    return section


# --- the services -------------------------------------------------------------------------
async def drop_services(
    org: str, services: Sequence[str], transport: httpx.AsyncBaseTransport | None = None
) -> list[str]:
    """Each of `services` stopped, then deleted through the ClickHouse Cloud API one at a
    time, the last named first, each gone before the next is deleted: Cloud deletes a
    service after the call answers and a warehouse's first service only once its others
    are gone, so a delete it refused is tried again once another is gone. The ids left
    standing."""
    left = []
    auth = (os.environ.get(CLOUD_KEY[0], ""), os.environ.get(CLOUD_KEY[1], ""))
    async with httpx.AsyncClient(
        base_url=f"{CLOUD_API}/organizations/{org}", auth=auth, timeout=60, transport=transport
    ) as http:
        stopped = []
        for service in services:
            try:
                await _stop(http, service)
                stopped.append(service)
            except Exception as e:  # noqa: BLE001 — one service left must not keep the others up
                print(f"service {service}: {type(e).__name__}: {e}", file=sys.stderr)
                left.append(service)
        pending = stopped[::-1]
        while pending:
            refused: dict[str, Exception] = {}
            for service in pending:
                try:
                    await _delete(http, service)
                    print(f"dropped service {service}", file=sys.stderr)
                except Exception as e:  # noqa: BLE001 — tried again once another is gone
                    refused[service] = e
            if len(refused) == len(pending):
                for service, error in refused.items():
                    print(f"service {service}: {type(error).__name__}: {error}", file=sys.stderr)
                    left.append(service)
                break
            pending = list(refused)
    return left


async def _stop(http: httpx.AsyncClient, service: str) -> None:
    (await http.patch(f"/services/{service}/state", json={"command": "stop"})).raise_for_status()
    await _until(http, service, "stopped", STOP_WAIT_S)


async def _delete(http: httpx.AsyncClient, service: str) -> None:
    """`service` deleted and gone: Cloud terminates it after the call answers."""
    (await http.delete(f"/services/{service}")).raise_for_status()
    await _until(http, service, "terminated", DELETE_WAIT_S)


async def _until(http: httpx.AsyncClient, service: str, state: str, wait_s: float) -> None:
    """Until `service` is in `state`, read every `STATE_POLL_S`, a service the API no
    longer finds being `terminated`; TimeoutError past `wait_s`."""
    deadline = time.monotonic() + wait_s
    while True:
        r = await http.get(f"/services/{service}")
        if r.status_code == httpx.codes.NOT_FOUND and state == "terminated":
            return
        r.raise_for_status()
        if r.json()["result"]["state"] == state:
            return
        if time.monotonic() > deadline:
            raise TimeoutError(f"service {service} was not {state} in {wait_s:.0f} s")
        await asyncio.sleep(STATE_POLL_S)


def drop_refusal(results: Mapping[str, Any]) -> str | None:
    """Why `drop_kept` may not run on a run's results: it kept no services, or no key."""
    if "kept" not in results:
        return "the run kept no services"
    return key_refusal()


async def drop_kept(results: dict[str, Any]) -> list[str]:
    """The services a run kept (`--keep-services`) stopped and deleted, and the hours since
    it ended, or since the last drop, added to its spend at its price; the ids left
    standing, which stay kept from now, so a later drop finds them and logs only its own
    hours. Their endpoints are not kept: a suite needs every service, some of which are
    gone."""
    kept = results.pop("kept")
    now = time.time()
    hours = (now - kept["at"]) / 3600
    spent = _spend("services kept for the rung's suites", hours, kept["hourly_usd"])
    results["spend"] = [*(results.get("spend") or []), spent]
    print(f"spend: {spent['dollars']:,.2f} dollars over {hours:.2f} h kept", file=sys.stderr)
    left = await drop_services(kept["cloud_org"], kept["services"])
    if left:
        results["kept"] = {
            "cloud_org": kept["cloud_org"],
            "services": left,
            "hourly_usd": kept["hourly_usd"],
            "at": now,
        }
    return left

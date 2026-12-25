"""The class run of the documents-at-scale harness: per vector class, the measurements
that set each vector search method's settings at a capacity class, taken on a listed
corpus under the load test's mix, and the plan that stores them as the settings.

A capacity class (`--capacity-class`) is the size a deployment is sized for: `10m` holds
up to ten million vectors with a largest collection of three million, `100m` up to a
hundred million with a largest of thirty million, each over up to 10,000 namespaces. A
scoped class (memory, code, conversations, entities, tracker, other) is loaded at ten
times its largest expected scope (`SCOPED`).

Admission. Only a listed corpus of real vectors at its own width is evidence
(`admits`): random vectors rank no neighbour a graph can miss and need no over-fetch.
With `--admission` a corpus that does not admit stops the run (exit 3), and so does
`--apply-settings`; without them the run goes on and every row says "not evidence". The
report's header records the class, the reference shape, the corpus, its width and rows,
the server's build and the spend: the provider cost of the bench org's calls since the
start, the compute at `--compute-usd-per-hour` over the run's hours, and the cap. Once
the spend reaches `--spend-cap-usd` the leg in progress stops, and its row and every
later one are withheld.

The legs (`LEGS`), each a row per class or per measurement with a verdict:

- `codes-grid`: per class and per codec the running ClickHouse accepts, a scratch copy of
  the class's largest scope with the column re-declared under that codec, searched at
  each shortlist multiplier of `GRID_MULTIPLIERS` (at least the shortlist floor's) against
  the exact scan of the same rows. A cell passes at a mean recall@10 of 0.99 with no
  probe under 0.95; the chosen cell is the passing one of least median CPU. It stores
  `vector_codes_first_multiplier_<class>`; a class with no passing cell plans its default
  method `exact`. The codec is fixed when a table is created, so it is reported only.
- `thresholds`: a ladder of scopes per class, each searched by the class's codes-first
  statement 300 times at 4 a second beside the load mix; straight lines fitted to CPU
  and p95 against rows give the rows where either reaches the class's target, the lower
  rounded down to 10,000 and stored as `vector_method_threshold_<class>`. A fit with R²
  under 0.9 is unresolved and stores nothing.
- `graph`: the graph's loaded bytes per quantization against the block model, the
  documents graph's recall and cost over `vector_hnsw_ef_search` x
  `vector_hnsw_rescore_multiplier` (stored: the cheapest passing cell), the cold-load
  time, the merge-rebuild CPU and the parts a scope's graph takes.
- `ivf`: the probe-list method's settings, when the server serves the method.
- `part-budget`: the planning and restart-load time of a scratch graph table at 500 to
  5,000 parts; stores the most parts planned within 25 ms and attached within 60 s as
  `vector_index_part_budget`.
- `min-chunks`: the documents ladder rung where a graph first beats the scan on CPU and
  p95, stored as `knowledge_vector_index_min_chunks`.
- `metadata-filter`: filtered searches keeping 10%, 1% and 0.1% of the largest documents
  scope on its graph, beside the mix, over `vector_filter_postfilter_min_share` x
  `vector_filter_fetch_multiplier`; no graph statement may ask for more than
  `vector_index_candidate_ceiling` rows.
- `concurrency`: scoped reads with and without concurrent reading, when the server has
  `vector_scan_concurrent_read_min_rows`; the default is kept only where it is faster.
- `scoped`: each scoped class at ten times its largest scope, beside the mix, against
  its latency and CPU bars, and the memory write's statements against the conflict bar.
- `ivf-vs-scan`: at class `100m` only, the probe-list method against the codes scan.
- `stored-bytes`: the documents harness's leg of that name, when this checkout has it.
- `lexical`: keyword searches of the largest documents scope, past the pruning
  threshold, beside the mix, against their p95 and CPU bars; and each query's top 50
  against the same search with every posting scored, run alone with the threshold
  raised out of reach. Queries of the scope's most posted terms must come back capped.
- `literal`: the plan of a literal filter on each part of the largest documents scope
  must skip granules through the content text index, and literal searches beside the
  mix must read it, against their p95 bar.
- `cold`: graph and scan scopes searched beside the mix, warm, then after the restart
  hook restarted one replica and then every replica at once: per method, the p95 and
  CPU over the phase, and those of the searches that read a cold graph; each graph
  scope's warm-up time, the disk reads, and the page-cache share the most searched
  namespaces' vectors need.
- `backfill`: an hour of documents at a hundred thousand an hour beside the mix into a
  new namespace set to `hnsw` before its first write: the rate, its one build through
  the staging table during the writes, the other graphs left intact and searched within
  their bar, and the merge CPU of a steady write after. The namespace is erased when the
  leg ends.

The `cold` and `backfill` legs wait for passes of the vector index worker, which builds
graphs and warms them again after a restart: both are withheld while no process runs it.

Settings. Each leg's measured values form a plan (`plan`): a live setting is written
through `POST /v1/admin/settings.set` with the value in force as `expected`, so a change
made during the run is never overwritten and every write shows in the settings history;
a restart setting is merged into `--settings-file`, the YAML settings file; a value rendered
into a table's DDL is reported only. Without `--apply-settings` the plan is printed and
nothing changes. A sweep restores each setting it moved in a `finally`.

Scratch tables live in the database `loom_bench`, dropped by their exact names on exit.
Scopes are namespaces of the bench org and stay for later runs.

The restart hook. `--restart-command` is the operator's command, run once per name of
`--replicas` with `{replica}` replaced by it: it must restart that ClickHouse replica,
drop its host's page cache, and exit 0 once ClickHouse answers again. The bench takes
the names from `--replicas` alone, never from the cluster. Without both, the cold rows
are withheld; a command without `{replica}`, one a shell cannot split, or either flag
without the other, refuses the setup.

The legs read `system.query_log` and `system.part_log` over every replica of the
server's cluster (`ch_cluster`), since a statement or a merge is logged on the replica
that ran it; with no cluster the bench's ClickHouse knows, the connected server's alone.

After the legs, the report's `admission` lists every row's verdict; `admits_class` is
true only when every leg ran on an admitting corpus and every row that counts passed. A
row that does not count says `applies: false`: it runs at another class, has nothing to
measure in this build, or compares with no bar.

Exit 0 when every row that counts passes, 1 on a failed or unresolved row, 2 when the
server, a token or the store refuses the setup, 3 for a refused admission, a withheld
run or a run in which no row counts. A row that does not count leaves the exit status
alone.

    PYTHONPATH=$PWD .venv/bin/python bench/documents_scale_class.py --capacity-class 10m \\
        --corpus <listed> --corpus-dir <dir> --dim <width> --spend-cap-usd 1500 \\
        --tokens tokens.json --admission
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import math
import os
import random
import re
import shlex
import statistics
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Any, Final, Literal, get_args

import httpx
from clickhouse_connect.driver.exceptions import ClickHouseError

from bench import documents_scale as ds
from bench import documents_scale_corpus as cf
from bench import documents_scale_load as dsl
from bench._gate import Verdict, worst
from bench.scale_load import (
    BASE_TS,
    EMBED_MODEL,
    LoopResult,
    _env,
    _pct,
    _save,
    bar_verdict,
    ch_client,
    ch_kwargs,
    flush_logs,
    op_reads,
    open_loop_at,
    rate_shortfall,
    saturated_qps,
    schedule,
)
from server.core.bm25 import MIN_TERM_LEN
from server.core.event_source import ALL_EVENTS
from server.core.schema import vector_index_ddl
from server.core.schema.vector_codec_ddl import CODEC_SETTING
from server.core.vectors.index import arena
from server.core.vectors.index.budget import CACHE_BYTES
from server.core.vectors.index.classes import VECTOR_CLASSES, VectorClass
from server.core.vectors.index.domain import neighbours_found
from server.core.vectors.search_settings import shortlist_multiplier
from server.knowledge.domain.bm25_prune import POSTINGS_PER_BLOCK
from server.knowledge.domain.documents import MAX_SEARCH_TOP_K
from server.knowledge.domain.search_match import inner_tokens
from server.knowledge.domain.vector_index import DOCUMENT_INDEX

ClassName = Literal["10m", "100m"]
CAPACITY_CLASSES: Final[tuple[ClassName, ...]] = get_args(ClassName)


@dataclass(frozen=True)
class ClassSize:
    """A capacity class: the vectors it holds, its largest collection and namespaces."""

    vectors: int
    largest: int
    namespaces: int


CLASS_SIZES: Final[Mapping[ClassName, ClassSize]] = MappingProxyType(
    {
        "10m": ClassSize(10_000_000, 3_000_000, 10_000),
        "100m": ClassSize(100_000_000, 30_000_000, 10_000),
    }
)


@dataclass(frozen=True)
class ScopedTarget:
    """A scoped class's largest expected scope and the bars on its vector statement at
    ten times it: p95 and CPU seconds per search."""

    largest: int
    p95_ms: float
    cpu_s: float


SCOPED: Final[Mapping[VectorClass, ScopedTarget]] = MappingProxyType(
    {
        "memory": ScopedTarget(250_000, 250.0, 0.5),
        "code": ScopedTarget(1_000_000, 1500.0, 1.0),
        "conversations": ScopedTarget(100_000, 250.0, 0.5),
        "entities": ScopedTarget(1_000_000, 250.0, 0.5),
        "tracker": ScopedTarget(1_000_000, 250.0, 0.5),
        "other": ScopedTarget(1_000_000, 250.0, 0.5),
    }
)
SCOPED_TIMES: Final = 10  # the scoped leg's scope against the largest expected one
VECTOR_P95_MS: Final = 250.0  # a warm vector statement's p95
DOCUMENTS_CPU_S: Final = 1.0  # a documents vector statement's CPU per search
CONFLICT_CPU_S: Final = 0.2  # a memory write's conflict read

LEGS: Final = (
    "codes-grid",
    "thresholds",
    "graph",
    "ivf",
    "part-budget",
    "min-chunks",
    "metadata-filter",
    "concurrency",
    "scoped",
    "ivf-vs-scan",
    "stored-bytes",
    "lexical",
    "literal",
    "cold",
    "backfill",
)
BENCH_DB: Final = "loom_bench"
AGENT: Final = "bench-agent"
TOP_K: Final = 10
QUERIES: Final = 200
# The recall rules: a mean of 0.95, and the probe rule, a mean of 0.99 with no probe
# under 0.95.
RECALL_MEAN: Final = 0.95
PROBE_MEAN: Final = 0.99
PROBE_MIN: Final = 0.95
GRID_MULTIPLIERS: Final = (3, 5, 10, 30, 100)
CODECS: Final = ("rabitq", "turboquant")
LADDER: Final = (50_000, 200_000, 500_000, 1_000_000, 2_000_000, 4_000_000)
LADDER_SEARCHES: Final = 300
LADDER_RATE: Final = 4.0
FIT_R2: Final = 0.9
THRESHOLD_STEP: Final = 10_000
THRESHOLD_BOUNDS: Final = (10_000, 50_000_000)  # vector_method_threshold_<class>'s
GRAPH_EF: Final = (64, 128, 256, 512)
GRAPH_RESCORE: Final = (4, 8, 16)
GRAPH_PARTS: Final = 8
LOADED_BAND: Final = 0.05
IVF_PROBES: Final = (16, 32, 64, 128)
IVF_CODES: Final = (10, 20, 50)
IVF_CLUSTER_ROWS: Final = (5_000, 10_000, 20_000)
PART_COUNTS: Final = (500, 1_000, 2_500, 5_000)
PLANNING_MS: Final = 25.0  # a tenth of the warm vector statement's p95
ATTACH_S: Final = 60.0
PLANNING_PROBES: Final = 50
FILTER_SHARES: Final = (0.1, 0.01, 0.001)
FILTER_QUERIES: Final = 100
FILTER_P95_MS: Final = 1500.0
POSTFILTER_SHARES: Final = (0.1, 0.2, 0.3, 0.5)
FILTER_FETCH: Final = (5, 10, 20)
CONCURRENCY_ROWS: Final = (100_000, 1_000_000)
CONCURRENCY_CLIENTS: Final = (1, 4, 16)
CONCURRENCY_SEARCHES: Final = 50
CONCURRENT_SETTING: Final = "vector_scan_concurrent_read_min_rows"
CONCURRENT_STATEMENT: Final = "merge_tree_min_rows_for_concurrent_read"
SCOPED_RATE: Final = 2.0
CONFLICT_RATE: Final = 0.2
SATURATION_RATES: Final = (1.0, 2.0, 4.0, 8.0, 16.0, 32.0)
SATURATION_S: Final = 60.0
POLL_S: Final = 30.0
MAX_IN_FLIGHT: Final = 128
SPEND_CAP: Final = "spend cap reached"
NOT_EVIDENCE: Final = "not evidence"
ADMISSION: Final = "a class run for admission needs a listed corpus with real vectors"
IVF_PROBES_SETTING: Final = "vector_ivf_probes"
MIN_CHUNKS_SETTING: Final = "knowledge_vector_index_min_chunks"
NOT_AT_CLASS: Final = "runs at class 100m only"
# The keyword legs: a page of 50 hits, 2 searches a second, the pruned search's bars,
# and the literal search's.
LEXICAL_TOP_K: Final = 50
LEXICAL_RATE: Final = 2.0
LEXICAL_P95_MS: Final = 500.0
LEXICAL_CPU_MS: Final = 1000.0
LITERAL_P95_MS: Final = 300.0
PRUNE_SETTING: Final = "knowledge_bm25_prune_min_chunks"
CAPPED_SETTING: Final = "knowledge_bm25_capped_blocks_max"
NEVER_PRUNED: Final = 2_147_483_647  # past any namespace's chunks: every posting is scored
TEXT_MERGES_SETTING: Final = "knowledge_text_index_merges"
LITERAL_OFF: Final = "literal package off: set knowledge_text_index_merges and restart"
LITERAL_PATHS: Final = ("index", "scan")
# Scores the same terms sum to in another order differ in their last bits.
SCORE_REL_TOL: Final = 1e-6
# The stop words: the scope's most posted terms among the words most chunks of a sample
# of it hold, whatever the corpus's language. Each must hold more postings than a capped
# term may read.
STOP_WORD_COUNT: Final = 10
STOP_CANDIDATES: Final = 3 * STOP_WORD_COUNT
STOP_SAMPLE_CHUNKS: Final = 10_000
STOP_QUERIES: Final = 10
# The cold leg: its searches a second, the warm baseline, the status samples and the
# vector leg's bar while graphs are cold; the scan scope searched beside the graph's.
COLD_RATE: Final = 4.0
COLD_BASELINE_S: Final = 300.0
COLD_SAMPLE_S: Final = 5.0
COLD_P95_MS: Final = 1000.0
COLD_SCAN_ROWS: Final = 1_000_000
COLD: Final = "cold"
NO_HOOK: Final = "no restart hook"
HOT_SHARE: Final = 0.8  # the most searched namespaces taking this share are the hot ones
# The worker whose passes build graphs and warm them again after a restart, and the
# workers.status states of a worker some process passes.
INDEX_WORKER: Final = DOCUMENT_INDEX.worker
RUNNING: Final = ("healthy", "degraded")
# The load mix's own back-fill stream, at its design rate.
MIX_BACKFILL_DOCS_PER_S: Final = 100_000 / 3600
# The back-fill leg: its rate and length, the searches of the other graph scopes and
# their bar, the samples, the window a graph read must show in, and the steady write.
BACKFILL_DOCS_PER_HOUR: Final = 100_000
BACKFILL_S: Final = 3600.0
BACKFILL_SEARCH_RATE: Final = 1.0
BACKFILL_SAMPLE_S: Final = 60.0
SEARCH_P95_MS: Final = 1500.0
GRAPH_WINDOW_S: Final = 300
STEADY_S: Final = 1800.0
# A system log's rows from the epoch second `{s:UInt32}` on, and up to `{u:UInt32}`,
# bounded on the log's sort key `(event_date, event_time)` so a read skips older parts.
LOGGED_SINCE: Final = (
    "event_date >= toDate(toDateTime({s:UInt32})) AND event_time >= toDateTime({s:UInt32})"
)
LOGGED_UNTIL: Final = (
    "event_date <= toDate(toDateTime({u:UInt32})) AND event_time <= toDateTime({u:UInt32})"
)
NO_COPY_BACKFILL: Final = "no copy back-fill in this build: nothing to upgrade"
UNSTAGED: Final = "the build staged no row: it ran before the first write landed"
BACKFILL_ROWS: Final = ("writes", "search", "intact", "build", "merge")


class SetupRefused(Exception):
    """The server, a token or the store refuses the run's setup (exit 2)."""


class SpendCapReached(Exception):
    """The spend reached the cap: no leg goes on."""


class NotBuilt(Exception):
    """The server under test lacks what a leg measures."""


Row = dict[str, Any]


def row(verdict: Verdict, reason: str, **figures: Any) -> Row:
    """A leg's row. A row that counts toward neither the class's admission nor the run's
    exit status carries `applies=False`: it runs at another class, has nothing to measure
    in this build, or compares with no bar."""
    return {"verdict": verdict, "reason": reason, **figures}


# --- admission ----------------------------------------------------------------------------


def admits(corpus: cf.CorpusSpec, dim: int) -> str:
    """'' when a run on `corpus` at `dim` dimensions is evidence, else why not."""
    if corpus.random:
        return "random vectors exercise no graph recall or over-fetch"
    if cf.corpora().get(corpus.name) != corpus:
        return f"{corpus.name} is not a listed corpus"
    if dim != corpus.dims:
        return f"{corpus.name} has no {dim}-dimension vectors"
    return ""


# --- recall -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Recall:
    """Recall@10 of each probe query, by key with ties (`neighbours_found`)."""

    probes: tuple[float, ...]

    @property
    def mean(self) -> float:
        return statistics.fmean(self.probes) if self.probes else 0.0

    @property
    def least(self) -> float:
        return min(self.probes, default=0.0)

    @property
    def at_floor(self) -> float:
        """The share of probes at or above the probe floor."""
        return sum(p >= PROBE_MIN for p in self.probes) / len(self.probes) if self.probes else 0.0

    def misses(self) -> list[str]:
        """The recall rules this misses: the mean, then the probe rule."""
        if not self.probes:
            return ["no probe was answered"]
        out = []
        if self.mean < RECALL_MEAN:
            out.append(f"mean recall {self.mean:.3f} is under {RECALL_MEAN}")
        if self.mean < PROBE_MEAN or self.least < PROBE_MIN:
            out.append(
                f"the probe rule wants a mean of {PROBE_MEAN} and no probe under {PROBE_MIN}: "
                f"mean {self.mean:.3f}, least {self.least:.3f}"
            )
        return out

    def figures(self) -> dict[str, float]:
        return {
            "recall_mean": round(self.mean, 4),
            "recall_least": round(self.least, 4),
            "share_at_floor": round(self.at_floor, 4),
        }


def recall_of(found: Sequence[Mapping[Any, float]], exact: Sequence[Mapping[Any, float]]) -> Recall:
    """Each probe's recall of its exact neighbours, by key with ties."""
    probes = []
    for got, want in zip(found, exact, strict=True):
        hits, wanted = neighbours_found(got, want)
        probes.append(hits / wanted if wanted else 1.0)
    return Recall(tuple(probes))


# --- the codes grid -----------------------------------------------------------------------


@dataclass(frozen=True)
class GridCell:
    """One codec and shortlist multiplier of the grid: the multiplier asked for, the one
    sent, recall, the statement's p95 and its median CPU per search."""

    codec: str
    multiplier: float
    effective: float
    recall: Recall
    p95_ms: float
    cpu_ms: float

    def figures(self) -> dict[str, Any]:
        return {
            "codec": self.codec,
            "multiplier": self.multiplier,
            "effective_multiplier": self.effective,
            **self.recall.figures(),
            "p95_ms": self.p95_ms,
            "cpu_ms": self.cpu_ms,
        }


def effective_multiplier(m: float) -> float:
    """The multiplier a codes-first read of `TOP_K` rows sends for `m`: never under the
    shortlist floor's."""
    return shortlist_multiplier(TOP_K, m)


def choose_cell(cells: Sequence[GridCell]) -> GridCell | None:
    """The passing cell of least median CPU; ties go to the smaller multiplier, then to
    `rabitq`. None when no cell passes."""
    passing = [c for c in cells if not c.recall.misses()]
    if not passing:
        return None
    return min(passing, key=lambda c: (c.cpu_ms, c.multiplier, c.codec != "rabitq"))


def grid_outcome(
    cls: VectorClass, cells: Sequence[GridCell], live_codec: str
) -> tuple[Row, list[Measured]]:
    """The class's grid row and what it stores: the chosen cell's multiplier, or with no
    passing cell the class's default method `exact`. A chosen cell on a codec other than
    the live table's is information: the codec is fixed when a table is created."""
    chosen = choose_cell([c for c in cells if c.codec == live_codec])
    better = choose_cell(cells)
    shown = [c.figures() for c in cells]
    codec = f"{live_codec} (fixed: a table's codec is set when it is created)"
    other = (
        {"other_codec": better.figures()}
        if better is not None and better.codec != live_codec and better != chosen
        else {}
    )
    if chosen is None:
        best = min(cells, key=lambda c: (-c.recall.mean, c.cpu_ms), default=None)
        name = f"vector_method_default_{cls}"
        reason = "no cell meets the recall rules: the class reads exact until an admin acts"
        if cls == "documents":
            reason = (
                "no cell meets the recall rules: namespaces with no method read exact until an "
                "admin acts; a graph's fallback still reads the codes scan"
            )
        figures = {"best": best.figures() if best else None}
        return (
            row("fail", reason, codec=codec, cells=shown, **figures, **other),
            [Measured(name, "exact", "live", "codes-grid")],
        )
    measured = Measured(
        f"vector_codes_first_multiplier_{cls}", chosen.multiplier, "live", "codes-grid"
    )
    return (
        row(
            "pass",
            f"{chosen.codec} at multiplier {chosen.multiplier:g} meets the recall rules at the "
            f"least CPU ({chosen.cpu_ms:.1f} ms a search)",
            codec=codec,
            chosen=chosen.figures(),
            cells=shown,
            **other,
        ),
        [measured],
    )


# --- the thresholds -----------------------------------------------------------------------


@dataclass(frozen=True)
class Rung:
    """One scope of the ladder: its rows, its statement's p95 and CPU per search."""

    rows: int
    p95_ms: float
    cpu_ms: float


@dataclass(frozen=True)
class Fit:
    """y = intercept + slope·x by least squares, and its R²."""

    intercept: float
    slope: float
    r2: float

    def crossing(self, y: float) -> float | None:
        """The x where the line reaches `y`; None when it never rises to it."""
        if self.slope <= 0:
            return None
        return (y - self.intercept) / self.slope


def linear_fit(xs: Sequence[float], ys: Sequence[float]) -> Fit:
    import numpy

    slope, intercept = numpy.polyfit(numpy.asarray(xs, float), numpy.asarray(ys, float), 1)
    mean = statistics.fmean(ys)
    total = sum((y - mean) ** 2 for y in ys)
    residual = sum((y - (intercept + slope * x)) ** 2 for x, y in zip(xs, ys, strict=True))
    r2 = 1.0 - residual / total if total else (1.0 if residual < 1e-12 else 0.0)
    return Fit(float(intercept), float(slope), r2)


def fit_threshold(
    rungs: Sequence[Rung], cpu_target_ms: float, p95_bar_ms: float
) -> tuple[int | None, Row]:
    """The scan threshold the ladder gives: the rows where the CPU line reaches the CPU
    target or the p95 line the p95 bar, whichever comes first, rounded down to
    `THRESHOLD_STEP`; None, with an unresolved or failed row, when the ladder gives
    none."""
    xs = [r.rows for r in rungs]
    shown = [asdict(r) for r in rungs]
    if len(rungs) < 3:
        return None, row("unresolved", "fewer than 3 rungs fit no line", rungs=shown)
    cpu = linear_fit(xs, [r.cpu_ms for r in rungs])
    p95 = linear_fit(xs, [r.p95_ms for r in rungs])
    fits = {"cpu_fit": asdict(cpu), "p95_fit": asdict(p95), "rungs": shown}
    if min(cpu.r2, p95.r2) < FIT_R2:
        return None, row("unresolved", f"ladder not linear (R² under {FIT_R2})", **fits)
    crossings = {
        what: n
        for what, n in (
            ("cpu", cpu.crossing(cpu_target_ms)),
            ("p95", p95.crossing(p95_bar_ms)),
        )
        if n is not None
    }
    if not crossings:
        return None, row("unresolved", "cost does not grow with rows over the ladder", **fits)
    binding = min(crossings, key=lambda k: crossings[k])
    n = math.floor(crossings[binding] / THRESHOLD_STEP) * THRESHOLD_STEP
    low, high = THRESHOLD_BOUNDS
    if n < low:
        return None, row("fail", f"the scan misses its {binding} target below {low:,} rows", **fits)
    n = min(n, high)
    figures = {k: round(v) for k, v in crossings.items()}
    return n, row("pass", f"{n:,} rows, bound by {binding}", threshold=n, crossings=figures, **fits)


def cpu_target_ms(cls: VectorClass) -> float:
    return 1000 * (DOCUMENTS_CPU_S if cls == "documents" else SCOPED[cls].cpu_s)


def largest_scope(size: ClassSize, cls: VectorClass) -> int:
    """The rows of the class's largest scope the run loads: the class's largest
    collection for documents, ten times the largest expected scope otherwise."""
    return size.largest if cls == "documents" else SCOPED_TIMES * SCOPED[cls].largest


def ladder(size: ClassSize, cls: VectorClass) -> list[int]:
    cap = largest_scope(size, cls)
    return [n for n in LADDER if n <= cap]


# --- the part budget, concurrency, filters, the comparison -------------------------------


@dataclass(frozen=True)
class PartTiming:
    parts: int
    planning_ms: float
    attach_s: float


def choose_part_budget(timings: Sequence[PartTiming]) -> int | None:
    """The most parts planned within `PLANNING_MS` and attached within `ATTACH_S`."""
    fit = [t.parts for t in timings if t.planning_ms <= PLANNING_MS and t.attach_s <= ATTACH_S]
    return max(fit, default=None)


def keeps_concurrent_default(default_p95_ms: float, zero_p95_ms: float) -> bool:
    """Whether the concurrent-read default stays: only where it is faster."""
    return default_p95_ms < zero_p95_ms


def statement_setting_misses(values: Iterable[str | None], expected: int) -> list[str]:
    """Statements that carry no `merge_tree_min_rows_for_concurrent_read`, or another
    value than the setting's."""
    got = list(values)
    missing = sum(v in (None, "") for v in got)
    other = sorted({v for v in got if v not in (None, "") and v != str(expected)})
    out = []
    if not got:
        out.append("no statement was read")
    if missing:
        out.append(f"{missing} statements carry no {CONCURRENT_STATEMENT}")
    if other:
        out.append(f"statements carry {CONCURRENT_STATEMENT} {', '.join(other)}, not {expected}")
    return out


_LIMIT = re.compile(r"\bLIMIT\s+(\d+)", re.IGNORECASE)


def limits_over(statements: Iterable[str], ceiling: int) -> list[int]:
    """The outermost `LIMIT` of each statement that asks for more than `ceiling` rows."""
    out = []
    for sql in statements:
        found = _LIMIT.findall(sql)
        if found and int(found[-1]) > ceiling:
            out.append(int(found[-1]))
    return out


def ivf_vs_scan_withheld(cls: ClassName) -> str:
    return "" if cls == "100m" else NOT_AT_CLASS


# --- the settings plan --------------------------------------------------------------------

Kind = Literal["live", "restart", "render"]


@dataclass(frozen=True)
class Measured:
    """A value a leg measured for a setting: `live` through the settings op, `restart`
    into the settings file, `render` (a value a table's DDL takes) reported only."""

    name: str
    value: int | float | str
    kind: Kind
    leg: str
    current: Any = None


class PlanRefused(ValueError):
    """A measured value names no setting, or a live one the settings op cannot set."""


def plan(rows: Sequence[Measured], current: Mapping[str, Any] | None = None) -> list[Measured]:
    """The settings to store, one per name (the last leg's), each with the value in
    force (`current`). Refuses a live or restart row whose name is no setting of
    `server.settings`, and a live row whose field is not LIVE."""
    from server.settings import Settings
    from server.settings._live import is_live

    fields = Settings.model_fields
    out: dict[str, Measured] = {}
    for m in rows:
        if m.kind != "render" and m.name not in fields:
            raise PlanRefused(f"{m.leg} measured {m.name}, which is no setting")
        if m.kind == "live" and not is_live(fields[m.name]):
            raise PlanRefused(f"{m.leg} measured {m.name} as live; the setting is not LIVE")
        out[m.name] = Measured(
            m.name, m.value, m.kind, m.leg, (current or {}).get(m.name, m.current)
        )
    return list(out.values())


def plan_table(planned: Sequence[Measured]) -> str:
    lines = ["name | current | measured | kind | leg"]
    lines += [f"{m.name} | {m.current} | {m.value} | {m.kind} | {m.leg}" for m in planned]
    return "\n".join(lines)


def _server_says(r: httpx.Response) -> str:
    try:
        detail = r.json().get("detail")
    except ValueError:
        detail = None
    return str(detail or r.text)[:300]


def apply(planned: Sequence[Measured], http: httpx.Client, settings_file: Path | None) -> list[Row]:
    """Store the plan. A live row is set with the value in force as `expected`: a 409
    (changed during the run) withholds it and the apply goes on; any other refusal fails
    it and stops the apply. Each set's history entry is kept. Restart rows are written
    to `settings_file`; render rows are reported only."""
    out: list[Row] = []
    stopped = ""
    restart: dict[str, Any] = {}
    for m in planned:
        named = {"name": m.name, "value": m.value, "kind": m.kind, "leg": m.leg}
        if m.kind == "render":
            out.append(row("withheld", "needs a copy or graph rebuild", **named))
            continue
        if m.kind == "restart":
            restart[m.name] = m.value
            continue
        if stopped:
            out.append(row("withheld", f"not applied: the apply stopped at {stopped}", **named))
            continue
        body = {"name": m.name, "value": m.value, "expected": m.current}
        r = http.post("/v1/admin/settings.set", json=body)
        if r.status_code == 409:
            out.append(row("withheld", "changed during the run", **named))
            continue
        if r.status_code != 200:
            stopped = m.name
            out.append(row("fail", f"{r.status_code}: {_server_says(r)}", **named))
            continue
        history = http.post("/v1/admin/settings.history", json={"name": m.name, "limit": 1})
        changes = history.json().get("changes", []) if history.status_code == 200 else []
        out.append(row("pass", "set", history=changes[:1], **named))
    unwritten = ""
    if restart and settings_file is not None:
        try:
            write_settings_file(settings_file, restart)
        except (OSError, ValueError) as e:  # a file the server would refuse is left as it is
            unwritten = str(e)
    for name, value in restart.items():
        leg = next(m.leg for m in planned if m.name == name)
        named = {"name": name, "value": value, "kind": "restart", "leg": leg}
        if settings_file is None:
            out.append(row("withheld", "no --settings-file to write it to", **named))
        elif unwritten:
            out.append(row("fail", f"not written: {unwritten}", **named))
        else:
            out.append(row("pass", f"written to {settings_file}: restart to apply", **named))
    return out


def write_settings_file(path: Path, values: Mapping[str, Any]) -> None:
    """Merge `values` into the YAML settings file at `path` (`LOOM_SETTINGS_FILE`),
    keeping every other setting it holds; a file the server would refuse is refused."""
    import yaml

    from server.settings import Settings
    from server.settings._file import VERSIONS, read_settings_file

    held: dict[str, Any] = {}
    if path.exists():
        read_settings_file(str(path), set(Settings.model_fields))
        held = dict((yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("settings") or {})
    doc = {"version": VERSIONS[-1], "settings": {**held, **values}}
    path.write_text(yaml.safe_dump(doc, sort_keys=True), encoding="utf-8")


# --- shared state -------------------------------------------------------------------------


class Scratch:
    """The scratch tables the run created in `BENCH_DB`, dropped by their exact names."""

    def __init__(self, ch: Any) -> None:
        self.ch = ch
        self.created: list[str] = []

    def create(self, name: str, ddl: str, settings: Mapping[str, Any] | None = None) -> str:
        """Create `BENCH_DB.<name>` with `ddl` (which names it) and keep its name."""
        if not re.fullmatch(r"[a-z0-9_]+", name):
            raise ValueError(f"{name!r} is no scratch table name")
        table = f"{BENCH_DB}.{name}"
        self.ch.command(f"CREATE DATABASE IF NOT EXISTS {BENCH_DB}")
        self.drop(table)
        self.ch.command(ddl, settings=dict(settings or {}))
        self.created.append(table)
        return table

    def drop(self, table: str) -> None:
        self.ch.command(f"DROP TABLE IF EXISTS {table} SYNC")

    def drop_all(self) -> None:
        """Drop every table the run created, then the database when nothing else is in
        it."""
        for table in reversed(dict.fromkeys(self.created)):
            self.drop(table)
        self.created.clear()
        left = self.ch.query(
            "SELECT count() FROM system.tables WHERE database = {db:String}",
            parameters={"db": BENCH_DB},
        ).result_rows[0][0]
        if not left:
            self.ch.command(f"DROP DATABASE IF EXISTS {BENCH_DB} SYNC")


@dataclass
class Spend:
    """The run's spend: the provider cost of the bench org's calls since the start, and
    the compute at `usd_per_hour` over the hours since."""

    cap_usd: float
    usd_per_hour: float
    started: float
    query_embedding_usd: float = 0.0
    now: float = 0.0

    @property
    def compute_usd(self) -> float:
        return self.usd_per_hour * max(0.0, self.now - self.started) / 3600

    @property
    def total_usd(self) -> float:
        return self.query_embedding_usd + self.compute_usd

    def record(self) -> dict[str, float]:
        return {
            "query_embedding_usd": round(self.query_embedding_usd, 2),
            "compute_usd_est": round(self.compute_usd, 2),
            "total_usd": round(self.total_usd, 2),
            "cap_usd": self.cap_usd,
        }


@dataclass
class ClassRun:
    """One class run: its server, store, tokens, corpus and class, what it loaded and
    created, the values earlier legs chose, and the report."""

    base_url: str
    env: dict[str, str]
    ch: Any
    cls: ClassName
    corpus: cf.CorpusSpec
    dim: int
    shape: ds.Shape
    admission: bool
    spend: Spend
    admin: dict[str, str]
    scratch: Scratch
    load: dsl.LoadRun | None = None
    mirrored: tuple[Any, cf.Reader] | str = ""
    settings: dict[str, dict[str, Any]] = field(default_factory=dict)
    measured: list[Measured] = field(default_factory=list)
    chosen: dict[str, Any] = field(default_factory=dict)
    queries: int = QUERIES
    index_wait_s: float = 4 * 3600
    scoped_s: float = 600.0
    # The restart hook (`--restart-command`, `{replica}` in it), the replicas it restarts,
    # each ClickHouse host's memory, how long the cold leg waits for warm graphs, and the
    # rate of the back-fill leg's steady write.
    restart_command: str = ""
    replicas: tuple[str, ...] = ()
    host_memory_gb: float = 0.0
    cold_wait_s: float = 1800.0
    steady_docs_per_hour: float = 10_000.0
    # The server's cluster, whose every replica the system log reads span; '' for the
    # connected server alone.
    cluster: str = ""
    out: str = ""
    result: dict[str, Any] = field(default_factory=dict)
    _queries: list[cf.Query] = field(default_factory=list)
    _pool: Any = None

    @property
    def size(self) -> ClassSize:
        return CLASS_SIZES[self.cls]

    def keep(self, path: str, value: Any) -> None:
        dsl.place(self.result, path, value)
        if self.out:
            _save(self.out, self.result)

    def charge(self) -> None:
        """Read the spend; at the cap, stop."""
        self.spend.query_embedding_usd = dsl.spent_since(self.ch, self.spend.started)
        self.spend.now = time.time()
        self.keep("spend", self.spend.record())
        if self.spend.total_usd >= self.spend.cap_usd:
            raise SpendCapReached(SPEND_CAP)

    def probes(self) -> list[cf.Query]:
        if not self._queries:
            self._queries = cf.queries(self.ch, self.corpus, self.queries)
        return self._queries

    def pool(self) -> Any:
        """A ClickHouse client with no session, which statements share from threads."""
        if self._pool is None:
            import clickhouse_connect

            self._pool = clickhouse_connect.get_client(
                **ch_kwargs(self.env),
                database="loom",
                autogenerate_session_id=False,
                settings={"max_execution_time": 0},
            )
        return self._pool

    def scope(self, cls: VectorClass, rows: int) -> str:
        """The namespace of the class's `rows`-row scope, loaded unless it is."""
        namespace = f"class-{cls}-{rows}"
        cf.load_scope(self.ch, self.corpus, cls, ds.ORG, namespace, rows, agent=AGENT)
        return namespace

    def setting(self, name: str) -> Any:
        """The value in force on the server; NotBuilt when it has no such setting."""
        if name not in self.settings:
            raise NotBuilt(f"the server has no setting {name}")
        return self.settings[name]["value"]

    def read_settings(self) -> None:
        with self.http() as http:
            r = http.post("/v1/admin/settings.list", json={})
        if r.status_code != 200:
            raise SetupRefused(f"settings.list answered {r.status_code}: {r.text[:200]}")
        self.settings = {s["name"]: s for s in r.json()["settings"]}

    def http(self) -> httpx.Client:
        return httpx.Client(base_url=self.base_url, timeout=600, headers=self.admin)

    def flushed_log(self, log: str) -> str:
        """The system log `log` over every replica of the run's cluster, after a `SYSTEM
        FLUSH LOGS` of it on that cluster: a statement or a merge is logged on the replica
        that ran it."""
        flush_logs(self.ch, log=log, cluster=self.cluster)
        if not self.cluster:
            return f"system.{log}"
        return f"clusterAllReplicas('{self.cluster}', system.{log})"

    def multiplier(self, cls: VectorClass) -> float:
        """The shortlist multiplier the codes grid chose for the class, else the
        server's."""
        name = f"vector_codes_first_multiplier_{cls}"
        return float(self.chosen.get(name, self.setting(name)))


# --- statements ---------------------------------------------------------------------------


def vector_sql(
    *,
    table: str,
    column: str,
    key: str,
    codes: bool,
    multiplier: float | None,
    comment: str,
) -> str:
    """A scope's vector statement as a search sends it: the bare distance ordered
    ascending, the codes-first settings when `codes`, and `comment` to find it in the
    query log by."""
    settings = [f"vector_search_use_quantized_codes = {int(codes)}"]
    if codes and multiplier is not None:
        settings.append(f"vector_search_index_fetch_multiplier = {multiplier:g}")
    settings.append(f"log_comment = '{comment}'")
    return (
        f"SELECT {key} AS k, cosineDistance({column}, {{q:Array(Float32)}}) AS distance "
        f"FROM {table} WHERE org = {{org:String}} AND namespace = {{ns:String}} "
        f"AND embedding_model = {{em:String}} ORDER BY distance ASC LIMIT {TOP_K} "
        f"SETTINGS {', '.join(settings)}"
    )


def base_sql(cls: VectorClass, *, codes: bool, multiplier: float | None, comment: str) -> str:
    loader = cf.SCOPE_LOADERS[cls]
    return vector_sql(
        table=f"loom.{loader.table}",
        column=loader.column,
        key=loader.key,
        codes=codes,
        multiplier=multiplier,
        comment=comment,
    )


def ranked(
    ch: Any, sql: str, run: ClassRun, namespace: str, vector: list[float]
) -> dict[str, float]:
    params = {"q": vector, "org": ds.ORG, "ns": namespace, "em": run.corpus.model}
    return {str(k): float(d) for k, d in ch.query(sql, parameters=params).result_rows}


def statement_stats(ch: Any, comments: Sequence[str], since: float) -> dict[str, dict[str, Any]]:
    """Each comment's finished statements since `since`: their durations and CPU per
    statement in milliseconds, the p95 and the median CPU, and the most rows read."""
    flush_logs(ch, log="query_log")
    rows = ch.query(
        "SELECT log_comment, groupArray(query_duration_ms), "
        "groupArray(ProfileEvents['OSCPUVirtualTimeMicroseconds'] / 1000), max(read_rows) "
        "FROM system.query_log WHERE type = 'QueryFinish' AND log_comment IN {c:Array(String)} "
        "AND event_time_microseconds >= fromUnixTimestamp64Micro({a:Int64}) GROUP BY log_comment",
        parameters={"c": list(comments), "a": int(since * 1e6)},
    ).result_rows
    out: dict[str, dict[str, Any]] = {}
    for comment, durations, cpu, read in rows:
        ms = [float(d) for d in durations]
        cpus = [float(c) for c in cpu]
        out[str(comment)] = {
            "statements": len(ms),
            "durations_ms": ms,
            "cpu_ms": cpus,
            "p95_ms": round(_pct(ms, 0.95), 1),
            "cpu_ms_median": round(statistics.median(cpus), 2) if cpus else 0.0,
            "read_rows_max": int(read or 0),
        }
    return out


async def statement_stream(
    run: ClassRun, sql: str, namespace: str, n: int, rate: float
) -> dict[str, Any]:
    """`n` of `sql` over the probe queries, open loop at `rate` a second, from threads
    of a session-less client: the loop's shortfall and the failures."""
    probes = run.probes()
    pool = run.pool()
    failed: list[str] = []

    async def one(i: int) -> None:
        q = probes[i % len(probes)]
        params = {"q": q.vector, "org": ds.ORG, "ns": namespace, "em": run.corpus.model}
        try:
            await asyncio.to_thread(pool.query, sql, parameters=params)
        except Exception as e:  # noqa: BLE001 — a failed statement is counted, never stops
            failed.append(type(e).__name__)

    times = schedule([(n / rate, rate)])
    loop = await open_loop_at(times, MAX_IN_FLIGHT, one, span_s=n / rate)
    return {"shortfall": rate_shortfall(loop), "skipped": loop.skipped, "failed": len(failed)}


def mix_plan(run: ClassRun, seconds: float, backfill_docs_per_s: float) -> dsl.Plan:
    """The load mix at its design rates, one sustained segment of `seconds`."""
    parts = tuple(dsl.segments(seconds, [], 0.0, 3.0, 10.0))
    left = max(0.0, run.spend.cap_usd - run.spend.total_usd)
    return dsl.Plan(parts, dsl.MIX, 3.0, backfill_docs_per_s, left, 512)


def under_mix[T](
    run: ClassRun,
    seconds: float,
    extra: Callable[[], Awaitable[T]],
    *,
    backfill_docs_per_s: float = MIX_BACKFILL_DOCS_PER_S,
) -> tuple[Row, T]:
    """`extra` beside the load mix for `seconds`, its back-fill at `backfill_docs_per_s`
    (0 for a leg whose own writes are the back-fill): the mix's verdict row and what
    `extra` returned. Without the mix (no load run) the row is withheld."""
    if run.load is None:
        got = asyncio.run(_alone(extra))
        return row("withheld", "the load mix did not run"), got
    plan = mix_plan(run, seconds, backfill_docs_per_s)
    report, got = asyncio.run(dsl.run_mix(run.load, plan, run.mirrored, extra))
    verdict = report.get("verdict", {})
    return (
        row(verdict.get("verdict", "withheld"), "; ".join(verdict.get("reasons", []))),
        got,
    )


async def _alone[T](extra: Callable[[], Awaitable[T]]) -> T:
    return await extra()


def mix_withholds(mix: Row) -> str:
    """Why the leg beside the mix is no evidence: the mix itself was withheld."""
    return f"the load mix was withheld: {mix['reason']}" if mix["verdict"] == "withheld" else ""


# --- searches through the server ----------------------------------------------------------


def search_body(namespace: str, text: str, **extra: Any) -> dict[str, Any]:
    return {
        "org": ds.ORG,
        "namespace": namespace,
        "query": text,
        "top_k": TOP_K,
        "search_mode": "semantic",
        "namespace_scope": "this",
        "rerank": "none",
        **extra,
    }


def hits_of(answer: Mapping[str, Any]) -> dict[str, float]:
    return {
        f"{h['source_uri']}#{h['chunk_idx']}": float(h["distance"])
        for h in answer.get("results") or []
    }


@dataclass
class Searched:
    """What a stream of searches answered: each body's hits and latency (None when it
    failed), the failures, and the op's statements per call."""

    hits: list[dict[str, float] | None]
    latency_ms: list[float | None]
    failed: dict[str, int]
    reads: dict[str, Any]
    started: float
    ended: float

    def p95(self, lo: int = 0, hi: int | None = None) -> float:
        """The p95 of the answered calls among bodies `lo` to `hi`."""
        return round(_pct([x for x in self.latency_ms[lo:hi] if x is not None], 0.95), 1)

    @property
    def p95_ms(self) -> float:
        return self.p95()


@dataclass
class Sent[T]:
    """What a stream of calls answered: when each call was sent (None for one not sent);
    what `read` kept of each answer, how long the call took and the request id the
    server answered it under (None for a call that failed or was not sent); the failures
    by status or error, the open loop's shortfall ('' when it kept its schedule), the
    window, and the stream's tag: call `i` is sent as request `<tag>-<i>`, the second
    word of its statements' log comment."""

    kept: list[T | None]
    sent_at: list[float | None]
    latency_ms: list[float | None]
    request_ids: list[str | None]
    failed: dict[str, int] = field(default_factory=dict)
    shortfall: str = ""
    started: float = 0.0
    ended: float = 0.0
    tag: str = ""

    @classmethod
    def unsent(cls, n: int, tag: str) -> Sent[T]:
        """A stream of `n` calls, none sent yet, starting now."""
        return cls(
            kept=[None] * n,
            sent_at=[None] * n,
            latency_ms=[None] * n,
            request_ids=[None] * n,
            started=time.time(),
            tag=tag,
        )

    @property
    def answered_ms(self) -> list[float]:
        return [ms for ms in self.latency_ms if ms is not None]

    def comment(self, op: str) -> str:
        """The start of the log comment of every statement the stream's calls of `op` ran."""
        return f"{op} {self.tag}-"


async def _send[T](
    run: ClassRun,
    bodies: Sequence[dict[str, Any]],
    rate: float | None,
    clients: int,
    read: Callable[[dict[str, Any]], T],
    *,
    op: str = ds.SEARCH,
    stop: asyncio.Event | None = None,
) -> Sent[T]:
    """Each body to `op` with the admin's token, under a request id of the stream's tag:
    open loop at `rate` a second until `stop` is set, or `clients` at a time one after
    another; `read` of each answer. A loop stopped early is judged over the part of its
    schedule it ran."""
    n = len(bodies)
    got: Sent[T] = Sent.unsent(n, f"class-{uuid.uuid4().hex[:12]}")
    async with httpx.AsyncClient(base_url=run.base_url, timeout=600, headers=run.admin) as http:

        async def one(i: int) -> None:
            got.sent_at[i] = time.time()
            t = time.perf_counter()
            try:
                r = await http.post(
                    f"/v1/{op}", json=bodies[i], headers={"X-Request-Id": f"{got.tag}-{i}"}
                )
            except httpx.HTTPError as e:
                got.failed[type(e).__name__] = got.failed.get(type(e).__name__, 0) + 1
                return
            if r.status_code != 200:
                got.failed[str(r.status_code)] = got.failed.get(str(r.status_code), 0) + 1
                return
            got.latency_ms[i] = (time.perf_counter() - t) * 1000
            got.request_ids[i] = r.headers.get("X-Request-Id")
            got.kept[i] = read(r.json())

        if rate is None:
            queue = iter(range(n))

            async def worker() -> None:
                for i in queue:
                    await one(i)

            await asyncio.gather(*(worker() for _ in range(clients)))
        else:
            loop = await open_loop_at(
                schedule([(n / rate, rate)]), MAX_IN_FLIGHT, one, span_s=n / rate, stop=stop
            )
            stopped = stop is not None and stop.is_set()
            got.shortfall = rate_shortfall(loop.window(0.0, loop.took_s) if stopped else loop)
    got.ended = time.time()
    return got


async def _searches(
    run: ClassRun, bodies: Sequence[dict[str, Any]], rate: float | None, clients: int
) -> Searched:
    got = await _send(run, bodies, rate, clients, hits_of)
    return Searched(got.kept, got.latency_ms, got.failed, {}, got.started, got.ended)


def searches(
    run: ClassRun, bodies: Sequence[dict[str, Any]], *, rate: float | None = None, clients: int = 1
) -> Searched:
    """Each body through `knowledge.search`: open loop at `rate`, or `clients` at a time
    one after another; with the op's statements per call."""
    got = asyncio.run(_searches(run, bodies, rate, clients))
    flush_logs(run.ch, log="query_log")
    got.reads = op_reads(run.ch, ds.SEARCH, got.started, got.ended, len(bodies))
    return got


def exact_hits(
    run: ClassRun, namespace: str, probes: Sequence[cf.Query], **extra: Any
) -> list[dict[str, float]]:
    """The exact scan's hits of each probe in `namespace` (`brute_force`)."""
    bodies = [search_body(namespace, q.text, brute_force=True, **extra) for q in probes]
    got = searches(run, bodies)
    if got.failed:
        raise NotBuilt(f"the exact searches failed: {got.failed}")
    return [h or {} for h in got.hits]


def found_recall(got: Searched, exact: Sequence[Mapping[str, float]]) -> Recall:
    return recall_of([h or {} for h in got.hits], exact)


class Sweep:
    """Settings moved through the settings op for a leg, each set with the value in force
    as `expected` and put back as it was when the leg ends: its starting override set
    again, or the override removed where none was set."""

    def __init__(self, run: ClassRun, names: Sequence[str]) -> None:
        self.run = run
        self.start = {n: dict(run.settings[n]) for n in names if n in run.settings}
        missing = [n for n in names if n not in run.settings]
        if missing:
            raise NotBuilt(f"the server has no setting {', '.join(missing)}")
        self.now = {n: s["value"] for n, s in self.start.items()}

    def __enter__(self) -> Sweep:
        return self

    def set(self, name: str, value: Any) -> None:
        with self.run.http() as http:
            r = http.post(
                "/v1/admin/settings.set",
                json={"name": name, "value": value, "expected": self.now[name]},
            )
        if r.status_code != 200:
            raise SetupRefused(
                f"settings.set {name}={value} answered {r.status_code}: {r.text[:200]}"
            )
        self.now[name] = value
        # Another process applies an override within the refresh interval.
        time.sleep(
            float(self.run.settings.get("runtime_overrides_refresh_seconds", {}).get("value", 10))
        )

    def __exit__(
        self, _t: type[BaseException] | None, _e: BaseException | None, _tb: TracebackType | None
    ) -> None:
        with self.run.http() as http:
            for name, start in self.start.items():
                if self.now[name] == start["value"]:
                    continue
                body: dict[str, Any] = {"name": name, "expected": self.now[name]}
                body.update(
                    {"value": start["value"]} if start["source"] == "override" else {"clear": True}
                )
                r = http.post("/v1/admin/settings.set", json=body)
                if r.status_code != 200:
                    print(f"{name} is left at {self.now[name]}: set it back by hand", flush=True)


SCAN: Final = "brute_force"  # a documents namespace's scan, codes first where coded


def configure(run: ClassRun, namespace: str, method: str) -> None:
    """Set the documents namespace's method after its dry run; NotBuilt when the dry run
    or the set refuses it."""
    scope = {"org": ds.ORG, "namespace": namespace}
    with run.http() as http:
        dry = http.post(
            "/v1/knowledge.vector_search_set", json={**scope, "method": method, "dry_run": True}
        )
        refusal = _server_says(dry) if dry.status_code != 200 else dry.json().get("refusal")
        if refusal:
            raise NotBuilt(f"{method} on {namespace}: {refusal}")
        r = http.post("/v1/knowledge.vector_search_set", json={**scope, "method": method})
    if r.status_code != 200:
        raise NotBuilt(f"{method} on {namespace} answered {r.status_code}: {_server_says(r)}")


def status_of(run: ClassRun, namespace: str) -> dict[str, Any]:
    """The documents namespace's `knowledge.vector_search_status`."""
    with run.http() as http:
        r = http.post(
            "/v1/knowledge.vector_search_status", json={"org": ds.ORG, "namespace": namespace}
        )
    if r.status_code != 200:
        raise NotBuilt(f"the status of {namespace} answered {r.status_code}: {_server_says(r)}")
    return dict(r.json())


def wait_serving(run: ClassRun, namespace: str, method: str) -> dict[str, Any]:
    """The namespace's status once its graph is ready and serves; NotBuilt when it fails
    or does not serve within `run.index_wait_s`."""
    waited = 0.0
    while True:
        status = status_of(run, namespace)
        if status.get("serving") and status.get("state") == "ready":
            return status
        if waited >= run.index_wait_s or status.get("state") == "failed":
            raise NotBuilt(
                f"{namespace}'s {method} did not serve within {waited:,.0f} s "
                f"(state {status.get('state')}, reason {status.get('reason') or '-'})"
            )
        time.sleep(POLL_S)
        waited += POLL_S


def set_method(run: ClassRun, namespace: str, method: str) -> dict[str, Any]:
    """Set the documents namespace's method after its dry run, and wait until it serves
    (at once for the scan); NotBuilt when the server refuses it."""
    configure(run, namespace, method)
    return {} if method == SCAN else wait_serving(run, namespace, method)


# --- the legs -----------------------------------------------------------------------------

Put = Callable[[str, Row], None]


def each_class(
    run: ClassRun,
    put: Put,
    classes: Iterable[VectorClass],
    measure: Callable[[ClassRun, VectorClass], Row],
) -> None:
    """`measure` of each class, its row put as it is measured; a class the server or the
    corpus cannot serve is withheld, naming why."""
    for cls in classes:
        try:
            put(cls, measure(run, cls))
        except NotBuilt as e:
            put(cls, row("withheld", f"not built: {e}"))
        except SystemExit as e:
            if not isinstance(e.code, str):
                raise
            put(cls, row("withheld", e.code))


def codec_of(ch: Any, table: str, column: str) -> str:
    """The `Quantized` codec of `loom.<table>.<column>`; '' when it has none."""
    rows = ch.query(
        "SELECT compression_codec FROM system.columns WHERE database = 'loom' "
        "AND table = {t:String} AND name = {c:String}",
        parameters={"t": table, "c": column},
    ).result_rows
    found = re.search(r"Quantized\('(\w+)'", str(rows[0][0])) if rows else None
    return found.group(1) if found else ""


def served_codecs(run: ClassRun) -> tuple[list[str], list[str]]:
    """The codecs of `CODECS` the running ClickHouse accepts on a vector column of the
    run's width, and those it refuses: each probed, never assumed."""
    served, refused = [], []
    for codec in CODECS:
        try:
            table = run.scratch.create(
                "codec_probe",
                f"CREATE TABLE {BENCH_DB}.codec_probe (v Array(BFloat16) "
                f"CODEC(Quantized('{codec}', {run.dim}, 0))) ENGINE = MergeTree ORDER BY tuple()",
                {CODEC_SETTING: 1},
            )
        except Exception:  # noqa: BLE001 — a refused codec is reported, never fails the grid
            refused.append(codec)
            continue
        run.scratch.drop(table)
        served.append(codec)
    return served, refused


def codes_copy(run: ClassRun, cls: VectorClass, codec: str, namespace: str) -> str:
    """A scratch copy of the scope's rows (key and vector) under `codec`."""
    loader = cf.SCOPE_LOADERS[cls]
    name = f"codes_{codec}_{cls}"
    on = {CODEC_SETTING: 1}
    table = run.scratch.create(
        name,
        f"CREATE TABLE {BENCH_DB}.{name} (org String, namespace String, embedding_model String, "
        f"k String, embedding Array(BFloat16) CODEC(Quantized('{codec}', {run.dim}, 0))) "
        "ENGINE = MergeTree ORDER BY (org, namespace, embedding_model, k)",
        on,
    )
    run.ch.command(
        f"INSERT INTO {table} SELECT org, namespace, embedding_model, {loader.key}, "
        f"CAST({loader.column} AS Array(BFloat16)) FROM loom.{loader.table} "
        "WHERE org = {org:String} AND namespace = {ns:String} AND embedding_model = {em:String}",
        parameters={"org": ds.ORG, "ns": namespace, "em": run.corpus.model},
        settings={**on, "max_insert_threads": 2},
    )
    return table


def grid_class(run: ClassRun, cls: VectorClass) -> Row:
    loader = cf.SCOPE_LOADERS[cls]
    live = codec_of(run.ch, loader.table, loader.column)
    if not live:
        raise NotBuilt(f"loom.{loader.table}.{loader.column} has no Quantized codec")
    namespace = run.scope(cls, largest_scope(run.size, cls))
    served, refused = served_codecs(run)
    cells: list[GridCell] = []
    for codec in served:
        table = codes_copy(run, cls, codec, namespace)
        sql = {"table": table, "column": "embedding", "key": "k"}
        exact_sql = vector_sql(
            **sql, codes=False, multiplier=None, comment=f"bench.class.grid.{cls}.exact"
        )
        exact = [ranked(run.ch, exact_sql, run, namespace, q.vector) for q in run.probes()]
        run.charge()
        for m in GRID_MULTIPLIERS:
            eff = effective_multiplier(m)
            comment = f"bench.class.grid.{cls}.{codec}.{m}"
            cell_sql = vector_sql(**sql, codes=True, multiplier=eff, comment=comment)
            since = time.time()
            found = [ranked(run.ch, cell_sql, run, namespace, q.vector) for q in run.probes()]
            stats = statement_stats(run.ch, [comment], since).get(comment, {})
            recall = recall_of(found, exact)
            p95, cpu = stats.get("p95_ms", 0.0), stats.get("cpu_ms_median", 0.0)
            cells.append(GridCell(codec, m, eff, recall, p95, cpu))
            run.charge()
        run.scratch.drop(table)
    out, measured = grid_outcome(cls, cells, live)
    if refused:
        out["not_served"] = {c: "codec not served" for c in refused}
    run.measured += measured
    run.chosen.update({m.name: m.value for m in measured})
    return out


def codes_grid(run: ClassRun, put: Put) -> None:
    each_class(run, put, VECTOR_CLASSES, grid_class)


def threshold_class(run: ClassRun, cls: VectorClass) -> Row:
    m = run.multiplier(cls)
    eff = effective_multiplier(m)
    rungs: list[Rung] = []
    for n in ladder(run.size, cls):
        namespace = run.scope(cls, n)
        comment = f"bench.class.thresholds.{cls}.{n}"
        sql = base_sql(cls, codes=True, multiplier=eff, comment=comment)
        since = time.time()
        mix, stream = under_mix(
            run,
            LADDER_SEARCHES / LADDER_RATE,
            partial(statement_stream, run, sql, namespace, LADDER_SEARCHES, LADDER_RATE),
        )
        failed = f"{stream['failed']} statements failed" if stream["failed"] else ""
        why = mix_withholds(mix) or stream["shortfall"] or failed
        if why:
            return row("withheld", f"at {n:,} rows: {why}", multiplier=m)
        stats = statement_stats(run.ch, [comment], since).get(comment)
        if not stats:
            return row("withheld", f"at {n:,} rows: no statement was logged", multiplier=m)
        rungs.append(Rung(n, stats["p95_ms"], stats["cpu_ms_median"]))
        run.charge()
    threshold, out = fit_threshold(rungs, cpu_target_ms(cls), VECTOR_P95_MS)
    if threshold is not None:
        run.measured.append(
            Measured(f"vector_method_threshold_{cls}", threshold, "live", "thresholds")
        )
    return {**out, "multiplier": m, "effective_multiplier": eff}


def thresholds(run: ClassRun, put: Put) -> None:
    each_class(run, put, VECTOR_CLASSES, threshold_class)


def cache_bytes(ch: Any) -> int:
    return sum(int(r[1]) for r in ch.query(CACHE_BYTES).result_rows)


def graph_copy(run: ClassRun, q: str, rows: int, parts: int, namespace: str) -> str:
    """A scratch graph table of `rows` of the documents scope's vectors at quantization
    `q`, in `parts` parts."""
    name = f"hnsw_{q}"
    table = run.scratch.create(
        name,
        f"CREATE TABLE {BENCH_DB}.{name} (k String, embedding Array(BFloat16), "
        f"INDEX {vector_index_ddl.INDEX_NAME} embedding TYPE "
        f"{vector_index_ddl.index_type(run.dim, q)} GRANULARITY {vector_index_ddl.GRANULARITY}) "
        "ENGINE = MergeTree ORDER BY k",
    )
    run.ch.command(f"SYSTEM STOP MERGES {table}")
    per = rows // parts
    for i in range(parts):
        run.ch.command(
            f"INSERT INTO {table} SELECT concat(source_uri, '#', toString(chunk_idx)), "
            "embedding FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} "
            "AND embedding_model = {em:String} ORDER BY source_uri, chunk_idx "
            "LIMIT {per:UInt64} OFFSET {at:UInt64}",
            parameters={
                "org": ds.ORG,
                "ns": namespace,
                "em": run.corpus.model,
                "per": per,
                "at": i * per,
            },
            settings={
                "max_insert_threads": 1,
                "max_threads": 1,
                "max_insert_block_size": per + 1,
                "min_insert_block_size_rows": per + 1,
                "min_insert_block_size_bytes": 0,
            },
        )
    return table


def warm_search(run: ClassRun, table: str) -> float:
    """Seconds of one search of `table` through its graph."""
    t = time.perf_counter()
    run.ch.query(
        f"SELECT k FROM {table} ORDER BY cosineDistance(embedding, {{q:Array(Float32)}}) "
        f"ASC LIMIT {TOP_K}",
        parameters={"q": run.probes()[0].vector},
    )
    return time.perf_counter() - t


def loaded_bytes_row(run: ClassRun, q: str, rows: int, parts: int, namespace: str) -> Row:
    """The cache's growth when the graphs of a scratch table load, against the block
    model of its parts; with one part, also the cold load's seconds per million rows
    and the merge-rebuild CPU of 1% more rows."""
    table = graph_copy(run, q, rows, parts, namespace)
    part_rows = [
        int(r[0])
        for r in run.ch.query(
            "SELECT rows FROM system.parts WHERE database = {db:String} AND table = {t:String} "
            "AND active",
            parameters={"db": BENCH_DB, "t": table.split(".")[1]},
        ).result_rows
    ]
    modelled = sum(
        arena.model_bytes(n, run.dim, q, vector_index_ddl.MAX_CONNECTIONS) for n in part_rows
    )
    run.ch.command("SYSTEM DROP VECTOR SIMILARITY INDEX CACHE")
    before = cache_bytes(run.ch)
    cold_s = warm_search(run, table)
    grown = cache_bytes(run.ch) - before
    figures: dict[str, Any] = {
        "rows": rows,
        "parts": len(part_rows),
        "loaded_bytes": grown,
        "model_bytes": modelled,
        "cold_load_s_per_million": round(cold_s / max(1, rows) * 1e6, 3),
    }
    if parts == 1:
        figures["merge_rebuild_cpu_s_per_million"] = merge_cpu(run, table, rows)
    run.scratch.drop(table)
    off = abs(grown - modelled) / modelled if modelled else math.inf
    if off <= LOADED_BAND:
        return row("pass", f"loaded within {off:.1%} of the model", **figures)
    return row("fail", f"loaded {grown:,} bytes, the model {modelled:,} ({off:.1%} off)", **figures)


def merge_cpu(run: ClassRun, table: str, rows: int) -> float:
    """The CPU seconds per million rows of merging 1% more rows into the table's part."""
    since = time.time()
    run.ch.command(
        f"INSERT INTO {table} SELECT concat('new-', k), embedding FROM {table} "
        f"LIMIT {max(1, rows // 100)}"
    )
    run.ch.command(f"SYSTEM START MERGES {table}")
    run.ch.command(f"OPTIMIZE TABLE {table} FINAL")
    flush_logs(run.ch, log="part_log")
    cpu_us, merged = run.ch.query(
        "SELECT sum(ProfileEvents['OSCPUVirtualTimeMicroseconds']), sum(rows) "
        "FROM system.part_log WHERE event_type = 'MergeParts' AND database = {db:String} "
        "AND table = {t:String} AND event_time_microseconds >= fromUnixTimestamp64Micro({a:Int64})",
        parameters={"db": BENCH_DB, "t": table.split(".")[1], "a": int(since * 1e6)},
    ).result_rows[0]
    return round(float(cpu_us or 0) / 1e6 / max(1, int(merged or 0)) * 1e6, 3)


def graph_cell(run: ClassRun, bodies: list[dict[str, Any]], exact: list[dict[str, float]]) -> Row:
    got = searches(run, bodies)
    recall = found_recall(got, exact)
    return {
        **recall.figures(),
        "p95_ms": got.p95_ms,
        "cpu_ms": got.reads["clickhouse_cpu_ms_per_call"],
        "failed": got.failed,
        "misses": recall.misses() + ([f"searches failed: {got.failed}"] if got.failed else []),
    }


def graph_sweep(run: ClassRun, namespace: str) -> Row:
    """The documents graph of the largest scope over `GRAPH_EF` x `GRAPH_RESCORE`: the
    smallest `ef`, then the smallest multiplier, that meets the recall rules."""
    status = set_method(run, namespace, "hnsw")
    exact = exact_hits(run, namespace, run.probes())
    bodies = [search_body(namespace, q.text) for q in run.probes()]
    cells = []
    names = ("vector_hnsw_ef_search", "vector_hnsw_rescore_multiplier")
    with Sweep(run, names) as sweep:
        for ef in GRAPH_EF:
            sweep.set(names[0], ef)
            for rescore in GRAPH_RESCORE:
                sweep.set(names[1], rescore)
                cells.append({"ef": ef, "rescore": rescore, **graph_cell(run, bodies, exact)})
                run.charge()
    chosen = next((c for c in cells if not c["misses"]), None)
    figures = {"cells": cells, "parts": status.get("parts"), "table": status.get("table")}
    if chosen is None:
        return row("fail", "no cell meets the recall rules", **figures)
    run.measured += [
        Measured(names[0], chosen["ef"], "live", "graph"),
        Measured(names[1], chosen["rescore"], "live", "graph"),
    ]
    return row(
        "pass", f"ef {chosen['ef']} at multiplier {chosen['rescore']}", chosen=chosen, **figures
    )


def declared_quantization(type_full: str) -> str:
    """The quantization a declared graph index's `TYPE` expression names, '' for none."""
    quoted = re.findall(r"'(\w+)'", type_full)
    return quoted[2] if len(quoted) > 2 else ""


def declared_quantizations(run: ClassRun) -> Row:
    """Each graph table's declared quantization against the one the run's width takes:
    a table takes another only when it is rebuilt."""
    rows = run.ch.query(
        "SELECT table, type_full FROM system.data_skipping_indices WHERE database = 'loom' "
        "AND name = {name:String}",
        parameters={"name": vector_index_ddl.INDEX_NAME},
    ).result_rows
    wanted = vector_index_ddl.quantization(run.dim)
    declared = {str(t): declared_quantization(str(full)) for t, full in rows}
    differ = sorted(t for t, q in declared.items() if q != wanted)
    reason = f"every graph table declares {wanted}"
    if differ:
        reason = f"declared otherwise than {wanted}, until rebuilt: {', '.join(differ)}"
    return row("pass", reason, wanted=wanted, declared=declared, differ=differ)


def graph(run: ClassRun, put: Put) -> None:
    namespace = run.scope("documents", run.size.largest)
    for q in ("b1", "i8", "bf16"):
        if q not in arena.QUANTIZED_BYTES:
            put(f"loaded_bytes.{q}", row("withheld", f"the block model holds no {q} figure"))
            continue
        if q == "b1" and run.dim % 8:
            put(f"loaded_bytes.{q}", row("withheld", "b1 needs a width that is a multiple of 8"))
            continue
        for rows in (run.size.largest // 3, run.size.largest):
            for parts in (1, GRAPH_PARTS):
                put(
                    f"loaded_bytes.{q}.{rows}.{parts}",
                    loaded_bytes_row(run, q, rows, parts, namespace),
                )
                run.charge()
    try:
        put("documents", graph_sweep(run, namespace))
    except NotBuilt as e:
        put("documents", row("withheld", f"not built: {e}"))
    for cls in VECTOR_CLASSES[1:]:
        put(cls, row("withheld", f"not built: no op sets a {cls} scope's method in this build"))
    put("quantization", declared_quantizations(run))


def ivf(run: ClassRun, put: Put) -> None:
    run.setting(IVF_PROBES_SETTING)
    namespace = run.scope("documents", run.size.largest)
    set_method(run, namespace, "ivf")
    exact = exact_hits(run, namespace, run.probes())
    bodies = [search_body(namespace, q.text) for q in run.probes()]
    names = ("vector_ivf_probes", "vector_ivf_codes_multiplier", "vector_ivf_target_cluster_rows")
    cells = []
    with Sweep(run, names) as sweep:
        for probes in IVF_PROBES:
            sweep.set(names[0], probes)
            for codes in IVF_CODES:
                sweep.set(names[1], codes)
                cells.append({"probes": probes, "codes": codes, **graph_cell(run, bodies, exact)})
                run.charge()
        passing = [c for c in cells if not c["misses"]]
        if not passing:
            put("documents", row("fail", "no cell meets the recall rules", cells=cells))
            return
        chosen = min(passing, key=lambda c: c["cpu_ms"])
        sweep.set(names[0], chosen["probes"])
        sweep.set(names[1], chosen["codes"])
        sizes = []
        for target in IVF_CLUSTER_ROWS:
            sweep.set(names[2], target)
            set_method(run, namespace, "ivf")
            sizes.append({"cluster_rows": target, **graph_cell(run, bodies, exact)})
            run.charge()
    run.measured += [
        Measured(names[0], chosen["probes"], "live", "ivf"),
        Measured(names[1], chosen["codes"], "live", "ivf"),
    ]
    sized = [c for c in sizes if not c["misses"]]
    if sized:
        best = min(sized, key=lambda c: c["cpu_ms"])
        run.measured.append(Measured(names[2], best["cluster_rows"], "live", "ivf"))
    put(
        "documents",
        row(
            "pass",
            f"{chosen['probes']} probes at codes multiplier {chosen['codes']}",
            chosen=chosen,
            cells=cells,
            cluster_rows=sizes,
        ),
    )


def planning_ms(run: ClassRun, table: str, parts: int) -> float:
    comment = f"bench.class.parts.{parts}"
    since = time.time()
    for _ in range(PLANNING_PROBES):
        run.ch.query(
            f"SELECT count() FROM {table} WHERE org = 'none'",
            settings={"log_comment": comment},
        )
    stats = statement_stats(run.ch, [comment], since).get(comment, {})
    return float(statistics.median(stats.get("durations_ms") or [math.inf]))


def attach_s(run: ClassRun, table: str) -> float:
    run.ch.command(f"DETACH TABLE {table}")
    t = time.perf_counter()
    run.ch.command(f"ATTACH TABLE {table}")
    return time.perf_counter() - t


def part_budget(run: ClassRun, put: Put) -> None:
    graph_table = "loom.chunk_vectors"
    held = run.ch.query(
        f"SELECT count() FROM {graph_table} WHERE org = {{org:String}}",
        parameters={"org": ds.ORG},
    ).result_rows[0][0]
    if not held:
        raise NotBuilt(f"{graph_table} holds no row of {ds.ORG} to copy: run the graph leg first")
    ddl = str(run.ch.query(f"SHOW CREATE TABLE {graph_table}").result_rows[0][0])
    probe = re.sub(
        rf"^CREATE TABLE {re.escape(graph_table)}\b", f"CREATE TABLE {BENCH_DB}.parts_probe", ddl
    )
    table = run.scratch.create("parts_probe", probe)
    run.ch.command(f"SYSTEM STOP MERGES {table}")
    timings, have = [], 0
    for n in PART_COUNTS:
        while have < n:
            run.ch.command(
                f"INSERT INTO {table} SELECT * FROM {graph_table} WHERE org = {{org:String}} "
                "LIMIT 1",
                parameters={"org": ds.ORG},
                settings={"insert_deduplicate": 0},
            )
            have += 1
        timings.append(PartTiming(n, planning_ms(run, table, n), attach_s(run, table)))
        run.charge()
    run.scratch.drop(table)
    shown = [asdict(t) for t in timings]
    budget = choose_part_budget(timings)
    if budget is None:
        why = f"no part count plans within {PLANNING_MS:g} ms and attaches within {ATTACH_S:g} s"
        put("budget", row("fail", why, timings=shown))
        return
    run.measured.append(Measured("vector_index_part_budget", budget, "live", "part-budget"))
    put("budget", row("pass", f"{budget:,} parts", budget=budget, timings=shown))


def min_chunks(run: ClassRun, put: Put) -> None:
    name = MIN_CHUNKS_SETTING
    rungs = []
    chosen = None
    with Sweep(run, [name]) as sweep:
        sweep.set(name, 0)
        for n in ladder(run.size, "documents"):
            namespace = run.scope("documents", n)
            bodies = [search_body(namespace, q.text) for q in run.probes()[:FILTER_QUERIES]]
            set_method(run, namespace, SCAN)
            scan = searches(run, bodies, rate=LADDER_RATE)
            try:
                set_method(run, namespace, "hnsw")
                hnsw = searches(run, bodies, rate=LADDER_RATE)
            finally:
                set_method(run, namespace, SCAN)
            costs = {
                arm: {"p95_ms": got.p95_ms, "cpu_ms": got.reads["clickhouse_cpu_ms_per_call"]}
                for arm, got in (("scan", scan), ("hnsw", hnsw))
            }
            rungs.append({"rows": n, **costs})
            run.charge()
            if all(costs["hnsw"][k] < costs["scan"][k] for k in ("p95_ms", "cpu_ms")):
                chosen = n
                break
    if chosen is None:
        put(
            "documents",
            row("fail", "no rung where the graph beats the scan", dim=run.dim, rungs=rungs),
        )
        return
    run.measured.append(Measured(name, chosen, "live", "min-chunks"))
    put(
        "documents",
        row("pass", f"{chosen:,} chunks at {run.dim} dimensions", dim=run.dim, rungs=rungs),
    )


def since_for(share: float) -> str:
    """The date filter that keeps `share` of a loaded scope's documents: their dated
    times spread evenly over the dated span."""
    at = BASE_TS - share * ds.DATED_SPAN_S
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


FILTERS: Final[dict[str, dict[str, Any]]] = {
    **{f"date {share:g}": {"since": since_for(share)} for share in FILTER_SHARES},
    "source 0.1": {"uri_prefix": ["src00/"]},
}


def graph_limits(run: ClassRun, since: float, until: float) -> list[str]:
    """The search statements of the window that name a documents graph table."""
    rows = run.ch.query(
        "SELECT query FROM system.query_log WHERE type = 'QueryFinish' "
        "AND startsWith(log_comment, {op:String}) AND position(query, 'chunk_vectors') > 0 "
        "AND event_time_microseconds BETWEEN fromUnixTimestamp64Micro({a:Int64}) "
        "AND fromUnixTimestamp64Micro({b:Int64})",
        parameters={"op": ds.SEARCH, "a": int(since * 1e6), "b": int(until * 1e6)},
    ).result_rows
    return [str(r[0]) for r in rows]


def choose_filter_cell(cells: Sequence[Row]) -> Row | None:
    """The cell of least CPU whose every filter meets the mean recall and the filtered
    p95 bar, with no statement over the candidate ceiling."""
    good = [
        c
        for c in cells
        if not c["over_ceiling"]
        and all(
            f["recall_mean"] >= RECALL_MEAN and f["p95_ms"] <= FILTER_P95_MS
            for f in c["filters"].values()
        )
    ]
    return min(good, key=lambda c: c["cpu_ms"], default=None)


def filter_cell(
    run: ClassRun, namespace: str, exact: Mapping[str, list[dict[str, float]]], ceiling: int
) -> Row:
    probes = run.probes()[:FILTER_QUERIES]
    bodies = [search_body(namespace, q.text, **f) for f in FILTERS.values() for q in probes]
    since = time.time()
    mix, got = under_mix(
        run, len(bodies) / LADDER_RATE, lambda: _searches(run, bodies, LADDER_RATE, 1)
    )
    flush_logs(run.ch, log="query_log")
    reads = op_reads(run.ch, ds.SEARCH, since, got.ended, len(bodies))
    filters = {}
    for i, name in enumerate(FILTERS):
        part = got.hits[i * len(probes) : (i + 1) * len(probes)]
        recall = recall_of([h or {} for h in part], exact[name])
        p95 = got.p95(i * len(probes), (i + 1) * len(probes))
        filters[name] = {**recall.figures(), "p95_ms": p95}
    over = limits_over(graph_limits(run, since, got.ended), ceiling)
    return {
        "filters": filters,
        "cpu_ms": reads["clickhouse_cpu_ms_per_call"],
        "failed": got.failed,
        "over_ceiling": over,
        "mix": mix,
    }


def metadata_filter(run: ClassRun, put: Put) -> None:
    namespace = run.scope("documents", run.size.largest)
    set_method(run, namespace, "hnsw")
    ceiling = int(run.setting("vector_index_candidate_ceiling"))
    probes = run.probes()[:FILTER_QUERIES]
    exact = {name: exact_hits(run, namespace, probes, **f) for name, f in FILTERS.items()}
    names = ("vector_filter_postfilter_min_share", "vector_filter_fetch_multiplier")
    cells = []
    with Sweep(run, names) as sweep:
        for share in POSTFILTER_SHARES:
            sweep.set(names[0], share)
            for fetch in FILTER_FETCH:
                sweep.set(names[1], fetch)
                cell = filter_cell(run, namespace, exact, ceiling)
                cells.append({"postfilter_min_share": share, "fetch_multiplier": fetch, **cell})
                run.charge()
    withheld = [mix_withholds(c["mix"]) for c in cells if mix_withholds(c["mix"])]
    over = sorted({n for c in cells for n in c["over_ceiling"]})
    if withheld:
        put("documents", row("withheld", withheld[0], cells=cells))
        return
    if over:
        put(
            "documents",
            row(
                "fail",
                f"graph statements asked for {over} rows, over the ceiling {ceiling}",
                cells=cells,
            ),
        )
        return
    chosen = choose_filter_cell(cells)
    if chosen is None:
        put(
            "documents",
            row("fail", "no cell meets recall and the filtered p95 at every filter", cells=cells),
        )
        return
    run.measured += [
        Measured(names[0], chosen["postfilter_min_share"], "live", "metadata-filter"),
        Measured(names[1], chosen["fetch_multiplier"], "live", "metadata-filter"),
    ]
    put(
        "documents",
        row(
            "pass",
            f"post-filter cut {chosen['postfilter_min_share']:g}, fetch multiplier "
            f"{chosen['fetch_multiplier']:g}",
            chosen=chosen,
            cells=cells,
        ),
    )


def statement_settings(run: ClassRun, since: float, until: float) -> list[str | None]:
    """The concurrent-read setting each vector statement of the window carried."""
    rows = run.ch.query(
        f"SELECT Settings['{CONCURRENT_STATEMENT}'] FROM system.query_log "
        "WHERE type = 'QueryFinish' AND startsWith(log_comment, {op:String}) "
        "AND position(query, {m:String}) > 0 "
        "AND event_time_microseconds BETWEEN fromUnixTimestamp64Micro({a:Int64}) "
        "AND fromUnixTimestamp64Micro({b:Int64})",
        parameters={"op": ds.SEARCH, "m": ds.VECTOR, "a": int(since * 1e6), "b": int(until * 1e6)},
    ).result_rows
    return [str(r[0]) if r[0] else None for r in rows]


def concurrency(run: ClassRun, put: Put) -> None:
    default = int(run.setting(CONCURRENT_SETTING))
    keep = True
    for n in CONCURRENCY_ROWS:
        namespace = run.scope("documents", n)
        measured: dict[int, dict[int, float]] = {}
        misses: list[str] = []
        with Sweep(run, [CONCURRENT_SETTING]) as sweep:
            for value in (default, 0):
                if sweep.now[CONCURRENT_SETTING] != value:
                    sweep.set(CONCURRENT_SETTING, value)
                for clients in CONCURRENCY_CLIENTS:
                    texts = [q.text for q in run.probes()]
                    bodies = [
                        search_body(namespace, texts[i % len(texts)])
                        for i in range(CONCURRENCY_SEARCHES * clients)
                    ]
                    got = searches(run, bodies, clients=clients)
                    measured.setdefault(value, {})[clients] = got.p95_ms
                    misses += statement_setting_misses(
                        statement_settings(run, got.started, got.ended), value
                    )
                    run.charge()
        top = CONCURRENCY_CLIENTS[-1]
        faster = keeps_concurrent_default(measured[default][top], measured[0][top])
        keep = keep and faster
        figures = {"p95_ms": {str(v): c for v, c in measured.items()}, "default": default}
        if misses:
            put(f"documents.{n}", row("fail", "; ".join(dict.fromkeys(misses)), **figures))
        else:
            said = "kept: faster" if faster else "0 is faster"
            put(f"documents.{n}", row("pass", f"the default at {top} clients is {said}", **figures))
    if not keep:
        run.measured.append(Measured(CONCURRENT_SETTING, 0, "live", "concurrency"))


def report_entry(run: ClassRun, cls: VectorClass, namespace: str) -> dict[str, Any] | None:
    """The threshold report's entry for the scope, if it lists it."""
    with run.http() as http:
        r = http.post(
            "/v1/knowledge.vector_search_report", json={"org": ds.ORG, "vector_class": cls}
        )
    if r.status_code != 200:
        return None
    return next((e for e in r.json().get("entries", []) if e.get("namespace") == namespace), None)


async def conflict_writes(run: ClassRun, namespace: str, n: int) -> dict[str, Any]:
    """`n` memory writes into the scope at `CONFLICT_RATE`, each checked for conflicts
    against its candidates."""
    probes = run.probes()
    failed: dict[str, int] = {}
    async with httpx.AsyncClient(base_url=run.base_url, timeout=600, headers=run.admin) as http:

        async def one(i: int) -> None:
            body = {
                "org": ds.ORG,
                "namespace": namespace,
                "agent": AGENT,
                "memory_key": f"scoped-write-{time.time_ns()}-{i}",
                "memory_type": "semantic",
                "value": probes[i % len(probes)].text,
            }
            r = await http.post("/v1/memory.set", json=body)
            if r.status_code != 200:
                failed[str(r.status_code)] = failed.get(str(r.status_code), 0) + 1

        t0 = time.time()
        await open_loop_at(
            schedule([(n / CONFLICT_RATE, CONFLICT_RATE)]),
            MAX_IN_FLIGHT,
            one,
            span_s=n / CONFLICT_RATE,
        )
    return {"writes": n, "failed": failed, "started": t0, "ended": time.time()}


def conflict_row(run: ClassRun, writes: dict[str, Any]) -> Row:
    reads = op_reads(run.ch, "memory.set", writes["started"], writes["ended"], writes["writes"])
    cpu_s = reads["clickhouse_cpu_ms_per_call"] / 1000
    figures = {"cpu_s_per_write": round(cpu_s, 3), "failed": writes["failed"], "reads": reads}
    if writes["failed"]:
        return row("fail", f"writes failed: {writes['failed']}", **figures)
    if cpu_s <= CONFLICT_CPU_S:
        return row("pass", f"a write's statements take {cpu_s:.3f} CPU-s", **figures)
    return row(
        "unresolved",
        f"a write's statements together take {cpu_s:.3f} CPU-s, over {CONFLICT_CPU_S}: the "
        "conflict read alone is not separated",
        **figures,
    )


def scoped_class(run: ClassRun, cls: VectorClass) -> Row:
    target = SCOPED[cls]
    namespace = run.scope(cls, SCOPED_TIMES * target.largest)
    entry = report_entry(run, cls, namespace)
    recommended = (entry or {}).get("recommended") or []
    method = (
        f"the report recommends {recommended[0]}; no op sets a {cls} scope's method in this "
        "build: the class default serves"
        if recommended
        else "the report recommends nothing: the class default serves"
    )
    eff = effective_multiplier(run.multiplier(cls))
    comment = f"bench.class.scoped.{cls}"
    sql = base_sql(cls, codes=True, multiplier=eff, comment=comment)
    n = int(run.scoped_s * SCOPED_RATE)
    writes = int(run.scoped_s * CONFLICT_RATE) if cls == "memory" else 0

    async def stream() -> tuple[dict[str, Any], dict[str, Any] | None]:
        reads = statement_stream(run, sql, namespace, n, SCOPED_RATE)
        if not writes:
            return await reads, None
        both = await asyncio.gather(reads, conflict_writes(run, namespace, writes))
        return both[0], both[1]

    since = time.time()
    mix, (read, wrote) = under_mix(run, run.scoped_s, stream)
    stats = statement_stats(run.ch, [comment], since).get(comment, {})
    judged = [
        ("p95", *bar_verdict(stats.get("durations_ms", []), 0.95, target.p95_ms)),
        ("cpu", *bar_verdict(stats.get("cpu_ms", []), 0.95, target.cpu_s * 1000)),
    ]
    figures: dict[str, Any] = {
        "rows": SCOPED_TIMES * target.largest,
        "method": method,
        "p95_ms": stats.get("p95_ms"),
        "cpu_ms_median": stats.get("cpu_ms_median"),
    }
    if wrote is not None:
        conflict = conflict_row(run, wrote)
        figures["conflict"] = conflict
        judged.append(("conflict", conflict["verdict"], conflict["reason"]))
    why = mix_withholds(mix) or read["shortfall"]
    if why:
        return row("withheld", why, **figures)
    verdict = worst(v for _n, v, _r in judged)
    return row(
        verdict, "; ".join(f"{name}: {r}" for name, v, r in judged if v == verdict), **figures
    )


def scoped(run: ClassRun, put: Put) -> None:
    each_class(run, put, tuple(SCOPED), scoped_class)


async def saturate(run: ClassRun, bodies: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The search rate the server sustains: one client for every send, the probe
    searches in turn."""
    turn = itertools.cycle(bodies)
    async with httpx.AsyncClient(
        base_url=run.base_url,
        timeout=600,
        headers=run.admin,
        limits=httpx.Limits(max_connections=MAX_IN_FLIGHT),
    ) as http:

        async def send() -> None:
            (await http.post(f"/v1/{ds.SEARCH}", json=next(turn))).raise_for_status()

        return await saturated_qps(
            send, SATURATION_RATES, SATURATION_S, max_in_flight=MAX_IN_FLIGHT
        )


def ivf_vs_scan(run: ClassRun, put: Put) -> None:
    if why := ivf_vs_scan_withheld(run.cls):
        put("comparison", row("withheld", why, applies=False))
        return
    run.setting(IVF_PROBES_SETTING)
    namespace = run.scope("documents", run.size.largest)
    exact = exact_hits(run, namespace, run.probes())
    bodies = [search_body(namespace, q.text) for q in run.probes()]
    variants: dict[str, dict[str, Any]] = {}
    for method in ("ivf", SCAN):
        set_method(run, namespace, method)
        got = searches(run, bodies, rate=LADDER_RATE)
        recall = found_recall(got, exact)
        qps = asyncio.run(saturate(run, bodies))
        variants[method] = {
            **recall.figures(),
            "misses": recall.misses(),
            "p95_ms": got.p95_ms,
            "reads": got.reads,
            "saturated": qps,
        }
        run.charge()
    with_prefix = variants["ivf"]
    misses = list(with_prefix["misses"])
    cpu_s = with_prefix["reads"]["clickhouse_cpu_ms_per_call"] / 1000
    if cpu_s > DOCUMENTS_CPU_S:
        misses.append(f"{cpu_s:.3f} CPU-s a search is over {DOCUMENTS_CPU_S}")
    put(
        "with_prefix",
        row("fail" if misses else "pass", "; ".join(misses) or "meets recall and CPU", **variants),
    )
    put(
        "without_prefix",
        row(
            "withheld",
            "the server's probe statements are not replayed on a copy without the tenant prefix",
            applies=False,  # a comparison, with no bar
        ),
    )


def stored_bytes(run: ClassRun, put: Put) -> None:
    leg = ds.SPECIAL.get("stored-bytes")
    if leg is None:
        raise NotBuilt("this checkout has no stored-bytes leg")
    if run.load is None:
        raise NotBuilt("the leg runs on the load run's documents")
    put("documents", leg(run.load.docs, lambda _row: None))


# --- the keyword legs ---------------------------------------------------------------------

Key = tuple[str, int]  # a hit's source and chunk: a page searches one namespace


def knowledge_leg_of(answer: Mapping[str, Any]) -> dict[str, Any]:
    """The documents leg of an answer's coverage; {} when it names none."""
    legs = (answer.get("coverage") or {}).get("legs") or []
    return dict(next((leg for leg in legs if leg.get("leg") == "knowledge"), {}))


@dataclass(frozen=True)
class Page:
    """A keyword search's answer: its hits' keys and scores in order, how its ranking
    scored them (`lexical`: capped, pruned or exhaustive) and its documents leg's state."""

    hits: tuple[tuple[Key, float], ...]
    lexical: str
    state: str


def page_of(answer: Mapping[str, Any]) -> Page:
    leg = knowledge_leg_of(answer)
    hits = tuple(
        ((str(h["source_uri"]), int(h["chunk_idx"])), float(h.get("lexical_score") or 0.0))
        for h in answer.get("results") or []
    )
    return Page(hits, str(leg.get("lexical") or ""), str(leg.get("state") or ""))


def _tie_groups(hits: Sequence[tuple[Key, float]]) -> list[tuple[float, list[Key]]]:
    """A page's hits in groups of one score, in order: each hit joins the group before it
    when its score is close to that group's first."""
    groups: list[tuple[float, list[Key]]] = []
    for key, score in hits:
        if groups and math.isclose(score, groups[-1][0], rel_tol=SCORE_REL_TOL):
            groups[-1][1].append(key)
        else:
            groups.append((score, [key]))
    return groups


def same_top(
    pruned: Sequence[tuple[Key, float]],
    exhaustive: Sequence[tuple[Key, float]],
    k: int = LEXICAL_TOP_K,
) -> bool:
    """Whether the pruned page's top `k` is a top `k` of the exhaustive page, in order of
    score. The hits of one score form a group compared as a set, so two orders of a tie
    are equal. The group at the cut may hold more hits than fit in `k`: the pruned
    page's hits of it must be among that group's hits on the exhaustive page, which runs
    past `k` to show the whole group."""
    left = min(len(exhaustive), k)
    if min(len(pruned), k) != left:
        return False
    groups = zip(_tie_groups(pruned[:k]), _tie_groups(exhaustive), strict=False)
    for (sa, keys_a), (sb, keys_b) in groups:
        if not math.isclose(sa, sb, rel_tol=SCORE_REL_TOL):
            return False
        if len(keys_b) >= left:  # the group at the cut
            return len(keys_a) == left and set(keys_a) <= set(keys_b)
        if set(keys_a) != set(keys_b):
            return False
        left -= len(keys_b)
    return left == 0


def cut_past_page(
    exhaustive: Sequence[tuple[Key, float]], k: int = LEXICAL_TOP_K, page: int = MAX_SEARCH_TOP_K
) -> bool:
    """Whether the exhaustive page's group at the cut at `k` runs to the end of a full
    page of `page` hits: the group may go on past it, so the page does not show it
    whole."""
    if len(exhaustive) < page:
        return False
    seen = 0
    for _score, keys in _tie_groups(exhaustive):
        seen += len(keys)
        if seen >= k:
            break
    return seen == len(exhaustive)


def stop_queries(words: Sequence[str], n: int = STOP_QUERIES) -> list[str]:
    """`n` queries of three stop words each, `words` in turn."""
    return [" ".join(words[(i + j) % len(words)] for j in range(3)) for i in range(n)]


def lexical_body(namespace: str, text: str, top_k: int = LEXICAL_TOP_K) -> dict[str, Any]:
    return search_body(namespace, text, search_mode="lexical", top_k=top_k, coverage="full")


def lexical_withheld(held: int, prune_at: int, postings: Mapping[str, int], capped_at: int) -> str:
    """Why the keyword leg's scope measures nothing at this size: it is below the
    pruning threshold, fewer than `STOP_WORD_COUNT` stop words were found in its
    postings, or a stop word holds no more postings than a capped term may read; '' when
    none holds."""
    if held < prune_at:
        return f"namespace below the pruning threshold: {held:,} chunks, {prune_at:,} needed"
    if len(postings) < STOP_WORD_COUNT:
        return f"{STOP_WORD_COUNT} stop words needed, {len(postings)} found in the scope's postings"
    short = sorted(w for w, n in postings.items() if n <= capped_at)
    if short:
        return (
            f"stop-word query not capped at this size: {', '.join(short)} hold at most "
            f"{capped_at:,} postings"
        )
    return ""


def stop_postings(ch: Any, namespace: str) -> dict[str, int]:
    """The scope's `STOP_WORD_COUNT` most posted terms, most first, with their postings.
    The candidates are the `STOP_CANDIDATES` words most chunks hold among the first
    `STOP_SAMPLE_CHUNKS` of the scope, split as the postings view splits a chunk; only
    their postings are counted, by key, never every term of the scope."""
    scope = "org = {org:String} AND namespace = {ns:String}"
    rows = ch.query(
        f"SELECT term, count() AS n FROM loom.chunk_terms WHERE {scope} AND term IN ("
        f"SELECT w FROM (SELECT content FROM loom.chunks WHERE {scope} "
        f"LIMIT {STOP_SAMPLE_CHUNKS}) "
        "ARRAY JOIN arrayDistinct(splitByNonAlpha(lowerUTF8(content))) AS w "
        f"WHERE length(w) >= {MIN_TERM_LEN} GROUP BY w ORDER BY count() DESC, w "
        f"LIMIT {STOP_CANDIDATES}) GROUP BY term ORDER BY n DESC, term LIMIT {STOP_WORD_COUNT}",
        parameters={"org": ds.ORG, "ns": namespace},
    ).result_rows
    return {str(t): int(n) for t, n in rows}


def cpu_by_request(
    rows: Iterable[tuple[str, float]], answered: Collection[str | None]
) -> dict[str, float]:
    """Each answered request's CPU from `(log comment, ms)` rows: a comment's second word
    is the request id, and a statement digest or a scan slot's mark may follow it."""
    out: dict[str, float] = {}
    for comment, ms in rows:
        words = str(comment).split(" ")
        if len(words) > 1 and words[1] in answered:
            out[words[1]] = out.get(words[1], 0.0) + float(ms)
    return out


def request_cpu_ms(run: ClassRun, op: str, got: Sent[Any]) -> dict[str, float]:
    """Each answered call's ClickHouse CPU in milliseconds, by its request id: the sum of
    its statements on every replica."""
    rows = run.ch.query(
        "SELECT log_comment, sum(ProfileEvents['OSCPUVirtualTimeMicroseconds']) / 1000 "
        f"FROM {run.flushed_log('query_log')} WHERE type = 'QueryFinish' AND {LOGGED_SINCE} "
        "AND startsWith(log_comment, {c:String}) "
        "AND event_time_microseconds >= fromUnixTimestamp64Micro({a:Int64}) GROUP BY log_comment",
        parameters={"c": got.comment(op), "a": int(got.started * 1e6), "s": int(got.started)},
    ).result_rows
    return cpu_by_request(rows, set(got.request_ids))


def lexical_latency_row(mix: Row, got: Sent[Page], cpu_ms: Sequence[float]) -> Row:
    """The pruned searches against the p95 and CPU bars. A search of the corpus that
    the postings did not rank pruned measures another path: the row is withheld."""
    paths = Counter(p.lexical or "unnamed" for p in got.kept if p is not None)
    figures: dict[str, Any] = {
        "searches": len(got.kept),
        "answered": len(got.answered_ms),
        "p95_ms": round(_pct(got.answered_ms, 0.95), 1),
        "cpu_ms_p95": round(_pct(list(cpu_ms), 0.95), 1),
        "paths": dict(paths),
        "failed": got.failed,
    }
    unpruned = sum(n for p, n in paths.items() if p not in ("pruned", "capped"))
    if why := mix_withholds(mix) or got.shortfall:
        return row("withheld", why, **figures)
    if got.failed:
        return row("fail", f"searches failed: {got.failed}", **figures)
    if unpruned:
        return row(
            "withheld",
            f"{unpruned} searches were not ranked from pruned postings: is the scope's "
            "postings build complete?",
            **figures,
        )
    judged = [
        ("p95", *bar_verdict(got.answered_ms, 0.95, LEXICAL_P95_MS)),
        ("cpu", *bar_verdict(cpu_ms, 0.95, LEXICAL_CPU_MS)),
    ]
    verdict = worst(v for _n, v, _r in judged)
    return row(verdict, "; ".join(f"{n}: {r}" for n, v, r in judged if v == verdict), **figures)


def lexical_equality(
    texts: Sequence[str],
    pruned: Sequence[Page | None],
    exhaustive: Mapping[int, Page | None],
    stops: Iterable[int],
) -> Row:
    """Each judged query's pruned top 50 against its page with every posting scored,
    which runs past 50 to show the tie at the cut whole. Every stop-word query must come
    back capped and partial. A capped corpus query is not judged, and is listed; so is
    one whose tie at the cut runs past the end of its page with every posting scored."""
    stop = set(stops)
    capped = [
        texts[i] for i, p in enumerate(pruned) if i not in stop and p and p.lexical == "capped"
    ]
    uncapped = [
        texts[i]
        for i in sorted(stop)
        if (p := pruned[i]) is None or (p.lexical, p.state) != ("capped", "partial")
    ]
    unanswered = [texts[i] for i, p in exhaustive.items() if p is None or pruned[i] is None]
    paged = {
        i: (q, p) for i, p in exhaustive.items() if p is not None and (q := pruned[i]) is not None
    }
    not_exhaustive = [texts[i] for i, (_q, p) in paged.items() if p.lexical != "exhaustive"]
    past = {i for i, (_q, p) in paged.items() if cut_past_page(p.hits)}
    scored = {i: qp for i, qp in paged.items() if i not in past}
    differ = [texts[i] for i, (q, p) in scored.items() if not same_top(q.hits, p.hits)]
    figures: dict[str, Any] = {
        "judged": len(scored),
        "capped_excluded": capped,
        "tie_past_page": [texts[i] for i in sorted(past)],
        "differ": differ[:20],
        "stop_words_uncapped": uncapped,
    }
    misses = []
    if uncapped:
        misses.append(f"{len(uncapped)} stop-word queries not capped and partial")
    if differ:
        misses.append(
            f"{len(differ)} of {len(scored)} judged queries differ from every posting scored"
        )
    if unanswered:
        misses.append(f"{len(unanswered)} judged queries unanswered")
    if misses:
        return row("fail", "; ".join(misses), **figures)
    if not_exhaustive:
        return row(
            "withheld",
            f"{len(not_exhaustive)} searches with the threshold raised were not ranked "
            "from every posting",
            **figures,
        )
    if not scored:
        return row("withheld", "no uncapped query to judge", **figures)
    return row("pass", f"each of {len(scored)} judged queries holds the same top 50", **figures)


def exhaustive_pages(run: ClassRun, bodies: Sequence[dict[str, Any]]) -> list[Page | None]:
    """Each body searched alone, one at a time, with every posting scored: the pruning
    threshold raised past any namespace's chunks, and put back even when a search
    raises."""
    with Sweep(run, [PRUNE_SETTING]) as sweep:
        sweep.set(PRUNE_SETTING, NEVER_PRUNED)
        got = asyncio.run(_send(run, bodies, None, 1, page_of))
    return got.kept


def lexical(run: ClassRun, put: Put) -> None:
    namespace = run.scope("documents", run.size.largest)
    prune_at = int(run.setting(PRUNE_SETTING))
    capped_at = int(run.setting(CAPPED_SETTING)) * POSTINGS_PER_BLOCK
    held = cf.scope_rows(run.ch, "documents", ds.ORG, namespace, run.corpus.model)
    stops = stop_postings(run.ch, namespace)
    if why := lexical_withheld(held, prune_at, stops, capped_at):
        put("latency", row("withheld", why))
        put("equality", row("withheld", why))
        return
    probes = [q.text for q in run.probes()]
    texts = probes + stop_queries(list(stops))
    bodies = [lexical_body(namespace, t) for t in texts]
    mix, got = under_mix(
        run,
        len(bodies) / LEXICAL_RATE,
        lambda: _send(run, bodies, LEXICAL_RATE, 1, page_of),
    )
    cpu = request_cpu_ms(run, ds.SEARCH, got)
    put("latency", lexical_latency_row(mix, got, list(cpu.values())))
    run.charge()
    judged = [i for i in range(len(probes)) if (p := got.kept[i]) and p.lexical != "capped"]
    pages = exhaustive_pages(
        run, [lexical_body(namespace, texts[i], top_k=MAX_SEARCH_TOP_K) for i in judged]
    )
    put(
        "equality",
        lexical_equality(
            texts, got.kept, dict(zip(judged, pages, strict=True)), range(len(probes), len(texts))
        ),
    )


_GRANULES = re.compile(r"Granules:\s*(\d+)/(\d+)")


def skip_granules(explain: str, index: str) -> tuple[int, int] | None:
    """The granules the skip index `index` kept of those it was given, from the text of
    `EXPLAIN indexes = 1`: the `Granules:` line after its `Name:` line; None when the
    plan does not name it."""
    lines = explain.splitlines()
    for i, line in enumerate(lines):
        if line.strip() != f"Name: {index}":
            continue
        for later in lines[i + 1 :]:
            if later.strip().startswith("Name:"):
                break
            if m := _GRANULES.search(later):
                return int(m[1]), int(m[2])
    return None


def literal_parts_row(index: str, plans: Mapping[str, str]) -> Row:
    """Each part's plan of a literal filter must skip granules through `index`: keep
    fewer than it was given, or none in a part holding no token."""
    misses = []
    for part, text in sorted(plans.items()):
        got = skip_granules(text, index)
        if got is None:
            misses.append(f"{part}: the plan does not use {index}")
        elif got[0] and got[0] >= got[1]:
            misses.append(f"{part}: {index} kept {got[0]}/{got[1]} granules")
    if not plans:
        return row("withheld", "the scope holds no part")
    if misses:
        return row("fail", "; ".join(misses[:20]), parts=len(plans), misses=len(misses))
    return row("pass", f"{index} skips granules in each of {len(plans)} parts", parts=len(plans))


def literal_requests_row(mix: Row, got: Sent[str]) -> Row:
    """Literal searches beside the mix: each reply must name the text index as its
    literal path, against the p95 bar. A build whose replies name no literal path has
    none to measure."""
    answered = [p for p, ms in zip(got.kept, got.latency_ms, strict=True) if ms is not None]
    paths = Counter(p or "unnamed" for p in answered)
    figures: dict[str, Any] = {
        "searches": len(got.kept),
        "p95_ms": round(_pct(got.answered_ms, 0.95), 1),
        "paths": dict(paths),
        "failed": got.failed,
    }
    if why := mix_withholds(mix) or got.shortfall:
        return row("withheld", why, **figures)
    if got.failed:
        return row("fail", f"searches failed: {got.failed}", **figures)
    if not any(p in LITERAL_PATHS for p in paths):
        return row(
            "withheld", f"not built: no reply names a literal path: {dict(paths)}", **figures
        )
    off = sum(n for p, n in paths.items() if p != "index")
    if off:
        return row(
            "fail", f"{off} of {len(answered)} replies did not read the text index", **figures
        )
    return row(*bar_verdict(got.answered_ms, 0.95, LITERAL_P95_MS), **figures)


def content_text_index(ch: Any) -> str:
    """The name of loom.chunks' text index on its lower-case content."""
    rows = ch.query(
        "SELECT name FROM system.data_skipping_indices WHERE database = 'loom' "
        "AND table = 'chunks' AND type = 'text' AND expr = 'content_lc'"
    ).result_rows
    if not rows:
        raise NotBuilt("loom.chunks has no text index on content_lc")
    return str(rows[0][0])


def literal_tokens() -> list[str]:
    """The tokens of a planted literal that the server's literal filter asks the content
    text index for (`inner_tokens`): each a whole token of the planted text."""
    return inner_tokens(ds.literals(0)[0])


def literal_plans(run: ClassRun, namespace: str, tokens: Sequence[str]) -> dict[str, str]:
    """The plan of a literal filter on each part of the scope."""
    scope = {"org": ds.ORG, "ns": namespace}
    parts = run.ch.query(
        "SELECT DISTINCT _part FROM loom.chunks WHERE org = {org:String} "
        "AND namespace = {ns:String}",
        parameters=scope,
    ).result_rows
    return {
        str(part): "\n".join(
            str(line[0])
            for line in run.ch.query(
                "EXPLAIN indexes = 1 SELECT source_uri, chunk_idx FROM loom.chunks "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                "AND hasAnyTokens(content_lc, {toks:Array(String)}) AND _part = {part:String}",
                parameters={**scope, "toks": list(tokens), "part": str(part)},
            ).result_rows
        )
        for (part,) in parts
    }


def literal(run: ClassRun, put: Put) -> None:
    if not run.setting(TEXT_MERGES_SETTING):
        put("parts", row("withheld", LITERAL_OFF))
        put("requests", row("withheld", LITERAL_OFF))
        return
    rows = run.size.largest
    namespace = run.scope("documents", rows)
    index = content_text_index(run.ch)
    put("parts", literal_parts_row(index, literal_plans(run, namespace, literal_tokens())))
    rng = random.Random(7)
    planted = [
        ds.PLANT_EVERY * rng.randrange(max(1, rows // ds.PLANT_EVERY)) for _ in range(run.queries)
    ]
    bodies = [
        {
            "org": ds.ORG,
            "namespace": namespace,
            "query": rng.choice(ds.literals(n)),
            "top_k": TOP_K,
            "namespace_scope": "this",
            "literal": "auto",
            "coverage": "full",
        }
        for n in planted
    ]
    mix, got = under_mix(
        run,
        len(bodies) / LEXICAL_RATE,
        lambda: _send(
            run,
            bodies,
            LEXICAL_RATE,
            1,
            lambda a: str(knowledge_leg_of(a).get("literal") or ""),
            op="search.query",
        ),
    )
    put("requests", literal_requests_row(mix, got))


# --- the cold leg -------------------------------------------------------------------------


@dataclass(frozen=True)
class VectorRead:
    """How a semantic search of one namespace read its vectors: the method its coverage
    names, why the method's index was skipped ('' when it was not), and the leg's tier."""

    method: str
    skipped: str
    tier: str


def vector_read_of(answer: Mapping[str, Any]) -> VectorRead:
    leg = knowledge_leg_of(answer)
    first: dict[str, Any] = next(iter(leg.get("vector") or []), {})
    return VectorRead(
        str(first.get("method") or ""), str(first.get("skipped") or ""), str(leg.get("tier") or "")
    )


def restart(command: str, replicas: Sequence[str], timeout_s: float) -> list[str]:
    """Run the restart hook for each of `replicas` at once: `command` split as a shell
    splits it, `{replica}` replaced in each word, run with no shell. Each failure."""
    words = shlex.split(command)

    def one(replica: str) -> str:
        argv = [w.replace("{replica}", replica) for w in words]
        try:
            done = subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout_s, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"{replica}: {type(e).__name__}"
        if done.returncode:
            return f"{replica}: exit {done.returncode}: {done.stderr.strip()[:200]}"
        return ""

    with ThreadPoolExecutor(max_workers=max(1, len(replicas))) as pool:
        return [m for m in pool.map(one, replicas) if m]


def cold_phases(replicas: Sequence[str]) -> list[tuple[str, tuple[str, ...]]]:
    """The cold leg's restarts in order: the first replica, then every replica at once."""
    return [("one-replica", tuple(replicas[:1])), ("every-replica", tuple(replicas))]


def _epoch(at: Any) -> float:
    if not at:
        return 0.0
    return datetime.fromisoformat(str(at)).timestamp()


Samples = Sequence[tuple[float, Mapping[str, Any]]]  # (the bench's time, a status read then)


def all_warm(status: Mapping[str, Any]) -> bool:
    """Whether a status says the server reads the graph: every replica holds it loaded."""
    replicas = status.get("replicas") or []
    return bool(replicas) and all(r.get("warm") for r in replicas)


def cold_window(samples: Samples) -> tuple[float, float] | None:
    """The first and last sample times of the first run of samples in which the server
    read the graph cold, by its own status; None when none did. A search sent between
    them read a cold graph. One sent before the server saw the restart, which it reads
    from the replica's uptime within seconds, or after the last cold sample may have
    read it warm."""
    window: tuple[float, float] | None = None
    for at, status in samples:
        if not all_warm(status):
            window = (window[0] if window else at, at)
        elif window:
            break
    return window


def warmed_up(
    samples: Samples, before: Mapping[str, Any], since: float, restarted: int
) -> tuple[float | None, dict[str, float | None]]:
    """The seconds from a restart at `since` to the first sample with every replica warm,
    `restarted` of them warmed again since `before` (the status read just before the
    restart), and each of those replicas' own warm-up seconds; (None, {}) while no
    sample was. A replica's `warmed_at` is on its own clock, so it is compared only with
    its own earlier one."""
    was = {str(r.get("replica")): _epoch(r.get("warmed_at")) for r in before.get("replicas") or []}
    for at, status in samples:
        again = {
            str(r.get("replica")): r.get("warmup_seconds")
            for r in status.get("replicas") or []
            if _epoch(r.get("warmed_at")) > was.get(str(r.get("replica")), 0.0)
        }
        if all_warm(status) and len(again) >= restarted:
            return at - since, again
    return None, {}


def cold_phase_row(
    mix: Row,
    got: Sent[VectorRead],
    scopes: Sequence[str],
    methods: Mapping[str, str],
    cold: Mapping[str, tuple[float, float] | None],
    warmup_s: Mapping[str, float | None],
    cpu_ms: Mapping[str, float],
    *,
    unread: Mapping[str, str] | None = None,
) -> Row:
    """One phase of the cold leg: each method's p95 against the bar over the searches of
    the phase, with its CPU; each graph scope's warm-up time; a search of a graph scope
    sent while the server read it cold (`cold`) must have skipped the graph as `cold`,
    and those searches' p95 and CPU are the cold path's. A graph scope of `cold` that no
    search read while cold measured no cold read: the phase is withheld. `scopes[i]` is
    search `i`'s namespace; `cpu_ms` is each request's CPU by its id; `unread` is each
    graph scope whose status reads all failed, with the last failure."""
    per_method: dict[str, list[float]] = {}
    method_cpu: dict[str, list[float]] = {}
    cold_ms: list[float] = []
    cold_cpu: list[float] = []
    cold_reads: Counter[str] = Counter()
    paths: list[str] = []
    tiered = 0
    for i, ms in enumerate(got.latency_ms):
        ns, sent, read, rid = scopes[i], got.sent_at[i], got.kept[i], got.request_ids[i]
        if ms is None or read is None or sent is None:
            continue
        cpu = cpu_ms.get(rid or "")
        per_method.setdefault(methods[ns], []).append(ms)
        if cpu is not None:
            method_cpu.setdefault(methods[ns], []).append(cpu)
        window = cold.get(ns)
        if window is None or not window[0] <= sent <= window[1]:
            continue
        cold_reads[ns] += 1
        cold_ms.append(ms)
        if cpu is not None:
            cold_cpu.append(cpu)
        tiered += read.tier == COLD
        if read.skipped != COLD:
            paths.append(
                f"a search of {ns} while cold read {read.method or 'no method'} "
                f"(skipped: {read.skipped or 'none'})"
            )
    unread = unread or {}
    figures: dict[str, Any] = {
        "p95_ms": {m: round(_pct(v, 0.95), 1) for m, v in per_method.items()},
        "cpu_ms_p95": {m: round(_pct(v, 0.95), 1) for m, v in method_cpu.items()},
        "warmup_s": {ns: None if s is None else round(s, 1) for ns, s in warmup_s.items()},
        "cold_reads": len(cold_ms),
        "cold_tier_share": round(tiered / len(cold_ms), 3) if cold_ms else None,
        "cold_path_p95_ms": round(_pct(cold_ms, 0.95), 1) if cold_ms else None,
        "cold_path_cpu_ms_p95": round(_pct(cold_cpu, 0.95), 1) if cold_cpu else None,
        "failed": got.failed,
    }
    if why := mix_withholds(mix) or got.shortfall:
        return row("withheld", why, **figures)
    misses = [f"no status read of {ns} answered: {e}" for ns, e in sorted(unread.items())]
    if still := sorted(ns for ns, s in warmup_s.items() if s is None and ns not in unread):
        misses.append(f"graphs still cold: {', '.join(still)}")
    if got.failed:
        misses.append(f"searches failed: {got.failed}")
    if misses or paths:
        return row("fail", "; ".join([*misses, *paths][:10]), **figures)
    if unseen := sorted(ns for ns in cold if not cold_reads[ns]):
        return row(
            "withheld",
            f"no search read {', '.join(unseen)} while the server read it cold: the graphs "
            "warmed before the first search",
            **figures,
        )
    judged = [(m, *bar_verdict(v, 0.95, COLD_P95_MS)) for m, v in sorted(per_method.items())]
    if not judged:
        return row("withheld", "no answered search to judge", **figures)
    verdict = worst(v for _m, v, _r in judged)
    return row(verdict, "; ".join(f"{m}: {r}" for m, v, r in judged if v == verdict), **figures)


def hot_namespaces(searches: Mapping[str, int], share: float = HOT_SHARE) -> list[str]:
    """The fewest most searched namespaces that together take `share` of the
    searches."""
    total = sum(searches.values())
    hot: list[str] = []
    taken = 0
    for ns, n in sorted(searches.items(), key=lambda kv: (-kv[1], kv[0])):
        if total and taken >= share * total:
            break
        hot.append(ns)
        taken += n
    return hot


def page_cache_share(
    vector_bytes: int, hot_rows: int, all_rows: int, host_memory_gb: float
) -> float:
    """The share of a host's memory the hot namespaces' full-precision vectors need:
    the vector column's stored bytes scaled by their share of its rows."""
    if not all_rows or host_memory_gb <= 0:
        return 0.0
    return vector_bytes * hot_rows / all_rows / (host_memory_gb * 2**30)


def page_cache_figures(run: ClassRun, got: Sent[Any]) -> dict[str, Any]:
    """The page-cache share the namespaces the mix searched most need, from the search
    events of the stream's window, a mirror's in their own table among them and the
    stream's own left out, and the chunks table's vector column on one replica."""
    if run.host_memory_gb <= 0:
        return {"page_cache_share": None, "page_cache": "no --host-memory-gb"}
    window = {
        "org": ds.ORG,
        "a": int(got.started * 1000),
        "b": int(got.ended * 1000),
        "own": f"{got.tag}-",
    }
    searched = run.ch.query(
        f"SELECT namespace, count() FROM {ALL_EVENTS} WHERE org = {{org:String}} "
        "AND operation IN ('search.query', 'knowledge.search') "
        "AND NOT startsWith(request_id, {own:String}) "
        "AND ts BETWEEN fromUnixTimestamp64Milli({a:Int64}) "
        "AND fromUnixTimestamp64Milli({b:Int64}) "
        "GROUP BY namespace",
        parameters=window,
    ).result_rows
    hot = hot_namespaces({str(ns): int(n) for ns, n in searched})
    stored, rows = run.ch.query(
        "SELECT sum(column_data_compressed_bytes), sum(rows) FROM system.parts_columns "
        "WHERE database = 'loom' AND table = 'chunks' AND column = 'embedding' AND active"
    ).result_rows[0]
    hot_rows = int(
        run.ch.query(
            "SELECT count() FROM loom.chunks WHERE org = {org:String} "
            "AND namespace IN {hot:Array(String)}",
            parameters={"org": ds.ORG, "hot": hot},
        ).result_rows[0][0]
    )
    share = page_cache_share(int(stored or 0), hot_rows, int(rows or 0), run.host_memory_gb)
    return {"page_cache_share": round(share, 4), "hot_namespaces": hot, "hot_rows": hot_rows}


def disk_reads(run: ClassRun, since: float, until: float) -> dict[str, Any]:
    """The bytes a second the window's statements read from disk on every replica, and
    each host's block-device read metrics beside it where ClickHouse keeps them."""
    seconds = max(1.0, until - since)
    window = {"s": int(since), "u": math.ceil(until)}
    read = run.ch.query(
        f"SELECT sum(ProfileEvents['OSReadBytes']) FROM {run.flushed_log('query_log')} "
        f"WHERE type = 'QueryFinish' AND {LOGGED_SINCE} AND {LOGGED_UNTIL} "
        "AND event_time_microseconds BETWEEN "
        "fromUnixTimestamp64Micro({a:Int64}) AND fromUnixTimestamp64Micro({b:Int64})",
        parameters={**window, "a": int(since * 1e6), "b": int(until * 1e6)},
    ).result_rows[0][0]
    out: dict[str, Any] = {"os_read_mib_per_s": round(int(read or 0) / seconds / 2**20, 1)}
    kept = run.ch.query(
        "SELECT count() FROM system.tables WHERE database = 'system' "
        "AND name = 'asynchronous_metric_log'"
    ).result_rows[0][0]
    if kept:
        devices = run.ch.query(
            "SELECT hostName(), metric, avg(value) "
            f"FROM {run.flushed_log('asynchronous_metric_log')} "
            f"WHERE metric LIKE 'BlockReadBytes_%' AND {LOGGED_SINCE} AND {LOGGED_UNTIL} "
            "GROUP BY 1, 2",
            parameters=window,
        ).result_rows
        means: dict[str, dict[str, float]] = {}
        for host, metric, value in devices:
            means.setdefault(str(host), {})[str(metric)] = round(float(value), 1)
        out["block_read_bytes_mean"] = means
    return out


def cold_bodies(run: ClassRun, scopes: Sequence[str], seconds: float) -> list[dict[str, Any]]:
    texts = [q.text for q in run.probes()]
    n = int(seconds * COLD_RATE)
    return [
        search_body(scopes[i % len(scopes)], texts[i % len(texts)], coverage="full")
        for i in range(n)
    ]


class StatusSampler:
    """Each graph scope's `knowledge.vector_search_status`, read every `COLD_SAMPLE_S` by
    a thread of its own from its start until it is stopped, so a restart's cold period is
    read from the hook's return on, while the load mix still probes. A read that fails,
    as one may while a restarted replica's connections recover, is a missed sample:
    counted, and read again at the next interval."""

    def __init__(self, run: ClassRun, scopes: Sequence[str]) -> None:
        self.run = run
        self.samples: dict[str, list[tuple[float, Mapping[str, Any]]]] = {ns: [] for ns in scopes}
        self.missed: Counter[str] = Counter()
        self.failure: dict[str, str] = {}
        self._halt = threading.Event()
        self._thread = threading.Thread(target=self._sample, name="status-sampler", daemon=True)

    def __enter__(self) -> StatusSampler:
        self._thread.start()
        return self

    def __exit__(
        self, _t: type[BaseException] | None, _e: BaseException | None, _tb: TracebackType | None
    ) -> None:
        self.stop()
        self._thread.join()

    def stop(self) -> None:
        self._halt.set()

    def unread(self) -> dict[str, str]:
        """Each scope no read of which answered, with the last failure."""
        return {ns: self.failure.get(ns, "") for ns, kept in self.samples.items() if not kept}

    def _sample(self) -> None:
        while True:
            for ns, kept in self.samples.items():
                try:
                    kept.append((time.time(), status_of(self.run, ns)))
                except (NotBuilt, httpx.HTTPError) as e:
                    self.missed[ns] += 1
                    self.failure[ns] = str(e)[:200] or type(e).__name__
            if self._halt.wait(COLD_SAMPLE_S):
                return


def cold_phase(
    run: ClassRun, methods: Mapping[str, str], graphs: Sequence[str], replicas: Sequence[str]
) -> Row:
    """Restart `replicas`, then search beside the mix while each graph scope's status is
    read from the hook's return on, until every graph is warm again and the baseline's
    length of searches has passed, or for `run.cold_wait_s` of them."""
    scopes = list(methods)
    before = {ns: status_of(run, ns) for ns in graphs}
    since = time.time()
    if failed := restart(run.restart_command, replicas, run.cold_wait_s):
        return row("fail", f"the restart hook failed: {'; '.join(failed)}")
    bodies = cold_bodies(run, scopes, run.cold_wait_s)
    with StatusSampler(run, graphs) as sampler:

        def warm(ns: str) -> bool:
            return warmed_up(sampler.samples[ns], before[ns], since, len(replicas))[0] is not None

        async def watch(stop: asyncio.Event) -> None:
            began = time.time()
            while time.time() - began < run.cold_wait_s:
                await asyncio.sleep(COLD_SAMPLE_S)
                if time.time() - began >= COLD_BASELINE_S and all(map(warm, graphs)):
                    break
            stop.set()

        async def both() -> Sent[VectorRead]:
            stop = asyncio.Event()
            got, _ = await asyncio.gather(
                _send(run, bodies, COLD_RATE, 1, vector_read_of, stop=stop), watch(stop)
            )
            sampler.stop()
            return got

        mix, got = under_mix(run, run.cold_wait_s, both)
    samples = sampler.samples
    warmups = {ns: warmed_up(s, before[ns], since, len(replicas)) for ns, s in samples.items()}
    judged = cold_phase_row(
        mix,
        got,
        [b["namespace"] for b in bodies],
        methods,
        {ns: cold_window(s) for ns, s in samples.items()},
        {ns: w[0] for ns, w in warmups.items()},
        request_cpu_ms(run, ds.SEARCH, got),
        unread=sampler.unread(),
    )
    judged.update(
        disk_reads(run, got.started, got.ended),
        replicas=list(replicas),
        replica_warmup_s={ns: w[1] for ns, w in warmups.items()},
        status_reads_missed=dict(sampler.missed),
    )
    return judged


def index_worker_withholds(workers: Mapping[str, Mapping[str, Any]]) -> str:
    """Why no graph is built, or warmed again after a restart, while a leg runs: the build
    has no vector index worker, or no process runs its passes; '' when one does."""
    worker = workers.get(INDEX_WORKER)
    if worker is None:
        return f"not built: the worker {INDEX_WORKER} is not registered"
    if worker.get("state") not in RUNNING:
        return (
            f"no process runs the worker {INDEX_WORKER} (state {worker.get('state')}): "
            "run the server's background workers"
        )
    return ""


def cold(run: ClassRun, put: Put) -> None:
    rows = ("warm", *(name for name, _ in cold_phases(run.replicas)))
    why = NO_HOOK
    if run.restart_command and run.replicas:
        why = index_worker_withholds(ds.registered_workers(run.base_url, run.admin))
    if why:
        for name in rows:
            put(name, row("withheld", why))
        return
    graph_scope = run.scope("documents", run.size.largest)
    scan_scope = run.scope("documents", COLD_SCAN_ROWS)
    set_method(run, graph_scope, "hnsw")
    set_method(run, scan_scope, SCAN)
    methods = {graph_scope: "hnsw", scan_scope: SCAN}
    bodies = cold_bodies(run, list(methods), COLD_BASELINE_S)
    mix, got = under_mix(
        run, COLD_BASELINE_S, lambda: _send(run, bodies, COLD_RATE, 1, vector_read_of)
    )
    scopes = [b["namespace"] for b in bodies]
    warm = cold_phase_row(mix, got, scopes, methods, {}, {}, request_cpu_ms(run, ds.SEARCH, got))
    warm.update(disk_reads(run, got.started, got.ended), **page_cache_figures(run, got))
    put("warm", warm)
    for name, replicas in cold_phases(run.replicas):
        run.charge()
        put(name, cold_phase(run, methods, [graph_scope], replicas))


# --- the back-fill leg --------------------------------------------------------------------


def _graph_names() -> list[str]:
    """The documents graph tables by their names in the system tables."""
    return [t.removeprefix("loom.") for t in DOCUMENT_INDEX.tables]


def graph_parts(ch: Any, namespaces: Sequence[str]) -> dict[str, set[str]]:
    """Each graph table's active parts that hold rows of `namespaces`."""
    out: dict[str, set[str]] = {}
    for table in DOCUMENT_INDEX.tables:
        rows = ch.query(
            f"SELECT DISTINCT _part FROM {table} WHERE org = {{org:String}} "
            "AND namespace IN {nss:Array(String)}",
            parameters={"org": ds.ORG, "nss": list(namespaces)},
        ).result_rows
        out[table.removeprefix("loom.")] = {str(p) for (p,) in rows}
    return out


def parts_replaced(
    before: Mapping[str, set[str]], after: Mapping[str, set[str]], merged: Mapping[str, set[str]]
) -> list[str]:
    """The parts each table held before and holds no more, that no merge took in."""
    return sorted(
        f"{table}/{part}"
        for table, parts in before.items()
        for part in parts - after.get(table, set()) - merged.get(table, set())
    )


def merged_from(run: ClassRun, since: float) -> dict[str, set[str]]:
    """The parts each graph table's merges since `since` took in, on every replica."""
    rows = run.ch.query(
        f"SELECT table, arrayJoin(merged_from) FROM {run.flushed_log('part_log')} "
        "WHERE database = 'loom' AND table IN {t:Array(String)} AND event_type = 'MergeParts' "
        f"AND {LOGGED_SINCE}",
        parameters={"t": _graph_names(), "s": int(since)},
    ).result_rows
    out: dict[str, set[str]] = {}
    for table, part in rows:
        out.setdefault(str(table), set()).add(str(part))
    return out


def graph_mutations(ch: Any, since: float) -> list[str]:
    """`MATERIALIZE INDEX` mutations on a graph table since `since`."""
    rows = ch.query(
        "SELECT table, command FROM system.mutations WHERE database = 'loom' "
        "AND table IN {t:Array(String)} "
        "AND positionCaseInsensitive(command, 'MATERIALIZE INDEX') > 0 "
        "AND create_time >= toDateTime({a:Int64})",
        parameters={"t": _graph_names(), "a": int(since)},
    ).result_rows
    return [f"{t}: {c}" for t, c in rows]


def whole_windows(rows: Iterable[tuple[int, int]], span_s: float) -> dict[int, int]:
    """The `(window, graph searches)` rows of each whole `GRAPH_WINDOW_S` window of a
    stream that ran `span_s` seconds; a window with none holds 0, and the part window at
    the end is left out."""
    got = {int(w): int(n) for w, n in rows}
    return {w: got.get(w, 0) for w in range(int(span_s // GRAPH_WINDOW_S))}


def graph_search_windows(run: ClassRun, op: str, got: Sent[Any]) -> dict[int, int]:
    """Graph searches (USearchSearchCount) of the stream's statements on every replica in
    each whole window of `GRAPH_WINDOW_S` from its start."""
    rows = run.ch.query(
        "SELECT intDiv(toUInt32(event_time) - {s:UInt32}, {w:UInt32}), "
        f"sum(ProfileEvents['USearchSearchCount']) FROM {run.flushed_log('query_log')} "
        f"WHERE type = 'QueryFinish' AND {LOGGED_SINCE} "
        "AND startsWith(log_comment, {c:String}) GROUP BY 1",
        parameters={"s": int(got.started), "w": GRAPH_WINDOW_S, "c": got.comment(op)},
    ).result_rows
    return whole_windows(rows, got.ended - got.started)


def intact_misses(
    before: Mapping[str, Mapping[str, Any]],
    after: Mapping[str, Mapping[str, Any]],
    mutations: Sequence[str],
    replaced: Sequence[str],
    windows: Mapping[str, Mapping[int, int]],
) -> list[str]:
    """What shows another graph was touched by the back-fill: a scope whose graph is
    no longer ready or was built again, a `MATERIALIZE INDEX` on a graph table, a part
    gone that no merge took in, or a window in which a scope's searches read no graph."""
    misses = []
    for ns, was in before.items():
        now = after.get(ns, {})
        if now.get("state") != "ready" or now.get("built_at") != was.get("built_at"):
            misses.append(
                f"{ns}: state {now.get('state')}, built {was.get('built_at')} -> "
                f"{now.get('built_at')}"
            )
    misses += [f"a graph table mutation: {m}" for m in mutations]
    if replaced:
        misses.append(f"parts replaced outside a merge: {', '.join(replaced[:10])}")
    for ns, per in windows.items():
        empty = [w for w, n in sorted(per.items()) if not n]
        if empty:
            misses.append(f"{ns}: no graph read in windows {empty}")
    return misses


def intact_row(misses: Sequence[str]) -> Row:
    if misses:
        return row("fail", f"other graphs not intact: {'; '.join(misses[:10])}")
    return row("pass", "every other graph intact")


def writes_row(wrote: Wrote, batch: int, withheld: str = "") -> Row:
    """The back-fill's writes: evidence only beside a mix that was not withheld
    (`withheld`) and within 5% of the schedule, every write answered. The parts figures
    are those of writes whose parts were sampled."""
    docs_per_hour = wrote.loop.achieved_rate * batch * 3600
    figures: dict[str, Any] = {
        "docs_per_hour": round(docs_per_hour),
        "outcomes": dict(wrote.outcomes),
    }
    if wrote.parts_peak is not None:
        figures.update(parts_peak=wrote.parts_peak, parts_samples_missed=wrote.samples_missed)
    if why := withheld or rate_shortfall(wrote.loop):
        return row("withheld", why, **figures)
    failed = {k: n for k, n in wrote.outcomes.items() if k != "ok"}
    if failed:
        return row("fail", f"writes failed: {failed}", **figures)
    return row("pass", f"{docs_per_hour:,.0f} documents an hour", **figures)


def build_row(replaces: int, build_s: float | None, *, staged: bool) -> Row:
    """The new namespace's graph: built once through the staging table. A build that
    replaced nothing and whose staging table took no part (`staged`) ran before the
    first write landed, so it measures nothing."""
    figures = {"staging_replaces": replaces, "build_s": build_s}
    if not replaces and not staged:
        return row("withheld", UNSTAGED, **figures)
    if replaces != 1:
        return row("fail", f"built once: {replaces} staging replaces, one expected", **figures)
    return row("pass", "one build through the staging table", **figures)


def staging_replaces(run: ClassRun, pid: str, since: float) -> int:
    """The staging replaces into a graph table for partition `pid` since `since`, on
    every replica: the replace statements from the query log, then the parts they made
    from the part log."""
    replaced = run.ch.query(
        f"SELECT DISTINCT query_id FROM {run.flushed_log('query_log')} "
        f"WHERE type = 'QueryFinish' AND {LOGGED_SINCE} "
        "AND positionCaseInsensitive(query, 'REPLACE PARTITION') > 0 "
        "AND position(query, {staging:String}) > 0",
        parameters={"s": int(since), "staging": DOCUMENT_INDEX.staging_table},
    ).result_rows
    if not replaced:
        return 0
    (n,) = run.ch.query(
        f"SELECT uniqExact(query_id) FROM {run.flushed_log('part_log')} "
        "WHERE database = 'loom' AND table IN {t:Array(String)} AND event_type = 'NewPart' "
        f"AND partition_id = {{pid:String}} AND {LOGGED_SINCE} "
        "AND query_id IN {ids:Array(String)}",
        parameters={
            "t": _graph_names(),
            "pid": pid,
            "s": int(since),
            "ids": [str(q) for (q,) in replaced],
        },
    ).result_rows[0]
    return int(n)


def build_started(run: ClassRun, pid: str, since: float) -> float | None:
    """When the build's first part reached the staging table, on any replica."""
    (first,) = run.ch.query(
        "SELECT toUnixTimestamp64Micro(min(event_time_microseconds)) "
        f"FROM {run.flushed_log('part_log')} WHERE database = 'loom' "
        "AND table = {t:String} AND event_type = 'NewPart' AND partition_id = {pid:String} "
        f"AND {LOGGED_SINCE}",
        parameters={"t": DOCUMENT_INDEX.staging_name, "pid": pid, "s": int(since)},
    ).result_rows[0]
    return int(first) / 1e6 if first and int(first) > 0 else None


def partition_of(ch: Any, table: str, namespace: str) -> str:
    rows = ch.query(
        f"SELECT DISTINCT _partition_id FROM loom.{table} WHERE org = {{org:String}} "
        "AND namespace = {ns:String} LIMIT 1",
        parameters={"org": ds.ORG, "ns": namespace},
    ).result_rows
    if not rows:
        raise NotBuilt(f"{namespace}'s graph holds no row in {table}")
    return str(rows[0][0])


def merge_cpu_s(
    run: ClassRun, table: str, pid: str, since: float, until: float
) -> tuple[float, int]:
    """The CPU seconds and count of the table's merges of partition `pid` in the window,
    summed over every replica."""
    cpu, n = run.ch.query(
        "SELECT sum(ProfileEvents['OSCPUVirtualTimeMicroseconds']) / 1e6, count() "
        f"FROM {run.flushed_log('part_log')} WHERE database = 'loom' AND table = {{t:String}} "
        "AND event_type = 'MergeParts' AND partition_id = {pid:String} "
        f"AND {LOGGED_SINCE} AND {LOGGED_UNTIL}",
        parameters={"t": table, "pid": pid, "s": int(since), "u": math.ceil(until)},
    ).result_rows[0]
    return float(cpu or 0.0), int(n)


def copy_backfill_row() -> Row:
    """The copy back-fill of a collection: this build has none, so the row has nothing to
    measure and does not count toward admission."""
    return row("withheld", NO_COPY_BACKFILL, applies=False)


@dataclass(frozen=True)
class Wrote:
    """A back-fill's writes: the loop and each outcome's count; for writes whose parts
    were sampled, the most parts a chunks partition reached and the samples of the
    parts that failed to read."""

    loop: LoopResult
    outcomes: Counter[str]
    parts_peak: int | None = None
    samples_missed: int = 0


async def write_backfill(
    run: ClassRun, namespace: str, docs_per_hour: float, seconds: float, *, sample: bool
) -> Wrote:
    """Documents into `namespace` at `docs_per_hour` for `seconds` with the run's admin
    token, open loop; with `sample`, the parts every `BACKFILL_SAMPLE_S`."""
    outcomes: Counter[str] = Counter()
    done = asyncio.Event()

    async def sampler() -> tuple[int, int]:
        """The most parts a chunks partition reached, and the samples that failed: a
        failed read is a missed sample, never the leg's failure."""
        pool = run.pool()
        peak = missed = 0
        while not done.is_set():
            try:
                peak = max(peak, await asyncio.to_thread(ds.most_parts, pool))
            except ClickHouseError:
                missed += 1
            with suppress(TimeoutError):
                await asyncio.wait_for(done.wait(), BACKFILL_SAMPLE_S)
        return peak, missed

    async with httpx.AsyncClient(
        base_url=run.base_url, timeout=dsl.REQUEST_TIMEOUT_S, headers=run.admin
    ) as http:
        sampled = asyncio.create_task(sampler()) if sample else None
        try:
            loop = await ds.backfill_writer(
                http,
                random.Random(namespace),
                docs_per_hour / 3600,
                seconds,
                batch=dsl.BACKFILL_BATCH,
                answered=lambda outcome, _ms: outcomes.update([outcome]),
                namespace=namespace,
            )
        finally:
            done.set()
            peak, missed = await sampled if sampled else (None, 0)
    return Wrote(loop, outcomes, parts_peak=peak, samples_missed=missed)


def backfill_hour(run: ClassRun, namespace: str, other: str) -> tuple[Row, Wrote, Sent[None]]:
    """An hour of back-fill into `namespace` beside the mix, the mix's own back-fill
    stream off, while `other` is searched: the mix's row, the writes and the searches."""
    probes = itertools.cycle(run.probes())
    searched = [
        search_body(other, next(probes).text) for _ in range(int(BACKFILL_S * BACKFILL_SEARCH_RATE))
    ]

    async def stream() -> tuple[Wrote, Sent[None]]:
        return await asyncio.gather(
            write_backfill(run, namespace, BACKFILL_DOCS_PER_HOUR, BACKFILL_S, sample=True),
            _send(run, searched, BACKFILL_SEARCH_RATE, 1, lambda _a: None),
        )

    mix, (wrote, got) = under_mix(run, BACKFILL_S, stream, backfill_docs_per_s=0.0)
    return mix, wrote, got


def search_row(mix: Row, got: Sent[Any]) -> Row:
    """The other graph scope's searches during the back-fill against their bar."""
    p95_ms = round(_pct(got.answered_ms, 0.95), 1)
    if why := mix_withholds(mix) or got.shortfall:
        return row("withheld", why, p95_ms=p95_ms)
    if got.failed:
        return row("fail", f"searches failed: {got.failed}", p95_ms=p95_ms)
    verdict, said = bar_verdict(got.answered_ms, 0.95, SEARCH_P95_MS)
    return row(verdict, said, p95_ms=p95_ms)


def built_once(run: ClassRun, pid: str, since: float, status: Mapping[str, Any]) -> Row:
    """The new namespace's build: the staging replaces into its graph partition since its
    method was set, and the build time."""
    started = build_started(run, pid, since)
    built = _epoch(status.get("built_at"))
    build_s = round(built - started, 1) if started and built else None
    return build_row(staging_replaces(run, pid, since), build_s, staged=started is not None)


def steady_merges(run: ClassRun, namespace: str, table: str, pid: str) -> Row:
    """The graph's merge CPU over `STEADY_S` of writes at the steady rate after the build,
    which replace documents of the back-fill."""
    t0 = time.time()
    steady = asyncio.run(
        write_backfill(run, namespace, run.steady_docs_per_hour, STEADY_S, sample=False)
    )
    cpu_s, merges = merge_cpu_s(run, table, pid, t0, time.time())
    judged = writes_row(steady, dsl.BACKFILL_BATCH)
    judged.update(merge_cpu_s=round(cpu_s, 1), merges=merges)
    if judged["verdict"] == "pass":
        judged["reason"] = f"{cpu_s:,.1f} CPU-s over {merges} merges of the graph"
    return judged


def erase_namespace(run: ClassRun, namespace: str) -> None:
    """Set the back-fill's namespace back to the scan, so its graph leaves, and erase it:
    the bench org's own rows, which every later run would otherwise carry."""
    try:
        with run.http() as http:
            http.post(
                "/v1/knowledge.vector_search_set",
                json={"org": ds.ORG, "namespace": namespace, "method": SCAN},
            )
            r = http.post(
                "/v1/erasure.request",
                json={
                    "org": ds.ORG,
                    "scope_type": "namespace_list",
                    "scope_value": json.dumps([namespace]),
                    "requester": "documents-class-bench",
                    # A namespace the leg made: no external backend holds its rows.
                    "external": False,
                },
            )
        status = r.json().get("status") if r.status_code == 200 else f"answered {r.status_code}"
    except httpx.HTTPError as e:
        status = type(e).__name__
    if status != "completed":
        print(f"the erasure of {namespace} is {status}: see erasure.status", flush=True)


def set_empty_hnsw(run: ClassRun, namespace: str) -> None:
    """Set the empty `namespace` to `hnsw`, which starts its build. The dry run refuses
    the method below its minimum chunks, so the minimum is 0 for this set alone."""
    with Sweep(run, [MIN_CHUNKS_SETTING]) as sweep:
        sweep.set(MIN_CHUNKS_SETTING, 0)
        configure(run, namespace, "hnsw")


def backfill_into(run: ClassRun, put: Put, namespace: str, other: str) -> None:
    """The back-fill into the new `namespace`, set to `hnsw` before its first write so
    that its build runs during the writes, beside `other`'s graph."""
    before = {other: status_of(run, other)}
    parts_before = graph_parts(run.ch, [other])
    since = time.time()
    set_empty_hnsw(run, namespace)
    mix, wrote, got = backfill_hour(run, namespace, other)
    put("writes", writes_row(wrote, dsl.BACKFILL_BATCH, mix_withholds(mix)))
    put("search", search_row(mix, got))
    run.charge()
    status = wait_serving(run, namespace, "hnsw")
    table = str(status.get("table") or "")
    pid = partition_of(run.ch, table, namespace)
    misses = intact_misses(
        before,
        {other: status_of(run, other)},
        graph_mutations(run.ch, since),
        parts_replaced(parts_before, graph_parts(run.ch, [other]), merged_from(run, since)),
        {other: graph_search_windows(run, ds.SEARCH, got)},
    )
    put("intact", intact_row(misses))
    put("build", built_once(run, pid, since, status))
    run.charge()
    put("merge", steady_merges(run, namespace, table, pid))


def backfill(run: ClassRun, put: Put) -> None:
    put("copy", copy_backfill_row())
    if why := index_worker_withholds(ds.registered_workers(run.base_url, run.admin)):
        for name in BACKFILL_ROWS:
            put(name, row("withheld", why))
        return
    other = run.scope("documents", run.size.largest)
    set_method(run, other, "hnsw")
    namespace = f"class-backfill-{int(time.time())}"
    try:
        backfill_into(run, put, namespace, other)
    finally:
        erase_namespace(run, namespace)


# Each leg's measurement, in the order `LEGS` runs them.
RUNNERS: Final[dict[str, Callable[[ClassRun, Put], None]]] = {
    "codes-grid": codes_grid,
    "thresholds": thresholds,
    "graph": graph,
    "ivf": ivf,
    "part-budget": part_budget,
    "min-chunks": min_chunks,
    "metadata-filter": metadata_filter,
    "concurrency": concurrency,
    "scoped": scoped,
    "ivf-vs-scan": ivf_vs_scan,
    "stored-bytes": stored_bytes,
    "lexical": lexical,
    "literal": literal,
    "cold": cold,
    "backfill": backfill,
}
# The legs that run beside the load mix, which needs the load test's store and tokens.
MIXED: Final = frozenset(
    {
        "thresholds",
        "metadata-filter",
        "scoped",
        "stored-bytes",
        "lexical",
        "literal",
        "cold",
        "backfill",
    }
)


def run_legs(run: ClassRun, legs: Sequence[str], admitted: bool) -> Verdict:
    """Each leg in order, each row kept as it is measured: the worst verdict of the rows
    that count, `withheld` when none counts. A leg the server lacks is withheld naming
    what is missing; a leg that fails on an error fails its row and the run goes on. At
    the spend cap the leg in progress and every later one are withheld."""
    verdicts: list[str] = []
    capped = False

    for leg in legs:

        def put(name: str, measured: Row, leg: str = leg) -> None:
            if not admitted:
                measured["reason"] = f"{measured['reason']}; {NOT_EVIDENCE}"
            if measured.get("applies", True):
                verdicts.append(measured["verdict"])
            run.result.setdefault("legs", {}).setdefault(leg, {})[name] = measured
            if run.out:
                _save(run.out, run.result)
            print(f"{leg} {name}: {measured['verdict']} — {measured['reason']}", flush=True)

        if capped:
            put("leg", row("withheld", SPEND_CAP))
            continue
        try:
            run.charge()
            RUNNERS[leg](run, put)
        except SpendCapReached:
            capped = True
            put("leg", row("withheld", SPEND_CAP))
        except NotBuilt as e:
            put("leg", row("withheld", f"not built: {e}"))
        except Exception as e:  # noqa: BLE001 — one leg's error fails its row, not the others
            put("leg", row("fail", f"{type(e).__name__}: {str(e)[:300]}"))
    return worst(verdicts) if verdicts else "withheld"


def roll_up(legs: Mapping[str, Mapping[str, Row]], admitted: bool) -> dict[str, Any]:
    """The admission summary: every row's verdict by `leg.row`, the rows that do not count
    (`applies: false`), the legs that did not run, and whether the run admits its class:
    every leg ran on an admitting corpus and every row that counts passed. A row withheld
    for any other reason, a build that lacks what it measures among them, counts: the
    class is not admitted on a measurement not made."""
    rows = {f"{leg}.{name}": r for leg, named in legs.items() for name, r in named.items()}
    counted = [r["verdict"] for r in rows.values() if r.get("applies", True)]
    not_run = [leg for leg in LEGS if leg not in legs]
    return {
        "rows": {name: r["verdict"] for name, r in rows.items()},
        "not_counted": sorted(name for name, r in rows.items() if not r.get("applies", True)),
        "not_run": not_run,
        "admits_class": admitted
        and not not_run
        and bool(counted)
        and all(v == "pass" for v in counted),
    }


# --- setup --------------------------------------------------------------------------------


def corpus_for(args: argparse.Namespace) -> cf.CorpusSpec | None:
    """The corpus `--corpus` names: a listed one, `random` (generated at `--dim`, as
    large as the class's largest scope), or None for a name that is not listed."""
    if args.corpus == "random":
        size = CLASS_SIZES[args.capacity_class]
        rows = max(largest_scope(size, c) for c in VECTOR_CLASSES)
        return cf.random_corpus(EMBED_MODEL, args.dim, rows, args.queries)
    return cf.corpora().get(args.corpus)


def header(
    args: argparse.Namespace, corpus: cf.CorpusSpec, refusal: str, server: dict[str, Any]
) -> dict[str, Any]:
    return {
        "class": args.capacity_class,
        "shape": args.shape,
        "corpus": corpus.name,
        "dims": args.dim,
        "rows": corpus.rows,
        "model": corpus.model,
        "admits": not refusal,
        **({"refusal": refusal} if refusal else {}),
        "spend": {},
        "server": server,
        "build": server.get("build"),
        "host": {"cores": os.cpu_count(), "load_1m": round(os.getloadavg()[0], 1)},
    }


def attach_mix(run: ClassRun, tokens: dict[str, str], shape: ds.Shape) -> None:
    """The load test's run beside which the mixed legs measure: its store loaded with the
    run's corpus (the server embeds with the corpus's model), its tokens checked, its
    mirror served from the same corpus."""
    headers = {k: {"Authorization": f"Bearer {t}"} for k, t in tokens.items()}
    corpus = None if run.corpus.random else run.corpus
    load = ds.ensure_loaded(run.ch, shape, corpus) or {}
    docs = ds.Run(
        run.base_url,
        run.env,
        run.ch,
        shape,
        LADDER_SEARCHES / LADDER_RATE,
        random.Random(1),
        load,
        ds.Tokens(ops=headers["bot"], admin=headers["admin"]),
    )
    dsl.check_tokens(run.base_url, headers)
    ds.serves_loaded_store(run.base_url, headers["bot"])
    run.load = dsl.LoadRun(docs, headers, dsl.read_questions(None, docs.rng))
    held = int(run.ch.query(f"SELECT count() FROM {run.corpus.numbered}").result_rows[0][0])
    run.mirrored = dsl.mirror_reader(run.load, min(ds.TARGET_ROWS, held), corpus)


def hook_refusal(command: str, replicas: Sequence[str]) -> str:
    """Why the restart hook's flags refuse the setup: a command without `{replica}`, which
    would run the same command for every replica at once, one a shell could not split,
    or either flag without the other; '' when both are given or neither is."""
    if bool(command) != bool(replicas):
        return "--restart-command and --replicas go together"
    if command and "{replica}" not in command:
        return "--restart-command must hold {replica}, the replica each run restarts"
    try:
        shlex.split(command)
    except ValueError as e:
        return f"--restart-command does not split as a shell splits it: {e}"
    return ""


def server_cluster(ch: Any, settings: Mapping[str, Mapping[str, Any]]) -> str:
    """The cluster whose every replica the server reads (`ch_cluster`), when the bench's
    ClickHouse knows it; '' otherwise, when the server too reads the connected one alone."""
    name = str((settings.get("ch_cluster") or {}).get("value") or "")
    if not name:
        return ""
    known = ch.query(
        "SELECT count() FROM system.clusters WHERE cluster = {c:String}", parameters={"c": name}
    ).result_rows[0][0]
    return name if known else ""


def stage_corpus(ch: Any, corpus: cf.CorpusSpec, args: argparse.Namespace) -> None:
    if corpus.random:
        cf.stage(ch, corpus)
        return
    if args.corpus_dir is None:
        raise SetupRefused(f"corpus {corpus.name} needs --corpus-dir")
    cf.stage(ch, cf.check(corpus.name, args.corpus_dir), args.corpus_dir)


def run_class(args: argparse.Namespace) -> int:
    """The class run from its parsed arguments: the exit status."""
    corpus = corpus_for(args)
    refusal = admits(corpus, args.dim) if corpus else f"{args.corpus} is not a listed corpus"
    if refusal and (args.admission or args.apply_settings):
        print(f"{ADMISSION}: {refusal}", file=sys.stderr)
        return 3
    if corpus is None:
        raise SetupRefused(refusal)
    replicas = tuple(r.strip() for r in args.replicas.split(",") if r.strip())
    if why := hook_refusal(args.restart_command, replicas):
        raise SetupRefused(why)
    env = _env(args.env)
    base_url = args.base_url or env.get("LOOM_BASE_URL", "")
    if not base_url:
        raise SetupRefused("no server: pass --base-url or set LOOM_BASE_URL")
    tokens = dsl.read_tokens(args.tokens)
    server = ds.free_server(base_url, None if corpus.random else corpus)
    if not ds.auth_on(base_url):
        raise SetupRefused(dsl.AUTH_OFF)
    ch = ch_client(env)
    ds.own_document_stores(ch)
    stage_corpus(ch, corpus, args)
    legs = list(dict.fromkeys(args.leg or LEGS))
    out = args.out or f"bench/out/documents_scale/class-{args.capacity_class}.json"
    run = ClassRun(
        base_url,
        env,
        ch,
        args.capacity_class,
        corpus,
        args.dim,
        ds.SIZES[args.shape],
        args.admission,
        Spend(args.spend_cap_usd, args.compute_usd_per_hour, time.time()),
        {"Authorization": f"Bearer {tokens['admin']}"},
        Scratch(ch),
        queries=args.queries,
        index_wait_s=args.index_wait_s,
        scoped_s=args.scoped_seconds,
        restart_command=args.restart_command,
        replicas=replicas,
        host_memory_gb=args.host_memory_gb,
        cold_wait_s=args.cold_wait_s,
        steady_docs_per_hour=args.steady_docs_per_hour,
        out=out,
        result=header(args, corpus, refusal, server),
    )
    run.read_settings()
    run.cluster = server_cluster(ch, run.settings)
    if MIXED & set(legs):
        attach_mix(run, tokens, run.shape)
    try:
        verdict = run_legs(run, legs, admitted=not refusal)
        run.keep("admission", roll_up(run.result.get("legs", {}), not refusal))
        planned = plan(run.measured, {n: s["value"] for n, s in run.settings.items()})
        run.keep("plan", [asdict(m) for m in planned])
        if args.apply_settings:
            with run.http() as http:
                applied = apply(planned, http, args.settings_file)
            run.keep("applied", applied)
            verdict = worst([verdict, *(a["verdict"] for a in applied)])
        else:
            print(plan_table(planned), flush=True)
    finally:
        run.scratch.drop_all()
    run.keep("verdict", verdict)
    print(f"class run {args.capacity_class}: {verdict}; wrote {out}")
    return exit_status(verdict)


def exit_status(verdict: Verdict) -> int:
    """The run's exit status from the worst verdict of the rows that count."""
    return {"pass": 0, "withheld": 3}.get(verdict, 1)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--capacity-class", choices=CAPACITY_CLASSES, required=True)
    p.add_argument(
        "--corpus", required=True, help="a corpus of bench/corpora/documents_scale.json, or random"
    )
    p.add_argument("--corpus-dir", type=Path, help="the directory holding the corpus's files")
    p.add_argument("--dim", type=int, required=True, help="the vectors' dimensions")
    p.add_argument(
        "--spend-cap-usd",
        type=float,
        required=True,
        help="the spend (provider calls and compute) at which the run stops",
    )
    p.add_argument(
        "--tokens",
        type=Path,
        required=True,
        help=f"the load test's tokens file: {', '.join(dsl.TOKEN_KEYS)}",
    )
    p.add_argument(
        "--shape", choices=tuple(ds.SIZES), default="full", help="the load mix's corpus shape"
    )
    p.add_argument(
        "--admission", action="store_true", help="refuse a corpus that is no evidence (exit 3)"
    )
    p.add_argument("--apply-settings", action="store_true", help="store the measured settings")
    p.add_argument(
        "--settings-file", type=Path, help="the YAML file restart settings are written to"
    )
    p.add_argument(
        "--compute-usd-per-hour", type=float, default=0.0, help="the deployment's compute cost"
    )
    p.add_argument("--leg", action="append", choices=LEGS, help="a leg to run; default: all")
    p.add_argument("--queries", type=int, default=QUERIES, help="held-out probe queries")
    p.add_argument(
        "--index-wait-s", type=float, default=4 * 3600, help="seconds to wait for a graph"
    )
    p.add_argument(
        "--scoped-seconds", type=float, default=600, help="seconds of each scoped class's leg"
    )
    p.add_argument(
        "--restart-command",
        default="",
        help="the cold leg's hook, {replica} in it: restarts that ClickHouse replica, drops "
        "its page cache and exits 0 once ClickHouse answers",
    )
    p.add_argument(
        "--replicas", default="", help="the ClickHouse replicas the hook restarts, comma-separated"
    )
    p.add_argument(
        "--host-memory-gb", type=float, default=0.0, help="each ClickHouse host's memory"
    )
    p.add_argument(
        "--cold-wait-s",
        type=float,
        default=1800,
        help="seconds the cold leg waits for every graph to warm after a restart",
    )
    p.add_argument(
        "--steady-docs-per-hour",
        type=float,
        default=10_000,
        help="the back-fill leg's steady write after the back-fill",
    )
    p.add_argument("--env", default=".env")
    p.add_argument("--base-url", help="the server under test; default: LOOM_BASE_URL")
    p.add_argument("--out", help="default: bench/out/documents_scale/class-<class>.json")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return run_class(args)
    except (SetupRefused, dsl.SetupRefused) as e:
        print(f"setup refused: {e}", file=sys.stderr)
        return 2
    except SystemExit as e:
        if not isinstance(e.code, str):
            raise
        print(f"setup refused: {e.code}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

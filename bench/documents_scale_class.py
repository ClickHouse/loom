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
  each shortlist multiplier of `GRID_MULTIPLIERS` (at least the server's shortlist
  floor's; multipliers the floor raises to one value are one cell) for the rows the
  class's search asks its scan for (`scan_count`), against the exact scan of the scope's
  live rows, read once a class. A cell passes at a mean recall@10 of 0.99 with no probe
  under 0.95; the chosen cell is the passing one of least median CPU. It stores
  `vector_codes_first_multiplier_<class>`. A scanned class with no passing cell plans its
  default method `exact`; documents, whose default is the graph, plans
  `vector_graph_fallback` `exact`, which a graph fallback and a namespace below the
  graph's minimum read. The codec is fixed when a table is created, so it is reported
  only.
- `thresholds`: a ladder of scopes per class, each searched 300 times at 4 a second
  beside the load mix, once by the class's codes-first statement and once by its exact
  statement, up to the first rung past both targets once three are held; straight lines
  fitted to CPU and p95 against rows give the rows where either reaches the class's
  target, the lower rounded down to 10,000 and stored as
  `vector_method_threshold_<class>` (codes first) and
  `vector_method_threshold_exact_<class>` (exact). A fit with R² under 0.9 is unresolved
  and stores nothing. `vector_method_not_helping_share` is not measured and keeps its
  default.
- `graph`: per class, its largest scope set to `hnsw` and built, then its graph's recall
  and cost over `vector_hnsw_ef_search` x `vector_hnsw_rescore_multiplier`: documents
  through `knowledge.search`, every other class by the server's own candidate statement
  on its graph table, for the candidates its search asks for (`graph_count`). Stored:
  the smallest `ef`, then the smallest rescore multiplier, that meets the probe rule in
  every class. Then the graph's loaded bytes per quantization against the block model,
  the cold-load time and the merge-rebuild CPU of a scratch copy, and each class's
  `vector_hnsw_quantization_<class>` (a restart setting): the widest quantization the
  setting takes whose read meets the recall rules and whose graph of the class's
  largest scope fits the memory budget, else the cheapest that meets them. `bf16` is
  measured and reported, never stored: the budget has no block model of it.
- `ivf`: the largest documents scope set to `ivf` and clustered, searched over
  `vector_ivf_probes` x `vector_ivf_codes_multiplier` (stored: the cell of least CPU
  that meets the recall rules), then a scope clustered at each
  `vector_ivf_target_cluster_rows` (stored the same way), then the ladder from 1M rows
  on the clusters against the codes scan: the documents scan threshold stored is the
  smaller of the crossing and the thresholds leg's, rounded up to 100,000.
- `part-budget`: the planning and restart-load time of a scratch graph table at 500 to
  5,000 parts; stores the most parts planned within 25 ms and attached within 60 s as
  `vector_index_part_budget`.
- `min-chunks`: the documents ladder rung where a graph first beats the scan on CPU and
  p95, stored as `knowledge_vector_index_min_chunks`.
- `metadata-filter`: searches filtered by date and by source, each keeping 10%, 1% and
  0.1% of the largest documents scope, one set to `hnsw` and one to `ivf`, beside the
  mix, over `vector_filter_postfilter_min_share` x `vector_filter_fetch_multiplier`; no
  graph statement may ask for more than `vector_index_candidate_ceiling` rows. Kind and
  facet filters are not measured (`UNFILTERED`).
- `concurrency`: scans of scopes of 100,000 and 1M rows, of documents through
  `knowledge.search` and of each scoped class by its codes-first statement, by 1, 4 and
  16 callers and by the mix's median calls in flight, with
  `vector_scan_concurrent_read_min_rows` at its default and at 0. A scan statement that
  does not carry the value fails the row; 0 is stored where it is no slower at every
  scope, since the default is kept only where it is faster.
- `scoped`: each scoped class at ten times its largest scope, set through
  `knowledge.vector_search_set` to the method the threshold report recommends for it,
  beside the mix, against its latency and CPU bars, and the memory write's statements
  against the conflict bar.
- `ivf-vs-scan`: at class `100m` only, the clusters of the largest documents scope at
  the chosen probes against its codes scan at the chosen multiplier, each read by the
  server's statement over the copy as served and over a scratch copy ordered without
  the tenant prefix: probes, rows and bytes read, CPU, p95, recall and saturated
  queries a second. The clusters over the served copy meet the vector bars and the
  recall rules; the other arms are reported.
- `stored-bytes`: the documents harness's leg of that name, on the load mix's store.

The legs that search through the server read each answer's `vector_methods` and
`vector_index_skipped`: a search the graph or the clusters did not rank measured the
scan, and withholds the sweep or rung it belongs to (in the filter sweep, a filter that
keeps too few of the graph's rows reads the scan as asked). A set of a method waits
until the scope serves it and its build is ready; a scope that keeps serving another
method withholds the leg. An exact search that returns nothing for a probe withholds
its leg.

Settings. Each leg's measured values form a plan (`plan`). A live setting is written
through `POST /v1/admin/settings.set` with the value in force as `expected`, so a change
made during the run is never overwritten and every write shows in the settings history.
A restart setting (`vector_hnsw_quantization_<class>`) is written to a settings file of
the run's own (`--settings-file`, else beside the report), to merge into the one the
server reads when it starts; a graph table takes it at the next embedding rebuild.
Without `--apply-settings` the plan is printed and nothing changes.
A sweep restores each setting it moved in a `finally`; a setting it cannot set back is
named in the report (`restore_failed`) and fails the run.

The server. Before any leg the run searches a documents scope it loaded through the
server, and refuses a server that returns no hit: every leg moves the settings of that
server, and `--apply-settings` stores there what was measured on this ClickHouse.

The graph legs wait for builds and the scoped leg reads the threshold report, both made
by background workers: the server runs them (`LOOM_BACKGROUND_WORKERS=on`) or has a
worker process beside it.

Scratch tables live in the database `loom_bench`, each created under a name no table
holds and dropped by that name; the database stays, so a table another run creates in it
is never dropped with it. Scopes are namespaces of the bench org and stay for later runs.

Exit 0 when every row passes, 1 on a failed or unresolved row or a setting left moved,
2 when the server, a token or the store refuses the setup, 3 for a refused admission or a
withheld run.

    PYTHONPATH=$PWD .venv/bin/python bench/documents_scale_class.py --capacity-class 10m \\
        --corpus <listed> --corpus-dir <dir> --dim <width> --spend-cap-usd 1500 \\
        --tokens tokens.json --admission
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import random
import re
import statistics
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Any, Final, Literal, NamedTuple, get_args

import httpx

from bench import documents_scale as ds
from bench import documents_scale_corpus as cf
from bench import documents_scale_load as dsl
from bench import vector_loaded_bytes as vlb
from bench._gate import Verdict, worst
from bench.documents_scale_remedy import probe_recalls
from bench.scale_load import (
    BASE_TS,
    EMBED_MODEL,
    _pct,
    _save,
    bar_verdict,
    ch_client,
    ch_kwargs,
    flush_logs,
    harness_env,
    op_reads,
    open_loop_at,
    rate_shortfall,
    saturated_qps,
    schedule,
)
from server.code.app.search.state import _POOL as CODE_POOL
from server.core.ch_errors import error_code
from server.core.schema import vector_index_ddl
from server.core.schema.vector_codec_ddl import CODEC_SETTING
from server.core.vectors.index import arena, build, class_store, vector_centroids
from server.core.vectors.index import budget as index_budget
from server.core.vectors.index import ivf as ivf_index
from server.core.vectors.index.classes import (
    CLASS_INDEXES,
    CLASS_TABLES,
    VECTOR_CLASSES,
    VectorClass,
)
from server.core.vectors.index.domain import (
    HNSW,
    INDEX_INSERT_SETTINGS,
    candidate_count,
    graph_read_settings,
)
from server.core.vectors.search_settings import shortlist_multiplier_at
from server.knowledge.domain.vector_index import CANDIDATE_SPARE_KEYS, DOCUMENT_INDEX
from server.knowledge.store import vector_copy
from server.memory.app.retrieval.fact_sql import fact_limit
from server.memory.domain.vector_index import MEMORY_INDEX, fact_candidates
from server.memory.store import vector_index as memory_graph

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
# The codes a probe of a codec meets when ClickHouse does not serve it: the codec gated
# off (BAD_ARGUMENTS), an unknown method (INCORRECT_DATA), no such setting
# (UNKNOWN_SETTING), no such codec family (UNKNOWN_CODEC), a width it refuses
# (ILLEGAL_CODEC_PARAMETER).
CODEC_REFUSALS: Final = frozenset({36, 115, 117, 432, 433})
SHORTLIST_FLOOR: Final = "vector_search_quantized_min_shortlist"
LADDER: Final = (50_000, 200_000, 500_000, 1_000_000, 2_000_000, 4_000_000)
LADDER_SEARCHES: Final = 300
LADDER_RATE: Final = 4.0
FIT_R2: Final = 0.9
FIT_RUNGS: Final = 3  # the fewest rungs a line is fitted to
THRESHOLD_STEP: Final = 10_000
# Each scan the ladder searches by, and the setting its threshold is stored as.
THRESHOLD_SETTINGS: Final = {
    "codes": "vector_method_threshold_{}",
    "exact": "vector_method_threshold_exact_{}",
}
GRAPH_SETTINGS: Final = ("vector_hnsw_ef_search", "vector_hnsw_rescore_multiplier")
GRAPH_EF: Final = (64, 128, 256, 512)
GRAPH_RESCORE: Final = (4, 8, 16)
GRAPH_PARTS: Final = 8
# A direct graph read's time limit: long enough that a graph's cold load is not refused.
GRAPH_READ_S: Final = 30.0
# The graph quantizations the run loads, the cheapest first, and those a class's
# `vector_hnsw_quantization_<class>` takes: the memory budget has no block model of a
# `bf16` graph, so `bf16` is measured and reported, never stored.
QUANTIZATIONS: Final = ("b1", "i8", "bf16")
STORED_QUANTIZATIONS: Final = ("b1", "i8")
MEMORY_GRAPH: Final = CLASS_TABLES["memory"][0].graph[0]
CANDIDATE_CEILING: Final = "vector_index_candidate_ceiling"
# The entity boost's reads: its graph read asks for entities, its scan for their edges.
ENTITY_HEADS: Final = "memory_search_entity_boost_top_entities"
ENTITY_EDGES: Final = "memory_search_entity_boost_max_pairs"
# The items tracker.similar's vector leg asks its read for (`similar._similar_vector_leg`);
# the bisect's fusion asks for 200, which the run does not measure.
TRACKER_ROWS: Final = 50
LOADED_BAND: Final = 0.05
PART_COUNTS: Final = (500, 1_000, 2_500, 5_000)
# The probe table's active parts at which an insert is delayed or refused: above every
# rung, so no rung's inserts are.
PART_ROOM: Final = 2 * PART_COUNTS[-1]
PLANNING_MS: Final = 25.0  # a tenth of the warm vector statement's p95
ATTACH_S: Final = 60.0
PLANNING_PROBES: Final = 50
MIN_CHUNKS_QUERIES: Final = 100
# The shares of a documents scope each filter keeps: the loader puts each share of the
# documents under a source of its own, and their dates spread evenly.
FILTER_SHARES: Final = cf.SOURCE_SHARES
FILTER_QUERIES: Final = 100
FILTER_P95_MS: Final = 1500.0
POSTFILTER_SHARES: Final = (0.1, 0.2, 0.3, 0.5)
FILTER_FETCH: Final = (5, 10, 20)
IVF_SETTINGS: Final = ("vector_ivf_probes", "vector_ivf_codes_multiplier")
IVF_PROBES: Final = (16, 32, 64, 128)
IVF_CODES: Final = (10, 20, 50)
CLUSTER_ROWS: Final = "vector_ivf_target_cluster_rows"
IVF_CLUSTER_ROWS: Final = (5_000, 10_000, 20_000)
# The ladder rungs the clusters are compared with the scan at, and the step the scan
# threshold that comparison stores is rounded up to.
IVF_LADDER_FROM: Final = 1_000_000
IVF_THRESHOLD_STEP: Final = 100_000
CONCURRENT_SETTING: Final = "vector_scan_concurrent_read_min_rows"
# The ClickHouse setting each scan statement carries it as.
CONCURRENT_STATEMENT: Final = "merge_tree_min_rows_for_concurrent_read"
CONCURRENCY_ROWS: Final = (100_000, 1_000_000)
CONCURRENCY_CLIENTS: Final = (1, 4, 16)
CONCURRENCY_SEARCHES: Final = 200
CONCURRENCY_MIX_S: Final = 60.0  # the mix run its calls in flight are read from
# The skip reason a filtered search of a graph namespace reads the scan by, as its filter
# setting asks: the metadata-filter leg's searches may name it.
FILTERED: Final = "filtered"
SCOPED_RATE: Final = 2.0
CONFLICT_RATE: Final = 0.2
CONFLICT_KEY: Final = "conflict-probe-"  # outside the memory loader's keys
POLL_S: Final = 30.0
# The worker that builds and verifies a documents graph, and the one that writes the
# threshold report.
GRAPH_BUILDER: Final = DOCUMENT_INDEX.worker
THRESHOLD_WATCH: Final = "knowledge_vector_method_watch"
# Seconds the graph builder may take to report its first pass: the bound
# `workers.status` calls a worker that has reported one stalled at.
BUILDER_FIRST_PASS_S: Final = max(
    3 * build.PASS_INTERVAL_SECONDS, build.PASS_INTERVAL_SECONDS + build.MAX_PASS_SECONDS
)
MAX_IN_FLIGHT: Final = 128
# The comparison's throughput climb: the rates a second, and the seconds at each.
SATURATION_RATES: Final = (1, 2, 4, 8, 16, 32)
SATURATION_S: Final = 60.0
SPEND_CAP: Final = "spend cap reached"
NOT_EVIDENCE: Final = "not evidence"
ADMISSION: Final = "a class run for admission needs a listed corpus with real vectors"


class SetupRefused(Exception):
    """The server, a token or the store refuses the run's setup (exit 2): checked before
    the legs run."""


class SettingRefused(Exception):
    """The settings op refuses a value a sweep sets: the leg fails."""


class SpendCapReached(Exception):
    """The spend reached the cap: no leg goes on."""


class Withheld(Exception):
    """What a class or leg measures cannot be taken here: its row is withheld with the
    message."""


class NotBuilt(Withheld):
    """The server under test lacks what a leg measures."""

    def __init__(self, what: str) -> None:
        super().__init__(f"not built: {what}")


# What withholds a class's or a leg's row, naming why.
WITHHOLDS: Final = (Withheld, cf.ScopeRefused)


Row = dict[str, Any]


def row(verdict: Verdict, reason: str, **figures: Any) -> Row:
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
    """Recall@10 of each probe query, by key with ties (`probe_recalls`)."""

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
    return Recall(tuple(probe_recalls(found, exact)))


def ground_truth(exact: list[dict[str, float]], where: str) -> list[dict[str, float]]:
    """`exact`, each probe's exact neighbours in `where`; Withheld when a probe has none:
    a probe with no neighbour to miss has a recall of 1.0, so any cell would pass."""
    if empty := sum(not e for e in exact):
        raise Withheld(
            f"the exact search of {where} returned no hit for {empty} of {len(exact)} probes"
        )
    return exact


# --- the codes grid -----------------------------------------------------------------------


@dataclass(frozen=True)
class GridCell:
    """One codec and shortlist multiplier of the grid: the multipliers asked for that
    send one statement (the smallest first), the multiplier sent, recall, the
    statement's p95 and its median CPU per search."""

    codec: str
    multipliers: tuple[float, ...]
    effective: float
    recall: Recall
    p95_ms: float
    cpu_ms: float

    @property
    def multiplier(self) -> float:
        return self.multipliers[0]

    def figures(self) -> dict[str, Any]:
        return {
            "codec": self.codec,
            "multiplier": self.multiplier,
            "multipliers": list(self.multipliers),
            "effective_multiplier": self.effective,
            **self.recall.figures(),
            "p95_ms": self.p95_ms,
            "cpu_ms": self.cpu_ms,
        }


def grid_multipliers(floor: int, count: int) -> dict[float, tuple[float, ...]]:
    """Each multiplier a codes-first read of `count` rows sends under the server's
    shortlist floor `floor` (`shortlist_multiplier_at`), with the multipliers of
    `GRID_MULTIPLIERS` that send it: those the floor raises to one value are one cell."""
    out: dict[float, tuple[float, ...]] = {}
    for m in GRID_MULTIPLIERS:
        eff = shortlist_multiplier_at(count, m, floor)
        out[eff] = (*out.get(eff, ()), m)
    return out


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
    passing cell the class's default method `exact`, and for documents, whose default is
    a graph, the graph's fallback `exact` alone. A chosen cell on a codec other than the
    live table's is information: the codec is fixed when a table is created. With no
    cell of the live codec measured, nothing is stored."""
    live = [c for c in cells if c.codec == live_codec]
    if not live:
        raise NotBuilt(f"no cell of the live codec {live_codec} was measured")
    chosen = choose_cell(live)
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
        if cls == "documents":
            # The documents default is a graph, which stays: what reads the coded copy is a
            # graph that cannot serve a search and a namespace below the graph minimum.
            planned = [Measured("vector_graph_fallback", "exact", "codes-grid")]
            reason = (
                "no cell meets the recall rules: graph fallbacks and below-minimum namespaces "
                "read exact until an admin acts"
            )
        else:
            planned = [Measured(f"vector_method_default_{cls}", "exact", "codes-grid")]
            reason = "no cell meets the recall rules: the class reads exact until an admin acts"
        figures = {"best": best.figures() if best else None}
        return row("fail", reason, codec=codec, cells=shown, **figures, **other), planned
    measured = Measured(f"vector_codes_first_multiplier_{cls}", chosen.multiplier, "codes-grid")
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


def bounds_of(name: str) -> tuple[float, float]:
    """The least and the greatest value `server.settings` takes for the setting `name`."""
    import annotated_types

    from server.settings import Settings

    low, high = -math.inf, math.inf
    for m in Settings.model_fields[name].metadata:
        if isinstance(m, annotated_types.Ge):
            low = float(m.ge)  # type: ignore[arg-type]
        elif isinstance(m, annotated_types.Le):
            high = float(m.le)  # type: ignore[arg-type]
    return low, high


def fit_threshold(
    rungs: Sequence[Rung],
    cpu_target_ms: float,
    p95_bar_ms: float,
    bounds: tuple[float, float] = (THRESHOLD_STEP, math.inf),
) -> tuple[int | None, Row]:
    """The scan threshold the ladder gives: the rows where the CPU line reaches the CPU
    target or the p95 line the p95 bar, whichever comes first, rounded down to
    `THRESHOLD_STEP` and held to the setting's `bounds`; None, with an unresolved or
    failed row, when the ladder gives none."""
    xs = [r.rows for r in rungs]
    shown = [asdict(r) for r in rungs]
    if len(rungs) < FIT_RUNGS:
        return None, row("unresolved", f"fewer than {FIT_RUNGS} rungs fit no line", rungs=shown)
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
    low, high = bounds
    if n < low:
        under = f"{max(low, THRESHOLD_STEP):,.0f}"
        return None, row("fail", f"the scan misses its {binding} target below {under} rows", **fits)
    n = int(min(n, high))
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


# --- the part budget and filters ---------------------------------------------------------


@dataclass(frozen=True)
class PartTiming:
    """One rung of the part budget: the parts it times, the active parts `system.parts`
    counted, the median planning time and the attach time."""

    parts: int
    active: int
    planning_ms: float
    attach_s: float


def choose_part_budget(timings: Sequence[PartTiming]) -> int | None:
    """The most parts planned within `PLANNING_MS` and attached within `ATTACH_S`, of
    the rungs timed at their own count of active parts."""
    fit = [
        t.parts
        for t in timings
        if t.active == t.parts and t.planning_ms <= PLANNING_MS and t.attach_s <= ATTACH_S
    ]
    return max(fit, default=None)


# A `LIMIT` as `system.query_log` holds it: a literal, or a bound value as ClickHouse
# writes it there (`LIMIT _CAST(4000, 'UInt32')`).
_LIMIT = re.compile(r"\bLIMIT\s+(?:_CAST\(\s*)?(\d+)\b", re.IGNORECASE)


def limits_over(statements: Iterable[tuple[str, int]], ceiling: int) -> list[int]:
    """The rows each logged statement (its text and the rows it returned) asked for, of
    those that asked for more than `ceiling`: its outermost `LIMIT`, or, where the text
    holds the bound parameter alone, the rows it returned, which a `LIMIT` caps."""
    out = []
    for sql, returned in statements:
        found = _LIMIT.findall(sql)
        asked = int(found[-1]) if found else returned
        if asked > ceiling:
            out.append(asked)
    return out


# --- the settings plan --------------------------------------------------------------------


Kind = Literal["live", "restart"]


@dataclass(frozen=True)
class Measured:
    """A value a leg measured for a setting: a live one, stored through the settings op,
    or a restart one, written to the settings file the server reads when it starts."""

    name: str
    value: int | float | str
    leg: str
    current: Any = None
    kind: Kind = "live"


class PlanRefused(ValueError):
    """A measured value names no setting, or one its kind cannot store."""


def plan(rows: Sequence[Measured], current: Mapping[str, Any] | None = None) -> list[Measured]:
    """The settings to store, one per name (the last leg's), each with the value in
    force (`current`). Refuses a name that is no setting of `server.settings`, a live
    value of a field that is not LIVE, and a restart value of one that is: the settings
    op stores that."""
    from server.settings import Settings
    from server.settings._live import is_live

    fields = Settings.model_fields
    out: dict[str, Measured] = {}
    for m in rows:
        if m.name not in fields:
            raise PlanRefused(f"{m.leg} measured {m.name}, which is no setting")
        live = is_live(fields[m.name])
        if m.kind == "live" and not live:
            raise PlanRefused(f"{m.leg} measured {m.name}; the setting is not LIVE")
        if m.kind == "restart" and live:
            raise PlanRefused(f"{m.leg} measured {m.name} for a restart; the setting is LIVE")
        held = (current or {}).get(m.name, m.current)
        out[m.name] = replace(m, current=held)
    return list(out.values())


def plan_table(planned: Sequence[Measured]) -> str:
    lines = ["name | current | measured | kind | leg"]
    lines += [f"{m.name} | {m.current} | {m.value} | {m.kind} | {m.leg}" for m in planned]
    return "\n".join(lines)


# The first line of a settings file the run writes: a file that starts otherwise is not the
# run's, and is never written over.
SETTINGS_FILE_HEAD: Final = (
    "# Restart settings a documents class run measured (bench/documents_scale_class.py).\n"
)


def write_settings_file(planned: Sequence[Measured], path: Path) -> list[Row]:
    """Write the plan's restart settings to `path`, a settings file of the run's own
    (`version: 1` and a `settings:` mapping) that an operator merges into the one the
    server reads (`LOOM_SETTINGS_FILE`): a row for each. The run replaces a file it wrote
    before and writes over no other, whose comments and order a rewrite would lose: its
    rows are withheld. A setting the server does not list is withheld unwritten."""
    import yaml

    restart = [m for m in planned if m.kind == "restart"]
    written = [m for m in restart if m.current is not None]
    out = [
        row(
            "withheld", f"the server has no setting {m.name}", name=m.name, value=m.value, leg=m.leg
        )
        for m in restart
        if m.current is None
    ]
    if not written:
        return out
    if path.exists() and not path.read_text().startswith(SETTINGS_FILE_HEAD):
        said = f"{path} is not a file this run wrote: name a new one and merge it into yours"
        return out + [row("withheld", said, name=m.name, value=m.value, leg=m.leg) for m in written]
    path.parent.mkdir(parents=True, exist_ok=True)
    settings = {m.name: m.value for m in written}
    path.write_text(SETTINGS_FILE_HEAD + yaml.safe_dump({"version": 1, "settings": settings}))
    said = (
        f"written to {path}: the server takes it at its next start, and a graph table at the "
        "next embedding rebuild"
    )
    return out + [row("pass", said, name=m.name, value=m.value, leg=m.leg) for m in written]


def _server_says(r: httpx.Response) -> str:
    try:
        detail = r.json().get("detail")
    except ValueError:
        detail = None
    return str(detail or r.text)[:300]


def apply(
    planned: Sequence[Measured], http: httpx.Client, unrestored: Mapping[str, Row] | None = None
) -> list[Row]:
    """Store the plan, each setting with the value in force as `expected`: a 409
    (changed during the run) withholds it and the apply goes on; any other refusal fails
    it and stops the apply. A 409 of a setting a sweep could not set back (`unrestored`)
    names that leftover. A setting the server does not list (no value in force) is
    withheld unsent. Each set's history entry is kept. Restart settings go to the
    settings file (`write_settings_file`)."""
    out: list[Row] = []
    unrestored = unrestored or {}
    stopped = ""
    for m in (m for m in planned if m.kind == "live"):
        named = {"name": m.name, "value": m.value, "leg": m.leg}
        if m.current is None:
            # Every setting the plan writes holds a value; None is one the server lacks.
            out.append(row("withheld", f"the server has no setting {m.name}", **named))
            continue
        if stopped:
            out.append(row("withheld", f"not applied: the apply stopped at {stopped}", **named))
            continue
        body = {"name": m.name, "value": m.value, "expected": m.current}
        r = http.post("/v1/admin/settings.set", json=body)
        if r.status_code == 409:
            why = "changed during the run"
            if m.name in unrestored:
                why = f"a sweep left it moved: {unrestored[m.name]['reason']}"
            out.append(row("withheld", why, **named))
            continue
        if r.status_code != 200:
            stopped = m.name
            out.append(row("fail", f"{r.status_code}: {_server_says(r)}", **named))
            continue
        history = http.post("/v1/admin/settings.history", json={"name": m.name, "limit": 1})
        changes = history.json().get("changes", []) if history.status_code == 200 else []
        out.append(row("pass", "set", history=changes[:1], **named))
    return out


# --- shared state -------------------------------------------------------------------------


class Scratch:
    """The scratch tables the run created in `BENCH_DB`, dropped by their exact names.
    A table another run holds is never taken over: a name in use refuses the create."""

    def __init__(self, ch: Any) -> None:
        self.ch = ch
        self.created: list[str] = []

    def create(self, name: str, ddl: str, settings: Mapping[str, Any] | None = None) -> str:
        """Create `BENCH_DB.<name>` with `ddl` (which names it) and keep its name;
        Withheld when a table of that name exists."""
        if not re.fullmatch(r"[a-z0-9_]+", name):
            raise ValueError(f"{name!r} is no scratch table name")
        table = f"{BENCH_DB}.{name}"
        self.ch.command(f"CREATE DATABASE IF NOT EXISTS {BENCH_DB}")
        held = self.ch.query(
            "SELECT count() FROM system.tables WHERE database = {db:String} AND name = {t:String}",
            parameters={"db": BENCH_DB, "t": name},
        ).result_rows[0][0]
        if held:
            raise Withheld(
                f"{table} exists: another class run uses it, or an earlier one left it; "
                "drop it once no run does"
            )
        self.ch.command(ddl, settings=dict(settings or {}))
        self.created.append(table)
        return table

    def drop(self, table: str) -> None:
        """Drop a table the run created."""
        self.ch.command(f"DROP TABLE IF EXISTS {table} SYNC")
        self.created.remove(table)

    def drop_all(self) -> None:
        """Drop every table the run created and has not dropped. The database stays: a
        table another run creates in it meanwhile is never dropped with it."""
        for table in reversed(self.created):
            self.ch.command(f"DROP TABLE IF EXISTS {table} SYNC")
        self.created.clear()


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
    # Each setting a sweep moved and could not set back, with its failed row.
    unrestored: dict[str, Row] = field(default_factory=dict)
    chosen: dict[str, Any] = field(default_factory=dict)
    # The codecs ClickHouse serves and those it refuses, probed once (`served_codecs`).
    codecs: tuple[tuple[str, ...], tuple[str, ...]] | None = None
    queries: int = QUERIES
    index_wait_s: float = 4 * 3600
    scoped_s: float = 600.0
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

    def scope(self, cls: VectorClass, rows: int, tag: str = "") -> str:
        """The namespace of the class's `rows`-row scope, `tag` naming another of that
        size (one set to `ivf` at a cluster size), loaded unless it is;
        `cf.ScopeRefused` when it holds another count or the corpus is too small."""
        namespace = f"class-{cls}-{rows}{f'-{tag}' if tag else ''}"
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

    def async_http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=self.base_url, timeout=600, headers=self.admin)

    def chosen_or_set(self, name: str) -> Any:
        """The value an earlier leg of the run chose for `name`, else the server's."""
        return self.chosen[name] if name in self.chosen else self.setting(name)

    def multiplier(self, cls: VectorClass) -> float:
        """The shortlist multiplier the codes grid chose for the class, else the
        server's."""
        return float(self.chosen_or_set(f"vector_codes_first_multiplier_{cls}"))

    def shortlist(self, cls: VectorClass) -> float:
        """The `vector_search_index_fetch_multiplier` the class's codes-first scan sends
        at its multiplier for its rows (`scan_count`, `shortlist_multiplier_at`)."""
        return shortlist_multiplier_at(scan_count(self, cls), self.multiplier(cls), self.floor())

    def concurrent_rows(self) -> int:
        """The concurrent-read threshold the scans send: the concurrency leg's choice,
        else the server's."""
        return int(self.chosen_or_set(CONCURRENT_SETTING))

    def floor(self) -> int:
        """The server's shortlist floor."""
        return int(self.setting(SHORTLIST_FLOOR))


# --- statements ---------------------------------------------------------------------------


# The scope condition of a documents copy read, as a search of one namespace with nothing
# to leave out sends it (`label_scope.namespaces_sql`).
ONE_NAMESPACE: Final = "namespace = {ns:String}"


def scan_count(run: ClassRun, cls: VectorClass) -> int:
    """The rows the class's search asks its scan for at a page of `TOP_K`, which size
    its codes-first shortlist: a documents search's copy read asks for spare keys beside
    the page (`vector_index_read`), memory's fact read for the rows its rerank takes
    (`fact_sql.fact_limit`), code.search's chunk leg for its pool, the entity boost's
    scan for its edges, tracker.similar's vector leg for `TRACKER_ROWS`, and the
    conversation and category reads for the page."""
    match cls:
        case "documents":
            return TOP_K + CANDIDATE_SPARE_KEYS
        case "memory":
            return fact_limit(TOP_K)
        case "code":
            return CODE_POOL
        case "entities":
            return int(run.setting(ENTITY_EDGES))
        case "tracker":
            return TRACKER_ROWS
    return TOP_K


def graph_count(run: ClassRun, cls: VectorClass, rescore: float) -> int:
    """The candidates the class's search asks its graph for at `rescore`, at most the
    candidate ceiling: memory's fact read for its rows, half of which may be key rows
    (`vector_index.fact_candidates`); a documents search for its page
    (`vector_index_read`); the entity boost for its entities; every other class for
    the rows its scan asks for (`scan_count`). Withheld where the ceiling leaves
    memory's graph no read."""
    ceiling = int(run.setting(CANDIDATE_CEILING))
    match cls:
        case "memory":
            count = fact_candidates(fact_limit(TOP_K), rescore, ceiling)
            if count is None:
                raise Withheld(f"a candidate ceiling of {ceiling} leaves memory's graph no read")
            return count
        case "documents":
            rows = TOP_K
        case "entities":
            rows = int(run.setting(ENTITY_HEADS))
        case _:
            rows = scan_count(run, cls)
    return min(candidate_count(rows, rescore), ceiling)


def scan_settings(concurrent: int, *, codes: bool, multiplier: float | None, comment: str) -> str:
    """A scan statement's `SETTINGS` clause as the server's scans send it
    (`vector_search_settings`): the concurrent-read threshold `concurrent` while above 0,
    the codes-first read at the shortlist multiplier `multiplier` where `codes`, else the
    exact read, and `comment` to find it in the query log by."""
    settings = [f"{CONCURRENT_STATEMENT} = {concurrent}"] if concurrent > 0 else []
    settings.append(f"vector_search_use_quantized_codes = {int(codes)}")
    if codes and multiplier is not None:
        settings.append(f"vector_search_index_fetch_multiplier = {multiplier:g}")
    settings.append(f"log_comment = '{comment}'")
    return f"SETTINGS {', '.join(settings)}"


def vector_sql(*, table: str, column: str, key: str, settings: str, limit: int) -> str:
    """A scoped class's vector statement as its search sends it: the bare distance
    ordered ascending, `limit` rows, under the `SETTINGS` clause `settings`
    (`scan_settings`)."""
    return (
        f"SELECT {key} AS k, cosineDistance({column}, {{q:Array(Float32)}}) AS distance "
        f"FROM {table} WHERE org = {{org:String}} AND namespace = {{ns:String}} "
        f"AND embedding_model = {{model:String}} ORDER BY distance ASC LIMIT {limit} {settings}"
    )


def copy_read(settings: str, table: str, *, clustered: bool = False) -> str:
    """The copy read a documents search of one namespace sends
    (`vector_copy.candidates_sql`) under the `SETTINGS` clause `settings`, pointed at
    `table`: the copy, or a copy of its rows."""
    sql = vector_copy.candidates_sql(ONE_NAMESPACE, settings, clustered=clustered)
    return sql.replace(f"FROM {vector_copy.COPY_TABLE} ", f"FROM {table} ", 1)


def base_sql(
    run: ClassRun,
    cls: VectorClass,
    *,
    codes: bool,
    comment: str,
    concurrent: int | None = None,
    table: str = "",
) -> str:
    """The class's scan of a scope as the server sends it, codes first at the class's
    shortlist (`ClassRun.shortlist`) or exact, at the run's concurrent-read threshold
    unless `concurrent` names another: the documents' copy read
    (`vector_copy.candidates_sql`), every other class's bare scan of its base table for
    the rows its search asks for (`scan_count`). A `table` reads a copy of the class's
    table in its place."""
    loader = cf.SCOPE_LOADERS[cls]
    settings = scan_settings(
        run.concurrent_rows() if concurrent is None else concurrent,
        codes=codes,
        multiplier=run.shortlist(cls) if codes else None,
        comment=comment,
    )
    source = table or f"loom.{loader.table}"
    if cls == "documents":
        return copy_read(settings, source)
    return vector_sql(
        table=source,
        column=loader.column,
        key=loader.key,
        settings=settings,
        limit=scan_count(run, cls),
    )


def row_key(r: Sequence[Any]) -> str:
    """A ranked row's key: a scan's first column (`vector_sql`), or a documents copy
    row's address and chunk (namespace, address, chunk, version, distance:
    `vector_copy.candidates_sql`), as a search's hit is keyed (`hits_of`)."""
    return str(r[0]) if len(r) == 2 else f"{r[1]}#{r[2]}"


def ranked_rows(
    ch: Any, sql: str, params: Mapping[str, Any], settings: Mapping[str, Any] | None = None
) -> dict[str, float]:
    """The first `TOP_K` rows' keys (`row_key`) and distances, in the statement's
    order."""
    rows = ch.query(sql, parameters=dict(params), settings=dict(settings or {})).result_rows
    return {row_key(r): float(r[-1]) for r in rows[:TOP_K]}


def scan_params(
    run: ClassRun, cls: VectorClass, namespace: str
) -> Callable[[cf.Query], dict[str, Any]]:
    """The parameters of the class's scan of a scope (`base_sql`) for a probe; a
    documents copy read also names the scope for its liveness read, and its rows."""
    fixed: dict[str, Any] = {"org": ds.ORG, "ns": namespace, "model": run.corpus.model}
    if cls == "documents":
        fixed |= {"nss": [namespace], "c": scan_count(run, cls)}
    return lambda q: {**fixed, "q": q.vector}


def statement_stats(ch: Any, comments: Sequence[str], since: float) -> dict[str, dict[str, Any]]:
    """Each comment's finished statements since `since`: their durations and CPU per
    statement in milliseconds, the p95 and the median CPU, and the median rows and bytes
    read."""
    flush_logs(ch, log="query_log")
    rows = ch.query(
        "SELECT log_comment, groupArray(query_duration_ms), "
        "groupArray(ProfileEvents['OSCPUVirtualTimeMicroseconds'] / 1000), "
        "groupArray(read_rows), groupArray(read_bytes) "
        "FROM system.query_log WHERE type = 'QueryFinish' AND log_comment IN {c:Array(String)} "
        "AND event_time_microseconds >= fromUnixTimestamp64Micro({a:Int64}) GROUP BY log_comment",
        parameters={"c": list(comments), "a": int(since * 1e6)},
    ).result_rows
    out: dict[str, dict[str, Any]] = {}
    for comment, durations, cpu, read_rows, read_bytes in rows:
        ms = [float(d) for d in durations]
        cpus = [float(c) for c in cpu]
        out[str(comment)] = {
            "statements": len(ms),
            "durations_ms": ms,
            "cpu_ms": cpus,
            "p95_ms": round(_pct(ms, 0.95), 1),
            "cpu_ms_median": round(statistics.median(cpus), 2) if cpus else 0.0,
            "read_rows_median": int(statistics.median(read_rows)) if read_rows else 0,
            "read_bytes_median": int(statistics.median(read_bytes)) if read_bytes else 0,
        }
    return out


@contextmanager
def query_callers(run: ClassRun) -> Iterator[Callable[..., Awaitable[Any]]]:
    """An awaitable `query(sql, **kwargs)` of the run's session-less client, sent from a
    thread of its own for each of the `MAX_IN_FLIGHT` sends an open loop may hold: the
    loop's default executor has fewer threads, and a send queued for one would count the
    client's limit as the server's latency and rate."""
    pool = run.pool()
    with ThreadPoolExecutor(max_workers=MAX_IN_FLIGHT) as callers:

        def query(sql: str, **kwargs: Any) -> Awaitable[Any]:
            loop = asyncio.get_running_loop()
            return loop.run_in_executor(callers, partial(pool.query, sql, **kwargs))

        yield query


async def statement_stream(
    run: ClassRun,
    sql: str,
    params: Callable[[cf.Query], dict[str, Any]],
    n: int,
    rate: float,
    settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """`n` of `sql` over the probe queries (`params` of each), open loop at `rate` a
    second, from threads of a session-less client (`query_callers`): the loop's
    shortfall and the failures."""
    probes = run.probes()
    failed: list[str] = []
    with query_callers(run) as query:

        async def one(i: int) -> None:
            bound = params(probes[i % len(probes)])
            try:
                await query(sql, parameters=bound, settings=dict(settings or {}))
            except Exception as e:  # noqa: BLE001 — a failed statement is counted, never stops
                failed.append(type(e).__name__)

        times = schedule([(n / rate, rate)])
        loop = await open_loop_at(times, MAX_IN_FLIGHT, one, span_s=n / rate)
    return {"shortfall": rate_shortfall(loop), "skipped": loop.skipped, "failed": len(failed)}


def mix_plan(run: ClassRun, seconds: float) -> dsl.Plan:
    """The load mix at its design rates, one sustained segment of `seconds`."""
    parts = tuple(dsl.segments(seconds, [], 0.0, dsl.SEARCH_RATE, dsl.BURST_RATE))
    left = max(0.0, run.spend.cap_usd - run.spend.total_usd)
    return dsl.Plan(
        parts,
        dsl.MIX,
        dsl.PEAK_RATE,
        dsl.BACKFILL_DOCS_PER_HOUR / 3600,
        left,
        dsl.MAX_IN_FLIGHT,
    )


def under_mix[T](run: ClassRun, seconds: float, extra: Callable[[], Awaitable[T]]) -> tuple[Row, T]:
    """`extra` beside the load mix for `seconds`: the mix's row (`mix_row`) and what
    `extra` returned. The spend is read once the mix ends, so a mix the cap stopped stops
    the leg."""
    assert run.load is not None, "the run attaches the load mix for every leg of MIXED"
    report, got = asyncio.run(dsl.run_mix(run.load, mix_plan(run, seconds), run.mirrored, extra))
    run.charge()
    return mix_row(report), got


def mix_row(report: Mapping[str, Any]) -> Row:
    """The load mix's row beside a leg. It is withheld only when the load did not run as
    scheduled: a rate shortfall, the spend cap or an unread spend withholds the mix's
    rate row (`dsl.judge`). The entries the mix left out of its schedule (not built) or
    that sent no call withhold nothing; the row is the worst of the entries it judged,
    and names those it left out."""
    rate = (report.get("rows") or {}).get("rate") or row("withheld", "the mix reported no rate")
    shown = {
        "left_out": sorted(report.get("not_built") or {}),
        "in_flight": report.get("in_flight_median"),
    }
    if rate["verdict"] == "withheld":
        return row("withheld", rate["reason"], **shown)
    judged = [e for e in (report.get("entries") or {}).values() if e["verdict"] != "withheld"]
    verdict = worst(e["verdict"] for e in judged)
    reasons = [f"{e['name']}: {e['reason']}" for e in judged if e["verdict"] == verdict]
    said = "; ".join(reasons) if verdict != "pass" else "every entry it judged holds its bars"
    return row(verdict, said, **shown)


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


class Ranked(NamedTuple):
    """What ranked one search's vector leg: its `vector_methods`, and the reason of each
    namespace it ranked otherwise than by its method (`vector_index_skipped`)."""

    methods: tuple[str, ...]
    skipped: tuple[str, ...]

    @classmethod
    def of(cls, answer: Mapping[str, Any]) -> Ranked:
        return cls(
            tuple(answer.get("vector_methods") or ()),
            tuple(s["reason"] for s in answer.get("vector_index_skipped") or ()),
        )


@dataclass
class Searched:
    """What a stream of searches answered: each body's hits, latency and what ranked it
    (None when it failed), the failures, and the op's statements per call."""

    hits: list[dict[str, float] | None]
    latency_ms: list[float | None]
    ranked: list[Ranked | None]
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

    def part(self, lo: int, hi: int) -> Searched:
        """The searches of bodies `lo` to `hi`, as a stream of their own; the failures and
        the op's statements stay the whole stream's."""
        return replace(
            self,
            hits=self.hits[lo:hi],
            latency_ms=self.latency_ms[lo:hi],
            ranked=self.ranked[lo:hi],
        )

    def ranked_by(self, method: str) -> int:
        """The answered searches whose vector leg `method` ranked."""
        return sum(got is not None and method in got.methods for got in self.ranked)

    def off_method(self, method: str = HNSW, allowed: Collection[str] = ()) -> dict[str, int]:
        """The answered searches `method` did not rank, counted by why: each skip reason
        the answer names outside `allowed`, else the methods that ranked it. A search
        skipped only for reasons of `allowed` read the scan as its settings ask."""
        out: Counter[str] = Counter()
        for got in self.ranked:
            if got is None:
                continue
            if off := [r for r in got.skipped if r not in allowed]:
                out.update(off)
            elif not got.skipped and method not in got.methods:
                out[f"ranked by {'+'.join(got.methods) or 'no vector leg'}"] += 1
        return dict(out)


def off_method_says(off: Mapping[str, int], method: str = HNSW) -> str:
    """Why searches of a graph or clusters measure neither, from `Searched.off_method`;
    '' for none."""
    if not off:
        return ""
    said = ", ".join(f"{why} {n}" for why, n in sorted(off.items()))
    return f"the {METHOD_WORDS[method]} did not rank {sum(off.values())} searches ({said})"


async def _searches(
    run: ClassRun, bodies: Sequence[dict[str, Any]], rate: float | None, clients: int = 1
) -> Searched:
    hits: list[dict[str, float] | None] = [None] * len(bodies)
    lat: list[float | None] = [None] * len(bodies)
    ranked: list[Ranked | None] = [None] * len(bodies)
    failed: Counter[str] = Counter()
    async with run.async_http() as http:

        async def one(i: int) -> None:
            t = time.perf_counter()
            try:
                r = await http.post(f"/v1/{ds.SEARCH}", json=bodies[i])
            except httpx.HTTPError as e:
                failed[type(e).__name__] += 1
                return
            if r.status_code != 200:
                failed[str(r.status_code)] += 1
                return
            lat[i] = (time.perf_counter() - t) * 1000
            answer = r.json()
            hits[i], ranked[i] = hits_of(answer), Ranked.of(answer)

        t0 = time.time()
        if rate is None:
            # Each caller sends the next body once its last is answered.
            due = iter(range(len(bodies)))

            async def caller() -> None:
                for i in due:
                    await one(i)

            await asyncio.gather(*(caller() for _ in range(clients)))
        else:
            await open_loop_at(
                schedule([(len(bodies) / rate, rate)]),
                MAX_IN_FLIGHT,
                one,
                span_s=len(bodies) / rate,
            )
        t1 = time.time()
    return Searched(hits, lat, ranked, dict(failed), {}, t0, t1)


def searches(
    run: ClassRun, bodies: Sequence[dict[str, Any]], *, rate: float | None = None, clients: int = 1
) -> Searched:
    """Each body through `knowledge.search`: open loop at `rate`, or by `clients` callers
    each sending its next once answered; with the op's statements per call."""
    got = asyncio.run(_searches(run, bodies, rate, clients))
    flush_logs(run.ch, log="query_log")
    got.reads = op_reads(run.ch, ds.SEARCH, got.started, got.ended, len(bodies))
    return got


def exact_hits(
    run: ClassRun, namespace: str, probes: Sequence[cf.Query], **extra: Any
) -> list[dict[str, float]]:
    """The exact scan's hits of each probe in `namespace` (`brute_force`); Withheld when
    a probe has none (`ground_truth`)."""
    bodies = [search_body(namespace, q.text, brute_force=True, **extra) for q in probes]
    got = searches(run, bodies)
    if got.failed:
        raise NotBuilt(f"the exact searches failed: {got.failed}")
    return ground_truth([h or {} for h in got.hits], namespace)


def found_recall(got: Searched, exact: Sequence[Mapping[str, float]]) -> Recall:
    return recall_of([h or {} for h in got.hits], exact)


class Sweep:
    """Settings moved through the settings op for a leg, each set with the value in force
    as `expected` and put back as it was when the leg ends: its starting override set
    again, or the override removed where none was set. A setting that cannot be put back
    is kept in the report (`restore_failed`) and in `ClassRun.unrestored`."""

    def __init__(self, run: ClassRun, names: Sequence[str]) -> None:
        self.run = run
        self.start = {n: dict(run.settings[n]) for n in names if n in run.settings}
        missing = [n for n in names if n not in run.settings]
        if missing:
            raise NotBuilt(f"the server has no setting {', '.join(missing)}")
        self.now = {n: s["value"] for n, s in self.start.items()}
        # Each value sent with no 200 back: a set that raised may have landed.
        self.pending: dict[str, Any] = {}

    def __enter__(self) -> Sweep:
        return self

    def set(self, name: str, value: Any) -> None:
        """Set `name` to `value`, unless it holds it."""
        if value == self.now[name]:
            return
        self.pending[name] = value
        with self.run.http() as http:
            r = http.post(
                "/v1/admin/settings.set",
                json={"name": name, "value": value, "expected": self.now[name]},
            )
        if r.status_code == 409:
            raise Withheld(f"{name} changed during the run: {_server_says(r)}")
        if r.status_code != 200:
            raise SettingRefused(
                f"settings.set {name}={value} answered {r.status_code}: {_server_says(r)}"
            )
        self.now[name] = self.pending.pop(name)
        # Another process applies an override within the refresh interval.
        time.sleep(
            float(self.run.settings.get("runtime_overrides_refresh_seconds", {}).get("value", 10))
        )

    def __exit__(
        self, _t: type[BaseException] | None, _e: BaseException | None, _tb: TracebackType | None
    ) -> None:
        with self.run.http() as http:
            for name, start in self.start.items():
                # From the value sent with no answer first: a 409 there says it did not
                # land, and the last value set is the one in force.
                if name in self.pending and self._put_back(
                    http, name, start, self.pending[name], unsure=True
                ):
                    continue
                if self.now[name] != start["value"]:
                    self._put_back(http, name, start, self.now[name])

    def _put_back(
        self,
        http: httpx.Client,
        name: str,
        start: Mapping[str, Any],
        expected: Any,
        *,
        unsure: bool = False,
    ) -> bool:
        """Set `name` back to `start` from `expected`: False only for the 409 that says a
        set `unsure` to have landed did not. A failure is kept (`_unrestored`)."""
        body: dict[str, Any] = {"name": name, "expected": expected}
        body.update({"value": start["value"]} if start["source"] == "override" else {"clear": True})
        try:
            r = http.post("/v1/admin/settings.set", json=body)
        except httpx.HTTPError as e:
            why = f"settings.set raised {type(e).__name__}"
        else:
            if r.status_code == 200:
                return True
            if unsure and r.status_code == 409:
                return False
            why = f"settings.set answered {r.status_code}: {_server_says(r)}"
        self._unrestored(name, expected, start["value"], why)
        return True

    def _unrestored(self, name: str, left: Any, start: Any, why: str) -> None:
        """Keep a setting the sweep could not put back: it fails the run."""
        said = f"left at {left}, not set back to {start} ({why}): set it back by hand"
        print(f"{name} is {said}", flush=True)
        self.run.unrestored[name] = row("fail", said, value=left, start=start)
        self.run.keep(f"restore_failed.{name}", self.run.unrestored[name])


SCAN: Final = "brute_force"  # a scope's scan, codes first where its column is coded
DEFAULT: Final = "default"  # a scope's override cleared: it follows the class default
IVF: Final = "ivf"
# What ranked a search's vector leg, as an answer's `vector_methods` names it, and its
# name in a row.
METHOD_WORDS: Final = {HNSW: "graph", IVF: "clusters"}
# The background worker that builds each class's graphs and clusters and checks a move
# off them.
BUILDERS: Final[Mapping[VectorClass, str]] = MappingProxyType(
    {
        "documents": GRAPH_BUILDER,
        "memory": MEMORY_INDEX.worker,
        **{cls: spec.worker for cls, spec in CLASS_INDEXES.items()},
    }
)
# The scope of a class that a loaded scope's rows are in: the loader writes shared
# memories, and every other class's rows are in its whole-namespace scope.
SCOPES: Final[Mapping[VectorClass, str]] = MappingProxyType({"memory": "shared"})


def worker_idle(run: ClassRun, name: str, *, grace_s: float = 0.0) -> str:
    """Why the background worker `name` makes no progress, from `workers.status`; '' while
    it does. A worker that is off, stalled or not registered makes none, and so does one
    that has reported no pass once its `grace_s` seconds are spent. A status that cannot
    be read names none: a wait goes on to its own bound."""
    with run.http() as http:
        r = http.get("/v1/admin/workers.status")
    if r.status_code != 200:
        return ""
    state = (r.json()["workers"].get(name) or {}).get("state", "not registered")
    if state in ("healthy", "degraded") or (state == "waiting" and grace_s > 0):
        return ""
    return (
        f"the {name} worker is {state}: run the server with LOOM_BACKGROUND_WORKERS=on, "
        "or a worker process beside it"
    )


def scope_status(answer: Mapping[str, Any], cls: VectorClass = "documents") -> dict[str, Any]:
    """The scope of `cls` a loaded scope's rows are in (`SCOPES`), from a
    `knowledge.vector_search_status` or `knowledge.vector_search_set` answer; {} when it
    lists none."""
    want = SCOPES.get(cls, "")
    for listed in answer.get("classes") or ():
        if listed.get("vector_class") == cls:
            return next((dict(s) for s in listed.get("scopes") or () if s.get("scope") == want), {})
    return {}


def method_status(run: ClassRun, namespace: str, cls: VectorClass = "documents") -> dict[str, Any]:
    """The scope's status now (`scope_status`); NotBuilt when the server refuses it."""
    with run.http() as http:
        r = http.post(
            "/v1/knowledge.vector_search_status",
            json={"org": ds.ORG, "namespace": namespace, "vector_class": cls},
        )
    if r.status_code != 200:
        raise NotBuilt(f"the status of {namespace} answered {r.status_code}: {_server_says(r)}")
    return scope_status(r.json(), cls)


def resolved(answer: Mapping[str, Any], method: str) -> str:
    """The method a set of `method` serves: `brute_force` resolved to the class's scan
    (`applied`)."""
    return next(
        (str(a["served"]) for a in answer.get("applied") or () if a.get("field") == "method"),
        method,
    )


def set_method(
    run: ClassRun, namespace: str, method: str, cls: VectorClass = "documents"
) -> dict[str, Any]:
    """Set the method of the class's scope of the namespace (`SCOPES`), a graph or
    clusters after their dry run, and wait until the scope serves it in phase `ready`:
    the scope's status. A move off a graph or clusters keeps them serving until the
    index build's check of the move passes, so a scan is waited for too. NotBuilt when
    the server refuses the set or its status, the move fails, or no worker builds it. A
    dry run is refused as the set would be, by an answer other than 200: the scan is
    never refused, so it takes none."""
    scope = {
        "org": ds.ORG,
        "namespace": namespace,
        "vector_class": cls,
        "scope": SCOPES.get(cls, ""),
    }
    with run.http() as http:
        if method != SCAN:
            dry = http.post(
                "/v1/knowledge.vector_search_set", json={**scope, "method": method, "dry_run": True}
            )
            if dry.status_code != 200:
                raise NotBuilt(f"{method} on {namespace}: {_server_says(dry)}")
        r = http.post("/v1/knowledge.vector_search_set", json={**scope, "method": method})
    if r.status_code != 200:
        raise NotBuilt(f"{method} on {namespace} answered {r.status_code}: {_server_says(r)}")
    serving = resolved(r.json(), method)
    waited = 0.0
    while True:
        status = method_status(run, namespace, cls)
        phase = status.get("phase")
        if status.get("serving") == serving and phase == "ready":
            return status
        if waited >= run.index_wait_s or phase == "failed":
            raise NotBuilt(
                f"{namespace}'s {serving} did not serve within {waited:,.0f} s (serving "
                f"{status.get('serving')}, phase {phase}, reason {status.get('reason') or '-'})"
            )
        if idle := worker_idle(run, BUILDERS[cls], grace_s=BUILDER_FIRST_PASS_S - waited):
            raise NotBuilt(f"{namespace}'s {serving} is not built: {idle}")
        time.sleep(POLL_S)
        waited += POLL_S


# --- the legs -----------------------------------------------------------------------------

Put = Callable[[str, Row], None]


def each_class(
    run: ClassRun,
    put: Put,
    classes: Iterable[VectorClass],
    measure: Callable[[ClassRun, VectorClass], Row],
) -> None:
    """`measure` of each class, its row put as it is measured; a class the server, the
    store or the corpus cannot serve is withheld, naming why."""
    for cls in classes:
        try:
            put(cls, measure(run, cls))
        except WITHHOLDS as e:
            put(cls, row("withheld", str(e)))


def codec_of(ch: Any, table: str, column: str) -> str:
    """The `Quantized` codec of `loom.<table>.<column>`; '' when it has none."""
    rows = ch.query(
        "SELECT compression_codec FROM system.columns WHERE database = 'loom' "
        "AND table = {t:String} AND name = {c:String}",
        parameters={"t": table, "c": column},
    ).result_rows
    found = re.search(r"Quantized\('(\w+)'", str(rows[0][0])) if rows else None
    return found.group(1) if found else ""


def served_codecs(run: ClassRun) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The codecs of `CODECS` the running ClickHouse accepts on a vector column of the
    run's width, and those it refuses (`CODEC_REFUSALS`): each probed once a run, never
    assumed. Any other error, such as a missing grant, is no answer and raises."""
    if run.codecs is None:
        served, refused = [], []
        for codec in CODECS:
            try:
                table = run.scratch.create(
                    "codec_probe",
                    f"CREATE TABLE {BENCH_DB}.codec_probe (v Array(BFloat16) "
                    f"CODEC(Quantized('{codec}', {run.dim}, 0))) "
                    "ENGINE = MergeTree ORDER BY tuple()",
                    {CODEC_SETTING: 1},
                )
            except Exception as e:  # a codec refusal means not served; any other error re-raises
                if error_code(e) not in CODEC_REFUSALS:
                    raise
                refused.append(codec)
                continue
            run.scratch.drop(table)
            served.append(codec)
        run.codecs = (tuple(served), tuple(refused))
    return run.codecs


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
    served, refused = served_codecs(run)
    if live not in served:
        raise NotBuilt(f"ClickHouse refuses the live codec {live} at {run.dim} dimensions")
    namespace = run.scope(cls, largest_scope(run.size, cls))
    # Each cell asks for the rows the class's scan asks for, at the shortlist that count
    # sends, and is scored on its first `TOP_K` (`ranked_rows`).
    count = scan_count(run, cls)
    multipliers = grid_multipliers(run.floor(), count)
    params = scan_params(run, cls, namespace)
    # The exact scan of the scope's live rows, which each codec's copy holds: once a class.
    exact_sql = base_sql(run, cls, codes=False, comment=f"bench.class.grid.{cls}.exact")
    found = [ranked_rows(run.ch, exact_sql, params(q)) for q in run.probes()]
    exact = ground_truth(found, namespace)
    run.charge()
    cells: list[GridCell] = []
    for codec in served:
        table = codes_copy(run, cls, codec, namespace)
        try:
            for eff, ms in multipliers.items():
                comment = f"bench.class.grid.{cls}.{codec}.{ms[0]:g}"
                settings = scan_settings(
                    run.concurrent_rows(), codes=True, multiplier=eff, comment=comment
                )
                cell_sql = vector_sql(
                    table=table, column="embedding", key="k", settings=settings, limit=count
                )
                since = time.time()
                found = [ranked_rows(run.ch, cell_sql, params(q)) for q in run.probes()]
                stats = statement_stats(run.ch, [comment], since).get(comment, {})
                recall = recall_of(found, exact)
                p95, cpu = stats.get("p95_ms", 0.0), stats.get("cpu_ms_median", 0.0)
                cells.append(GridCell(codec, ms, eff, recall, p95, cpu))
                run.charge()
        finally:
            run.scratch.drop(table)
    out, measured = grid_outcome(cls, cells, live)
    if refused:
        out["not_served"] = {c: "codec not served" for c in refused}
    run.measured += measured
    run.chosen.update({m.name: m.value for m in measured})
    return out


def codes_grid(run: ClassRun, put: Put) -> None:
    each_class(run, put, VECTOR_CLASSES, grid_class)


def ladder_rungs(run: ClassRun, cls: VectorClass, codes: bool) -> list[Rung] | Row:
    """The class's ladder searched beside the load mix by its codes-first statement where
    `codes`, else by its exact statement (`base_sql`), each tagged so that the mix's own
    searches are not counted with it: a rung per scope up to the first past both the CPU
    target and the p95 bar (a larger scope only costs more) once the `FIT_RUNGS` a line
    needs are held, or the withheld row of the first rung that gives no figure."""
    scan = "codes" if codes else "exact"
    target = cpu_target_ms(cls)
    rungs: list[Rung] = []
    for n in ladder(run.size, cls):
        namespace = run.scope(cls, n)
        comment = f"bench.class.thresholds.{cls}.{scan}.{n}"
        sql = base_sql(run, cls, codes=codes, comment=comment)
        since = time.time()
        mix, stream = under_mix(
            run,
            LADDER_SEARCHES / LADDER_RATE,
            partial(
                statement_stream,
                run,
                sql,
                scan_params(run, cls, namespace),
                LADDER_SEARCHES,
                LADDER_RATE,
            ),
        )
        failed = f"{stream['failed']} statements failed" if stream["failed"] else ""
        if why := mix_withholds(mix) or stream["shortfall"] or failed:
            return row("withheld", f"at {n:,} rows: {why}")
        stats = statement_stats(run.ch, [comment], since).get(comment)
        if not stats:
            return row("withheld", f"at {n:,} rows: no statement was logged")
        rungs.append(Rung(n, stats["p95_ms"], stats["cpu_ms_median"]))
        if (
            len(rungs) >= FIT_RUNGS
            and rungs[-1].p95_ms > VECTOR_P95_MS
            and rungs[-1].cpu_ms > target
        ):
            break
    return rungs


def threshold_class(run: ClassRun, cls: VectorClass) -> Row:
    """Both scan thresholds of the class: the codes-first scan's at the multiplier the
    codes grid chose, and the exact scan's, each fitted to its own ladder."""
    scans: dict[str, Row] = {}
    for scan in ("codes", "exact"):
        name = THRESHOLD_SETTINGS[scan].format(cls)
        rungs = ladder_rungs(run, cls, scan == "codes")
        if isinstance(rungs, dict):
            scans[scan] = rungs
            continue
        threshold, scans[scan] = fit_threshold(
            rungs, cpu_target_ms(cls), VECTOR_P95_MS, bounds_of(name)
        )
        if threshold is not None:
            run.measured.append(Measured(name, threshold, "thresholds"))
    verdict = worst(r["verdict"] for r in scans.values())
    reason = "; ".join(f"{scan}: {r['reason']}" for scan, r in scans.items())
    return row(
        verdict,
        reason,
        multiplier=run.multiplier(cls),
        effective_multiplier=run.shortlist(cls),
        **scans,
    )


def thresholds(run: ClassRun, put: Put) -> None:
    each_class(run, put, VECTOR_CLASSES, threshold_class)


def active_parts(run: ClassRun, table: str) -> list[int]:
    """The rows of each active part of the scratch table `table`."""
    database, name = table.split(".")
    return [
        int(r[0])
        for r in run.ch.query(
            "SELECT rows FROM system.parts WHERE database = {db:String} AND table = {t:String} "
            "AND active",
            parameters={"db": database, "t": name},
        ).result_rows
    ]


def graph_copy(run: ClassRun, q: str, rows: int, parts: int, namespace: str) -> str:
    """A scratch graph table (`vector_loaded_bytes.ddl`) of `rows` of the documents
    scope's vectors at quantization `q`, in `parts` parts: a partition each, written in
    the usual blocks with the graph left to the merge that folds each partition into one
    part, as a graph table is written."""
    name = f"hnsw_{q}"
    partition = f"id % {parts}" if parts > 1 else ""
    source = cf.SCOPE_LOADERS["documents"]
    table = run.scratch.create(name, vlb.ddl(f"{BENCH_DB}.{name}", run.dim, q, partition))
    try:
        run.ch.command(
            f"INSERT INTO {table} SELECT toUInt32(rowNumberInAllBlocks()), embedding FROM ("
            f"SELECT CAST({source.column} AS Array(BFloat16)) AS embedding "
            f"FROM loom.{source.table} WHERE org = {{org:String}} AND namespace = {{ns:String}} "
            "AND embedding_model = {em:String} LIMIT {rows:UInt64})",
            parameters={"org": ds.ORG, "ns": namespace, "em": run.corpus.model, "rows": rows},
            settings={**INDEX_INSERT_SETTINGS, "max_insert_threads": 2},
        )
        for p in range(parts) if parts > 1 else (None,):
            run.ch.command(f"OPTIMIZE TABLE {table}{'' if p is None else f' PARTITION {p}'} FINAL")
        held = len(active_parts(run, table))
        if held != parts:
            raise NotBuilt(f"{table} holds {held} parts after its merges, not {parts}")
    except BaseException:
        run.scratch.drop(table)
        raise
    return table


def warm_search(run: ClassRun, table: str) -> float:
    """Seconds of one search of `table` through its graph."""
    t = time.perf_counter()
    run.ch.query(
        f"SELECT id FROM {table} ORDER BY cosineDistance(embedding, {{q:Array(Float32)}}) "
        f"ASC LIMIT {TOP_K}",
        parameters={"q": run.probes()[0].vector},
    )
    return time.perf_counter() - t


def scratch_recall(run: ClassRun, table: str, ef: int, count: int) -> Recall:
    """Recall@10 of the scratch graph table's graph read at candidate list `ef` and
    `count` candidates, against the exact scan of its rows."""
    exact, found = [], []
    for q in run.probes():
        params = {"q": q.vector}
        exact.append(
            ranked_rows(
                run.ch, f"{scratch_distance(table)} ORDER BY distance ASC, k LIMIT {TOP_K}", params
            )
        )
        found.append(
            ranked_rows(
                run.ch,
                f"{scratch_distance(table)} ORDER BY distance ASC LIMIT {count}",
                params,
                graph_read_settings(count, max(ef, count), GRAPH_READ_S),
            )
        )
    return recall_of(found, ground_truth(exact, table))


def scratch_distance(table: str) -> str:
    return (
        f"SELECT id AS k, cosineDistance(embedding, {{q:Array(Float32)}}) AS distance FROM {table}"
    )


def loaded_bytes_row(
    run: ClassRun, q: str, rows: int, parts: int, namespace: str, cell: tuple[int, int] | None
) -> Row:
    """The cache's growth when the graphs of a scratch table load, against the block
    model of its parts, off by a share of the loaded bytes as `vector_loaded_bytes`
    counts it, and the cold load's seconds per million rows; with one part, also the
    merge-rebuild CPU of 1% more rows, and with `cell` (`ef`, candidates) the recall of
    its graph read there. A quantization the model holds no figure for is measured and
    reported, not judged."""
    table = graph_copy(run, q, rows, parts, namespace)
    try:
        part_rows = active_parts(run, table)
        run.ch.command("SYSTEM DROP VECTOR SIMILARITY INDEX CACHE")
        before = vlb.cache_bytes(run.ch)
        cold_s = warm_search(run, table)
        grown = vlb.cache_bytes(run.ch) - before
        figures: dict[str, Any] = {
            "rows": rows,
            "parts": len(part_rows),
            "loaded_bytes": grown,
            "cold_load_s_per_million": round(cold_s / max(1, rows) * 1e6, 3),
        }
        if parts == 1:
            figures["merge_rebuild_cpu_s_per_million"] = merge_cpu(run, table, rows)
        if cell is not None:
            recall = scratch_recall(run, table, *cell)
            figures |= {"ef": cell[0], "candidates": cell[1], **recall.figures()}
            figures["recall_misses"] = recall.misses()
    finally:
        run.scratch.drop(table)
    if q not in arena.QUANTIZED_BYTES:
        return row("pass", f"reported: the block model holds no {q} figure", **figures)
    modelled = sum(
        arena.model_bytes(n, run.dim, q, vector_index_ddl.MAX_CONNECTIONS) for n in part_rows
    )
    figures["model_bytes"] = modelled
    off = vlb.off_by(grown, modelled)
    if abs(off) <= LOADED_BAND:
        return row("pass", f"the model is {off:+.1%} off the loaded bytes", **figures)
    return row(
        "fail", f"loaded {grown:,} bytes, the model {modelled:,} ({off:+.1%} off)", **figures
    )


def merge_cpu(run: ClassRun, table: str, rows: int) -> float:
    """The CPU seconds per million rows of merging 1% more rows into the table's part."""
    since = time.time()
    run.ch.command(
        f"INSERT INTO {table} SELECT id + {rows}, embedding FROM {table} "
        f"LIMIT {max(1, rows // 100)}",
        settings=INDEX_INSERT_SETTINGS,
    )
    run.ch.command(f"OPTIMIZE TABLE {table} FINAL")
    flush_logs(run.ch, log="part_log")
    cpu_us, merged = run.ch.query(
        "SELECT sum(ProfileEvents['OSCPUVirtualTimeMicroseconds']), sum(rows) "
        "FROM system.part_log WHERE event_type = 'MergeParts' AND database = {db:String} "
        "AND table = {t:String} AND event_time_microseconds >= fromUnixTimestamp64Micro({a:Int64})",
        parameters={"db": BENCH_DB, "t": table.split(".")[1], "a": int(since * 1e6)},
    ).result_rows[0]
    return round(float(cpu_us or 0) / 1e6 / max(1, int(merged or 0)) * 1e6, 3)


def method_cell(
    run: ClassRun, bodies: list[dict[str, Any]], exact: list[dict[str, float]], method: str = HNSW
) -> Row:
    """One cell of a sweep through `knowledge.search`: recall, p95, CPU and rows read per
    search, the failures, the rules missed, and why `method` did not rank a search it
    should have ('' when it ranked every one)."""
    got = searches(run, bodies)
    recall = found_recall(got, exact)
    return {
        **recall.figures(),
        "p95_ms": got.p95_ms,
        "cpu_ms": got.reads["clickhouse_cpu_ms_per_call"],
        "read_rows": got.reads.get("read_rows_per_call"),
        "failed": got.failed,
        "misses": recall.misses() + ([f"searches failed: {got.failed}"] if got.failed else []),
        "off_method": off_method_says(got.off_method(method), method),
    }


@dataclass(frozen=True)
class GraphRead:
    """A class's graph read as its searches send it: the candidate statement its plane
    sends (`candidates`, over `{q}` and `{c}`), the exact scan of the same partition's
    stored vectors it is measured against, and the partition's parameters."""

    candidates: str
    exact: str
    params: dict[str, Any]

    def top(
        self, ch: Any, vector: list[float], count: int, settings: Mapping[str, Any]
    ) -> dict[str, float]:
        """The `TOP_K` nearest keys of the graph's `count` candidates of `vector`."""
        rows = ch.query(
            self.candidates, parameters={**self.params, "q": vector, "c": count}, settings=settings
        ).result_rows
        # Each statement returns a row's key columns, the key the exact scan names last,
        # then its distance and its count.
        return {str(r[-3]): float(r[-2]) for r in rows[:TOP_K]}


def graph_read(run: ClassRun, cls: VectorClass, namespace: str) -> GraphRead:
    """The graph read of the class's loaded scope in `namespace`: memory's through its
    plane's statement over the scope's partition, every other class but documents through
    the class graph's, over the partition of the loader's base table."""
    of = "org = {org:String} AND namespace = {ns:String} AND embedding_model = {model:String}"
    params: dict[str, Any] = {"org": ds.ORG, "ns": namespace, "model": run.corpus.model}
    if cls == "memory":
        table, key, candidates = MEMORY_GRAPH, "memory_key", memory_graph.CANDIDATES
        params["scope"] = SCOPES["memory"]
        where = f"{of} AND scope = {{scope:String}}"
    else:
        table, key = CLASS_INDEXES[cls].index_table, "item_key"
        candidates = class_store.Statements(cls).candidates
        base = cf.SCOPE_LOADERS[cls].table
        scopes = run.ch.query(
            f"SELECT DISTINCT scope FROM {table} WHERE {of} AND base = {{base:String}}",
            parameters={**params, "base": base},
        ).result_rows
        if len(scopes) != 1:
            raise NotBuilt(
                f"{table} holds {len(scopes)} scopes of {namespace}'s {base} rows, not one"
            )
        params |= {"base": base, "scope": scopes[0][0]}
        where = f"{of} AND base = {{base:String}} AND scope = {{scope:String}}"
    # A sort by more than the distance reads no graph.
    exact = (
        f"SELECT {key} AS k, min(cosineDistance(embedding, {{q:Array(Float32)}})) AS distance "
        f"FROM {table} WHERE {where} GROUP BY k ORDER BY distance ASC, k LIMIT {TOP_K}"
    )
    return GraphRead(candidates, exact, params)


def direct_graph_cells(run: ClassRun, cls: VectorClass, namespace: str) -> list[Row]:
    """The class's graph over `GRAPH_EF` x `GRAPH_RESCORE` by its graph read
    (`graph_read`): each cell's recall against the exact scan of the graph's partition,
    its statement's p95 and median CPU."""
    read = graph_read(run, cls, namespace)
    probes = run.probes()
    exact = ground_truth(
        [ranked_rows(run.ch, read.exact, {**read.params, "q": q.vector}) for q in probes],
        namespace,
    )
    cells: list[Row] = []
    for ef in GRAPH_EF:
        for rescore in GRAPH_RESCORE:
            count = graph_count(run, cls, rescore)
            comment = f"bench.class.graph.{cls}.{ef}.{rescore}"
            settings = {
                **graph_read_settings(count, max(ef, count), GRAPH_READ_S),
                "log_comment": comment,
            }
            since = time.time()
            found = [read.top(run.ch, q.vector, count, settings) for q in probes]
            stats = statement_stats(run.ch, [comment], since).get(comment, {})
            recall = recall_of(found, exact)
            cells.append(
                {
                    "ef": ef,
                    "rescore": rescore,
                    **recall.figures(),
                    "p95_ms": stats.get("p95_ms", 0.0),
                    "cpu_ms": stats.get("cpu_ms_median", 0.0),
                    "misses": recall.misses(),
                }
            )
            run.charge()
    return cells


def documents_graph_cells(run: ClassRun, namespace: str) -> list[Row] | Row:
    """The documents graph over `GRAPH_EF` x `GRAPH_RESCORE` through `knowledge.search`,
    each pair set through the settings op; or, at the first cell with a search the graph
    did not rank (a graph not ready, cold, unverified, merging or failed: it measured the
    scan), the withheld row."""
    exact = exact_hits(run, namespace, run.probes())
    bodies = [search_body(namespace, q.text) for q in run.probes()]
    cells: list[Row] = []
    with Sweep(run, GRAPH_SETTINGS) as sweep:
        for ef in GRAPH_EF:
            sweep.set(GRAPH_SETTINGS[0], ef)
            for rescore in GRAPH_RESCORE:
                sweep.set(GRAPH_SETTINGS[1], rescore)
                cell = {"ef": ef, "rescore": rescore, **method_cell(run, bodies, exact)}
                cells.append(cell)
                if cell["off_method"]:
                    why = f"at ef {ef} and multiplier {rescore}, {cell['off_method']}"
                    return row("withheld", why, cells=cells)
                run.charge()
    return cells


def set_back(run: ClassRun, namespace: str, cls: VectorClass) -> dict[str, str]:
    """Set the class's scope back to its default method: {} once it serves it, else
    `set_back` naming why. A move off a graph keeps it serving until the move's check
    passes, which the run's wait may not see."""
    try:
        set_method(run, namespace, DEFAULT, cls)
    except NotBuilt as e:
        return {"set_back": str(e)}
    return {}


def measure_graph(run: ClassRun, cls: VectorClass) -> Row:
    """The class's graph at its largest scope, set to `hnsw` through the method op and
    built by its worker: the sweep's cells, passing while one meets the recall rules. A
    class other than documents, whose default is a scan, is set back to its default after,
    so the scoped leg reads the threshold report at it; a set-back that does not finish
    is named on the row (`set_back`) and keeps the cells measured. When the sweep raises,
    its error is the one raised, and a set-back that fails too is noted on it."""
    namespace = run.scope(cls, largest_scope(run.size, cls))
    status = set_method(run, namespace, HNSW, cls)
    scanned = cls != "documents"
    try:
        cells = (
            direct_graph_cells(run, cls, namespace)
            if scanned
            else documents_graph_cells(run, namespace)
        )
    except BaseException as e:
        if scanned:
            try:
                set_back(run, namespace, cls)
            except Exception as failed:  # noqa: BLE001 — the sweep's own error is the one raised
                e.add_note(f"setting {namespace} back to {DEFAULT} failed too: {failed!r}")
        raise
    back = set_back(run, namespace, cls) if scanned else {}
    if isinstance(cells, dict):
        return {**cells, **back}
    figures = {"cells": cells, "parts": status.get("parts"), "table": status.get("table"), **back}
    good = [(c["ef"], c["rescore"]) for c in cells if not c["misses"]]
    if not good:
        return row("fail", "no cell meets the recall rules", **figures)
    return row(
        "pass",
        f"{len(good)} of {len(cells)} cells meet the recall rules, the least ef {good[0][0]} "
        f"at multiplier {good[0][1]}",
        **figures,
    )


def choose_graph_cell(rows: Mapping[str, Row]) -> tuple[Row, tuple[int, int] | None]:
    """The settings every class's graph reads: the smallest `ef`, then the smallest
    rescore multiplier, at which each class's cell meets the recall rules, and the row
    saying so. Withheld while a class's graph was not measured: a value no class checked
    would serve its graph."""
    missing = [
        cls for cls in VECTOR_CLASSES if rows.get(cls, {}).get("verdict") in (None, "withheld")
    ]
    if missing:
        return row("withheld", f"not measured on every class's graph: {', '.join(missing)}"), None
    failing = {
        cls: {(c["ef"], c["rescore"]) for c in rows[cls]["cells"] if c["misses"]}
        for cls in VECTOR_CLASSES
    }
    for ef in GRAPH_EF:
        for rescore in GRAPH_RESCORE:
            if not any((ef, rescore) in bad for bad in failing.values()):
                why = f"ef {ef} at multiplier {rescore} meets the recall rules on every class"
                return row("pass", why, ef=ef, rescore=rescore), (ef, rescore)
    return row("fail", "no cell meets the recall rules on every class's graph"), None


def effective_budget(run: ClassRun) -> int:
    """The vector index memory budget in bytes: the setting, or the share of the
    replica's index cache it takes while unset (`budget.limit_bytes`)."""
    explicit = run.setting("vector_index_memory_budget_bytes")
    if explicit is not None:
        return int(explicit)
    cache = int(run.ch.query(index_budget.INDEX_CACHE).result_rows[0][0])
    return int(cache * index_budget.DEFAULT_CACHE_SHARE)


def choose_quantization(
    measured: Mapping[str, Row], largest: int, budget_bytes: int
) -> tuple[str | None, str]:
    """The quantization a class's graphs take, of those the setting takes
    (`STORED_QUANTIZATIONS`): the widest whose graph read met the recall rules and whose
    graph of the class's largest scope, at the bytes per row the scratch table loaded,
    fits the memory budget; else the cheapest whose read met the recall rules. None, with
    why, when none met them."""
    met = [
        q
        for q in STORED_QUANTIZATIONS
        if "recall_mean" in (got := measured.get(q) or {}) and not got.get("recall_misses")
    ]
    for q in reversed(met):
        got = measured[q]
        need = got["loaded_bytes"] / max(1, got["rows"]) * largest
        if need <= budget_bytes:
            return (
                q,
                f"its graph of {largest:,} rows loads about {need:,.0f} bytes, within the budget",
            )
    if met:
        return met[0], "the cheapest quantization whose graph read meets the recall rules"
    return None, "no quantization the setting takes meets the recall rules"


def declared_quantizations(run: ClassRun) -> dict[str, str]:
    """Each graph table's declared quantization."""
    rows = run.ch.query(
        "SELECT table, type_full FROM system.data_skipping_indices WHERE database = 'loom' "
        "AND name = {name:String}",
        parameters={"name": vector_index_ddl.INDEX_NAME},
    ).result_rows
    return {str(t): vector_index_ddl.declared_quantization(str(full)) for t, full in rows}


def quantization_rows(
    run: ClassRun, put: Put, measured: Mapping[str, Row], unread: str = ""
) -> None:
    """Each class's quantization (`choose_quantization`), planned as its restart setting,
    with every graph table of the class that declares another: the tables take it only
    at the next embedding rebuild, and the budget prices each at what it declares until
    then. While no graph cell was chosen (`unread`, why), no read measured a quantization's
    recall: each row is withheld with that reason, and nothing is planned."""
    if unread:
        for cls in VECTOR_CLASSES:
            put(f"quantization.{cls}", row("withheld", f"no graph cell was chosen: {unread}"))
        return
    budget_bytes = effective_budget(run)
    declared = declared_quantizations(run)
    for cls in VECTOR_CLASSES:
        largest = largest_scope(run.size, cls)
        q, why = choose_quantization(measured, largest, budget_bytes)
        if q is None:
            put(f"quantization.{cls}", row("fail", why, budget_bytes=budget_bytes))
            continue
        tables = vector_index_ddl.class_tables(cls)
        differ = sorted(t for t in tables if declared.get(t, q) != q)
        run.measured.append(Measured(f"vector_hnsw_quantization_{cls}", q, "graph", kind="restart"))
        said = f"{q}: {why}; taken at the next embedding rebuild"
        if differ:
            said += f", and until then declared otherwise: {', '.join(differ)}"
        put(
            f"quantization.{cls}",
            row("pass", said, quantization=q, budget_bytes=budget_bytes, differ=differ),
        )


def graph(run: ClassRun, put: Put) -> None:
    rows: dict[str, Row] = {}
    for cls in VECTOR_CLASSES:
        try:
            rows[cls] = measure_graph(run, cls)
        except WITHHOLDS as e:
            rows[cls] = row("withheld", str(e))
        put(cls, rows[cls])
        run.charge()
    chosen_row, chosen = choose_graph_cell(rows)
    put("settings", chosen_row)
    if chosen is not None:
        ef, rescore = chosen
        run.measured += [
            Measured(GRAPH_SETTINGS[0], ef, "graph"),
            Measured(GRAPH_SETTINGS[1], rescore, "graph"),
        ]
    namespace = run.scope("documents", run.size.largest)
    cell = (chosen[0], graph_count(run, "documents", chosen[1])) if chosen is not None else None
    measured: dict[str, Row] = {}
    for q in QUANTIZATIONS:
        if q == "b1" and run.dim % 8:
            put(f"loaded_bytes.{q}", row("withheld", "b1 needs a width that is a multiple of 8"))
            continue
        for rows_n in (run.size.largest // 3, run.size.largest):
            for parts in (1, GRAPH_PARTS):
                at_cell = cell if (rows_n, parts) == (run.size.largest, 1) else None
                got = loaded_bytes_row(run, q, rows_n, parts, namespace, at_cell)
                if at_cell is not None:
                    measured[q] = got
                put(f"loaded_bytes.{q}.{rows_n}.{parts}", got)
                run.charge()
    quantization_rows(run, put, measured, "" if chosen else chosen_row["reason"])


def ivf_tag(target: int) -> str:
    """The tag of a documents scope set to `ivf` and first clustered at `target` rows a
    cluster: a clustered copy keeps its clusters' ids, and so their count, through every
    later training, so each cluster size takes a scope of its own."""
    return f"ivf-{target}"


def cluster_rows(run: ClassRun) -> int:
    """The rows a cluster the run's `ivf` scopes are clustered at: the ivf leg's choice,
    else the server's."""
    return int(run.chosen_or_set(CLUSTER_ROWS))


def ivf_scope(
    run: ClassRun, sweep: Sweep, rows: int, target: int | None = None
) -> tuple[str, dict[str, Any]]:
    """The documents scope of `rows` set to `ivf` at `target` rows a cluster (the run's
    by default), which the sweep holds while it is first clustered: its namespace and
    status. Withheld when its build leaves it one cluster, as under the scan threshold."""
    target = target or cluster_rows(run)
    sweep.set(CLUSTER_ROWS, target)
    namespace = run.scope("documents", rows, ivf_tag(target))
    status = set_method(run, namespace, IVF)
    if not status.get("generation"):
        raise Withheld(f"{namespace} is read as one cluster: it is under the scan threshold")
    return namespace, status


def cheapest(cells: Sequence[Row], *order: str) -> Row | None:
    """The cell of least CPU that meets the recall rules, ties going to the least of
    `order`."""
    good = [c for c in cells if not c["misses"]]
    return min(good, key=lambda c: (c["cpu_ms"], *(c[k] for k in order)), default=None)


def ivf_sweep(run: ClassRun, sweep: Sweep) -> Row:
    """The largest documents scope set to `ivf`, through `knowledge.search` over
    `IVF_PROBES` x `IVF_CODES`: the cell of least CPU that meets the recall rules. Each
    cell records the probes and codes multiplier the scope serves, which its build's
    recall check may have raised above the setting. A cell with a search the clusters did
    not rank withholds the sweep there."""
    namespace, status = ivf_scope(run, sweep, run.size.largest)
    exact = exact_hits(run, namespace, run.probes())
    bodies = [search_body(namespace, q.text) for q in run.probes()]
    cells: list[Row] = []
    figures = {"cells": cells, "clusters": status.get("clusters"), "namespace": namespace}
    for probes in IVF_PROBES:
        sweep.set(IVF_SETTINGS[0], probes)
        for codes in IVF_CODES:
            sweep.set(IVF_SETTINGS[1], codes)
            served = method_status(run, namespace).get("ivf") or {}
            cell = {
                "probes": probes,
                "codes_multiplier": codes,
                "served": {k: served.get(k) for k in ("probes", "codes_multiplier")},
                **method_cell(run, bodies, exact, IVF),
            }
            cells.append(cell)
            if cell["off_method"]:
                why = f"at {probes} probes and codes multiplier {codes}, {cell['off_method']}"
                return row("withheld", why, **figures)
            run.charge()
    chosen = cheapest(cells, "probes", "codes_multiplier")
    if chosen is None:
        return row("fail", "no cell meets the recall rules", **figures)
    for name, key in zip(IVF_SETTINGS, ("probes", "codes_multiplier"), strict=True):
        run.measured.append(Measured(name, chosen[key], "ivf"))
        run.chosen[name] = chosen[key]
    return row(
        "pass",
        f"{chosen['probes']} probes at codes multiplier {chosen['codes_multiplier']}, "
        f"{chosen['cpu_ms']:.1f} ms CPU a search",
        chosen=chosen,
        **figures,
    )


def cluster_rows_sweep(run: ClassRun, sweep: Sweep) -> Row:
    """The chosen probes and codes multiplier (else the server's) on a largest documents
    scope clustered at each of `IVF_CLUSTER_ROWS`: the cluster size of least CPU that
    meets the recall rules."""
    for name in IVF_SETTINGS:
        sweep.set(name, run.chosen.get(name, sweep.now[name]))
    cells: list[Row] = []
    for target in IVF_CLUSTER_ROWS:
        namespace, status = ivf_scope(run, sweep, run.size.largest, target)
        exact = exact_hits(run, namespace, run.probes())
        bodies = [search_body(namespace, q.text) for q in run.probes()]
        cell = {
            "target_cluster_rows": target,
            "clusters": status.get("clusters"),
            **method_cell(run, bodies, exact, IVF),
        }
        cells.append(cell)
        if cell["off_method"]:
            return row(
                "withheld", f"at {target:,} rows a cluster, {cell['off_method']}", cells=cells
            )
        run.charge()
    chosen = cheapest(cells, "target_cluster_rows")
    if chosen is None:
        return row("fail", "no cluster size meets the recall rules", cells=cells)
    run.measured.append(Measured(CLUSTER_ROWS, chosen["target_cluster_rows"], "ivf"))
    run.chosen[CLUSTER_ROWS] = chosen["target_cluster_rows"]
    return row(
        "pass", f"{chosen['target_cluster_rows']:,} rows a cluster", chosen=chosen, cells=cells
    )


def ivf_threshold(run: ClassRun, sweep: Sweep) -> Row:
    """The first ladder rung from `IVF_LADDER_FROM` where the clusters take less CPU a
    search than the codes scan, against the documents scan threshold the thresholds leg
    measured (else the server's): a rung of the two more than one rung apart is said,
    and the threshold stored is the smaller, rounded up to `IVF_THRESHOLD_STEP`. The
    sweep holds the scan threshold at `IVF_LADDER_FROM` meanwhile, so every rung's scope
    is clustered."""
    name = THRESHOLD_SETTINGS["codes"].format("documents")
    scan_threshold = int(
        next((m.value for m in reversed(run.measured) if m.name == name), None) or run.setting(name)
    )
    for setting in IVF_SETTINGS:
        sweep.set(setting, run.chosen.get(setting, sweep.now[setting]))
    sweep.set(name, IVF_LADDER_FROM)
    rungs: list[Row] = []
    crossing = None
    for n in (r for r in ladder(run.size, "documents") if r >= IVF_LADDER_FROM):
        plain = run.scope("documents", n)
        set_method(run, plain, SCAN)
        clustered, _ = ivf_scope(run, sweep, n)
        probes = run.probes()[:MIN_CHUNKS_QUERIES]
        scan = searches(run, [search_body(plain, q.text) for q in probes], rate=LADDER_RATE)
        got = searches(run, [search_body(clustered, q.text) for q in probes], rate=LADDER_RATE)
        costs, why = rung_costs(scan, got, IVF)
        if why:
            return row("withheld", f"at {n:,} rows, {why}", rungs=rungs)
        rungs.append({"rows": n, **costs})
        run.charge()
        if costs[IVF]["cpu_ms"] < costs["scan"]["cpu_ms"]:
            crossing = n
            break
    figures = {"rungs": rungs, "scan_threshold": scan_threshold}
    if crossing is None:
        return row("unresolved", "the clusters take less CPU than the scan at no rung", **figures)
    step = IVF_THRESHOLD_STEP
    stored = int(min(math.ceil(min(crossing, scan_threshold) / step) * step, bounds_of(name)[1]))
    run.measured.append(Measured(name, stored, "ivf"))
    said = (
        f"{stored:,} rows: the clusters take less CPU from {crossing:,}, the scan threshold "
        f"is {scan_threshold:,}"
    )
    if (apart := abs(rung_of(crossing) - rung_of(scan_threshold))) > 1:
        said += f", {apart} rungs apart"
    return row("pass", said, crossing=crossing, threshold=stored, **figures)


def rung_of(rows: int) -> int:
    """The place on the ladder of the first rung at or above `rows`."""
    return sum(r < rows for r in LADDER)


def ivf(run: ClassRun, put: Put) -> None:
    """The probe-list method's settings on documents, each part a row: the probes and
    codes multiplier, the cluster size, and the scan threshold against where the clusters
    beat the scan."""
    threshold = THRESHOLD_SETTINGS["codes"].format("documents")
    with Sweep(run, (*IVF_SETTINGS, CLUSTER_ROWS, threshold)) as sweep:
        for name, measure in (
            ("documents", ivf_sweep),
            ("cluster_rows", cluster_rows_sweep),
            ("threshold", ivf_threshold),
        ):
            try:
                put(name, measure(run, sweep))
            except WITHHOLDS as e:
                put(name, row("withheld", str(e)))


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
    """Seconds `table` takes to attach once detached. Its merges are stopped again after:
    a table merges again once attached, whatever stopped its merges before."""
    run.ch.command(f"DETACH TABLE {table}")
    t = time.perf_counter()
    run.ch.command(f"ATTACH TABLE {table}")
    took = time.perf_counter() - t
    run.ch.command(f"SYSTEM STOP MERGES {table}")
    return took


def held_graph_table(run: ClassRun) -> str:
    """A documents graph table holding a row of the bench org: a build places a scope's
    graph in whichever of the class's tables has the most room."""
    for table in CLASS_TABLES["documents"][0].graph:
        held = run.ch.query(
            f"SELECT count() FROM {table} WHERE org = {{org:String}}", parameters={"org": ds.ORG}
        ).result_rows[0][0]
        if held:
            return table
    raise NotBuilt(f"no documents graph table holds a row of {ds.ORG} to copy: run the graph leg")


def part_budget(run: ClassRun, put: Put) -> None:
    graph_table = held_graph_table(run)
    table = run.scratch.create("parts_probe", scratch_ddl(run, graph_table, "parts_probe"))
    timings: list[PartTiming] = []
    try:
        run.ch.command(
            f"ALTER TABLE {table} MODIFY SETTING parts_to_delay_insert = {PART_ROOM}, "
            f"parts_to_throw_insert = {PART_ROOM}"
        )
        run.ch.command(f"SYSTEM STOP MERGES {table}")
        for n in PART_COUNTS:
            for _ in range(n - len(active_parts(run, table))):
                run.ch.command(
                    f"INSERT INTO {table} SELECT * FROM {graph_table} WHERE org = {{org:String}} "
                    "LIMIT 1",
                    parameters={"org": ds.ORG},
                    settings={"insert_deduplicate": 0},
                )
            active = len(active_parts(run, table))
            if active != n:
                why = f"the probe holds {active:,} active parts where the rung times {n:,}"
                put("budget", row("withheld", why, timings=[asdict(t) for t in timings]))
                return
            timings.append(PartTiming(n, active, planning_ms(run, table, n), attach_s(run, table)))
            run.charge()
    finally:
        run.scratch.drop(table)
    shown = [asdict(t) for t in timings]
    budget = choose_part_budget(timings)
    if budget is None:
        why = f"no part count plans within {PLANNING_MS:g} ms and attaches within {ATTACH_S:g} s"
        put("budget", row("fail", why, timings=shown))
        return
    run.measured.append(Measured("vector_index_part_budget", budget, "part-budget"))
    put("budget", row("pass", f"{budget:,} parts", budget=budget, timings=shown))


def rung_costs(scan: Searched, other: Searched, method: str) -> tuple[Row, str]:
    """A rung's p95 and CPU per search of the scan arm and of the `method` arm, and why
    the rung is no evidence: a failed search in either arm (a failed call has no latency,
    so it would cheapen its arm), a scan arm search an index ranked, or a `method` arm
    search `method` did not rank; '' when it is evidence."""
    costs = {
        arm: {"p95_ms": got.p95_ms, "cpu_ms": got.reads["clickhouse_cpu_ms_per_call"]}
        for arm, got in (("scan", scan), (method, other))
    }
    if scan.failed or other.failed:
        why = f"searches failed: scan {scan.failed or 'none'}, {method} {other.failed or 'none'}"
        return costs, why
    if indexed := {m: n for m in METHOD_WORDS if (n := scan.ranked_by(m))}:
        said = ", ".join(f"{METHOD_WORDS[m]} {n}" for m, n in indexed.items())
        return costs, f"the scan arm's searches were ranked by an index ({said})"
    return costs, off_method_says(other.off_method(method), method)


def beats(costs: Row, method: str) -> bool:
    """Whether the `method` arm of a rung beats its scan arm on both p95 and CPU."""
    return all(costs[method][k] < costs["scan"][k] for k in ("p95_ms", "cpu_ms"))


def min_chunks(run: ClassRun, put: Put) -> None:
    """The first rung where the graph beats the scan on p95 and CPU. A rung whose arms
    are no evidence (`rung_costs`) withholds the leg there."""
    name = "knowledge_vector_index_min_chunks"
    rungs: list[Row] = []
    chosen = None
    with Sweep(run, [name]) as sweep:
        sweep.set(name, 0)
        for n in ladder(run.size, "documents"):
            namespace = run.scope("documents", n)
            bodies = [search_body(namespace, q.text) for q in run.probes()[:MIN_CHUNKS_QUERIES]]
            set_method(run, namespace, SCAN)
            scan = searches(run, bodies, rate=LADDER_RATE)
            try:
                set_method(run, namespace, HNSW)
                hnsw = searches(run, bodies, rate=LADDER_RATE)
            finally:
                set_method(run, namespace, SCAN)
            costs, why = rung_costs(scan, hnsw, HNSW)
            if why:
                put("documents", row("withheld", f"at {n:,} rows, {why}", dim=run.dim, rungs=rungs))
                return
            rungs.append({"rows": n, **costs})
            run.charge()
            if beats(costs, HNSW):
                chosen = n
                break
    if chosen is None:
        put(
            "documents",
            row("fail", "no rung where the graph beats the scan", dim=run.dim, rungs=rungs),
        )
        return
    run.measured.append(Measured(name, chosen, "min-chunks"))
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
    **{
        f"source {share:g}": {"uri_prefix": [f"src{i:02d}/"]}
        for i, share in enumerate(FILTER_SHARES)
    },
}
# What the filter leg's row leaves out, and why.
UNFILTERED: Final = (
    "no kind or facet filter: each selects through a registered source, by its kind or by "
    "the facet fields it declares, and the run writes its documents with no source"
)


def graph_limits(run: ClassRun, since: float, until: float) -> list[tuple[str, int]]:
    """The search statements of the window that name a documents graph table: each one's
    text and the rows it returned."""
    rows = run.ch.query(
        "SELECT query, result_rows FROM system.query_log WHERE type = 'QueryFinish' "
        "AND startsWith(log_comment, {op:String}) AND position(query, 'chunk_vectors') > 0 "
        "AND event_time_microseconds BETWEEN fromUnixTimestamp64Micro({a:Int64}) "
        "AND fromUnixTimestamp64Micro({b:Int64})",
        parameters={"op": ds.SEARCH, "a": int(since * 1e6), "b": int(until * 1e6)},
    ).result_rows
    return [(str(sql), int(returned)) for sql, returned in rows]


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
    run: ClassRun,
    scopes: Mapping[str, str],
    exact: Mapping[tuple[str, str], list[dict[str, float]]],
    ceiling: int,
) -> Row:
    """One cell of the filter sweep: each filter's searches of each scope (method ->
    namespace) beside the load mix, their recall and p95 by `<method> <filter>`, the CPU
    a search, the graph statements over the candidate ceiling, the mix's row, and why a
    scope's method did not rank a search it should have. A filter that keeps too few of
    a graph's rows, or narrows a clustered namespace, reads the scan as the settings ask
    (`FILTERED`); any other reason is a graph or clusters that did not serve."""
    probes = run.probes()[:FILTER_QUERIES]
    keys = [(method, name) for method in scopes for name in FILTERS]
    bodies = [search_body(scopes[m], q.text, **FILTERS[f]) for m, f in keys for q in probes]
    since = time.time()
    mix, got = under_mix(
        run, len(bodies) / LADDER_RATE, lambda: _searches(run, bodies, LADDER_RATE)
    )
    flush_logs(run.ch, log="query_log")
    reads = op_reads(run.ch, ds.SEARCH, since, got.ended, len(bodies))
    filters = {}
    for i, (method, name) in enumerate(keys):
        part = got.part(i * len(probes), (i + 1) * len(probes))
        recall = recall_of([h or {} for h in part.hits], exact[(method, name)])
        filters[f"{method} {name}"] = {**recall.figures(), "p95_ms": part.p95_ms}
    each = len(FILTERS) * len(probes)
    off = [
        said
        for j, method in enumerate(scopes)
        if (
            said := off_method_says(
                got.part(j * each, (j + 1) * each).off_method(method, (FILTERED,)), method
            )
        )
    ]
    return {
        "filters": filters,
        "cpu_ms": reads["clickhouse_cpu_ms_per_call"],
        "failed": got.failed,
        "over_ceiling": limits_over(graph_limits(run, since, got.ended), ceiling),
        "mix": mix,
        "off_method": "; ".join(off),
    }


def metadata_filter(run: ClassRun, put: Put) -> None:
    """Filtered searches of the largest documents scope set to `hnsw` and of one set to
    `ivf` over `vector_filter_postfilter_min_share` x `vector_filter_fetch_multiplier`:
    the cell of least CPU whose every filter of both meets the mean recall and the
    filtered p95, with no graph statement over the candidate ceiling. The row names the
    filters it leaves out (`UNFILTERED`)."""

    def done(verdict: Verdict, reason: str, **figures: Any) -> None:
        put("documents", row(verdict, reason, partial=UNFILTERED, **figures))

    graph_ns = run.scope("documents", run.size.largest)
    set_method(run, graph_ns, HNSW)
    ceiling = int(run.setting(CANDIDATE_CEILING))
    names = ("vector_filter_postfilter_min_share", "vector_filter_fetch_multiplier")
    cells: list[Row] = []
    with Sweep(run, (*names, CLUSTER_ROWS)) as sweep:
        scopes = {HNSW: graph_ns, IVF: ivf_scope(run, sweep, run.size.largest)[0]}
        probes = run.probes()[:FILTER_QUERIES]
        exact = {
            (method, name): exact_hits(run, namespace, probes, **f)
            for method, namespace in scopes.items()
            for name, f in FILTERS.items()
        }
        for share in POSTFILTER_SHARES:
            sweep.set(names[0], share)
            for fetch in FILTER_FETCH:
                sweep.set(names[1], fetch)
                cell = filter_cell(run, scopes, exact, ceiling)
                cells.append({"postfilter_min_share": share, "fetch_multiplier": fetch, **cell})
                # The leg is no evidence from here on: the cells left would spend for nothing.
                if why := mix_withholds(cell["mix"]) or cell["off_method"]:
                    why = f"at share {share} and multiplier {fetch}, {why}"
                    done("withheld", why, cells=cells)
                    return
    over = sorted({n for c in cells for n in c["over_ceiling"]})
    if over:
        done(
            "fail",
            f"graph statements asked for {over} rows, over the ceiling {ceiling}",
            cells=cells,
        )
        return
    chosen = choose_filter_cell(cells)
    if chosen is None:
        done("fail", "no cell meets recall and the filtered p95 at every filter", cells=cells)
        return
    run.measured += [
        Measured(names[0], chosen["postfilter_min_share"], "metadata-filter"),
        Measured(names[1], chosen["fetch_multiplier"], "metadata-filter"),
    ]
    done(
        "pass",
        f"post-filter cut {chosen['postfilter_min_share']:g}, fetch multiplier "
        f"{chosen['fetch_multiplier']:g}",
        chosen=chosen,
        cells=cells,
    )


def concurrent_reads(
    run: ClassRun, since: float, until: float, comment: str = ""
) -> dict[str, int]:
    """How many scan statements in the window carried each value of
    `merge_tree_min_rows_for_concurrent_read` ('' for none): those `knowledge.search`
    sent to the documents' copy, or those of `comment`."""
    flush_logs(run.ch, log="query_log")
    which = (
        "log_comment = {c:String}"
        if comment
        else "startsWith(log_comment, {op:String}) AND position(query, {copy:String}) > 0 "
        "AND position(query, 'cosineDistance') > 0"
    )
    rows = run.ch.query(
        "SELECT Settings[{s:String}] AS v, count() FROM system.query_log "
        f"WHERE type = 'QueryFinish' AND {which} "
        "AND event_time_microseconds BETWEEN fromUnixTimestamp64Micro({a:Int64}) "
        "AND fromUnixTimestamp64Micro({b:Int64}) GROUP BY v",
        parameters={
            "s": CONCURRENT_STATEMENT,
            "op": ds.SEARCH,
            "copy": CLASS_TABLES["documents"][0].copy,
            "c": comment,
            "a": int(since * 1e6),
            "b": int(until * 1e6),
        },
    ).result_rows
    return {str(v): int(n) for v, n in rows}


def documents_arm(run: ClassRun, namespace: str, clients: int) -> Row:
    """The scope's searches through `knowledge.search` by `clients` callers: their p95,
    the setting's values their scan statements carried, and why they are no evidence (a
    failed search, or one an index ranked)."""
    bodies = [search_body(namespace, q.text) for q in run.probes()[:CONCURRENCY_SEARCHES]]
    got = searches(run, bodies, clients=clients)
    indexed = {METHOD_WORDS[m]: k for m in METHOD_WORDS if (k := got.ranked_by(m))}
    no_evidence = (
        f"searches failed: {got.failed}"
        if got.failed
        else f"an index ranked searches: {indexed}"
        if indexed
        else ""
    )
    return {
        "p95_ms": got.p95_ms,
        "failed": got.failed,
        "sent": concurrent_reads(run, got.started, got.ended),
        "no_evidence": no_evidence,
    }


def scoped_arm(run: ClassRun, cls: VectorClass, namespace: str, value: int, clients: int) -> Row:
    """The class's codes-first scan of the scope by `clients` callers, each statement
    carrying the setting's value as the server's scans send it (none at 0,
    `vector_search_settings`): the p95 the query log holds, the values it recorded, and
    the failed statements."""
    comment = f"bench.class.concurrency.{namespace}.{value}.{clients}"
    sql = base_sql(run, cls, codes=True, comment=comment, concurrent=value)
    params = scan_params(run, cls, namespace)
    pool = run.pool()

    def one(q: cf.Query) -> int:
        try:
            pool.query(sql, parameters=params(q))
        except Exception:  # noqa: BLE001 — a failed statement is counted, never stops the arm
            return 1
        return 0

    since = time.time()
    with ThreadPoolExecutor(max_workers=clients) as callers:
        failed = sum(callers.map(one, run.probes()[:CONCURRENCY_SEARCHES]))
    until = time.time()
    stats = statement_stats(run.ch, [comment], since).get(comment, {})
    return {
        "p95_ms": stats.get("p95_ms", 0.0),
        "failed": failed,
        "sent": concurrent_reads(run, since, until, comment),
        "no_evidence": f"statements failed: {failed}" if failed else "",
    }


def concurrency_row(
    value_arms: Mapping[int, Mapping[int, Row]], in_flight: int, default: int
) -> Row:
    """One scope's row from its arms (setting value -> callers -> figures): failed when a
    scan statement did not carry the setting's value (none at 0, which sends nothing),
    withheld when a search failed or an index ranked one, else which value's p95 is lower
    at the mix's calls in flight."""
    arms = {str(v): {str(c): f for c, f in by.items()} for v, by in value_arms.items()}
    for value, by in value_arms.items():
        want = str(value) if value else ""
        for clients, got in by.items():
            if not got["sent"]:
                return row(
                    "fail",
                    f"at {value} and {clients} callers no scan statement was logged",
                    arms=arms,
                )
            if wrong := sorted(v for v in got["sent"] if v != want):
                return row(
                    "fail",
                    f"at {value} scan statements sent {CONCURRENT_STATEMENT} = "
                    f"{', '.join(w or 'none' for w in wrong)}",
                    arms=arms,
                )
            if why := got["no_evidence"]:
                return row("withheld", f"at {value} and {clients} callers, {why}", arms=arms)
    kept, zero = (value_arms[v][in_flight]["p95_ms"] for v in (default, 0))
    if kept < zero:
        faster = "the default is faster"
    elif zero < kept:
        faster = "0 is faster"
    else:
        faster = "they tie, and the default is kept only where it is faster"
    said = (
        f"at {in_flight} callers the default's p95 is {kept:,.0f} ms and 0's {zero:,.0f} ms: "
        f"{faster}"
    )
    return row("pass", said, zero_no_slower=zero <= kept, arms=arms)


async def _idle() -> None:
    """A leg's stream that sends nothing: the mix runs alone."""


def concurrency(run: ClassRun, put: Put) -> None:
    """The scans of scopes of `CONCURRENCY_ROWS` rows of documents (through
    `knowledge.search`) and of each scoped class (its codes-first statement) by 1, 4 and
    16 callers and by as many as the load mix keeps in flight (its median, read from a
    mix run first), with `vector_scan_concurrent_read_min_rows` at its default and at 0,
    set through the settings op. Every scan statement must carry the setting's value.
    0 is stored when its p95 at the mix's calls in flight is no higher at every scope:
    the default is kept only where it is faster."""
    from server.settings import Settings

    mix, _ = under_mix(run, CONCURRENCY_MIX_S, _idle)
    if why := mix_withholds(mix):
        raise Withheld(why)
    in_flight = max(1, int(mix.get("in_flight") or 1))
    clients = sorted({*CONCURRENCY_CLIENTS, in_flight})
    default = int(Settings.model_fields[CONCURRENT_SETTING].default)
    scopes = {
        (cls, n): run.scope(cls, n) for cls in ("documents", *SCOPED) for n in CONCURRENCY_ROWS
    }
    for n in CONCURRENCY_ROWS:
        set_method(run, scopes["documents", n], SCAN)
    arms: dict[tuple[VectorClass, int], dict[int, dict[int, Row]]] = {k: {} for k in scopes}
    with Sweep(run, [CONCURRENT_SETTING]) as sweep:
        for value in (default, 0):
            sweep.set(CONCURRENT_SETTING, value)
            for (cls, n), namespace in scopes.items():
                for c in clients:
                    got = (
                        documents_arm(run, namespace, c)
                        if cls == "documents"
                        else scoped_arm(run, cls, namespace, value, c)
                    )
                    arms[cls, n].setdefault(value, {})[c] = got
                    run.charge()
    rows = {k: concurrency_row(arms[k], in_flight, default) for k in scopes}
    for (cls, n), got_row in rows.items():
        put(f"{cls}.{n}", {**got_row, "in_flight": in_flight})
    if any(r["verdict"] != "pass" for r in rows.values()):
        return
    if all(r["zero_no_slower"] for r in rows.values()):
        run.measured.append(Measured(CONCURRENT_SETTING, 0, "concurrency"))
        run.chosen[CONCURRENT_SETTING] = 0
        put("setting", row("pass", "0 is no slower at every scope: stored", value=0))
        return
    put(
        "setting", row("pass", f"the default ({default}) is faster at a scope: kept", value=default)
    )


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
    against its candidates. Their keys are outside the loader's, so the scope still
    counts as loaded on the next run (`ScopeLoader.own`)."""
    probes = run.probes()
    failed: Counter[str] = Counter()
    async with run.async_http() as http:

        async def one(i: int) -> None:
            body = {
                "org": ds.ORG,
                "namespace": namespace,
                "agent": AGENT,
                "memory_key": f"{CONFLICT_KEY}{time.time_ns()}-{i}",
                "memory_type": "semantic",
                "value": probes[i % len(probes)].text,
            }
            try:
                r = await http.post("/v1/memory.set", json=body)
            except httpx.HTTPError as e:
                failed[type(e).__name__] += 1
                return
            if r.status_code != 200:
                failed[str(r.status_code)] += 1

        t0 = time.time()
        await open_loop_at(
            schedule([(n / CONFLICT_RATE, CONFLICT_RATE)]),
            MAX_IN_FLIGHT,
            one,
            span_s=n / CONFLICT_RATE,
        )
    return {"writes": n, "failed": dict(failed), "started": t0, "ended": time.time()}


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


def scoped_read(
    run: ClassRun, cls: VectorClass, namespace: str, serving: str, comment: str
) -> tuple[str, Callable[[cf.Query], dict[str, Any]], dict[str, Any]]:
    """The vector statement a search of the class's scope sends under the method it
    serves, its parameters for a probe and its settings: the codes-first scan at the
    class's multiplier, the exact scan, or the graph's candidate read (`graph_read`) at
    the graph settings. Withheld for clusters, whose read routes by centroids the run
    does not hold for a scoped class."""
    if serving in ("codes_first", "exact"):
        sql = base_sql(run, cls, codes=serving == "codes_first", comment=comment)
        return sql, scan_params(run, cls, namespace), {}
    if serving == HNSW:
        read = graph_read(run, cls, namespace)
        count = graph_count(run, cls, float(run.chosen_or_set(GRAPH_SETTINGS[1])))
        ef = int(run.chosen_or_set(GRAPH_SETTINGS[0]))
        settings = {
            **graph_read_settings(count, max(ef, count), GRAPH_READ_S),
            "log_comment": comment,
        }
        return read.candidates, lambda q: {**read.params, "q": q.vector, "c": count}, settings
    raise Withheld(f"{namespace} serves {serving}, whose read the scoped leg does not send")


def scoped_class(run: ClassRun, cls: VectorClass) -> Row:
    """The class's scope at ten times its largest expected one, set to the method the
    threshold report recommends for it (else as it is), beside the load mix: the vector
    statement of the method it serves against the class's p95 and CPU bars, and for
    memory the write's statements against the conflict bar."""
    target = SCOPED[cls]
    namespace = run.scope(cls, SCOPED_TIMES * target.largest)
    entry = report_entry(run, cls, namespace) or {}
    recommended = entry.get("recommended") or []
    if recommended:
        status = set_method(run, namespace, recommended[0], cls)
        method = f"the report recommends {recommended[0]}: set"
    else:
        status = method_status(run, namespace, cls)
        idle = worker_idle(run, THRESHOLD_WATCH)
        method = f"no threshold report: {idle}" if idle else "the report recommends nothing"
    serving = str(status.get("serving"))
    comment = f"bench.class.scoped.{cls}"
    sql, params, settings = scoped_read(run, cls, namespace, serving, comment)
    n = int(run.scoped_s * SCOPED_RATE)
    writes = int(run.scoped_s * CONFLICT_RATE) if cls == "memory" else 0

    async def stream() -> tuple[dict[str, Any], dict[str, Any] | None]:
        reads = statement_stream(run, sql, params, n, SCOPED_RATE, settings)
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
        "serving": serving,
        "evaluated": {k: entry.get(k) for k in ("evaluated_method", "evaluated_at")},
        "p95_ms": stats.get("p95_ms"),
        "cpu_ms_median": stats.get("cpu_ms_median"),
    }
    if wrote is not None:
        conflict = conflict_row(run, wrote)
        figures["conflict"] = conflict
        judged.append(("conflict", conflict["verdict"], conflict["reason"]))
    failed = f"{read['failed']} statements failed" if read["failed"] else ""
    if why := mix_withholds(mix) or read["shortfall"] or failed:
        return row("withheld", why, **figures)
    verdict = worst(v for _n, v, _r in judged)
    return row(
        verdict, "; ".join(f"{name}: {r}" for name, v, r in judged if v == verdict), **figures
    )


def scoped(run: ClassRun, put: Put) -> None:
    each_class(run, put, tuple(SCOPED), scoped_class)


def read_centroids(run: ClassRun, namespace: str, status: Mapping[str, Any]) -> ivf_index.Centroids:
    """The serving generation of the documents scope's clusters, as a search routes by
    it: its centroids, their rows and the fresh tier's."""
    generation = int(status["generation"])
    rows = run.ch.query(
        f"SELECT cid, rows, centroid FROM {vector_centroids.TABLE} WHERE org = {{org:String}} "
        "AND namespace = {ns:String} AND vector_class = 'documents' AND scope = '' "
        "AND embedding_model = {em:String} AND generation = {g:UInt32} ORDER BY cid",
        parameters={"org": ds.ORG, "ns": namespace, "em": run.corpus.model, "g": generation},
    ).result_rows
    if not rows:
        raise NotBuilt(f"{vector_centroids.TABLE} holds no generation {generation} of {namespace}")
    import numpy

    held = vector_centroids.Generation(
        ids=numpy.asarray([r[0] for r in rows], dtype=numpy.uint32),
        matrix=numpy.asarray([r[2] for r in rows], dtype=numpy.float32),
        rows={int(r[0]): int(r[1]) for r in rows},
    )
    ivf_status = status.get("ivf") or {}
    detail = {"fresh_rows": status.get("fresh_rows") or 0, **ivf_status}
    return vector_centroids.centroids_of(held, generation, detail)


def scratch_ddl(run: ClassRun, source: str, name: str, order_by: str = "") -> str:
    """The DDL of the table `source` (`db.table`) for the scratch table
    `BENCH_DB.<name>`: unreplicated, so it takes no replication path of its own, and
    sorted by `order_by` where given."""
    ddl = str(run.ch.query(f"SHOW CREATE TABLE {source}").result_rows[0][0])
    ddl = re.sub(rf"^CREATE TABLE {re.escape(source)}\b", f"CREATE TABLE {BENCH_DB}.{name}", ddl)
    ddl = re.sub(r"\bReplicated(\w*MergeTree)\([^)]*\)", r"\1", ddl)
    if order_by:
        ddl = re.sub(r"^ORDER BY .*$", f"ORDER BY {order_by}", ddl, flags=re.MULTILINE)
        ddl = re.sub(r"^PRIMARY KEY .*\n?", "", ddl, flags=re.MULTILINE)
    return ddl


def cid_first_copy(run: ClassRun, namespace: str) -> str:
    """A scratch copy of the documents scope's coded copy rows sorted by cluster id, with
    no tenant prefix before it."""
    copy = CLASS_TABLES["documents"][0].copy
    ddl = scratch_ddl(run, copy, "ivf_cid_first", "(cid, source_uri, chunk_idx, doc_version)")
    table = run.scratch.create("ivf_cid_first", ddl, {CODEC_SETTING: 1})
    try:
        run.ch.command(
            f"INSERT INTO {table} SELECT * FROM {copy} WHERE org = {{org:String}} "
            "AND namespace = {ns:String} AND embedding_model = {em:String}",
            parameters={"org": ds.ORG, "ns": namespace, "em": run.corpus.model},
            settings={CODEC_SETTING: 1, "max_insert_threads": 2},
        )
    except BaseException:
        run.scratch.drop(table)
        raise
    return table


def comparison_arm(
    run: ClassRun,
    sql: str,
    params: Sequence[dict[str, Any]],
    exact: Sequence[Mapping[str, float]],
    comment: str,
) -> Row:
    """One arm of the comparison: `sql` (tagged `comment`) once per probe, with the
    probe's `params`: its recall of the probes' exact neighbours, p95, median CPU, rows
    and bytes read, and its saturated throughput (`saturated_qps`, sent through
    `query_callers`)."""
    since = time.time()
    found = [ranked_rows(run.ch, sql, p) for p in params]
    stats = statement_stats(run.ch, [comment], since).get(comment, {})
    recall = recall_of(found, exact)
    turn = iter(range(1 << 62))
    with query_callers(run) as query:

        async def send() -> None:
            await query(sql, parameters=params[next(turn) % len(params)])

        saturated = asyncio.run(saturated_qps(send, SATURATION_RATES, SATURATION_S, MAX_IN_FLIGHT))
    run.charge()
    return {
        **recall.figures(),
        "misses": recall.misses(),
        "p95_ms": stats.get("p95_ms", 0.0),
        "cpu_ms": stats.get("cpu_ms_median", 0.0),
        "read_rows": stats.get("read_rows_median", 0),
        "read_bytes": stats.get("read_bytes_median", 0),
        "saturated_qps": saturated["qps"],
        "saturation": saturated["rates"],
    }


def ivf_vs_scan(run: ClassRun, put: Put) -> None:
    """At class `100m`: the largest documents scope read through its clusters at the
    chosen probes and codes multiplier, against the codes-first scan of the same rows at
    the chosen multiplier, each on the coded copy as served (the tenant prefix before
    the cluster id) and on a scratch copy sorted by cluster id alone. Each arm sends the
    statement a search sends (`vector_copy.candidates_sql`, at the server's settings),
    over the copy it reads. The clusters on the served copy are held to the warm vector
    statement's p95 and CPU bars and the recall rules; the other arms are reported."""
    if run.cls != "100m":
        put("comparison", row("withheld", "runs at class 100m only"))
        return
    with Sweep(run, [CLUSTER_ROWS]) as hold:
        namespace, status = ivf_scope(run, hold, run.size.largest)
    served = status.get("ivf") or {}
    probes_n = max(int(run.chosen_or_set(IVF_SETTINGS[0])), int(served.get("probes") or 0))
    codes = max(int(run.chosen_or_set(IVF_SETTINGS[1])), int(served.get("codes_multiplier") or 0))
    centroids = read_centroids(run, namespace, status)
    scan_rows = int(run.setting(THRESHOLD_SETTINGS["codes"].format("documents")))
    count = graph_count(run, "documents", float(run.chosen_or_set(GRAPH_SETTINGS[1])))
    probes = run.probes()
    params = scan_params(run, "documents", namespace)
    exact_sql = base_sql(run, "documents", codes=False, comment="bench.class.ivf_vs_scan.exact")
    exact = ground_truth([ranked_rows(run.ch, exact_sql, params(q)) for q in probes], namespace)
    routed = [ivf_index.probe_ids(q.vector, centroids, probes_n, scan_rows)[0] for q in probes]
    shortlist = shortlist_multiplier_at(count, codes, run.floor())
    table = cid_first_copy(run, namespace)
    try:
        for variant, source in (("prefix", vector_copy.COPY_TABLE), ("cid_first", table)):
            comment = f"bench.class.ivf_vs_scan.ivf.{variant}"
            settings = scan_settings(
                run.concurrent_rows(), codes=True, multiplier=shortlist, comment=comment
            )
            sql = copy_read(settings, source, clustered=True)
            clustered = [
                {**params(q), "c": count, "cids": cids}
                for q, cids in zip(probes, routed, strict=True)
            ]
            got = {
                "probes": probes_n,
                "codes_multiplier": codes,
                "clusters_read": statistics.fmean(len(c) for c in routed),
                **comparison_arm(run, sql, clustered, exact, comment),
            }
            put(f"ivf.{variant}", ivf_arm_row(variant, got))
            comment = f"bench.class.ivf_vs_scan.scan.{variant}"
            sql = base_sql(run, "documents", codes=True, comment=comment, table=source)
            got = {
                "multiplier": run.multiplier("documents"),
                **comparison_arm(run, sql, [params(q) for q in probes], exact, comment),
            }
            put(f"scan.{variant}", row("pass", "reported: no bar", **got))
    finally:
        run.scratch.drop(table)


def ivf_arm_row(variant: str, got: Row) -> Row:
    """A clusters arm's row: on the served copy (`prefix`) held to the warm vector
    statement's p95 and CPU bars and the recall rules, on the other copy reported."""
    if variant != "prefix":
        return row("pass", "reported: no bar", **got)
    misses = got["misses"] + [
        f"{what} {got[k]:,.1f} is over {bar:,.0f}"
        for what, k, bar in (
            ("p95 ms", "p95_ms", VECTOR_P95_MS),
            ("CPU ms", "cpu_ms", DOCUMENTS_CPU_S * 1000),
        )
        if got[k] > bar
    ]
    if misses:
        return row("fail", "; ".join(misses), **got)
    return row("pass", "within the vector statement's bars and the recall rules", **got)


def stored_bytes(run: ClassRun, put: Put) -> None:
    """The documents harness's `stored-bytes` leg on the load mix's store, as a row: a
    miss fails it, and a store with no copy row withholds it."""
    assert run.load is not None, "the run attaches the load mix for every leg of MIXED"
    got = ds.stored_bytes(run.load.docs, lambda _row: None)
    if "not_built" in got:
        raise NotBuilt(got["not_built"])
    misses = got.pop("misses")
    if misses:
        put("documents", row("fail", "; ".join(misses), **got))
        return
    put("documents", row("pass", "the vector bytes hold their bars", **got))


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
}
# The legs that run beside the load mix, which needs the load test's store and tokens.
MIXED: Final = frozenset({"thresholds", "metadata-filter", "concurrency", "scoped", "stored-bytes"})


def run_legs(run: ClassRun, legs: Sequence[str], admitted: bool) -> Verdict:
    """Each leg in order, each row kept as it is measured. A leg the server, the store or
    the corpus cannot serve (`WITHHOLDS`) is withheld naming why; a leg that fails on an
    error fails its row and the run goes on. At the spend cap the leg in progress and
    every later one are withheld."""
    verdicts: list[str] = []
    capped = False

    for leg in legs:

        def put(name: str, measured: Row, leg: str = leg) -> None:
            if not admitted:
                measured["reason"] = f"{measured['reason']}; {NOT_EVIDENCE}"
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
        except WITHHOLDS as e:
            put("leg", row("withheld", str(e)))
        except Exception as e:  # noqa: BLE001 — one leg's error fails its row, not the others
            put("leg", row("fail", f"{type(e).__name__}: {str(e)[:300]}"))
    return worst(verdicts)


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
    run.load = dsl.LoadRun(docs, headers, dsl.read_questions(None, docs.rng))
    held = int(run.ch.query(f"SELECT count() FROM {run.corpus.numbered}").result_rows[0][0])
    run.mirrored = dsl.mirror_reader(run.load, min(ds.TARGET_ROWS, held), corpus)


def reads_loaded_store(run: ClassRun) -> None:
    """Refuse a server that does not read the run's ClickHouse (`ds.serves_loaded_store`)
    by a probe of the smallest documents scope. Every leg moves the server's settings,
    `--apply-settings` stores there what was measured here, and the load mix's store is
    in the same ClickHouse."""
    try:
        namespace = run.scope("documents", LADDER[0])
    except cf.ScopeRefused as e:
        raise SetupRefused(f"no documents scope to check the server against: {e}") from e
    text = run.probes()[0].text
    ds.serves_loaded_store(run.base_url, run.admin, namespace=namespace, query=text)


def stage_corpus(ch: Any, corpus: cf.CorpusSpec, args: argparse.Namespace) -> None:
    if corpus.random:
        cf.stage(ch, corpus)
        return
    if args.corpus_dir is None:
        raise SetupRefused(f"corpus {corpus.name} needs --corpus-dir")
    cf.stage(ch, cf.check(corpus.name, args.corpus_dir), args.corpus_dir)


def run_verdict(run: ClassRun, verdicts: Iterable[str]) -> Verdict:
    """The worst of `verdicts`, or `fail` when a sweep left a setting moved, whatever the
    legs gave: a withheld run would hide that the deployment was left changed."""
    return "fail" if run.unrestored else worst(verdicts)


def run_class(args: argparse.Namespace) -> int:
    """The class run from its parsed arguments: the exit status."""
    corpus = corpus_for(args)
    refusal = admits(corpus, args.dim) if corpus else f"{args.corpus} is not a listed corpus"
    if refusal and (args.admission or args.apply_settings):
        print(f"{ADMISSION}: {refusal}", file=sys.stderr)
        return 3
    if corpus is None:
        raise SetupRefused(refusal)
    env = harness_env(args.env)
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
        out=out,
        result=header(args, corpus, refusal, server),
    )
    reads_loaded_store(run)
    run.read_settings()
    if MIXED & set(legs):
        attach_mix(run, tokens, run.shape)
    try:
        verdicts = [run_legs(run, legs, admitted=not refusal)]
        planned = plan(run.measured, {n: s["value"] for n, s in run.settings.items()})
        run.keep("plan", [asdict(m) for m in planned])
        if args.apply_settings:
            with run.http() as http:
                applied = apply(planned, http, run.unrestored)
            settings_file = args.settings_file or Path(f"{Path(out).with_suffix('')}-settings.yaml")
            applied += write_settings_file(planned, settings_file)
            run.keep("applied", applied)
            verdicts += [a["verdict"] for a in applied]
        else:
            print(plan_table(planned), flush=True)
    finally:
        run.scratch.drop_all()
    verdict = run_verdict(run, verdicts)
    run.keep("verdict", verdict)
    print(f"class run {args.capacity_class}: {verdict}; wrote {out}")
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
        "--settings-file",
        type=Path,
        help="a settings file of the run's own the measured restart settings are written to, "
        "to merge into the server's; a file the run did not write is left as it is; "
        "default: <out>-settings.yaml",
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

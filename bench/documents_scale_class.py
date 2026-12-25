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
`--apply-settings`; without them the run goes on and every row says "not evidence". An
admission run also takes the reference shape, the load mix's `full` corpus
(`REFERENCE_SHAPE`): `--admission` with another `--shape` stops the run (exit 3). The
report's header records the class, the reference shape, the corpus, its width and rows,
the server's build and the spend: the provider cost of the bench org's calls since the
start, the compute at `--compute-usd-per-hour` over the run's hours, and the cap. Once
the spend reaches `--spend-cap-usd` the leg in progress stops, and its row and every
later one are withheld. With `--admission` the report also carries `admission`: each
target a capacity class publishes (`server/core/capacity_class.py`) with the figure of
the leg row that measured it (`SOURCES`) and whether it meets it, and the verdict of
each leg that runs at the class (`class_legs`). It is admissible only when every one of
those legs passed and every target was measured and met; the run then prints the
`capacity_class` value a platform admin sets, and otherwise the targets and legs that
keep it from admitting its class. The bench never sets it.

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
  time, the merge-rebuild CPU and the parts a scope's graph takes. Every other class's
  graph row is withheld: no op sets the method of a scope of those classes.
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
- `ivf-vs-scan`: at class `100m` only, the probe-list method against the codes scan; a
  `10m` run leaves it out, and refuses it when `--leg` names it.
- `stored-bytes`: the documents harness's leg of that name, when this checkout has it.

Settings. Each leg's measured values form a plan (`plan`): a live setting is written
through `POST /v1/admin/settings.set` with the value in force as `expected`, so a change
made during the run is never overwritten and every write shows in the settings history;
a restart setting is merged into `--settings-file`, the YAML settings file; a value rendered
into a table's DDL is reported only. Without `--apply-settings` the plan is printed and
nothing changes. A sweep restores each setting it moved in a `finally`.

Scratch tables live in the database `loom_bench`, dropped by their exact names on exit.
Scopes are namespaces of the bench org and stay for later runs.

Exit 0 when every row passes, 1 on a failed or unresolved row, 2 when the server, a
token or the store refuses the setup, 3 for a refused admission or a withheld run.

    PYTHONPATH=$PWD .venv/bin/python bench/documents_scale_class.py --capacity-class 10m \\
        --corpus <listed> --corpus-dir <dir> --dim <width> --spend-cap-usd 1500 \\
        --tokens tokens.json --admission
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import math
import os
import random
import re
import statistics
import sys
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Any, Final, Literal, get_args

import httpx

from bench import documents_scale as ds
from bench import documents_scale_corpus as cf
from bench import documents_scale_load as dsl
from bench._gate import Verdict, worst
from bench.scale_load import (
    BASE_TS,
    EMBED_MODEL,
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
from server.core import capacity_class
from server.core.schema import vector_index_ddl
from server.core.schema.vector_codec_ddl import CODEC_SETTING
from server.core.vectors.index import arena
from server.core.vectors.index.budget import CACHE_BYTES
from server.core.vectors.index.classes import VECTOR_CLASSES, VectorClass
from server.core.vectors.index.domain import neighbours_found
from server.core.vectors.search_settings import shortlist_multiplier

CAPACITY_CLASSES: Final[tuple[capacity_class.Admitted, ...]] = get_args(capacity_class.Admitted)


@dataclass(frozen=True)
class ClassSize:
    """A capacity class: the vectors it holds, its largest collection and namespaces."""

    vectors: int
    largest: int
    namespaces: int


def _size(bounds: capacity_class.ClassBounds) -> ClassSize:
    assert bounds.largest_collection is not None and bounds.namespaces is not None, bounds
    return ClassSize(bounds.vectors, bounds.largest_collection, bounds.namespaces)


CLASS_SIZES: Final[Mapping[capacity_class.Admitted, ClassSize]] = MappingProxyType(
    {cls: _size(capacity_class.BOUNDS[cls]) for cls in CAPACITY_CLASSES}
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
# The load mix's corpus an admission run measures beside: the reference shape.
REFERENCE_SHAPE: Final = "full"
IVF_PROBES_SETTING: Final = "vector_ivf_probes"


class SetupRefused(Exception):
    """The server, a token or the store refuses the run's setup (exit 2)."""


class SpendCapReached(Exception):
    """The spend reached the cap: no leg goes on."""


class NotBuilt(Exception):
    """The server under test lacks what a leg measures."""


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


def class_legs(cls: capacity_class.Admitted) -> tuple[str, ...]:
    """The legs that run at the class: the scan comparison runs at `100m` only."""
    return LEGS if cls == "100m" else tuple(leg for leg in LEGS if leg != "ivf-vs-scan")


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
    cls: capacity_class.Admitted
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
    statement in milliseconds, the p95 and the median CPU, and the most rows read. The
    log's sort key is bounded too, so the read skips the log's earlier parts."""
    flush_logs(ch, log="query_log")
    rows = ch.query(
        "SELECT log_comment, groupArray(query_duration_ms), "
        "groupArray(ProfileEvents['OSCPUVirtualTimeMicroseconds'] / 1000), max(read_rows) "
        "FROM system.query_log WHERE type = 'QueryFinish' AND log_comment IN {c:Array(String)} "
        "AND event_date >= toDate(fromUnixTimestamp64Micro({a:Int64})) "
        "AND event_time >= toDateTime(fromUnixTimestamp64Micro({a:Int64})) "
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
            "cpu_ms_p95": round(_pct(cpus, 0.95), 2),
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


def mix_plan(run: ClassRun, seconds: float) -> dsl.Plan:
    """The load mix at its design rates, one sustained segment of `seconds`."""
    parts = tuple(dsl.segments(seconds, [], 0.0, 3.0, 10.0))
    left = max(0.0, run.spend.cap_usd - run.spend.total_usd)
    return dsl.Plan(parts, dsl.MIX, 3.0, 100_000 / 3600, left, 512)


def under_mix[T](run: ClassRun, seconds: float, extra: Callable[[], Awaitable[T]]) -> tuple[Row, T]:
    """`extra` beside the load mix for `seconds`: the mix's verdict row and what `extra`
    returned. Without the mix (no load run) the row is withheld."""
    if run.load is None:
        got = asyncio.run(_alone(extra))
        return row("withheld", "the load mix did not run"), got
    report, got = asyncio.run(dsl.run_mix(run.load, mix_plan(run, seconds), run.mirrored, extra))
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


async def _searches(
    run: ClassRun, bodies: Sequence[dict[str, Any]], rate: float | None, clients: int
) -> Searched:
    hits: list[dict[str, float] | None] = [None] * len(bodies)
    lat: list[float | None] = [None] * len(bodies)
    failed: dict[str, int] = {}
    async with httpx.AsyncClient(base_url=run.base_url, timeout=600, headers=run.admin) as http:

        async def one(i: int) -> None:
            t = time.perf_counter()
            try:
                r = await http.post(f"/v1/{ds.SEARCH}", json=bodies[i])
            except httpx.HTTPError as e:
                failed[type(e).__name__] = failed.get(type(e).__name__, 0) + 1
                return
            if r.status_code != 200:
                failed[str(r.status_code)] = failed.get(str(r.status_code), 0) + 1
                return
            lat[i] = (time.perf_counter() - t) * 1000
            hits[i] = hits_of(r.json())

        t0 = time.time()
        if rate is None:
            queue = iter(range(len(bodies)))

            async def worker() -> None:
                for i in queue:
                    await one(i)

            await asyncio.gather(*(worker() for _ in range(clients)))
        else:
            await open_loop_at(
                schedule([(len(bodies) / rate, rate)]),
                MAX_IN_FLIGHT,
                one,
                span_s=len(bodies) / rate,
            )
        t1 = time.time()
    return Searched(hits, lat, failed, {}, t0, t1)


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


def set_method(run: ClassRun, namespace: str, method: str) -> dict[str, Any]:
    """Set the documents namespace's method after its dry run, and wait until it serves
    (at once for the scan); NotBuilt when the server refuses it."""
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
        if method == SCAN:
            return dict(r.json())
        waited = 0.0
        while True:
            status = http.post("/v1/knowledge.vector_search_status", json=scope).json()
            if status.get("serving") and status.get("state") == "ready":
                return dict(status)
            if waited >= run.index_wait_s or status.get("state") == "failed":
                raise NotBuilt(
                    f"{namespace}'s {method} did not serve within {waited:,.0f} s "
                    f"(state {status.get('state')}, reason {status.get('reason') or '-'})"
                )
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


def call_cpu_p95(ch: Any, op: str, since: float, until: float) -> float | None:
    """The p95 over the op's calls in the window of the ClickHouse CPU each call's
    statements used, in milliseconds: a call's statements share the request id that
    follows the op in their `log_comment`. None when the query log holds no statement of
    the op in the window, as on a replica that did not run the calls: no measurement.
    The window also bounds the log's sort key, the date and the second, so the read
    skips the log's other parts and granules."""
    ((calls, p95),) = ch.query(
        "SELECT count(), quantileExact(0.95)(cpu_ms) FROM ("
        "SELECT splitByChar(' ', log_comment)[2] AS call, "
        "sum(ProfileEvents['OSCPUVirtualTimeMicroseconds']) / 1000 AS cpu_ms "
        "FROM system.query_log WHERE type != 'QueryStart' AND startsWith(log_comment, {op:String}) "
        "AND event_date BETWEEN toDate(fromUnixTimestamp64Micro({a:Int64})) "
        "AND toDate(fromUnixTimestamp64Micro({b:Int64})) "
        "AND event_time BETWEEN toDateTime(fromUnixTimestamp64Micro({a:Int64})) "
        "AND toDateTime(fromUnixTimestamp64Micro({b:Int64})) "
        "AND event_time_microseconds BETWEEN fromUnixTimestamp64Micro({a:Int64}) "
        "AND fromUnixTimestamp64Micro({b:Int64}) GROUP BY call)",
        parameters={"op": op + " ", "a": int(since * 1e6), "b": int(until * 1e6)},
    ).result_rows
    return round(float(p95), 2) if calls else None


def graph_cell(run: ClassRun, bodies: list[dict[str, Any]], exact: list[dict[str, float]]) -> Row:
    got = searches(run, bodies)
    recall = found_recall(got, exact)
    return {
        **recall.figures(),
        "p95_ms": got.p95_ms,
        "cpu_ms": got.reads["clickhouse_cpu_ms_per_call"],
        "cpu_ms_p95": call_cpu_p95(run.ch, ds.SEARCH, got.started, got.ended),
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
    name = "knowledge_vector_index_min_chunks"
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
    """The writes against the conflict bar at the p95 over them of the CPU a write's
    statements used, the figure `memory_conflict_cpu_s` reads; the mean is reported.
    Withheld, with no p95, when the query log holds none of the writes' statements."""
    since, until = writes["started"], writes["ended"]
    reads = op_reads(run.ch, "memory.set", since, until, writes["writes"])
    cpu_ms = call_cpu_p95(run.ch, "memory.set", since, until)
    figures = {
        "cpu_s_per_write": round(reads["clickhouse_cpu_ms_per_call"] / 1000, 3),
        "cpu_s_p95_per_write": None if cpu_ms is None else round(cpu_ms / 1000, 3),
        "failed": writes["failed"],
        "reads": reads,
    }
    if writes["failed"]:
        return row("fail", f"writes failed: {writes['failed']}", **figures)
    if cpu_ms is None:
        return row("withheld", "the query log holds no statement of the writes", **figures)
    cpu_s = cpu_ms / 1000
    if cpu_s <= CONFLICT_CPU_S:
        return row("pass", f"a write's statements take {cpu_s:.3f} CPU-s at p95", **figures)
    return row(
        "unresolved",
        f"a write's statements together take {cpu_s:.3f} CPU-s at p95, over {CONFLICT_CPU_S}: "
        "the conflict read alone is not separated",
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
        "cpu_ms_p95": stats.get("cpu_ms_p95"),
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
        ),
    )


def stored_bytes(run: ClassRun, put: Put) -> None:
    leg = ds.SPECIAL.get("stored-bytes")
    if leg is None:
        raise NotBuilt("this checkout has no stored-bytes leg")
    if run.load is None:
        raise NotBuilt("the leg runs on the load run's documents")
    put("documents", leg(run.load.docs, lambda _row: None))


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
MIXED: Final = frozenset({"thresholds", "metadata-filter", "scoped", "stored-bytes"})


def run_legs(run: ClassRun, legs: Sequence[str], admitted: bool) -> Verdict:
    """Each leg in order, each row kept as it is measured. A leg the server lacks is
    withheld naming what is missing; a leg that fails on an error fails its row and the
    run goes on. At the spend cap the leg in progress and every later one are
    withheld."""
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
        except NotBuilt as e:
            put("leg", row("withheld", f"not built: {e}"))
        except Exception as e:  # noqa: BLE001 — one leg's error fails its row, not the others
            put("leg", row("fail", f"{type(e).__name__}: {str(e)[:300]}"))
    return worst(verdicts)


# --- the admission block ------------------------------------------------------------------

Legs = Mapping[str, Mapping[str, Row]]


def _figure(*path: str, scale: float = 1.0) -> Callable[[Legs], float | None]:
    """The figure at `path` under the report's legs, times `scale`; None where no leg
    measured it."""

    def read(legs: Legs) -> float | None:
        value: Any = legs
        for key in path:
            value = value.get(key) if isinstance(value, Mapping) else None
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        return float(value) * scale

    return read


def _most(*reads: Callable[[Legs], float | None]) -> Callable[[Legs], float | None]:
    """The largest of several figures, each a bound's measurement; None unless every one
    was measured."""

    def read(legs: Legs) -> float | None:
        values = [r(legs) for r in reads]
        return None if any(v is None for v in values) else max(v for v in values if v is not None)

    return read


def _unmeasured(_legs: Legs) -> float | None:
    return None


_OTHER: Final[tuple[VectorClass, ...]] = ("entities", "tracker", "other")
# Per published target, the figure of the leg row that measured it in this run. A target
# no leg of this harness measures reads None, so the run does not admit its class.
SOURCES: Final[Mapping[str, Callable[[Legs], float | None]]] = MappingProxyType(
    {
        "knowledge_p95_ms": _unmeasured,
        "knowledge_p99_ms": _unmeasured,
        "unfiltered_p95_ms": _unmeasured,
        "permission_filtered_p95_ms": _unmeasured,
        "metadata_filtered_p95_ms": _most(
            *(
                _figure("metadata-filter", "documents", "chosen", "filters", f, "p95_ms")
                for f in FILTERS
            )
        ),
        "recall_at_10": _figure("graph", "documents", "chosen", "recall_mean"),
        "link_depth1_ms": _unmeasured,
        "link_3hop_ms": _unmeasured,
        "sync_docs_per_hour": _unmeasured,
        "backfill_days": _unmeasured,
        "vector_warm_p95_ms": _figure("graph", "documents", "chosen", "p95_ms"),
        "vector_warm_cpu_s": _figure("graph", "documents", "chosen", "cpu_ms_p95", scale=0.001),
        "vector_cold_p95_ms": _unmeasured,
        "lexical_p95_ms": _unmeasured,
        "lexical_cpu_s": _unmeasured,
        "literal_p95_ms": _unmeasured,
        "memory_vector_p95_ms": _figure("scoped", "memory", "p95_ms"),
        "memory_search_p95_ms": _unmeasured,
        "memory_cpu_s": _figure("scoped", "memory", "cpu_ms_p95", scale=0.001),
        "memory_conflict_cpu_s": _figure("scoped", "memory", "conflict", "cpu_s_p95_per_write"),
        "code_vector_p95_ms": _figure("scoped", "code", "p95_ms"),
        "code_search_p95_ms": _unmeasured,
        "code_cpu_s": _figure("scoped", "code", "cpu_ms_p95", scale=0.001),
        "conversations_vector_p95_ms": _figure("scoped", "conversations", "p95_ms"),
        "conversations_p95_ms": _unmeasured,
        "conversations_cpu_s": _figure("scoped", "conversations", "cpu_ms_p95", scale=0.001),
        "other_vector_p95_ms": _most(*(_figure("scoped", c, "p95_ms") for c in _OTHER)),
        "other_p95_ms": _unmeasured,
        "other_cpu_s": _most(*(_figure("scoped", c, "cpu_ms_p95", scale=0.001) for c in _OTHER)),
    }
)


def leg_verdicts(result: Mapping[str, Any]) -> dict[str, Verdict]:
    """The verdict of each leg that runs at the run's class (`class_legs`), the worst of
    its rows; `withheld` for a leg the run did not reach."""
    legs = result.get("legs") or {}
    return {
        leg: worst(r["verdict"] for r in legs[leg].values()) if legs.get(leg) else "withheld"
        for leg in class_legs(result["class"])
    }


def admission(result: Mapping[str, Any]) -> dict[str, Any]:
    """The report's admission block: per published target its measured value and whether
    it meets it, and the verdict of each leg that runs at the class. Admissible only when
    every one of those legs passed and every target was measured and met."""
    legs = result.get("legs") or {}
    targets = []
    for slo in capacity_class.SLOS:
        measured = SOURCES[slo.key](legs)
        met = measured is not None and (
            measured <= slo.target if slo.at_most else measured >= slo.target
        )
        targets.append(
            {
                "key": slo.key,
                "target": slo.target,
                "unit": slo.unit,
                "measured": measured,
                "met": met,
            }
        )
    verdicts = leg_verdicts(result)
    return {
        "class": result["class"],
        "shape": result["shape"],
        "admissible": all(v == "pass" for v in verdicts.values())
        and all(t["met"] for t in targets),
        "targets": targets,
        "legs": verdicts,
    }


def admission_line(block: Mapping[str, Any]) -> str:
    """What the run prints of its admission block: the value a platform admin sets, or the
    targets and legs that keep the class from being admitted."""
    if block["admissible"]:
        return f"admit: set capacity_class to {block['class']} through settings.set"
    missed = [t["key"] for t in block["targets"] if not t["met"]]
    failed = [f"{leg} ({v})" for leg, v in block["legs"].items() if v != "pass"]
    return (
        f"not admissible: targets not met or not measured: {', '.join(missed) or 'none'}; "
        f"legs not passed: {', '.join(failed) or 'none'}"
    )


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


def stage_corpus(ch: Any, corpus: cf.CorpusSpec, args: argparse.Namespace) -> None:
    if corpus.random:
        cf.stage(ch, corpus)
        return
    if args.corpus_dir is None:
        raise SetupRefused(f"corpus {corpus.name} needs --corpus-dir")
    cf.stage(ch, cf.check(corpus.name, args.corpus_dir), args.corpus_dir)


def run_class(args: argparse.Namespace) -> int:
    """The class run from its parsed arguments: the exit status."""
    at_class = class_legs(args.capacity_class)
    legs = list(dict.fromkeys(args.leg or at_class))
    if off := [leg for leg in legs if leg not in at_class]:
        raise SetupRefused(f"not run at class {args.capacity_class}: {', '.join(off)}")
    if args.admission and args.shape != REFERENCE_SHAPE:
        print(
            f"a class run for admission runs on the reference shape, --shape {REFERENCE_SHAPE}",
            file=sys.stderr,
        )
        return 3
    corpus = corpus_for(args)
    refusal = admits(corpus, args.dim) if corpus else f"{args.corpus} is not a listed corpus"
    if refusal and (args.admission or args.apply_settings):
        print(f"{ADMISSION}: {refusal}", file=sys.stderr)
        return 3
    if corpus is None:
        raise SetupRefused(refusal)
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
    run.read_settings()
    if MIXED & set(legs):
        attach_mix(run, tokens, run.shape)
    try:
        verdict = run_legs(run, legs, admitted=not refusal)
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
    if args.admission:
        block = admission(run.result)
        run.keep("admission", block)
        print(admission_line(block), flush=True)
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
        "--shape",
        choices=tuple(ds.SIZES),
        default=REFERENCE_SHAPE,
        help=f"the load mix's corpus shape; an admission run takes {REFERENCE_SHAPE}",
    )
    p.add_argument(
        "--admission",
        action="store_true",
        help="refuse a corpus that is no evidence (exit 3); write the admission block and "
        "print the capacity_class value to set, or why the run does not admit its class",
    )
    p.add_argument("--apply-settings", action="store_true", help="store the measured settings")
    p.add_argument(
        "--settings-file", type=Path, help="the YAML file restart settings are written to"
    )
    p.add_argument(
        "--compute-usd-per-hour", type=float, default=0.0, help="the deployment's compute cost"
    )
    p.add_argument(
        "--leg",
        action="append",
        choices=LEGS,
        help="a leg to run; default: every leg that runs at the class",
    )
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

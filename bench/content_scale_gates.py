"""The content scale ladder's rungs and gates (`bench/content_scale.py`). No I/O but reading
a file's JSON object (`read_object`), such as the model file (`Model.read`).

Four rungs measure the content shards' search path at growing sizes: L, 10^6 documents in
local containers, and H1, H2 and H3, 10^8, 10^9 and 10^10 documents on services of their
own. `RUNGS` gives each one's size, what the build must hold before it starts, and the
gates it runs; a gate that needs more than its rung (`Gate.needs`) is held back, and named,
until the build holds it. A capability is held when its module is importable; one no build
has yet names no module and is never held.

A gate's line (`LINES`) reads the figures a rung recorded, one section of the results a
gate, and gives its verdict: `pass`, `fail` with what follows the fail, or `recorded` for
a figure the rung measures and does not judge. A gate measured otherwise on a hosted rung
has its line there (`RUNG_LINES`), and a hosted rung's spend, summed over its runs, is
recorded beside its line. A figure a line needs and no section holds fails as not measured.
Rung L's corpus is the generator's, which is load, not evidence: a gate whose figures read a
recall, the rows scanned for one, scan work or term statistics is load there (`Gate.load`),
and those figures' checks are recorded, never judged, measured or not. Its checks that read
no neighbourhood (`Gate.judged`) judge as written, and a figure no section holds fails them
as not measured, as it fails the other gates. The load gates' figures are judged on the
hosted rungs, on real vectors, where a missing section fails: exhaustive at H1, latency at
H1 and H2, lexical and cost at H2. A gate that judges a recall at rung L, `transitions`,
reads a section measured on real vectors.
The lines that rest on figures measured or priced before this harness, the lexical leg's
cost fit, the statement counts per op, the vector leg's scoped p99, the scanned bytes a
chunk, the planning line, the cost model's other lines, the reference ingest rate, the
filtered rows the model predicts, rung L's draw count at the narrowest share and the hosted
rungs' other lines, come from a model file (`Model`), not from here.
"""

from __future__ import annotations

import importlib.util
import json
import math
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, NamedTuple

import numpy as np

from bench import content_scale_fit as fits
from bench.content_scale_fit import PlanningLine
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS, KnowledgeSettings

Verdict = Literal["pass", "fail", "recorded", "held"]
Results = Mapping[str, Any]

CLASSES = ("one", "five", "org")
CACHES = ("warm", "cold_data", "cold")


@dataclass(frozen=True)
class ClassTarget:
    """A search class's targets: warm p50 and p99, and the cold p99 with nothing cached;
    None for the whole org, whose cold answer is complete or marked incomplete."""

    warm_p50_ms: float
    warm_p99_ms: float
    cold_p99_ms: float | None


TARGETS = {
    "one": ClassTarget(200.0, 600.0, 1500.0),
    "five": ClassTarget(250.0, 700.0, 2000.0),
    "org": ClassTarget(300.0, 900.0, None),
}
RECALL = 0.95  # end-to-end recall@10 against exact hybrid search over what the caller reads
SHARES = (1.0, 0.3, 0.1, 0.01, 0.001)
NARROWEST = 0.001
# The remedies for a recall miss at a share, in the order they are tried; the probes only
# where a slice of the search was read through its lists.
PROBES = "raise the share's probes in content_probe_table"
RESCORING = "raise the rescoring margin and limit"
NARROW_LAYOUT = "measure the narrow-reader layout"
# The layouts the end-to-end searches are repeated on.
LAYOUTS = (
    "parts of a 0.27 TB shard",
    "parts of a 2.7 TB shard",
    "granularity 8",
    "granularity 64",
    "heads at the old merge ceiling",
    "heads at the raised merge ceiling",
)
# Keyed reads a search: normally 200 vectors, 40 heads and 20 documents' segments; a
# refill round adds 40 heads, at most 3 rounds; an extra rescoring round adds 200 vectors.
KEYED_NORMAL = 260
KEYED_REFILL = 40
REFILL_ROUNDS = 3
KEYED_RESCORE = 200
KEYED_WORST = 2180
KEYED_CASES = ("normal", "refill", "worst")


class RoundBaseline(NamedTuple):
    """A keyed round's GETs and cold p99 on a local object store with S3-like latency
    injected, measured before this harness."""

    gets: int
    cold_p99_ms: float


# What each round's figures are recorded beside.
ROUND_BASELINES = {
    "vectors": RoundBaseline(gets=196, cold_p99_ms=825.0),
    "heads": RoundBaseline(gets=280, cold_p99_ms=446.0),
    "postings": RoundBaseline(gets=88, cold_p99_ms=354.0),
}
# What `system.disks` names a local object store, whose cold p99s `cold` does not judge.
LOCAL_STORE = "Local"
TRANSITIONS = (
    "a topic absent at training, then added",
    "a slice growing tenfold in a day",
    "new terminology",
    "half the namespace deleted",
    "an embedding model upgrade mid-flight",
    "a namespace in several languages",
    "a new org's first hour",
)
WRITE_P99_MS = 600.0
WRITE_STEPS = ("heads read", "keys and holds", "batch log", "rows", "heads", "lease re-check")
WRITE_KINDS = ("add", "upsert")  # a new document, and a new version of one written before
# The readers whose warm gets by address the get gate judges, against knowledge.get's p99
# for a content namespace (`shard_reads.GET_SHAPE`), read from the catalog when judged.
GET_SHARES = (1.0, 0.01)
GET_OP, GET_SHAPE = "knowledge.get", "content"
PARTS = 11  # a partition's parts at the compaction pass's bound
DRIFT_MAX = 0.01
EXHAUSTIVE_RECALL = 0.995
LEXICAL_JUDGED = (1.0, 0.3, 0.1, 0.03)
LEXICAL_RECORDED = (0.01, 0.001)
LEXICAL_CPU_BAND = 0.5
# The rule the lexical leg's pairs were adopted on, judged at H2: the fused result with
# pairs within this much nDCG@10 of the fused result with the exact lexical top in the leg's
# place, on the paired interval's lower bound.
LEXICAL_LABELLED_MARGIN = 0.01
# The share of a lexical arm's queries or questions that may fail: a search or exact
# statement that fails at its bound is a heavy one, so past it those measured are the easier
# ones, and the arm is not measured.
LEXICAL_FAILED_MAX = 0.05
# The labelled arms by the key the lexical section holds each under, what its checks' names
# add, and whether it measures the cap on pair reads binding: the first namespace searched
# alone, and the namespaces on its shard the labelled set is dealt over, where a question of
# two pairs or more with a word cut in each needs more pair reads than the cap.
LABELLED_ARMS = {"labelled": ("", False), "labelled_beside": (", the pair reads capped", True)}
LEXICAL_MISS = "widen the cut-off's margin and reprice the candidate statement"
# A miss of the labelled check changes the design: no setting is tuned from it.
LABELLED_MISS = "report the miss as a design amendment; tune no setting from it"
COST_CEILING = 300_000.0  # dollars a PB-month at the reference mix
COST_COMPONENTS = (
    "candidate-scan CPU",
    "object-storage requests",
    "bytes transferred",
    "warm-set cache",
    "idle elastic replicas",
    "replica starts and recovery",
    "ingestion and merges",
    "restricted readers' extra probing",
    "hedged statements",
    "extra rescoring rounds",
)
SCANNED_BYTES_BAND = 0.10
# Rung H2's cost leg (`content_scale_hosted.cost`) prices a PB-month at this mix of `MIXES`,
# for a reader of this share of each namespace read whole, as the cost model does.
COST_MIX = "E6"
COST_SHARE = 0.3
# The model's `cost_rates`, the rates and prices the cost leg prices what it measured at:
# searches and ingested chunks a PB-second at the reference mix, chunks a PB, the shares of
# chunks searched within the warm window and of searches into data no cache holds, vCPU
# provisioned a busy vCPU, warehouses a PB, the times a day replica starts and recoveries
# read a PB's whole warm set in again, and the published prices of a vCPU-hour, a GET, a GB
# transferred and a GB-month of cache.
COST_RATES = (
    "searches_a_pb_second",
    "ingest_chunks_a_pb_second",
    "chunks_a_pb",
    "active_share",
    "cold_share",
    "vcpu_a_busy_vcpu",
    "warehouses_a_pb",
    "warm_refills_a_day",
    "vcpu_hour_usd",
    "get_usd",
    "transfer_gb_usd",
    "cache_gb_month_usd",
)
ANSWER_WAYS = ("exhaustive path", "lists across 16 slices")
ANSWER_MARGIN = -3.0  # nDCG@10 points: the paired lower bound stays above it
ANSWER_QUERIES = 300
THREADS = (1, 2, 4)
# The hosted rungs' lines.
HOSTED_THREADS = (1, 2, 4, 8, 16, 32)
# The legs of each hosted rung this harness runs (`content_scale_hosted`).
LEGS = {
    "H1": (
        "growth",
        "filtered",
        "latency",
        "exhaustive",
        "visibility",
        "statements",
        "erasure",
    ),
    "H2": ("growth", "filtered", "org", "latency", "cost", "lexical"),
}
THREAD_EFFICIENCY = 0.5  # the model's speed-up a thread, which the measured one replaces
ROUND_SLACK = 2.0  # a keyed round's cold p99 on Cloud within this many times the rig's
# The share of a burst's answers its p99 leaves above it: a class whose answers lost a part,
# to its deadline or a failure, past this share has no p99 within its target.
BURST_TAIL = 0.01
HOSTED_ROUNDS = ("vectors", "heads", "postings, 1 term", "postings, 3 terms")
FULL_SHARD_ROWS = 10**9  # a full 2.7 TB shard's rows
# The largest slice the scanned rows' fit reaches: at H2, a full shard's.
SLICE_REACH = {"H1": 1e8, "H2": float(FULL_SHARD_ROWS)}
# The filtered rows: the shares judged, the draws a share needs for its mean's standard
# error to stay under 8% at the rig's worst spread (the narrowest from rung L's spread, in
# the model), a draw's readable share within 5% of f, the mean at most 25% over the
# model's. The groups' layouts: by index at a fixed count and in proportion, and by
# directory in proportion.
FILTERED_SHARES = (0.3, 0.1, 0.03, 0.01, 0.001)
FILTERED_DRAWS = {0.3: 4, 0.1: 4, 0.03: 12, 0.01: 29}
FILTERED_SHARE_BAND = 0.05
FILTERED_BAND = 0.25
GROUP_LAYOUTS = ("fixed", "proportional", "directory")
# A miss of the directory layout's, whose groups follow topic, changes the design: it is
# never answered by a probe count chosen from the result.
DIRECTORY_REMEDY = (
    "amend the design before the next hosted run; choose no probe count from this result"
)
# The keys of rung H1's answers section: two ways with a row a set, and the agents' tasks.
ANSWER_DISTRACTOR = "inside a distractor namespace at f=0.3"
ANSWER_SELF_HOSTED = "the self-hosted model"
ANSWER_AGENTS = "agents"
# How far the distractors reached each query of a distractor set, over its exact top 100 rows
# counted as distinct documents: the corpus documents in its top 10 and top 100, the
# query's relevant documents in each, and how many relevant documents it has.
REACH_COUNTS = ("corpus_top10", "corpus_top100", "relevant_top10", "relevant_top100", "relevant")
# What follows each outcome but a pass of the embedder's cost run
# (`bench/embedder_cost.py`).
EMBEDDER_REMEDIES = {
    "provider": "the default embedder stays the provider and the embedding line is repriced",
    "slow": "reprice the self-hosted line",
    "reprice": "reprice the self-hosted line",
    "harness": "run the cost run again from a faster core: a figure may be the harness's",
}
VECTOR_VISIBLE_S = 600.0
WRITER_STARTING_S = 5.0
FEED_DRAIN_S = 3600.0
MASKING_BAND = 0.5
MERGE_RATE_BAND = 0.5
MIGRATION_HOURS = 24.0
# The causes a hosted rung's load records a document it did not land whole under: the writer
# refused it, or dropped a vector of it. Of the documents it sent its writers, a load may
# record at most `UNLANDED_SHARE` (1,000 at 10^8); more is a writer defect, not noise.
UNLANDED = ("refused", "vectors_dropped")
UNLANDED_SHARE = 1e-5
# What the migration suite counts the cutover copied of its fixture, by step: the documents,
# their versions and the guarded tables' rows (step 2), the code rows (step 4), and the held
# versions' keys, the originals and the erasure waits (step 6).
MIGRATION_COPIED = (
    "documents",
    "versions",
    "carried",
    "codes",
    "held_keys",
    "originals",
    "hold_waits",
)
# Rung H2's lines. The mixes the load runs at the 3x peak: E6's, and whole-org searches at
# 30% of them; a mix's classes are set beside the contention model's two estimates.
MIXES = {
    "E6": {"one": 0.70, "five": 0.25, "org": 0.05},
    "whole org at 30%": {"one": 0.52, "five": 0.18, "org": 0.30},
}
VARIANTS = ("idle threads", "busy threads")
NEIGHBOUR_COUNTS = (1, 2, 4, 8)  # neighbour orgs whose whole-org load a victim org meets
ORG_SIZES_PB = (20.0, 50.0)  # the org sizes whose classes the model derives, recorded
RESTORE_SERVING_S = 4 * 3600.0
# The pooled shard the restore gate judges, restored as the runbook says: a full shard's
# rows in namespaces of 10^5 chunks, at the recount's default settings, on the runbook's
# writer replicas. Each namespace is one range, so its recount gains only from the restore's
# namespaces at once, which are at most the restoring process's Postgres pool.
POOLED_RUN = {
    "namespaces": 10**4,
    "range_postings": KnowledgeSettings.model_fields[
        "knowledge_content_recount_range_postings"
    ].default,
    "concurrency": KnowledgeSettings.model_fields[
        "knowledge_content_recount_now_concurrency"
    ].default,
}
# The most word postings a namespace may hold: its recount reads them in ranges of
# `range_postings` (`recount_steps`), so up to this many it is one range.
POOLED_NAMESPACE_POSTINGS = POOLED_RUN["range_postings"]
RECOVERY_VCPU = 64  # the runbook's writer replicas for a recount, 2 x 32 vCPU, in all
POOLED_RUNBOOK = (
    f"{FULL_SHARD_ROWS:,} chunks or more in {POOLED_RUN['namespaces']:,} namespaces of at "
    f"most {POOLED_NAMESPACE_POSTINGS:,} word postings, ranges of "
    f"{POOLED_RUN['range_postings']:,} postings, {POOLED_RUN['concurrency']} at once, a "
    f"Postgres pool of {POOLED_RUN['concurrency']} or more, on {RECOVERY_VCPU} vCPU or more"
)
POOLED_AGAIN = "the pooled shard restored again as the runbook says"
RESTORE_FITS = "content_shard_target_bytes falls until the restore fits"
RESTORE_LOST = "find why the restore lost an acknowledged write or brought an erased row back"
# What runs more of a restore's recount statements at once: the setting bounds them across
# the namespaces it brings back, whose other steps take the same slots, and the Postgres
# pool bounds the namespaces. Its default, since `_pooled_run` holds the run to it.
RECOUNT_LEVER = (
    "a higher default knowledge_content_recount_now_concurrency, with pg_pool_max_size at "
    "least as high, on the same vCPU"
)
# A pooled shard's steps besides its recount: the copy, then each namespace's own.
POOLED_STEPS = (
    "its copy, and each namespace's replay, holds, masking, bitmaps, settle, counts and term "
    "statistics"
)
REPLICA_SERVING_S = 600.0
RECOVERY_HOURS = 24.0
# Rung H3's lines: the longest a namespace's writes may wait across its move, the control
# cell's statements whose cost H3 records, an org deletion's times from its request, the
# content tables a namespace move copies, whose compressed bytes a row from the generator
# must reach the real corpus's at H1's checkpoints within `BYTES_BAND`, and the rig's checks
# the generator gate records, by the key each is under.
MOVE_PAUSE_S = 300.0
# The longest a split's moved buckets' writes may wait: its pause holds its range's
# `term_df` recount, and half a full shard, 3.7e10 word postings, takes about 39 minutes at
# 1.6e7 a second, at the recount's default concurrency on writer replicas of `RECOVERY_VCPU`
# vCPU in all. An erasure the pause meets runs again without counting its attempt
# (`MoveHoldsWriters`).
SPLIT_PAUSE_S = 3600.0
CONTROL_CELL = ("unwraps", "lease renewals", "batch statements")
ORG_DELETION_TIMES = (
    ("unreadable_s", "unreadable at the key commit"),
    ("dropped_s", "the shard step done"),
    ("objects_deleted_s", "every object deleted"),
)
BYTES_TABLES = ("heads", "segments", "postings", "chunk_terms", "vectors", "vector_codes")
# Two loads of rows of one layout, such as the int8 vectors either source writes, compress
# within a few parts in 10^5 of each other, so a generator as heavy as real rows passes at
# any draw; and 1% fewer bytes shortens a move's copy by about 1%.
BYTES_BAND = 0.01
RECORDED_RIG_CHECKS = (
    ("generator_check", (fits.CALIBRATED, *fits.GENERATOR_FIGURES)),
    ("filtered_check", fits.FILTERED_FIGURES),
)
GENERATOR_SLOPE = "the generator's slope against the self-hosted vectors'"
# A load gate's recorded checks' detail starts with it (`Gate.load`).
LOAD = "load: the generator is not evidence"
# The checks of rung L's load gates that read no neighbourhood, judged there.
INGESTING = "a writer ingests throughout"
LISTS_PROBED = "the one-namespace class probes its lists"
COLD_ORG = "cold org"  # the whole org's cold answers: complete or marked incomplete


def read_object(path: str) -> dict[str, Any]:
    """The JSON object a file holds. ValueError naming the file when it holds no JSON or
    JSON of another type, since a parse error's own message names no file; OSError, whose
    message names it, when it cannot be read."""
    try:
        found = json.loads(Path(path).read_text())
    except ValueError as e:
        raise ValueError(f"{path}: {e}") from e
    if not isinstance(found, dict):
        raise ValueError(f"{path}: not a JSON object")
    return found


@dataclass(frozen=True)
class Model:
    """The lines measured or priced before this harness, read from the model file: none has
    a default, so a gate whose line is missing fails rather than judge against a guess.
    `cost_lines` are the cost model's lines a PB-month beside the components the ladder
    measures (storage and the rest), in dollars, and `cost_rates` what rung H2's cost leg
    prices those components at; `ingest_docs_per_s` the reference mix's ingest rate at the
    rung's size, which the searches' writer must reach. The rest are the hosted rungs'
    lines."""

    planning: PlanningLine | None = None
    scoped_p99_ms: float | None = None  # the vector leg's scoped p99
    lexical_cpu_ms: tuple[float, float] | None = None  # a statement's ms, and ms a range
    lexical_rows: tuple[float, float] | None = None  # R_LEX, and a granule's rows
    statements: Mapping[str, int] = field(default_factory=dict)  # each op's most
    scanned_bytes_a_chunk: float | None = None
    cost_lines: Mapping[str, float] = field(default_factory=dict)
    cost_rates: Mapping[str, float] = field(default_factory=dict)  # `COST_RATES`
    ingest_docs_per_s: float | None = None
    # The filtered rows scanned for recall 0.95 the model predicts at each share, and the
    # draws rung L's spread gives at the narrowest.
    filtered_rows: Mapping[float, float] = field(default_factory=dict)
    narrowest_draws: int | None = None
    head_check_ms: float | None = None  # the page's head check at its keys
    gets_a_second: float | None = None  # a replica's sustained object-store GETs
    listing_rate: float | None = None  # permissions-only listings a second a source needs
    masking_cpu_s: float | None = None  # the hourly masking run's CPU a (shard, table)-hour
    daily_mask_cpu_s: float | None = None  # the daily posting step's CPU a shard-day
    part_versions: int | None = None  # new part versions a (shard, table)-hour
    merge_rates: Mapping[str, float] = field(default_factory=dict)  # rows a thread-second
    spend: Mapping[str, float] = field(default_factory=dict)  # each hosted rung's dollars
    # Rung H2's: the 3x peak's searches a second; each mix's classes (p50 and p99) under
    # each of the contention model's estimates, and the vCPU-seconds a second a serving
    # replica runs at; how many neighbours the first tenants' traffic shows; the largest
    # org every class must hold at, each class's p99 the model derives there and at each of
    # `ORG_SIZES_PB`, and the whole-org search's CPU a shard it derives them from.
    peak_rate: float | None = None
    contention: Mapping[str, Mapping[str, Mapping[str, tuple[float, float]]]] = field(
        default_factory=dict
    )
    replica_cpu: Mapping[str, float] = field(default_factory=dict)
    neighbours: int | None = None
    largest_org_pb: float | None = None
    org_classes: Mapping[float, Mapping[str, float]] = field(default_factory=dict)
    org_cpu_s_a_shard: float | None = None
    # Rung H3's: the CPU ms a statement of each of `CONTROL_CELL` the model estimates.
    control_cell_ms: Mapping[str, float] = field(default_factory=dict)

    @classmethod
    def read(cls, path: str | None) -> Model:
        """The model file's lines, none without one."""
        return cls.from_json(read_object(path) if path else {})

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> Model:
        p = d.get("planning")
        cpu, rows = d.get("lexical_cpu_ms"), d.get("lexical_rows")
        return cls(
            planning=PlanningLine(**p) if p else None,
            scoped_p99_ms=d.get("scoped_p99_ms"),
            lexical_cpu_ms=(float(cpu[0]), float(cpu[1])) if cpu else None,
            lexical_rows=(float(rows[0]), float(rows[1])) if rows else None,
            statements=dict(d.get("statements") or {}),
            scanned_bytes_a_chunk=d.get("scanned_bytes_a_chunk"),
            cost_lines={k: float(v) for k, v in (d.get("cost_lines") or {}).items()},
            cost_rates={k: float(v) for k, v in (d.get("cost_rates") or {}).items()},
            ingest_docs_per_s=d.get("ingest_docs_per_s"),
            filtered_rows={float(k): float(v) for k, v in (d.get("filtered_rows") or {}).items()},
            narrowest_draws=d.get("narrowest_draws"),
            head_check_ms=d.get("head_check_ms"),
            gets_a_second=d.get("gets_a_second"),
            listing_rate=d.get("listing_rate"),
            masking_cpu_s=d.get("masking_cpu_s"),
            daily_mask_cpu_s=d.get("daily_mask_cpu_s"),
            part_versions=d.get("part_versions"),
            merge_rates={k: float(v) for k, v in (d.get("merge_rates") or {}).items()},
            spend={k: float(v) for k, v in (d.get("spend") or {}).items()},
            peak_rate=d.get("peak_rate"),
            contention={
                mix: {
                    variant: {c: (float(x[0]), float(x[1])) for c, x in classes.items()}
                    for variant, classes in variants.items()
                }
                for mix, variants in (d.get("contention") or {}).items()
            },
            replica_cpu={k: float(v) for k, v in (d.get("replica_cpu") or {}).items()},
            neighbours=d.get("neighbours"),
            largest_org_pb=d.get("largest_org_pb"),
            org_classes={
                float(pb): {c: float(v) for c, v in classes.items()}
                for pb, classes in (d.get("org_classes") or {}).items()
            },
            org_cpu_s_a_shard=d.get("org_cpu_s_a_shard"),
            control_cell_ms={k: float(v) for k, v in (d.get("control_cell_ms") or {}).items()},
        )


@dataclass(frozen=True)
class Check:
    name: str
    verdict: Verdict
    detail: str = ""


def _check(name: str, ok: bool, detail: str = "") -> Check:
    return Check(name, "pass" if ok else "fail", detail)


def _missing(name: str) -> Check:
    return Check(name, "fail", "not measured")


@dataclass(frozen=True)
class GateResult:
    gate: str
    verdict: Verdict
    checks: tuple[Check, ...]
    then: str = ""  # what follows the fail


def outcome(gate: str, checks: Sequence[Check], then: Sequence[str] = ()) -> GateResult:
    """A fail if any check fails, a pass if any passed, else recorded; `then` only for a
    fail."""
    verdicts = {c.verdict for c in checks}
    verdict: Verdict = (
        "fail" if "fail" in verdicts or not checks else "pass" if "pass" in verdicts else "recorded"
    )
    return GateResult(
        gate, verdict, tuple(checks), "; ".join(dict.fromkeys(then)) if verdict == "fail" else ""
    )


# --- the end-to-end searches --------------------------------------------------------------
def next_remedy(share: float, tried: Collection[str], *, probed: bool = True) -> str:
    """The next remedy for a recall miss at `share`, after those `tried`: the probes where a
    slice was read through its lists (`probed`), then the rescoring margin and limit, then,
    at the narrowest share alone, the narrow-reader layout; past them, the model is
    repriced."""
    order = [*([PROBES] if probed else []), RESCORING]
    order += [NARROW_LAYOUT] if share == NARROWEST else []
    return next((r for r in order if r not in tried), "reprice the model from the measured rows")


def _rows(results: Results, cls: str, share: float, cache: str) -> list[Mapping[str, Any]]:
    return [
        r
        for r in results.get("searches") or []
        if r.get("class") == cls and r.get("share") == share and r.get("cache") == cache
    ]


def _probed(row: Mapping[str, Any]) -> bool:
    """Whether a search read any slice through its lists."""
    return "lists" in (row.get("paths") or {}).values()


def _label(name: str, rows: Sequence[Mapping[str, Any]], i: int) -> str:
    """A check's name for row `i` of several rows of one cell, each a layout or a run."""
    if len(rows) == 1:
        return name
    return f"{name} ({rows[i].get('layout') or f'row {i + 1}'})"


def end_to_end(results: Results, model: Model) -> GateResult:
    """Recall@10 of the whole pipeline against exact hybrid search at each class and share,
    each class's warm p50 and p99 against its targets, every row of a cell judged (one a
    layout or a run), and each search's reads warm, cold-data and fully cold, its times to
    first result and first page with the early page's recall, and how often late shards
    change the top 10, recorded. The one-namespace class's slice is read through its lists,
    the layouts are each searched, and a writer ingests throughout at the reference rate."""
    checks, then = [], []
    tried: Mapping[str, Sequence[str]] = results.get("tried") or {}
    for cls in CLASSES:
        target = TARGETS[cls]
        for share in SHARES:
            name = f"{cls} at f={share:g}"
            warm = _rows(results, cls, share, "warm")
            if not warm:
                checks.append(_missing(f"recall {name}"))
                continue
            for i, row in enumerate(warm):
                recall = float(row["recall"])
                checks.append(
                    _check(_label(f"recall {name}", warm, i), recall >= RECALL, f"{recall:.4f}")
                )
                if recall < RECALL:
                    remedy = next_remedy(
                        share, tried.get(f"{cls}@{share:g}", ()), probed=_probed(row)
                    )
                    then.append(f"{name}: {remedy}")
                ok = row["p50_ms"] <= target.warm_p50_ms and row["p99_ms"] <= target.warm_p99_ms
                checks.append(
                    _check(
                        _label(f"warm latency {name}", warm, i),
                        ok,
                        f"p50 {row['p50_ms']:.0f} / p99 {row['p99_ms']:.0f} ms against "
                        f"{target.warm_p50_ms:.0f} / {target.warm_p99_ms:.0f}",
                    )
                )
                if not ok:
                    then.append("reprice the search service's replicas from the measured CPU")
            checks.extend(_recorded_search(name, results, cls, share))
    checks.append(_lists_probed(results))
    checks.extend(_layouts(results))
    checks.append(_ingesting(results, model))
    return outcome("end_to_end", checks, then)


def _lists_probed(results: Results) -> Check:
    """The one-namespace class's searches read its slice through its lists, so the IVF
    path, its probes and their share factors are what the rows measure."""
    rows = [r for r in results.get("searches") or [] if r.get("class") == "one"]
    if not rows:
        return _missing(LISTS_PROBED)
    whole = sum(not _probed(r) for r in rows)
    return _check(LISTS_PROBED, not whole, f"{whole} of {len(rows)} rows read every code row")


def _ingesting(results: Results, model: Model) -> Check:
    """A writer ingested through every search at the reference rate or above."""
    rows = results.get("searches") or []
    found = results.get("ingest")
    if not rows or not found:
        return _missing(INGESTING)
    if model.ingest_docs_per_s is None:
        return Check(INGESTING, "fail", "the model gives no reference ingest rate")
    stopped = sum(not r.get("ingesting") for r in rows)
    rate = float(found["docs_per_s"])
    ok = not stopped and rate >= model.ingest_docs_per_s
    detail = f"{rate:.1f} documents a second against {model.ingest_docs_per_s:g}"
    if stopped:
        detail += f"; stopped before {stopped} of {len(rows)} rows ended ({found.get('error')})"
    return _check(INGESTING, ok, detail)


# Each search's reads, recorded per cache state.
_PER_SEARCH = ("read_bytes", "fetched_bytes", "cached_bytes", "cpu_s", "gets")
_STAGES = ("first_result_ms", "first_page_ms", "first_page_recall", "late_change_share")


def _recorded_search(name: str, results: Results, cls: str, share: float) -> list[Check]:
    out = []
    for cache in CACHES:
        rows = _rows(results, cls, share, cache)
        if not rows:
            out.append(_missing(f"{cache} reads {name}"))
        for i, r in enumerate(rows):
            label = _label(f"{cache} reads {name}", rows, i)
            if any(r.get(k) is None for k in _PER_SEARCH):
                out.append(_missing(label))
                continue
            detail = (
                f"{r['read_bytes']} bytes read, {r['fetched_bytes']} fetched, "
                f"{r['cached_bytes']} from the cache, {r['cpu_s']} CPU-s, {r['gets']} GETs"
            )
            out.append(Check(label, "recorded", detail))
    warm = _rows(results, cls, share, "warm")
    for i, r in enumerate(warm):
        label = _label(f"stages {name}", warm, i)
        if all(r.get(k) is not None for k in _STAGES):
            out.append(Check(label, "recorded", ", ".join(f"{k} {r[k]}" for k in _STAGES)))
        else:
            out.append(_missing(label))
    if not warm:
        out.append(_missing(f"stages {name}"))
    return out


def _layouts(results: Results) -> list[Check]:
    seen = {r.get("layout") for r in results.get("searches") or []}
    return [
        Check(f"layout: {layout}", "recorded") if layout in seen else _missing(f"layout: {layout}")
        for layout in LAYOUTS
    ]


def cold(results: Results, model: Model) -> GateResult:
    """Each class's p99 with nothing cached against its cold target; the whole org's cold
    answers are each complete or marked incomplete: none comes back short with no coverage
    note. The p99s are judged only where the shards' parts are on a remote object store
    (`object_stores`): a cold search reads a local one's files from the operating system's
    page cache, which no dropped cache empties, so there they are recorded and the gate
    fails as not measured. An S3-compatible store on the stack's own host serves from that
    page cache too, yet `system.disks` names it `S3`: its p99s are judged, and they mean a
    cold read only with S3-like latency injected in front of it."""
    stores = results.get("object_stores") or []
    remote = bool(stores) and LOCAL_STORE not in stores
    checks = []
    if not stores:
        checks.append(_missing("a remote object store"))
    elif not remote:
        checks.append(
            Check("a remote object store", "fail", "not measured: the parts are on a local one")
        )
    for cls in CLASSES:
        target = TARGETS[cls].cold_p99_ms
        name = COLD_ORG if target is None else f"cold {cls}"
        rows = [r for s in SHARES for r in _rows(results, cls, s, "cold")]
        if not rows:
            checks.append(_missing(name))
            continue
        if target is None:
            short = sum(int(r.get("unmarked_short", 1)) for r in rows)
            checks.append(_check(name, short == 0, f"{short} answers short with no coverage note"))
            continue
        p99 = max(float(r["p99_ms"]) for r in rows)
        detail = f"p99 {p99:.0f} ms against {target:.0f}"
        checks.append(
            _check(name, p99 <= target, detail) if remote else Check(name, "recorded", detail)
        )
    then = (
        "content_shard_target_bytes falls until one statement's cold p99 fits, "
        "or the cold targets are restated for approval"
        if remote
        else "run the rung on a remote object store behind a cache disk"
    )
    return outcome("cold", checks, [then])


def keyed_bound(refill_rounds: int, extra_rounds: int) -> int:
    """The keyed reads a search may take after its refill and extra rescoring rounds."""
    return KEYED_NORMAL + KEYED_REFILL * refill_rounds + KEYED_RESCORE * extra_rounds


def keyed_reads(results: Results, model: Model) -> GateResult:
    """Each search's keyed reads within their bound, the normal, refill and worst cases
    reported apart, and each round's GETs and cold and warm times recorded beside the
    rig's."""
    section = results.get("keyed_reads") or {}
    checks = []
    searches = section.get("searches") or []
    for case in KEYED_CASES:
        rows = [s for s in searches if s.get("case") == case]
        if not rows:
            checks.append(_missing(f"keyed reads, {case}"))
            continue
        worst = max(
            rows, key=lambda s: s["reads"] - keyed_bound(s["refill_rounds"], s["extra_rounds"])
        )
        bound = min(keyed_bound(worst["refill_rounds"], worst["extra_rounds"]), KEYED_WORST)
        ok = worst["reads"] <= bound and worst["refill_rounds"] <= REFILL_ROUNDS
        checks.append(
            _check(
                f"keyed reads, {case}",
                ok,
                f"{worst['reads']} reads after {worst['refill_rounds']} refill and "
                f"{worst['extra_rounds']} extra rescoring rounds, bound {bound}",
            )
        )
    for r in section.get("rounds") or []:
        base = ROUND_BASELINES.get(r["round"])
        beside = f" (rig: {base.gets} GETs, cold p99 {base.cold_p99_ms:.0f} ms)" if base else ""
        detail = (
            f"{r['gets']} GETs, cold {r['cold_p50_ms']:.0f} / {r['cold_p99_ms']:.0f} ms, "
            f"warm {r['warm_p50_ms']:.0f} / {r['warm_p99_ms']:.0f} ms{beside}"
        )
        checks.append(Check(f"round {r['round']}", "recorded", detail))
    return outcome(
        "keyed_reads", checks, ["the round past its bound is fixed, and the cost gate is repriced"]
    )


def transitions(results: Results, model: Model) -> GateResult:
    """Recall in each transition before retraining finishes: at the recall target before
    the recall check, or restored by it. The recall is judged against the target, so its
    section is measured on real vectors, not on rung L's corpus: the generator is load,
    not evidence."""
    found = results.get("transitions") or {}
    checks = []
    for name in TRANSITIONS:
        r = found.get(name)
        if r is None:
            checks.append(_missing(name))
            continue
        ok = r["before"] >= RECALL or r["after"] >= RECALL
        checks.append(
            _check(name, ok, f"before the check {r['before']:.4f}, after {r['after']:.4f}")
        )
    return outcome(
        "transitions", checks, ["the recall check's trigger and the model-upgrade path change"]
    )


def write_chain(results: Results, model: Model) -> GateResult:
    """The writers' whole chain, Postgres's read and the lease re-check included, within the
    write p99 over all writes and over each kind's, at least one of each timed, with the
    batch log before any shard insert; each step's p50 and p99 recorded beside it."""
    section = results.get("write_chain")
    if not section:
        return outcome("write_chain", [_missing("the write chain")])
    timed = {s["step"]: s for s in section.get("steps") or []}
    steps = list(timed)
    checks = [
        _check(f"step {s}", s in timed, _times(timed[s]) if s in timed else "not timed")
        for s in WRITE_STEPS
    ]
    if {"batch log", "rows", "heads"} <= set(steps):
        log = steps.index("batch log")
        checks.append(
            _check("the log first", log < steps.index("rows") and log < steps.index("heads"))
        )
    checks.append(_write_p99("chain p99", section))
    kinds = section.get("kinds") or {}
    for kind in WRITE_KINDS:
        found = kinds.get(kind)
        if found and found["count"]:
            checks.append(_write_p99(f"{kind} p99", found))
        else:
            checks.append(_check(f"{kind} p99", False, "none timed"))
    return outcome(
        "write_chain", checks, ["the log stays first and the step past its share is fixed"]
    )


def _write_p99(name: str, timed: Mapping[str, Any]) -> Check:
    p99 = float(timed["p99_ms"])
    detail = f"{p99:.0f} ms against {WRITE_P99_MS:.0f} over {timed['count']} writes"
    return _check(name, p99 <= WRITE_P99_MS, detail)


def _times(row: Mapping[str, Any]) -> str:
    return f"p50 {row['p50_ms']:.0f} ms, p99 {row['p99_ms']:.0f} ms"


def get(results: Results, model: Model) -> GateResult:
    """Each reader's warm gets by address (`shard_reads.get`), at least one, within
    knowledge.get's p99 for a content namespace, as the catalog prices it when judged."""
    budget = float(OP_SHAPE_BUDGETS_P99_MS[GET_OP][GET_SHAPE])
    found = {float(r["share"]): r for r in results.get("get") or []}
    checks = []
    for share in GET_SHARES:
        name = f"get p99 at f = {share:g}"
        r = found.get(share)
        if r is None:
            checks.append(_missing(name))
            continue
        p99 = float(r["p99_ms"])
        detail = f"{p99:.0f} ms against {budget:.0f}, p50 {r['p50_ms']:.0f} ms over {r['count']}"
        checks.append(_check(name, r["count"] > 0 and p99 <= budget, detail))
    return outcome("get", checks, ["the get's shard statement or its key read is fixed"])


# --- the vector leg -----------------------------------------------------------------------
def vector_growth(results: Results, model: Model) -> GateResult:
    """The rows the IVF path scans for recall 0.95 grow no faster than the planning line;
    recall across a namespace's shards equals a lone slice's within noise; recall after 30
    simulated days of inserts stays within `DRIFT_MAX` of fresh centres. Every rung prices
    the model again from its rows. The rig writes the section. The stack's most parts a
    partition after the load, from the run's `vector_layout` section, are recorded beside
    it, as a hosted rung records its own (`hosted_vector_growth`)."""
    section = results.get("vector_growth") or {}
    parts = (results.get("vector_layout") or {}).get("parts_per_partition")
    name = "parts a partition"
    layout = _missing(name) if parts is None else Check(name, "recorded", f"{parts} after the load")
    checks, then = _growth(section, model, layout)
    return outcome("vector_growth", checks, then)


def hosted_vector_growth(reach: float, *, generator: bool) -> Line:
    """The vector growth of a hosted rung: rung L's checks, with the fit's slices reaching
    `reach` rows. With `generator`, the generator's slope against the self-hosted vectors'
    over the same nested sizes is recorded: the generator is load, not evidence, and no gate
    rests on its slope; H2 runs on real vectors alone.
    Each checkpoint's parts a partition are recorded beside the slope: the rows scanned and
    the recall come from the lists' rows and the exact top 10, which do not depend on how
    the partition's rows are split into parts, so no verdict rests on a count the merges
    set."""

    def line(results: Results, model: Model) -> GateResult:
        section = results.get("vector_growth") or {}
        found = section.get("parts")
        name = "parts a partition at each checkpoint"
        layout = (
            Check(
                name,
                "recorded",
                ", ".join(f"{p['source']} {p['n']:.3g}: {p['parts']}" for p in found),
            )
            if found
            else _missing(name)
        )
        checks, then = _growth(section, model, layout)
        sizes = [float(p[1]) for p in (section.get("fit") or {}).get("points") or []]
        name = f"slices reach {reach:.0e} rows"
        checks.append(
            _check(name, max(sizes) >= reach, f"largest {max(sizes):.3g}")
            if sizes
            else _missing(name)
        )
        if generator:
            checks.append(_generator_slope(section.get("generator_slope")))
        return outcome("vector_growth", checks, then)

    return line


def _generator_slope(slope: Mapping[str, Any] | None) -> Check:
    if slope is None:
        return _missing(GENERATOR_SLOPE)
    return _beside(GENERATOR_SLOPE, slope)


def _growth(
    section: Mapping[str, Any], model: Model, layout: Check
) -> tuple[list[Check], list[str]]:
    """The checks a vector-growth section gives, with `layout`, its partitions' check."""
    checks, then = [], ["reprice the model from the measured rows"]
    fit = section.get("fit")
    if not fit:
        checks.append(_missing("the scanned rows' growth"))
    elif fit.get("status") != "fit" or not fit.get("interval"):
        why = fit.get("status") if fit.get("status") != "fit" else "no interval"
        checks.append(Check("the scanned rows' growth", "fail", str(why)))
    elif not fit.get("proven"):
        checks.append(
            Check(
                "the scanned rows' growth",
                "fail",
                "the generator's points alone, and its check did not pass: not evidence",
            )
        )
    elif model.planning is None:
        checks.append(Check("the scanned rows' growth", "fail", "the model gives no planning line"))
    else:
        interval = (float(fit["interval"][0]), float(fit["interval"][1]))
        raised, rose = model.planning.against(interval)
        detail = f"b {fit['b']} ({interval[0]} to {interval[1]}) against {model.planning.slope}"
        checks.append(_check("the scanned rows' growth", not rose, detail))
        if rose:
            then.append(
                f"choose the list size and probes again, and the cutover waits; the planning "
                f"line rises to {raised.slope:.4g} and the cost gate's line to {raised.total:,.0f}"
            )
    checks.append(layout)
    across = section.get("across_shards")
    if across is None:
        checks.append(_missing("recall across shards"))
    else:
        lo, hi = across["interval"]
        checks.append(
            _check(
                "recall across shards",
                lo <= 0 <= hi,
                f"{across['recall']:.4f} against a lone slice's {across['lone']:.4f}",
            )
        )
    drift = section.get("drift")
    if drift is None:
        checks.append(_missing("recall after 30 days"))
    else:
        gap = drift["fresh"] - drift["after_30_days"]
        checks.append(_check("recall after 30 days", gap <= DRIFT_MAX, f"{gap:.4f} below fresh"))
        if gap > DRIFT_MAX:
            then.append("retrain centres more often than at 4x growth")
    return checks, then


def exhaustive_rows(sweep: Sequence[Mapping[str, Any]], scoped_p99_ms: float) -> int | None:
    """The largest slice whose exhaustive path's p99 fits the vector leg's scoped p99 with
    recall@10 at `EXHAUSTIVE_RECALL` or above; None when none does."""
    fits = [
        int(r["rows"])
        for r in sweep
        if r["path"] == "exhaustive"
        and r["p99_ms"] <= scoped_p99_ms
        and r["recall"] >= EXHAUSTIVE_RECALL
    ]
    return max(fits, default=None)


def exhaustive(results: Results, model: Model) -> GateResult:
    """The threshold sweep: both paths on the same slices, and `content_exhaustive_rows`
    at the largest count the rule gives, once a larger count was measured that does not
    fit."""
    section = results.get("exhaustive") or {}
    sweep = section.get("sweep") or []
    if not sweep:
        return outcome("exhaustive", [_missing("the threshold sweep")])
    if model.scoped_p99_ms is None:
        return outcome(
            "exhaustive", [Check("the threshold", "fail", "the model gives no scoped p99")]
        )
    checks = [
        Check(
            f"{r['path']} at {r['rows']:,} rows",
            "recorded",
            f"{r['cpu_s']} CPU-s, p50 {r['p50_ms']} / p99 {r['p99_ms']} ms, recall {r['recall']}",
        )
        for r in sweep
    ]
    chosen = exhaustive_rows(sweep, model.scoped_p99_ms)
    setting = section.get("setting")
    if chosen is None:
        checks.append(Check("the threshold", "fail", "no exhaustive count fits"))
        return outcome("exhaustive", checks, ["the exhaustive path rescores more rounds"])
    # Without a larger count that does not fit, the rule's count may be too small.
    sizes = [int(r["rows"]) for r in sweep if r["path"] == "exhaustive"]
    above = [n for n in sizes if n > chosen]
    if not above:
        checks.append(Check("a larger count", "fail", f"none above {chosen:,} rows measured"))
        return outcome("exhaustive", checks, [f"sweep the exhaustive path past {chosen:,} rows"])
    checks.append(Check("a larger count", "pass", f"{min(above):,} rows do not fit"))
    checks.append(
        _check("the threshold", setting == chosen, f"{chosen:,} rows; in force {setting}")
    )
    return outcome("exhaustive", checks, [f"content_exhaustive_rows takes {chosen}"])


def lexical(results: Results, model: Model) -> GateResult:
    """The lexical leg's top 10 against exact BM25 over what the reader reads, its CPU a
    statement within a band of the cost fit, and its rows a term within twice R_LEX plus a
    granule a part; and the labelled check the query's pairs were adopted on, in each arm:
    the fused result with them within `LEXICAL_LABELLED_MARGIN` nDCG@10 of the fused result
    with the exact lexical leg in the leg's place, on the paired interval. The recall and
    the fused result without pairs are recorded. A remedy follows a measured miss alone."""
    section = results.get("lexical") or {}
    checks, then = _lexical_recalls(section)
    cost, missed = _lexical_cost(section, model)
    checks += cost
    if missed:
        then.append(LEXICAL_MISS)
    for key, (where, capped) in LABELLED_ARMS.items():
        labelled, missed = _labelled(section.get(key), where, capped=capped)
        checks += labelled
        if missed:
            then.append(LABELLED_MISS)
    return outcome("lexical", checks, then)


def _lexical_recalls(section: Mapping[str, Any]) -> tuple[list[Check], list[str]]:
    """The lexical leg's recall at each share with pairs, judged against `RECALL` at the
    shares of `LEXICAL_JUDGED` and recorded at the others, and without pairs, recorded;
    and the remedies: a share no grant of whole groups reached fails on its grant. A judged
    share where more than `LEXICAL_FAILED_MAX` of the queries failed is not measured."""

    def by_share(key: str) -> dict[float, float]:
        return {float(k): float(v) for k, v in (section.get(key) or {}).items()}

    recall, without, failed = (
        by_share("recall"),
        by_share("recall_without_pairs"),
        by_share("failed"),
    )
    ungranted = {float(s) for s in section.get("ungranted") or ()}
    queries = int(section.get("queries") or 0)
    checks, then, missed = [], [], False
    for share in (*LEXICAL_JUDGED, *LEXICAL_RECORDED):
        name = f"recall at f={share:g}"
        if share in ungranted:
            checks.append(Check(f"{name}: grant", "fail", "no grant of whole groups reads f"))
            then.append(f"{name}: load more documents, so whole groups can read f")
            continue
        lost = failed.get(share, 0)
        note = f", {lost:.0f} queries failed" if lost else ""
        got = recall.get(share)
        if got is None:
            checks.append(_missing(name))
        elif share in LEXICAL_JUDGED and lost > LEXICAL_FAILED_MAX * queries:
            detail = f"not measured: {lost:.0f} of {queries} queries failed"
            checks.append(Check(name, "fail", detail))
        elif share in LEXICAL_JUDGED:
            checks.append(_check(name, got >= RECALL, f"{got:.4f}{note}"))
            missed = missed or got < RECALL
        else:
            checks.append(Check(name, "recorded", f"{got:.4f}{note}"))
        name = f"recall without pairs at f={share:g}"
        got = without.get(share)
        checks.append(_missing(name) if got is None else Check(name, "recorded", f"{got:.4f}"))
    if missed:
        then.append(LEXICAL_MISS)
    return checks, then


def _labelled(
    found: Mapping[str, Any] | None, where: str, *, capped: bool
) -> tuple[list[Check], bool]:
    """A labelled arm's fused result with pairs against the exact leg's, judged on the
    paired interval's lower bound, and the one without pairs, recorded; and whether the
    check pairs were adopted on missed. An arm that measured no question fails, and so do,
    as not measured, one where more than `LEXICAL_FAILED_MAX` of the questions failed and
    one that measures the cap (`capped`) where it bound on no question: it measured nothing
    of what it is for."""
    name = f"fused with pairs against the exact lexical leg{where}"
    if not found:
        return [_missing(f"the labelled arm{where}")], False
    failed = found.get("failed", 0)
    if not found.get("questions"):
        return [Check(name, "fail", f"no question measured, {failed} failed")], False
    asked = found["questions"] + failed
    if failed > LEXICAL_FAILED_MAX * asked:
        return [Check(name, "fail", f"not measured: {failed} of {asked} questions failed")], False
    if capped and not found.get("capped"):
        detail = f"not measured: the cap bound on none of {found['questions']} questions"
        return [Check(name, "fail", detail)], False
    against = found["against_exact"]
    ok = against["pairs"]["lower"] >= -LEXICAL_LABELLED_MARGIN
    without = f"fused without pairs against the exact lexical leg{where}"
    checks = [
        _check(name, ok, _paired(against["pairs"], found, capped=capped)),
        Check(without, "recorded", _paired(against["without_pairs"], found, capped=capped)),
    ]
    return checks, not ok


def _paired(d: Mapping[str, float], found: Mapping[str, Any], *, capped: bool) -> str:
    failed = f", {found['failed']} failed" if found.get("failed") else ""
    bound = f", the cap bound on {found['capped']}" if capped else ""
    return (
        f"{d['mean']:+.4f} [{d['lower']:+.4f}, {d['upper']:+.4f}] nDCG@10 "
        f"over {found['questions']} questions{failed}{bound}"
    )


def _lexical_cost(section: Mapping[str, Any], model: Model) -> tuple[list[Check], bool]:
    """The lexical cost checks, each figure the leg did not write failing as not measured,
    and whether a measured one missed."""
    if model.lexical_cpu_ms is None or model.lexical_rows is None:
        return [Check("lexical cost", "fail", "the model gives no lexical cost line")], False
    base, per_range = model.lexical_cpu_ms
    r_lex, granule = model.lexical_rows
    arms = {"pairs": ", with pairs", "without_pairs": ", without pairs"}
    cpu = []
    for s in section.get("cpu") or []:
        line = base + per_range * s["ranges"]
        ok = abs(s["cpu_ms"] - line) <= LEXICAL_CPU_BAND * line
        name = f"CPU at {s['ranges']:,.0f} ranges{arms.get(s.get('arm'), '')}"
        cpu.append(_check(name, ok, f"{s['cpu_ms']:.1f} ms against {line:.1f}"))
    rows = []
    for s in section.get("rows_a_term") or []:
        bound = 2 * r_lex + granule * s["parts"]
        name = f"rows a term at {s['parts']} parts"
        rows.append(_check(name, s["rows"] <= bound, f"{s['rows']} against {bound:.0f}"))
    missed = any(c.verdict == "fail" for c in cpu + rows)
    return (cpu or [_missing("lexical CPU")]) + (rows or [_missing("rows a term")]), missed


# --- the rest of rung L -------------------------------------------------------------------
def cost(results: Results, model: Model) -> GateResult:
    """A PB-month at the reference mix, priced from each named component at the measured
    rate with the cost model's other lines, at or below the ceiling; the scanned bytes a
    chunk within a band of the model's."""
    section = results.get("cost") or {}
    components: Mapping[str, float] = section.get("components") or {}
    checks = [
        Check(f"component: {c}", "recorded", f"{components[c]:,.0f}")
        if c in components
        else _missing(f"component: {c}")
        for c in COST_COMPONENTS
    ]
    checks += [
        Check(f"model line: {k}", "recorded", f"{v:,.0f}") for k, v in model.cost_lines.items()
    ]
    total = sum(float(v) for v in components.values()) + sum(model.cost_lines.values())
    if not model.cost_lines:
        checks.append(Check("a PB-month", "fail", "the model gives no other cost lines"))
    else:
        checks.append(
            _check("a PB-month", total <= COST_CEILING, f"{total:,.0f} against {COST_CEILING:,.0f}")
        )
    measured = section.get("scanned_bytes_a_chunk")
    if measured is None or model.scanned_bytes_a_chunk is None:
        checks.append(_missing("scanned bytes a chunk"))
    else:
        line = model.scanned_bytes_a_chunk
        ok = abs(measured - line) <= SCANNED_BYTES_BAND * line
        checks.append(_check("scanned bytes a chunk", ok, f"{measured} against {line}"))
    return outcome(
        "cost",
        checks,
        ["reprice the model; the cutover waits until the repriced total is approved"],
    )


def latency(results: Results, model: Model) -> GateResult:
    """At L, recorded: the candidate statements at 1, 2 and 4 threads with the concurrent
    read threshold lowered, the keyed reads with the keyed-read settings, and the code
    scan with and without them."""
    section = results.get("latency") or {}
    threads = {int(k): v for k, v in (section.get("threads") or {}).items()}
    checks = [
        Check(f"{t} threads", "recorded", f"{threads[t]} ms")
        if t in threads
        else _missing(f"{t} threads")
        for t in THREADS
    ]
    if 1 in threads and 4 in threads and threads[4]:
        checks.append(Check("speed-up at 4 threads", "recorded", f"{threads[1] / threads[4]:.2f}x"))
    for key in ("keyed_reads_ms", "code_scan_with_ms", "code_scan_without_ms"):
        got = section.get(key)
        checks.append(_missing(key) if got is None else Check(key, "recorded", f"{got} ms"))
    return outcome("latency", checks)


def answers(results: Results, model: Model) -> GateResult:
    """The whole pipeline answers as well as today's search, each way on each set: the
    paired nDCG@10 lower bound above the margin with enough queries."""
    section = results.get("answers") or {}
    checks = []
    for way in ANSWER_WAYS:
        sets = section.get(way)
        checks += _answer_sets(way, sets) if sets else [_missing(way)]
    return outcome(
        "answers",
        checks,
        ["the cutover does not merge; swap stages back to find the one that fails"],
    )


def embedder(results: Results, model: Model) -> GateResult:
    """At L, the content embedder's answers are correct on a CPU (`bench/embedder_cost.py`
    with `--gpus 0`)."""
    found = results.get("embedder")
    if found is None:
        return outcome("embedder", [_missing("embedder correctness")])
    return outcome("embedder", [_check("embedder correctness", bool(found.get("correct")))])


def statements(results: Results, model: Model) -> GateResult:
    """Statements per op at or below the model's table."""
    found: Mapping[str, int] = results.get("statements") or {}
    if not model.statements:
        return outcome("statements", [Check("statements", "fail", "the model gives no table")])
    checks = [
        _missing(op)
        if op not in found
        else _check(op, found[op] <= most, f"{found[op]} against {most}")
        for op, most in sorted(model.statements.items())
    ]
    return outcome("statements", checks, ["fix the change that added statements"])


def clickhouse_only(results: Results, model: Model) -> GateResult:
    """ClickHouse-only statement shapes and read counts as before."""
    found = results.get("clickhouse_only")
    if found is None:
        return outcome("clickhouse_only", [_missing("ClickHouse-only shapes")])
    checks = [_check("statement shapes", found.get("shapes") == "pass")]
    checks += [
        _check(f"reads of {op}", before == after, f"{before} then {after}")
        for op, (before, after) in sorted((found.get("reads") or {}).items())
    ]
    return outcome("clickhouse_only", checks, ["fix the change that moved them"])


# The leakage suite's cases the ladder's stack cannot serve, by test function within
# tests/integration/test_cross_principal_leakage.py (a parametrized one with every
# parameter), each with the reason. A run may leave these out; any other case left out fails
# the gate. The ladder runs under the Postgres authority, where these skip
# (`_skip_under_postgres` in test_label_lapse_reads.py, which the worlds of
# test_label_lapse.py call). The ladder's server runs with delegation on (running.md), so
# test_a_delegated_read_labels_an_item_as_its_person_reads_it runs and is not listed.
LEAKAGE_LEFT_OUT: dict[str, str] = dict.fromkeys(
    (
        "test_a_held_shadow_document_is_counted_for_no_signed_in_caller",
        "test_a_graph_withheld_from_a_reader_serves_it_no_fact_hub_community_or_summary",
        "test_finding_link_lapsed_removal_answers_as_missing",
        "test_finding_confirm_hidden_record_answers_as_missing",
        "test_a_lapsed_removal_leaves_no_trace_of_its_row_for_a_reader_who_cannot_read_its_source",
    ),
    "its seed writes the label columns to ClickHouse alone",
)


def leakage(results: Results, model: Model) -> GateResult:
    """No case of the leakage suite read another tenant's rows, and every case ran but those
    LEAKAGE_LEFT_OUT names."""
    found = results.get("leakage")
    if not found or not {"cross_org_reads", "ran", "left_out"} <= found.keys() or not found["ran"]:
        return outcome("leakage", [_missing("cross-org reads")])
    n = found["cross_org_reads"]
    left_out = found["left_out"]
    named = [f"{case} ({LEAKAGE_LEFT_OUT.get(case, 'not listed')})" for case in left_out]
    checks = [
        _check("cross-org reads", n == 0, f"{n} over {found['ran']} cases"),
        _check(
            "cases left out", set(left_out) <= set(LEAKAGE_LEFT_OUT), ", ".join(named) or "none"
        ),
    ]
    return outcome("leakage", checks, ["the rung fails"])


def faults(results: Results, model: Model) -> GateResult:
    """The fault gate: the invariants hold in every case; the time a restarted or added
    replica's searches take to reach the warm figures is recorded."""
    cases: Mapping[str, Mapping[str, Any]] = (results.get("faults") or {}).get("cases") or {}
    if not cases:
        return outcome("faults", [_missing("fault cases")])
    checks = [_check(name, bool(c.get("held")), "") for name, c in sorted(cases.items())]
    checks += [
        Check(f"{name}: back to warm", "recorded", f"{c['warm_s']} s")
        for name, c in sorted(cases.items())
        if c.get("warm_s") is not None
    ]
    return outcome("faults", checks, ["the rung fails"])


def erasure_lookup(results: Results, model: Model) -> GateResult:
    """Each erasure pass's delete finds its run's staged keys through the primary key,
    reading no more rows than the pass is priced at."""
    deletes = (results.get("erasure_lookup") or {}).get("deletes") or []
    if not deletes:
        return outcome("erasure_lookup", [_missing("erasure deletes")])
    checks = [
        _check(
            f"delete on {d['table']}",
            bool(d["by_primary_key"]) and d["rows_read"] <= d["rows_priced"],
            f"{d['rows_read']} rows read against {d['rows_priced']} priced",
        )
        for d in deletes
    ]
    return outcome(
        "erasure_lookup",
        checks,
        ["derive the compaction bound's cost again and revisit its approval"],
    )


# --- the hosted rungs ---------------------------------------------------------------------
def landed(results: Results, model: Model) -> GateResult:
    """Each hosted run's load, a row a run: the documents it recorded as not landed whole,
    by cause (`UNLANDED`), at most `UNLANDED_SHARE` of those it sent its writers: those it
    dealt, less those its caps left out (`content_scale_loaders.documents_sent`). The suites
    that read the load leave those out. A rung with no row fails as not measured."""
    rows = results.get("landed") or []
    if not rows:
        return outcome("landed", [_missing("the load's documents not landed whole")])
    checks = []
    for row in rows:
        total = sum(row[cause] for cause in UNLANDED)
        bound = UNLANDED_SHARE * row["documents"]
        causes = ", ".join(f"{row[cause]:,} {cause}" for cause in UNLANDED)
        checks.append(
            _check(
                f"the {row['corpus']} corpus's load",
                total <= bound,
                f"{total:,} of {row['documents']:,} documents not landed whole ({causes}), "
                f"at most {bound:,.0f}",
            )
        )
    return outcome("landed", checks, ["find the writer defect that refused or dropped them"])


def filtered_draws(share: float, model: Model) -> int | None:
    """The draws a share's point needs: the rig's spread gives each wide share's, rung L's
    the narrowest's (from the model, None where it gives none)."""
    return model.narrowest_draws if share == NARROWEST else FILTERED_DRAWS[share]


def filtered_rows(results: Results, model: Model) -> GateResult:
    """At each share, the filtered rows scanned for recall 0.95, a cell's mean over its
    draws, at most `FILTERED_BAND` over the model's prediction, with each draw's readable
    share within `FILTERED_SHARE_BAND` of f and enough draws; with groups at a fixed count,
    in proportion to the namespace's size and by directory, the worst deciding. A cell that
    no grant of whole groups reached fails, a directory cell's miss takes
    `DIRECTORY_REMEDY`, and how far the directory deal followed topic is recorded."""
    rows = results.get("filtered_rows") or []
    checks, then = [_directory_deal(results.get("directory_deal"))], []
    for layout in GROUP_LAYOUTS:
        for share in FILTERED_SHARES:
            name = f"{layout} groups at f={share:g}"
            cell = [r for r in rows if r.get("layout") == layout and r.get("share") == share]
            if not cell:
                checks.append(_missing(name))
                continue
            if cell[0].get("granted") is False:
                checks.append(Check(f"{name}: grant", "fail", "no grant of whole groups reads f"))
                then.append(
                    f"{name}: {DIRECTORY_REMEDY}"
                    if layout == "directory"
                    else f"{name}: load more documents, so whole groups can read f"
                )
                continue
            draws = cell[0]["draws"]
            found = _filtered_cell(name, share, draws, model)
            checks.extend(found)
            if any(d.get("past_ranking") for d in draws):
                then.append(f"{name}: rank the truth deeper and run the leg again")
            elif any(c.verdict == "fail" for c in found) and layout == "directory":
                then.append(f"{name}: {DIRECTORY_REMEDY}")
            elif any(c.verdict == "fail" for c in found):
                then.append(
                    "refit the filtered fit, the probes per share and the cost lines, and "
                    "reprice the content search budgets"
                )
                if share == NARROWEST:
                    then.append(NARROW_LAYOUT)
    return outcome("filtered_rows", checks, then)


def _directory_deal(deal: Mapping[str, float] | None) -> Check:
    if not deal:
        return _missing("directory deal")
    return Check(
        "directory deal",
        "recorded",
        f"{deal['documents_a_directory']:.1f} documents a directory, "
        f"{deal['directories_a_group']:.1f} directories a group, "
        f"{deal['largest_directory_share']:.0%} of a group's documents in its largest "
        f"directory, over {deal['groups']:,.0f} groups",
    )


def _filtered_cell(
    name: str, share: float, draws: Sequence[Mapping[str, Any]], model: Model
) -> list[Check]:
    need = filtered_draws(share, model)
    predicted = model.filtered_rows.get(share)
    if need is None or predicted is None:
        return [Check(name, "fail", "the model gives no draw count or prediction")]
    out = [_check(f"{name}: draws", len(draws) >= need, f"{len(draws)} of {need}")]
    off = [
        d["share_read"] for d in draws if abs(d["share_read"] - share) > FILTERED_SHARE_BAND * share
    ]
    out.append(_check(f"{name}: shares read", not off, f"off f: {off}" if off else ""))
    past = sum(bool(d.get("past_ranking")) for d in draws)
    short = sum(d["rows"] is None for d in draws) - past
    if past:
        why = f"the truth of {past} of {len(draws)} draws lies past the rows ranked"
        out.append(Check(f"{name}: rows", "fail", why))
        return out
    if not draws or short:
        why = f"{short} of {len(draws)} draws never reached recall 0.95 in the lists probed"
        out.append(Check(f"{name}: rows", "fail", why))
        return out
    # Rows feed upper limits, the price, latency and the narrow reader's budget, so only a
    # mean over the line fails; one well under it says the model is pessimistic there.
    mean = sum(d["rows"] for d in draws) / len(draws)
    detail = f"{mean:,.1f} against {predicted:,.1f}"
    if mean < (1 - FILTERED_BAND) * predicted:
        detail += ": the model is pessimistic here"
    out.append(_check(f"{name}: rows", mean <= (1 + FILTERED_BAND) * predicted, detail))
    return out


def hosted_latency(results: Results, model: Model) -> GateResult:
    """On Cloud: every timed search's answer whole and every timed statement run to its
    end, the candidate statement's speed-up at the widest thread count against the model's
    efficiency, the page's head check against the model's, each keyed round's cold p99
    within `ROUND_SLACK` of the rig's, a replica's sustained GET rate, each class's p99
    while added replicas come in under a burst, beside the answers it left partial, and
    the fully cold p99 of a replica with an empty cache; the spread over a namespace's
    shards and the hedges that landed on the replica already running their statement are
    recorded."""
    section = results.get("latency") or {}
    checks: list[Check] = []
    then: list[str] = []
    partial, failed = section.get("partial_answers"), section.get("failed_statements")
    if partial is None or failed is None:
        checks.append(_missing("timed answers whole"))
    else:
        detail = f"{partial} answers lost a part, {failed} statements failed"
        checks.append(_check("timed answers whole", not partial and not failed, detail))
        if partial or failed:
            then.append("find why a timed search lost a part and run the leg again")
    # A thread count whose searches sent no candidate statement has no time: not measured.
    found = (section.get("threads") or {}).items()
    threads = {int(k): float(v) for k, v in found if v is not None}
    checks += [
        Check(f"{t} threads", "recorded", f"{threads[t]:.0f} ms")
        if t in threads
        else _missing(f"{t} threads")
        for t in HOSTED_THREADS
    ]
    widest = HOSTED_THREADS[-1]
    if 1 in threads and widest in threads and threads[widest]:
        speed = threads[1] / threads[widest]
        ok = speed >= THREAD_EFFICIENCY * widest
        checks.append(
            _check(
                f"speed-up at {widest} threads",
                ok,
                f"{speed:.1f}x against {THREAD_EFFICIENCY * widest:.0f}x",
            )
        )
        if not ok:
            then.append(
                "split each shard's candidate work by document-key range into 2 statements "
                "(4 over more than 8 namespaces), each on its own threads"
            )
    head = _measured_against(
        section.get("head_check_ms"), model.head_check_ms, "the head check", "ms", above=False
    )
    checks.append(head)
    if head.verdict == "fail":
        then.append("reprice the class targets and the content search budgets from the reads")
    checks += _rounds(section.get("rounds") or [], then)
    width = section.get("io_pool_width")
    name = "GETs a second a replica" + (f" at {width} I/O threads" if width else "")
    gets = _measured_against(
        section.get("gets_a_second"), model.gets_a_second, name, "", above=True
    )
    checks.append(gets)
    if gets.verdict == "fail":
        then.append("reprice the cold targets and the cost gate")
    checks += _scaling(section, then)
    spread = section.get("spread_p99_ms")
    checks.append(
        _missing("statement spread over the shards")
        if spread is None
        else Check("statement spread over the shards", "recorded", f"p99 {spread:.0f} ms")
    )
    hedges = section.get("hedges")
    if hedges is None:
        checks.append(_missing("hedges"))
    else:
        detail = f"{hedges['same_replica']} of {hedges['sent']} on the replica already running"
        checks.append(Check("hedges", "recorded", detail))
    return outcome("latency", checks, then)


def _measured_against(
    got: float | None, line: float | None, name: str, unit: str, *, above: bool
) -> Check:
    """`got` at or below `line` (at or above with `above`)."""
    if got is None:
        return _missing(name)
    if line is None:
        return Check(name, "fail", "the model gives no line")
    ok = got >= line if above else got <= line
    return _check(name, ok, f"{got:,.1f}{unit} against {line:,.1f}{unit}")


def _within(got: float | None, line: float | None, band: float, name: str, unit: str) -> Check:
    """`got` within `band` of `line`, either way."""
    if got is None:
        return _missing(name)
    if line is None:
        return Check(name, "fail", "the model gives no line")
    ok = abs(got - line) <= band * line
    return _check(name, ok, f"{got:,.1f}{unit} against {line:,.1f}{unit}")


def _under(got: float | None, line: float | None) -> bool:
    return got is not None and line is not None and got < line


def _remedies(
    checks: Sequence[Check], explained: Collection[str], cause: str, rest: str
) -> list[str]:
    """`cause` when a check named in `explained` failed, and `rest` when any other check
    failed: a fault's remedy stands only for the fails the fault can explain."""
    failed = {c.name for c in checks if c.verdict == "fail"}
    then: list[str] = []
    if failed & set(explained):
        then.append(cause)
    if failed - set(explained):
        then.append(rest)
    return then


def _rounds(rounds: Sequence[Mapping[str, Any]], then: list[str]) -> list[Check]:
    by = {r["round"]: r for r in rounds}
    out = []
    for name in HOSTED_ROUNDS:
        r = by.get(name)
        # A round none of whose searches sent its statement has no p99: not measured.
        if r is None or r.get("cold_p99_ms") is None:
            out.append(_missing(f"round {name}"))
            continue
        line = ROUND_SLACK * ROUND_BASELINES[name.split(",")[0]].cold_p99_ms
        ok = r["cold_p99_ms"] <= line
        warm = r.get("warm_p99_ms")
        detail = (
            f"cold p99 {r['cold_p99_ms']:.0f} ms against {line:.0f}, warm p99 "
            f"{'not measured' if warm is None else f'{warm:.0f} ms'}, {r['gets']} GETs"
        )
        out.append(_check(f"round {name}", ok, detail))
        if not ok:
            then.append("reprice the cold targets and the cost gate")
    return out


def _scaling(section: Mapping[str, Any], then: list[str]) -> list[Check]:
    """Each class's p99 under a burst, while added replicas come in, within its warm target,
    with at most `BURST_TAIL` of its answers partial; and from a replica started with an
    empty cache within its cold target. The whole org's cold answers are complete or marked
    incomplete, not timed."""
    out = []
    for key, label in (("burst", "under a burst"), ("cold_start", "from a cold start")):
        found = section.get(key)
        if found is None:
            out.append(_missing(label))
            continue
        for cls in CLASSES:
            target = TARGETS[cls]
            line = target.warm_p99_ms if key == "burst" else target.cold_p99_ms
            p99, name = found["p99_ms"].get(cls), f"{cls} {label}"
            if p99 is None:
                out.append(_missing(name))
            elif line is None:
                out.append(Check(name, "recorded", f"p99 {p99:.0f} ms"))
            elif key == "burst":
                partial = found["partial"][cls]
                searches = found["searches"][cls]
                ok = p99 <= line and partial <= BURST_TAIL * searches
                detail = f"p99 {p99:.0f} ms against {line:.0f}, {partial} of {searches} partial"
                out.append(_check(name, ok, detail))
            else:
                out.append(_check(name, p99 <= line, f"p99 {p99:.0f} ms against {line:.0f}"))
        if key == "burst":
            serve = found.get("to_serve_s")
            detail = "no replica was added" if serve is None else f"{serve:.0f} s"
            out.append(Check("added replicas serve", "recorded", detail))
    if any(c.verdict == "fail" for c in out):
        then.append("raise the search service's floor and reprice the cost gate")
    return out


def hosted_answers(results: Results, model: Model) -> GateResult:
    """At H1: each harness corpus inside a distractor namespace of about 10^8 chunks with
    access groups at f = 0.3, with how far its distractors reached each query recorded
    beside it (`REACH_COUNTS`), agents completing tasks on the shard search path, each
    within its harness's noise, and the chosen self-hosted model against today's provider
    search on the same harnesses."""
    section = results.get("answers") or {}
    checks: list[Check] = []
    then: list[str] = []
    for way, fail in (
        (
            ANSWER_DISTRACTOR,
            "the cutover does not merge; swap stages back to find the one that fails",
        ),
        (ANSWER_SELF_HOSTED, "the self-hosted model is not the default"),
    ):
        sets = section.get(way)
        if not sets:
            checks.append(_missing(way))
            continue
        found = _answer_sets(way, sets)
        if way == ANSWER_DISTRACTOR:
            found += [_reach(way, name, r.get("reach")) for name, r in sorted(sets.items())]
        checks += found
        if any(c.verdict == "fail" for c in found):
            then.append(fail)
    agents = section.get(ANSWER_AGENTS)
    if agents is None:
        checks.append(_missing("agents' tasks"))
    else:
        ok = agents.get("verdict") == "pass"
        checks.append(_check("agents' tasks", ok, str(agents.get("detail", ""))))
        if not ok:
            then.append("the cutover does not merge; swap stages back to find the one that fails")
    return outcome("answers", checks, then)


def _reach(way: str, name: str, reach: Mapping[str, Any] | None) -> Check:
    """A distractor set's reach, recorded: a distractor far from every query passes the
    paired check without being tested, so its means stand beside the set's row."""
    check = f"{way}: {name}, the distractors' reach"
    means = (reach or {}).get("means") or {}
    if any(means.get(k) is None for k in REACH_COUNTS):
        return _missing(check)
    c10, c100, r10, r100, relevant = (float(means[k]) for k in REACH_COUNTS)
    return Check(
        check,
        "recorded",
        f"corpus documents {c10:.1f} in the top 10 and {c100:.1f} in the top 100; relevant "
        f"documents {r10:.1f} in the top 10 and {r100:.1f} in the top 100 of {relevant:.1f}",
    )


def _answer_sets(way: str, sets: Mapping[str, Mapping[str, Any]]) -> list[Check]:
    out = []
    for name, r in sorted(sets.items()):
        enough = r["queries"] >= ANSWER_QUERIES
        ok = enough and r["lower"] > ANSWER_MARGIN
        why = f"lower bound {r['lower']:+.2f} points over {r['queries']} queries"
        out.append(_check(f"{way}: {name}", ok, why if enough else f"unresolved: {why}"))
    return out


def hosted_embedder(results: Results, model: Model) -> GateResult:
    """The self-hosted embedder's cost run (`bench/embedder_cost.py` on a GPU, its report
    as the section), judged by the report's own outcome: a pass at or below its line with
    the query embed's p99 within its budget, else what follows that outcome
    (`EMBEDDER_REMEDIES`). A CPU run prices nothing."""
    report = results.get("embedder")
    if not report:
        return outcome("embedder", [_missing("the embedder's cost run")])
    verdict, metrics = report.get("verdict"), report.get("metrics") or {}
    if verdict is None:
        return outcome(
            "embedder", [Check("the embedder's cost", "fail", "a CPU run prices nothing")]
        )
    found = verdict["outcome"]
    detail = (
        f"{found}: ${metrics['dollars_a_million']:.4f} a million tokens against "
        f"${verdict['line_usd']:.4f} (the provider ${verdict['provider_usd']:.4f}), query "
        f"p99 {metrics['query_p99_ms']:.1f} ms against {verdict['query_p99_line_ms']:g}"
    )
    then = [EMBEDDER_REMEDIES.get(found, f"an outcome the gate does not know: {found}")]
    return outcome("embedder", [_check("the embedder's cost", found == "pass", detail)], then)


def visibility(results: Results, model: Model) -> GateResult:
    """A document's vector visible within `VECTOR_VISIBLE_S` at p99, a synchronous write
    within the write p99, and with the writer's holder killed a synchronous write refused
    as `writer_starting` within `WRITER_STARTING_S`, then taken on retry. Documents left
    unseen while drain passes failed name the drain for a vector p99 over its line, not the
    embedder's share."""
    section = results.get("visibility")
    if not section:
        return outcome("visibility", [_missing("visibility")])
    held = section.get("holder_killed") or {}
    refused = f"{held.get('code')} in {held.get('refused_s')} s"
    seen = f"{section['vector_p99_s']:.0f} s against {VECTOR_VISIBLE_S:.0f}"
    unseen, failed = section.get("unseen", 0), section.get("drain_failed_passes", 0)
    if unseen and failed:
        seen += f"; {unseen} documents unseen, {failed} drain passes failed"
    checks = [
        _check("vector visibility p99", section["vector_p99_s"] <= VECTOR_VISIBLE_S, seen),
        _check(
            "synchronous write p99",
            section["write_p99_ms"] <= WRITE_P99_MS,
            f"{section['write_p99_ms']:.0f} ms against {WRITE_P99_MS:.0f}",
        ),
        _check(
            "a write with the holder killed",
            held.get("code") == "writer_starting"
            and held.get("refused_s", math.inf) <= WRITER_STARTING_S
            and bool(held.get("retried")),
            f"{refused}, taken on retry: {held.get('retried')}",
        ),
    ]
    # A failed pass leaves documents unembedded: their times are the drain's failure, not
    # the embedder's pace, and explain a late vector but not a slow write.
    then = _remedies(
        checks,
        {"vector visibility p99"} if unseen and failed else set(),
        "find why the drain's passes failed (the run's stderr) and run the leg again",
        "give the embedder a larger share or tune the writer's batch",
    )
    return outcome("visibility", checks, then)


def permissions(results: Results, model: Model) -> GateResult:
    """Permission feeds drained within `FEED_DRAIN_S`; an injected gap and a cursor reset
    each fail closed until a listing; permissions-only listings at the rate the largest
    source needs."""
    section = results.get("permissions")
    if not section:
        return outcome("permissions", [_missing("permission feeds")])
    checks = [
        _check(
            "feeds drained",
            section["drained_s"] <= FEED_DRAIN_S,
            f"{section['drained_s']:.0f} s against {FEED_DRAIN_S:.0f}",
        ),
        _check("a gap fails closed", bool(section.get("gap_fails_closed"))),
        _check("a cursor reset fails closed", bool(section.get("reset_fails_closed"))),
        _measured_against(
            section.get("listing_rate"), model.listing_rate, "listing rate", "/s", above=True
        ),
    ]
    return outcome(
        "permissions",
        checks,
        [
            "that source class lists hourly or fails closed, and a source too large for the "
            "rate is listed per container"
        ],
    )


def erasure_passes(results: Results, model: Model) -> GateResult:
    """The masking and compaction passes on a namespace of the rung: new part versions a
    (shard, table)-hour within the model's budget; the hourly masking run's CPU, without the
    posting tables, and the daily posting step's, its deletes on them, each within
    `MASKING_BAND` of its own line, with each one's wall time recorded; a delete on compact
    parts written as a patch part that reads apply and a merge folds in, no part rewritten;
    no compacted row left to a read that applies no patch parts; the cache-key drop accepted
    and no replica caching a key of a replaced part; merge rates within `MERGE_RATE_BAND` of
    the local ones. Refused supersedes are recorded, and named before the bound's own remedy
    for a CPU that fails under its line."""
    section = results.get("erasure_passes")
    if not section:
        return outcome("erasure_passes", [_missing("the masking and compaction passes")])
    budget = model.part_versions
    checks = [
        _measured_against(
            h["part_versions"], budget, f"part versions on {h['table']}", "", above=False
        )
        for h in section.get("hours") or []
    ]
    cpu = (
        ("masking_cpu_s", model.masking_cpu_s, "masking CPU"),
        ("daily_mask_cpu_s", model.daily_mask_cpu_s, "daily posting step CPU"),
    )
    checks += [_within(section.get(key), line, MASKING_BAND, name, " s") for key, line, name in cpu]
    checks += [
        _missing(name)
        if section.get(key) is None
        else Check(name, "recorded", f"{section[key]:,.1f} s")
        for key, name in (
            ("masking_s", "masking wall time"),
            ("daily_mask_s", "daily posting step wall time"),
        )
    ]
    ended = section.get("ended") or {}
    refused = ended.get("refused", 0)
    if refused:
        n = refused + ended.get("superseded", 0)
        checks.append(Check("supersedes refused", "recorded", f"{refused} of {n}"))
    patch = section.get("patch_parts") or {}
    checks.append(
        _check(
            "patch parts",
            bool(patch.get("written") and patch.get("applied") and patch.get("folded"))
            and patch.get("rewritten_parts", 1) == 0,
            str(patch),
        )
    )
    checks.append(_check("no compacted row left", section.get("compacted_left", 1) == 0))
    checks.append(_check("cache-key drop accepted", bool(section.get("cache_drop_accepted"))))
    stale = section.get("stale_cache_keys", 1)
    checks.append(_check("no replaced part's key cached", stale == 0, f"{stale} keys"))
    checks += [
        _within(rate, model.merge_rates.get(kind), MERGE_RATE_BAND, f"merge rate of {kind}", "")
        for kind, rate in sorted((section.get("merge_rates") or {}).items())
    ]
    # A refused supersede leaves its version live, so the passes masked fewer versions than
    # the model's lines price. That can pull a CPU under its line, but a few refusals move
    # it little, so the bound's own remedy stays after it.
    then = ["derive the compaction bound's cost again and revisit its approval"]
    failed = {c.name for c in checks if c.verdict == "fail"}
    if refused and any(
        name in failed and _under(section.get(key), line) for key, line, name in cpu
    ):
        then.insert(0, "find why the writer refused the leg's supersedes and run the leg again")
    if stale:
        then.append("a cached key that outlives its part takes the support path")
    return outcome("erasure_passes", checks, then)


def migration(results: Results, model: Model) -> GateResult:
    """The content tier's cutover run over a 10^8-document org with every kind of row the
    copy carries: steps 1-7 within `MIGRATION_HOURS` from the run's start to its last
    namespace verified, its slices' centres trained and code rows written in the copy, and
    each step's rows of the fixture copied (`MIGRATION_COPIED`), a step missing or that
    copied none failing as not measured; steps 8 and 9 recorded."""
    section = results.get("migration")
    if not section:
        return outcome("migration", [_missing("the cutover run")])
    copied = section.get("copied") or {}
    checks = [
        _check(
            "copy, seal and verify",
            section["hours"] <= MIGRATION_HOURS,
            f"{section['hours']:.1f} h against {MIGRATION_HOURS:.0f}",
        ),
        _check(
            "centres trained and codes written in the copy",
            bool(section.get("trained") and section.get("codes_written")),
        ),
    ]
    checks += [
        _check(f"{name} copied", True, f"{copied[name]:,}")
        if copied.get(name)
        else _missing(f"{name} copied")
        for name in MIGRATION_COPIED
    ]
    for key, name in (("backup_s", "step 8, the shards' backups"), ("drop_s", "step 9")):
        seconds = section.get(key)
        checks.append(
            _missing(name) if seconds is None else Check(name, "recorded", f"{seconds:,.0f} s")
        )
    return outcome(
        "migration",
        checks,
        ["the release waits until the copy is parallelised to fit, or a longer window is approved"],
    )


# --- rung H2 ------------------------------------------------------------------------------
def peak_latency(results: Results, model: Model) -> GateResult:
    """At H2, on partitions of at least `PARTS` parts, as many as the design prices a
    partition at: fewer would read fewer parts than the classes' targets assume. Each mix
    of `MIXES` offered at the model's 3x peak rate, every search answered and complete, and
    each class's p50 and p99 within its warm targets; the rate answered over the pass and
    how late the arrivals left the harness's loop recorded; the classes set beside the
    contention model's two estimates, the one they follow recorded; the busiest serving
    replica's CPU a second beside the model's and the search service's replicas recorded.
    Then a victim org's classes beside each count of `NEIGHBOUR_COUNTS` neighbours'
    whole-org load, answered and complete within the warm targets at every count up to the
    one the first tenants' traffic shows (every count while the model gives none),
    recorded past it."""
    section = results.get("latency") or {}
    parts = section.get("parts")
    name = f"at least {PARTS} parts a partition"
    checks = [_missing(name) if parts is None else _check(name, parts >= PARTS, f"{parts} parts")]
    then: list[str] = []
    by = {m["mix"]: m for m in section.get("mixes") or []}
    for name in MIXES:
        mix = by.get(name)
        if mix is None:
            checks.append(_missing(f"{name} at the peak"))
            continue
        found, missed = _peak_mix(name, mix, model)
        checks += found
        if missed:
            then.append("raise the search service's replica bounds and reprice the cost gate")
    victims = _victims(section.get("victim") or [], model)
    checks += victims
    if any(c.verdict == "fail" for c in victims):
        then.append("give each org a lower share of a pooled shard's search service")
    if parts is not None and parts < PARTS:
        then.append(f"run the leg again once the partition holds {PARTS} parts")
    return outcome("latency", checks, then)


def _warm(cls: str, p50: float, p99: float) -> tuple[bool, str]:
    t = TARGETS[cls]
    ok = p50 <= t.warm_p50_ms and p99 <= t.warm_p99_ms
    return ok, f"p50 {p50:.0f} / p99 {p99:.0f} ms against {t.warm_p50_ms:.0f} / {t.warm_p99_ms:.0f}"


def _complete(incomplete: Mapping[str, int]) -> tuple[bool, str]:
    """No class's answer incomplete: one cut at its deadline met no target."""
    detail = ", ".join(f"{c} {incomplete.get(c, 0)}" for c in CLASSES)
    return not any(incomplete.values()), f"incomplete: {detail}"


def _peak_mix(name: str, mix: Mapping[str, Any], model: Model) -> tuple[list[Check], bool]:
    """One mix's checks, and whether a class missed its targets. The rate judged is the
    one offered: the searches a Poisson stream sends in a pass fall short of it about half
    the time, so the rate answered is recorded beside it."""
    out = [
        _measured_against(
            mix.get("offered_rate"), model.peak_rate, f"{name}: searches a second", "", above=True
        )
    ]
    rate, late = mix.get("answered_rate"), mix.get("late_p99_ms")
    out.append(
        _missing(f"{name}: searches answered a second")
        if rate is None or late is None
        else Check(
            f"{name}: searches answered a second",
            "recorded",
            f"{rate:,.1f} a second; {mix.get('sent', 0):,} sent, the drain included; "
            f"arrivals p99 {late:.0f} ms late",
        )
    )
    errors = int(mix.get("errors", 0))
    out.append(_check(f"{name}: every search answered", errors == 0, f"{errors} failed"))
    classes: Mapping[str, Mapping[str, float]] = mix.get("classes") or {}
    whole, detail = _complete({c: int(v.get("incomplete", 0)) for c, v in classes.items()})
    out.append(_check(f"{name}: every answer complete", whole, detail))
    missed = not whole
    for cls in CLASSES:
        c = classes.get(cls)
        if c is None:
            out.append(_missing(f"{name}: {cls}"))
            continue
        ok, detail = _warm(cls, c["p50_ms"], c["p99_ms"])
        missed |= not ok
        out.append(_check(f"{name}: {cls}", ok, detail))
    out.append(_estimate(name, classes, model.contention.get(name) or {}))
    cpu, line = mix.get("replica_cpu_s"), model.replica_cpu.get(name)
    if cpu is None:
        out.append(_missing(f"{name}: the busiest replica"))
    else:
        beside = (
            f" against the model's {line:.1f}" if line is not None else ", no line in the model"
        )
        out.append(
            Check(f"{name}: the busiest replica", "recorded", f"{cpu:.1f} vCPU-s a second{beside}")
        )
    replicas = mix.get("replicas") or []
    out.append(
        Check(f"{name}: replicas", "recorded", f"{min(replicas)} to {max(replicas)}")
        if replicas
        else _missing(f"{name}: replicas")
    )
    return out, missed


def nearer_estimate(
    classes: Mapping[str, Mapping[str, float]],
    estimates: Mapping[str, Mapping[str, tuple[float, float]]],
) -> tuple[str, dict[str, float]]:
    """The contention model's estimate the measured classes follow: the one whose p50s and
    p99s lie nearest them, by the mean squared log ratio; and each one's distance."""
    distance = {}
    for variant in VARIANTS:
        predicted = estimates[variant]
        logs = [
            math.log(classes[c][key] / predicted[c][i])
            for c in CLASSES
            for i, key in enumerate(("p50_ms", "p99_ms"))
        ]
        distance[variant] = sum(x * x for x in logs) / len(logs)
    return min(distance, key=lambda v: distance[v]), distance


def _estimate(
    name: str,
    classes: Mapping[str, Mapping[str, float]],
    estimates: Mapping[str, Mapping[str, tuple[float, float]]],
) -> Check:
    check = f"{name}: the contention estimate"
    if not all(v in estimates and set(CLASSES) <= set(estimates[v]) for v in VARIANTS):
        return Check(check, "fail", "the model gives no classes for the mix")
    if not set(CLASSES) <= set(classes):
        return _missing(check)
    chosen, distance = nearer_estimate(classes, estimates)
    apart = " against ".join(f"{distance[v]:.3f}" for v in VARIANTS)
    return Check(check, "recorded", f"the {chosen} estimate ({apart})")


def _victims(rows: Sequence[Mapping[str, Any]], model: Model) -> list[Check]:
    by = {int(r["neighbours"]): r for r in rows}
    alone = by.get(0)
    if alone is None:
        out = [_missing("the victim alone")]
    else:
        detail = ", ".join(f"{c} p99 {_ms(alone['p99_ms'].get(c))}" for c in CLASSES)
        detail += f"; {_complete(alone.get('incomplete') or {})[1]}"
        out = [Check("the victim alone", "recorded", detail)]
    for k in NEIGHBOUR_COUNTS:
        r = by.get(k)
        if r is None:
            out.append(_missing(f"the victim beside {k}"))
            continue
        judged = model.neighbours is None or k <= model.neighbours
        mine, theirs = int(r.get("errors", 0)), int(r.get("neighbour_errors", 0))
        detail = f"{mine} of the victim's and {theirs} of the neighbours' failed"
        out.append(_up_to(judged, f"the searches beside {k} answered", mine == theirs == 0, detail))
        whole, detail = _complete(r.get("incomplete") or {})
        out.append(_up_to(judged, f"the victim's answers beside {k} complete", whole, detail))
        for cls in CLASSES:
            name = f"the victim's {cls} beside {k}"
            p50, p99 = r["p50_ms"].get(cls), r["p99_ms"].get(cls)
            if p50 is None or p99 is None:
                out.append(_missing(name))
            else:
                out.append(_up_to(judged, name, *_warm(cls, p50, p99)))
    return out


def _up_to(judged: bool, name: str, ok: bool, detail: str) -> Check:
    """A victim's check, judged up to the model's neighbours and recorded past them."""
    return _check(name, ok, detail) if judged else Check(name, "recorded", detail)


def _ms(value: float | None) -> str:
    return "none answered" if value is None else f"{value:.0f} ms"


def _p99(records: np.ndarray) -> float:
    return float(np.quantile(records, 0.99))


def org_fanout(results: Results, model: Model) -> GateResult:
    """Whole-org searches reaching every shard of the rung, each warm answer complete; the
    whole org has no cold target, so a fully cold answer cut at its deadline is recorded.
    The largest checkpoint at a full shard's rows (`FULL_SHARD_ROWS`), and there each
    class's warm answers complete and its warm p50 and p99 within its targets: an answer cut
    at its deadline came back within it. Each class's warm p99 and the whole org's CPU a
    shard are fitted against a shard's rows over the checkpoints and recorded, no further
    than the full shard.

    Past a full shard an org grows by shards, not by rows a shard, and the rung's 1, 5 and
    8 shards span less than the decade a fit needs, so the org sizes are the model's,
    derived from the CPU a shard: the whole org's CPU a shard at the largest checkpoint at
    or below the model's, and each class's p99 the model derives at the largest org every
    class must hold at within its warm target; its p99s at `ORG_SIZES_PB` are recorded."""
    section = results.get("org_fanout") or {}
    points = sorted(section.get("points") or [], key=lambda p: p["rows"])
    if not points:
        return outcome("org_fanout", [_missing("whole-org searches")])
    org = [p["classes"]["org"] for p in points]
    reached, shards = org[-1]["warm"]["shards"], section.get("shards")
    checks = [
        _check("whole-org searches reach every shard", reached == shards, f"{reached} of {shards}"),
    ]
    short = {
        cache: sum(len(c[cache]["ms"]) - c[cache]["complete"] for c in org)
        for cache in ("warm", "cold")
    }
    checks.append(
        _check("whole-org warm answers complete", short["warm"] == 0, f"{short['warm']} incomplete")
    )
    checks.append(
        Check("whole-org cold answers complete", "recorded", f"{short['cold']} incomplete")
    )
    rows = points[-1]["rows"]
    full = rows >= FULL_SHARD_ROWS
    checks.append(
        _check(
            "the largest checkpoint at a full shard",
            full,
            f"{rows:.3g} rows against {FULL_SHARD_ROWS:.3g}",
        )
    )
    last = points[-1]["classes"]
    whole, detail = _complete(
        {c: len(last[c]["warm"]["ms"]) - last[c]["warm"]["complete"] for c in CLASSES}
    )
    checks.append(_check("warm answers at the largest checkpoint complete", whole, detail))
    for cls in CLASSES:
        checks += _org_class(cls, points)
    checks += _org_cpu(points, model)
    checks += _org_sizes(model)
    then = [] if full else ["run the org leg again until the first namespace's shard is full"]
    then.append(
        "derive the classes at the org sizes again from the measured CPU a shard and "
        "reprice the org-size line from them; an org above it takes the choice between a "
        "whole-org target that grows with the org and a per-org rate of whole-org searches "
        "before it is placed"
    )
    return outcome("org_fanout", checks, then)


def _org_class(cls: str, points: Sequence[Mapping[str, Any]]) -> list[Check]:
    """`cls`'s warm p50 and p99 at the largest checkpoint against its targets, and its warm
    p99 fitted against a shard's rows, recorded."""
    warm = points[-1]["classes"][cls]["warm"]
    name = f"{cls} at the largest checkpoint"
    if not warm["ms"]:
        return [_missing(name)]
    ms = np.asarray(warm["ms"], dtype=np.float64)
    ok, detail = _warm(cls, float(np.quantile(ms, 0.5)), _p99(ms))
    growth = _shard_growth(
        f"{cls} warm p99", points, lambda p: p["classes"][cls]["warm"]["ms"], _p99
    )
    return [_check(name, ok, f"{detail}; shards in scope: {warm['shards']}"), growth]


def _shard_growth(
    name: str,
    points: Sequence[Mapping[str, Any]],
    values: Callable[[Mapping[str, Any]], Sequence[float]],
    statistic: fits.Statistic,
) -> Check:
    """`name`'s fit against a shard's rows over the checkpoints, recorded: its slope and
    interval up to the rows of the largest checkpoint, past which it says nothing."""
    found = [
        fits.Point(fits.SELF_HOSTED, float(p["rows"]), np.asarray(values(p), dtype=np.float64))
        for p in points
    ]
    fit = fits.fit(name, found, statistic=statistic)
    rows = points[-1]["rows"]
    detail = (
        f"b {fit.b} ({fit.interval}) up to {rows:.3g} rows" if fit.b is not None else fit.status
    )
    return Check(f"{name} over a shard's rows", "recorded", detail)


def _org_cpu(points: Sequence[Mapping[str, Any]], model: Model) -> list[Check]:
    """The whole org's CPU a shard at the largest checkpoint at or below the model's, which
    the classes it derives at the org sizes rest on, and its fit over a shard's rows."""
    name = "whole-org CPU a shard"
    cpu = [p["classes"]["org"]["warm"].get("cpu_s") or [] for p in points]
    if not cpu[-1] or any(None in c for c in cpu):
        return [_missing(name)]
    got, line = float(np.mean(cpu[-1])), model.org_cpu_s_a_shard
    found = (
        Check(name, "fail", "the model gives no line")
        if line is None
        else _check(name, got <= line, f"{got:.3f} CPU-s against the model's {line:.3f}")
    )
    growth = _shard_growth(name, points, lambda p: p["classes"]["org"]["warm"]["cpu_s"], fits.mean)
    return [found, growth]


def _org_sizes(model: Model) -> list[Check]:
    """Each class's p99 the model derives at the largest org every class must hold at,
    within its warm target; and at `ORG_SIZES_PB`, recorded."""
    largest = model.largest_org_pb
    if largest is None:
        return [Check("the largest org", "fail", "the model gives no org size")]
    out = []
    for cls in CLASSES:
        derived, line = (model.org_classes.get(largest) or {}).get(cls), TARGETS[cls].warm_p99_ms
        name = f"{cls} at {largest:g} PB, as the model derives it"
        out.append(
            Check(name, "fail", "the model derives none")
            if derived is None
            else _check(name, derived <= line, f"p99 {derived:.0f} ms against {line:.0f}")
        )
    for pb in ORG_SIZES_PB:
        classes = model.org_classes.get(pb) or {}
        detail = ", ".join(
            f"{c} p99 {classes[c]:.0f} ms" if c in classes else f"{c} none" for c in CLASSES
        )
        out.append(
            Check(f"the classes at {pb:g} PB, as the model derives them", "recorded", detail)
        )
    return out


def restore(results: Results, model: Model) -> GateResult:
    """A service of the rung's shards restored and a day of batch log replayed while
    erasures and ingestion go on: serving again within `RESTORE_SERVING_S` of the restore's
    start, a full pooled shard restored as the runbook says serving within it too
    (`_pooled_shard`), each class then within its cold target, no acknowledged write lost
    and no erased row back; with two replicas lost at once, a lost replica serving within
    `REPLICA_SERVING_S`."""
    section = results.get("restore")
    if not section:
        return outcome("restore", [_missing("the restore")])
    pooled, then = _pooled_shard(section.get("pooled") or {})
    serving = _measured_against(
        section.get("serving_s"), RESTORE_SERVING_S, "serving again", " s", above=False
    )
    cold = section.get("cold_p99_ms") or {}
    cold_checks: list[Check] = []
    for cls in CLASSES:
        name, got, line = f"{cls} cold after the restore", cold.get(cls), TARGETS[cls].cold_p99_ms
        if got is None or line is None:
            cold_checks.append(
                _missing(name) if got is None else Check(name, "recorded", f"p99 {got:.0f} ms")
            )
        else:
            cold_checks.append(_check(name, got <= line, f"p99 {got:.0f} ms against {line:.0f}"))
    lost = _nothing_lost(section)
    replica = _measured_against(
        section.get("replica_serving_s"),
        REPLICA_SERVING_S,
        "a lost replica serving",
        " s",
        above=False,
    )
    # A smaller shard restores sooner, but brings back no write the restore lost. A count
    # never measured fails too, yet shows no loss.
    if any(c.verdict == "fail" for c in (serving, *cold_checks, replica)):
        then.append(RESTORE_FITS)
    if section.get("acknowledged_lost") or section.get("erased_back"):
        then.append(RESTORE_LOST)
    return outcome("restore", [serving, *pooled, *cold_checks, *lost, replica], then)


POOLED_FIGURES = (
    "serving_s",
    "recount_range_s",
    "concurrency",
    "recount_postings",
    "recount_vcpu",
    "recount_thread_postings_per_s",
)
POOLED_SETUP = (
    "chunks",
    "largest_namespace_postings",
    "recount_vcpu",
    "pg_pool_max_size",
    *POOLED_RUN,
)


def _pooled_shard(pooled: Mapping[str, Any]) -> tuple[list[Check], list[str]]:
    """One full pooled shard the leg restores (`pooled`), run as the runbook says
    (`_pooled_run`), serving again within `RESTORE_SERVING_S` of its restore's start, and
    its remedies. Its recount's ranges share the restore's `concurrency` slots with its
    namespaces' other steps, so the recount's share of the time is its ranges' summed
    seconds (`recount_range_s`) over `concurrency`, and its other steps take `serving_s`
    less that share. The detail sets the recount's rate in its share beside the rate its
    word postings need in what the other steps leave of the bound, and the vCPU in all that
    rate takes at the measured rate a thread. A run set up otherwise is to be run again. A
    late shard's remedy names the part that overran: more statements at once when the vCPU
    the recount ran on give the needed rate, and otherwise the other steps, which no recount
    on the runbook's compute makes up for."""
    run = _pooled_run(pooled)
    name = "a full pooled shard serving again"
    if any(not pooled.get(k) for k in POOLED_FIGURES):
        return [run, _missing(name)], [POOLED_AGAIN] if run.verdict == "fail" else []
    serving_s = pooled["serving_s"]
    recount_s = pooled["recount_range_s"] / pooled["concurrency"]
    postings, vcpu = pooled["recount_postings"], pooled["recount_vcpu"]
    per_thread = pooled["recount_thread_postings_per_s"]
    other_s = serving_s - recount_s
    left = RESTORE_SERVING_S - other_s
    detail = (
        f"{serving_s:,.1f} s against {RESTORE_SERVING_S:,.1f} s; its recount "
        f"{postings / recount_s:,.0f} postings a second"
    )
    needed_vcpu = math.inf
    if left > 0:
        needed = postings / left
        needed_vcpu = math.ceil(needed / per_thread)
        detail += (
            f" against {needed:,.0f} needed: its {postings:,.0f} postings in the {left:,.0f} s "
            f"its other steps leave; at {per_thread:,.0f} postings a second a thread that "
            f"takes {needed_vcpu:,} vCPU in all, and the recount ran on {vcpu:g}"
        )
    else:
        detail += f" on {vcpu:g} vCPU, but its other steps take {other_s:,.0f} s"
    check = _check(name, serving_s <= RESTORE_SERVING_S, detail)
    if run.verdict == "fail":
        then = [POOLED_AGAIN]
    elif check.verdict == "pass":
        then = []
    elif needed_vcpu <= vcpu:
        then = [f"more of the recount's statements at once: {RECOUNT_LEVER}", RESTORE_FITS]
    else:
        steps = f"{other_s:,.0f} s of {RESTORE_SERVING_S:,.0f} s: {POOLED_STEPS}"
        then = [f"find which of the pooled shard's other steps run long, {steps}", RESTORE_FITS]
    return [run, check], then


def _pooled_run(pooled: Mapping[str, Any]) -> Check:
    """The pooled shard's chunks at least a full shard's, none of its namespaces over
    `POOLED_NAMESPACE_POSTINGS` word postings, its recount on `RECOVERY_VCPU` or more, its
    namespaces and recount settings `POOLED_RUN`'s, and the restoring process's Postgres
    pool at least `concurrency`, since the restore brings back no more namespaces at once
    than the pool holds: run another way, the layout or the compute would decide its serving
    check."""
    name = "a pooled shard restored as the runbook says"
    if any(not pooled.get(k) for k in POOLED_SETUP):
        return _missing(name)
    namespaces = pooled["namespaces"]
    detail = (
        f"{pooled['chunks']:,.0f} chunks in {namespaces:,.0f} "
        f"namespace{'' if namespaces == 1 else 's'} of at most "
        f"{pooled['largest_namespace_postings']:,.0f} word postings, ranges of "
        f"{pooled['range_postings']:,.0f} postings, {pooled['concurrency']:,.0f} at once, a "
        f"Postgres pool of {pooled['pg_pool_max_size']:,.0f}, on {pooled['recount_vcpu']:g} vCPU"
    )
    ok = (
        pooled["chunks"] >= FULL_SHARD_ROWS
        and pooled["largest_namespace_postings"] <= POOLED_NAMESPACE_POSTINGS
        and pooled["recount_vcpu"] >= RECOVERY_VCPU
        and pooled["pg_pool_max_size"] >= pooled["concurrency"]
        and all(pooled[k] == v for k, v in POOLED_RUN.items())
    )
    if ok:
        return Check(name, "pass", detail)
    return Check(name, "fail", f"{detail}, where the runbook says {POOLED_RUNBOOK}")


def _nothing_lost(section: Mapping[str, Any]) -> list[Check]:
    return [
        _zero(name, section.get(key))
        for key, name in (
            ("acknowledged_lost", "acknowledged writes lost"),
            ("erased_back", "erased rows back"),
        )
    ]


def _zero(name: str, got: int | None) -> Check:
    """A count that must be 0."""
    return _missing(name) if got is None else _check(name, got == 0, str(got))


def _true(name: str, got: bool | None) -> Check:
    return _missing(name) if got is None else _check(name, bool(got))


def backup(results: Results, model: Model) -> GateResult:
    """A namespace of the rung restored and its batch log replayed within `RECOVERY_HOURS`,
    nothing acknowledged lost and nothing erased back, and a full shard's recovery from the
    measured copy, postings rebuild and merge rates within the same hours."""
    section = results.get("backup")
    if not section:
        return outcome("backup", [_missing("the restore of a namespace")])
    checks = [
        _measured_against(
            section.get("hours"), RECOVERY_HOURS, "restore and replay", " h", above=False
        ),
        *_nothing_lost(section),
        _measured_against(
            section.get("shard_recovery_hours"),
            RECOVERY_HOURS,
            "a full shard's recovery",
            " h",
            above=False,
        ),
    ]
    return outcome("backup", checks, ["more restore parallelism"])


# --- rung H3 ------------------------------------------------------------------------------
def moves(results: Results, model: Model) -> GateResult:
    """Rung H3's moves section: a whole namespace's write pause against `MOVE_PAUSE_S`; a
    split's against `SPLIT_PAUSE_S`, its recount's rate recorded and every erasure its pause
    met finished; and the move cases' losses and waits."""
    section = results.get("moves")
    if not section:
        return outcome("moves", [_missing("the moves")])
    target = section.get("target_lost") or {}
    org = section.get("org_move") or {}
    recount = section.get("split_recount_postings_per_s")
    pause = _measured_against(
        section.get("write_pause_s"),
        MOVE_PAUSE_S,
        "a whole namespace's write pause",
        " s",
        above=False,
    )
    split_pause = _measured_against(
        section.get("split_pause_s"), SPLIT_PAUSE_S, "a split's write pause", " s", above=False
    )
    erasures = _zero(
        "erasures during a split's pause left unfinished", section.get("split_erasures_unfinished")
    )
    cases = [
        _zero("a move, then its target lost and restored", target.get("acknowledged_lost")),
        _zero("an org move across the authority switch", org.get("acknowledged_lost")),
        _zero("held versions after the org move", org.get("held_versions_lost")),
        _true("a per-org restore during step 9 waits it out", section.get("restore_waited")),
    ]
    rate = (
        _missing("a split's recount rate")
        if recount is None
        else Check("a split's recount rate", "recorded", f"{recount:,.0f} postings a second")
    )
    then: list[str] = []
    if split_pause.verdict == "fail":
        then.append(
            f"the split's target given writer replicas of {RECOVERY_VCPU} vCPU in all before "
            "its step 4, and its move run with knowledge_content_recount_now_concurrency at "
            f"its default {POOLED_RUN['concurrency']}"
        )
    if erasures.verdict == "fail":
        then.append("find why an erasure during the split's pause did not finish")
    if any(c.verdict == "fail" for c in (pause, *cases)):
        then += [
            "another delta pass before the leases",
            "the source copy is kept until the target's next verified backup",
        ]
    return outcome("moves", [pause, split_pause, rate, erasures, *cases], then)


def org_deletion(results: Results, model: Model) -> GateResult:
    """Rung H3's org deletion section: each of `ORG_DELETION_TIMES` recorded, and the hits
    served after the key commit and the replicas still caching at done judged."""
    section = results.get("org_deletion")
    if not section:
        return outcome("org_deletion", [_missing("the org deletion")])
    checks = [
        _missing(name)
        if section.get(key) is None
        else Check(name, "recorded", f"{section[key]:,.0f} s")
        for key, name in ORG_DELETION_TIMES
    ]
    checks.append(_zero("hits served after the key commit", section.get("served_after_unreadable")))
    name = "every dedicated replica's cache empty at done"
    cached: Mapping[str, int] = section.get("cached_bytes_at_done") or {}
    full = sorted(replica for replica, n in cached.items() if n)
    detail = f"still cached on {', '.join(full)}" if full else f"{len(cached)} replicas"
    checks.append(_check(name, not full, detail) if cached else _missing(name))
    return outcome(
        "org_deletion",
        checks,
        [
            "fix the org deletion's step that missed: the key step's commit leaves nothing "
            "to serve, and the shard step reports done only once every replica's cache is "
            "empty"
        ],
    )


def generator_bytes(results: Results, model: Model) -> GateResult:
    """The `growth` command's generator section: at every checkpoint both of H1's sources
    were measured at, each of `BYTES_TABLES`' compressed bytes a row (`bytes_a_row`) from
    the generator no more than `BYTES_BAND` under the real corpus's. One-sided: H3's lines
    are an upper limit, the write pause, and recorded times, which a heavier load can only
    fail falsely. The rig's checks (`RECORDED_RIG_CHECKS`) and H1's slope check are recorded
    beside it, not required: the generator is load, not evidence."""
    section = results.get("generator") or {}
    measured: dict[tuple[str, float], dict[str, Mapping[str, Any]]] = {}
    for row in section.get("tables") or []:
        if row["rung"] == "H1":
            measured.setdefault((row["source"], row["n"]), {})[row["table"]] = row
    generated = {n for source, n in measured if source == fits.GENERATOR}
    real = {n for source, n in measured if source == fits.SELF_HOSTED}
    shared = sorted(generated & real)
    checks = [] if shared else [Check("bytes a row", "fail", "no checkpoint both measured")]
    for n in shared:
        got = bytes_a_row(measured[fits.GENERATOR, n])
        want = bytes_a_row(measured[fits.SELF_HOSTED, n])
        for table in BYTES_TABLES:
            per = "head" if table == "heads" else "chunk"
            name = f"{table}: bytes a {per} at {n:.3g} chunks"
            if table not in got or table not in want:
                checks.append(_missing(name))
                continue
            floor = (1 - BYTES_BAND) * want[table]
            detail = (
                f"{got[table]:,.1f} against {floor:,.1f}, {BYTES_BAND * 100:g}% under the "
                f"real corpus's {want[table]:,.1f}"
            )
            checks.append(_check(name, got[table] >= floor, detail))
    for key, names in RECORDED_RIG_CHECKS:
        found = {c["name"]: c for c in section.get(key) or []}
        checks += [_beside(name, found.get(name)) for name in names]
    checks.append(_beside(GENERATOR_SLOPE, section.get("slope")))
    return outcome(
        "generator",
        checks,
        [
            "the generator's rows are lighter than real ones: H3's lines would pass on a "
            "lighter load than real rows give"
        ],
    )


def bytes_a_row(tables: Mapping[str, Mapping[str, Any]]) -> dict[str, float]:
    """Each table's compressed bytes a row of what it holds rows of. For `heads` that is a
    head, one a document version. For the others it is a chunk, counted as a `vectors` row.
    H3 is sized in documents, so a head's bytes are divided by heads, not by chunks: the two
    corpora need not give a document the same number of chunks. A table whose divisor is
    zero is left out."""
    chunks = tables["vectors"]["rows"] if "vectors" in tables else 0
    out = {}
    for table, row in tables.items():
        rows = row["rows"] if table == "heads" else chunks
        if rows:
            out[table] = row["bytes"] / rows
    return out


def _beside(name: str, found: Mapping[str, Any] | None) -> Check:
    """A check the generator gate records beside its own, with the verdict it had."""
    if found is None:
        return Check(name, "recorded", "not measured")
    detail = found["detail"]
    return Check(name, "recorded", f"{found['verdict']}: {detail}" if detail else found["verdict"])


def control_cell_statements(results: Results, model: Model) -> GateResult:
    """At H3, the statements per op as at every rung, and the control cell's cost of each
    of `CONTROL_CELL`, its statements a second and CPU a statement, recorded beside the
    model's estimate: the cells' Postgres sizing follows them."""
    checks = list(statements(results, model).checks)
    cell = results.get("control_cell") or {}
    for kind in CONTROL_CELL:
        name, got = f"control cell: {kind}", cell.get(kind)
        if got is None:
            checks.append(_missing(name))
            continue
        line = model.control_cell_ms.get(kind)
        detail = f"{got['per_s']:,.0f} a second, {got['cpu_ms']:g} ms of CPU each"
        if line is None:
            detail += ", no estimate in the model"
        else:
            detail += f" against the estimate's {line:g} ms"
        checks.append(Check(name, "recorded", detail))
    return outcome("statements", checks, ["fix the change that added statements"])


def spend(rung: str, results: Results, model: Model) -> GateResult:
    """A hosted rung's spend, summed over every run of it whose results the judge reads and
    the hours its services were kept for its suites, recorded beside its line: the rung's
    report sets the two side by side, and a rung that logged none fails as not measured."""
    found = results.get("spend") or []
    if not found:
        return outcome("spend", [_missing("spend")])
    line = model.spend.get(rung)
    beside = f" against the line's ${line:,.0f}" if line is not None else ", no line in the model"
    dollars, hours = sum(s["dollars"] for s in found), sum(s["hours"] for s in found)
    parts = "; ".join(f"{s.get('what', 'a run')}: ${s['dollars']:,.0f}" for s in found)
    detail = f"${dollars:,.0f} over {hours:.1f} h{beside} ({parts})"
    return outcome("spend", [Check("spend", "recorded", detail)])


Line = Callable[[Results, Model], GateResult]
LINES: dict[str, Line] = {
    "end_to_end": end_to_end,
    "cold": cold,
    "keyed_reads": keyed_reads,
    "transitions": transitions,
    "write_chain": write_chain,
    "get": get,
    "vector_growth": vector_growth,
    "exhaustive": exhaustive,
    "lexical": lexical,
    "cost": cost,
    "latency": latency,
    "answers": answers,
    "embedder": embedder,
    "statements": statements,
    "clickhouse_only": clickhouse_only,
    "leakage": leakage,
    "faults": faults,
    "erasure_lookup": erasure_lookup,
    "filtered_rows": filtered_rows,
    "landed": landed,
    "visibility": visibility,
    "permissions": permissions,
    "erasure_passes": erasure_passes,
    "migration": migration,
    "org_fanout": org_fanout,
    "restore": restore,
    "backup": backup,
    "moves": moves,
    "org_deletion": org_deletion,
    "generator": generator_bytes,
}
# A gate whose line differs on a rung: its line there.
RUNG_LINES: dict[tuple[str, str], Line] = {
    ("vector_growth", "H1"): hosted_vector_growth(SLICE_REACH["H1"], generator=True),
    ("latency", "H1"): hosted_latency,
    ("answers", "H1"): hosted_answers,
    ("embedder", "H1"): hosted_embedder,
    ("vector_growth", "H2"): hosted_vector_growth(SLICE_REACH["H2"], generator=False),
    ("latency", "H2"): peak_latency,
    ("statements", "H3"): control_cell_statements,
}


def line_of(gate: str, rung: str) -> Line:
    return RUNG_LINES.get((gate, rung)) or LINES[gate]


# --- the rungs ----------------------------------------------------------------------------
@dataclass(frozen=True)
class Need:
    """A capability a rung or a gate needs from the build, and the module whose presence
    marks it; None for one no build has yet."""

    label: str
    module: str | None

    def held(self) -> bool:
        if self.module is None:
            return False
        try:
            return importlib.util.find_spec(self.module) is not None
        except ModuleNotFoundError:
            return False


SHARD_SEARCH = Need("one candidate statement a shard", "server.knowledge.app.content_search")
TRAINING = Need("IVF lists trained on the shards", "server.knowledge.app.vector_training")
MASKING = Need("the masking and compaction passes", "server.erasure.app.content_masking")
BACKUPS = Need("content shards' backup and restore", "server.knowledge.app.content_restore")
PERMISSION_FEEDS = Need("permission feeds with evidence", "server.knowledge.app.permission_feeds")
# The compaction pass belongs to MASKING, so org deletion on content shards marks this one.
ERASURE_AT_SCALE = Need("erasure at petabyte scale", "server.erasure.app.org_delete_content")
CUTOVER_COPY = Need("the content tier's cutover run", "server.knowledge.app.content_cutover_run")
# No op routes a search to the content shards yet; the change that routes them names its
# module here.
CUTOVER = Need("the content tier serving searches", None)
MOVES = Need("dedicated shards and namespace moves", "server.knowledge.app.content_move")


@dataclass(frozen=True)
class Gate:
    name: str
    rungs: tuple[str, ...]
    needs: tuple[Need, ...] = ()
    elsewhere: str = ""  # a gate another harness reports; the rung points to it
    # The rungs whose figures for it come from the generator's corpus, which is load there,
    # not evidence: its line runs and its checks are recorded (`as_load`), but those of
    # `judged`, which read no neighbourhood.
    load: tuple[str, ...] = ()
    judged: tuple[str, ...] = ()


GATES = {
    g.name: g
    for g in (
        Gate("end_to_end", ("L",), load=("L",), judged=(LISTS_PROBED, INGESTING)),
        Gate("cold", ("L",), load=("L",), judged=(COLD_ORG,)),
        Gate("keyed_reads", ("L",)),
        Gate("transitions", ("L",)),
        Gate("write_chain", ("L",)),
        Gate("get", ("L",)),
        Gate("vector_growth", ("L", "H1", "H2")),
        Gate("exhaustive", ("L", "H1"), load=("L",)),
        Gate("answers", ("L", "H1")),
        Gate("latency", ("L", "H1", "H2"), load=("L",)),
        Gate("lexical", ("L", "H2"), load=("L",)),
        Gate("embedder", ("L", "H1")),
        Gate("cost", ("L", "H2"), load=("L",)),
        Gate("statements", ("L", "H1", "H2", "H3")),
        Gate("clickhouse_only", ("L",)),
        Gate("leakage", ("L", "H1", "H2", "H3")),
        Gate("faults", ("L", "H1", "H2", "H3")),
        Gate("erasure_lookup", ("L",), (MASKING,)),
        Gate("dimensions", ("L",), elsewhere="bench/prefix_dims.py"),
        Gate("vocabulary", ("L",), elsewhere="bench/glossary_retrieval.py"),
        Gate("filtered_rows", ("H1", "H2")),
        Gate("landed", ("H1", "H2")),
        Gate("visibility", ("H1",)),
        Gate("permissions", ("H1",), (PERMISSION_FEEDS,)),
        Gate("erasure_passes", ("H1",), (MASKING, ERASURE_AT_SCALE)),
        Gate("migration", ("H1",), (CUTOVER_COPY,)),
        Gate("org_fanout", ("H2",)),
        Gate("restore", ("H2",), (BACKUPS,)),
        Gate("backup", ("H2",), (BACKUPS,)),
        Gate("moves", ("H3",), (MOVES,)),
        Gate("org_deletion", ("H3",), (MOVES, ERASURE_AT_SCALE)),
        Gate("generator", ("H3",)),
    )
}

# The leakage suite's cases: two orgs on one pooled shard and on two dedicated shards
# everywhere; the pooled per-org restore once backups exist, from H2.
LEAKAGE_BASE = ("two orgs on one pooled shard", "two orgs on two dedicated shards")
LEAKAGE_RESTORE = "one org restored while the other writes"


@dataclass(frozen=True)
class Rung:
    name: str
    documents: int
    chunks: int
    hosted: bool
    needs: tuple[Need, ...]
    leakage: tuple[str, ...]

    @property
    def gates(self) -> tuple[str, ...]:
        return tuple(g.name for g in GATES.values() if self.name in g.rungs)


_L_NEEDS = (SHARD_SEARCH, TRAINING)
_H1_NEEDS = _L_NEEDS
# H2 restores, erases and backs up while it serves.
_H2_NEEDS = (*_H1_NEEDS, MASKING, ERASURE_AT_SCALE, BACKUPS)
# H3 also masks under a hold in its org move and deletes an org, after the cutover.
_H3_NEEDS = (*_H2_NEEDS, CUTOVER, MOVES)
RUNGS = {
    "L": Rung("L", 10**6, 8_600_000, False, _L_NEEDS, LEAKAGE_BASE),
    "H1": Rung("H1", 10**8, 860_000_000, True, _H1_NEEDS, LEAKAGE_BASE),
    "H2": Rung("H2", 10**9, 8_600_000_000, True, _H2_NEEDS, (*LEAKAGE_BASE, LEAKAGE_RESTORE)),
    "H3": Rung("H3", 10**10, 86_000_000_000, True, _H3_NEEDS, (*LEAKAGE_BASE, LEAKAGE_RESTORE)),
}


def refusal(rung: Rung) -> str | None:
    """Why `rung` cannot start on this build: the capabilities it needs and lacks."""
    lacking = [n.label for n in rung.needs if not n.held()]
    return f"rung {rung.name} needs {', '.join(lacking)}" if lacking else None


def hosted_refusal(rung: Rung, endpoints: Mapping[str, str], approved: bool) -> str | None:
    """Why a hosted rung may not start: no endpoints for its services, or no approval of its
    spend. A local rung needs neither."""
    if not rung.hosted:
        return None
    if not endpoints:
        return f"rung {rung.name} runs on services of its own: name their endpoints"
    if not approved:
        return f"rung {rung.name} spends on hosted services: it needs the spend's approval"
    return None


def plan(rung: Rung) -> tuple[list[str], list[tuple[str, str]], list[tuple[str, str]]]:
    """The gates `rung` judges on this build, the ones held back with what they wait for,
    and the ones another harness reports, with where."""
    runs, held, elsewhere = [], [], []
    for name in rung.gates:
        g = GATES[name]
        if g.elsewhere:
            elsewhere.append((name, g.elsewhere))
            continue
        lacking = [n.label for n in g.needs if not n.held()]
        if lacking:
            held.append((name, ", ".join(lacking)))
        else:
            runs.append(name)
    return runs, held, elsewhere


def judge(rung: Rung, results: Results, model: Model) -> list[GateResult]:
    """Every gate of `rung` on its recorded `results`: a line's verdict, a load gate's line
    recorded (`as_load`), a held-back gate as held, and one another harness reports as
    recorded."""
    runs, held, elsewhere = plan(rung)
    out = []
    for name in runs:
        found = line_of(name, rung.name)(results, model)
        gate = GATES[name]
        out.append(as_load(found, gate.judged) if rung.name in gate.load else found)
    out += [
        GateResult(name, "held", (Check(name, "held", f"waits for {why}"),)) for name, why in held
    ]
    out += [
        GateResult(name, "recorded", (Check(name, "recorded", f"reported by {where}"),))
        for name, where in elsewhere
    ]
    if rung.hosted:
        out.append(spend(rung.name, results, model))
    return out


def as_load(found: GateResult, judged: Collection[str] = ()) -> GateResult:
    """A load gate's line. Every check is recorded with the verdict its line gave, after
    `LOAD`, so its figures never fail the rung, measured or not; the checks `judged` names,
    which read no neighbourhood, keep their verdict. The line's remedies follow its figures'
    fails, so none follows here."""
    checks = [c if c.name in judged else _load_check(c) for c in found.checks]
    return outcome(found.gate, checks)


def _load_check(c: Check) -> Check:
    if c == _missing(c.name):
        return Check(c.name, "recorded", f"{LOAD}; not measured")
    detail = f"{LOAD}; {c.verdict}" + (f": {c.detail}" if c.detail else "")
    return Check(c.name, "recorded", detail)


def rung_verdict(results: Sequence[GateResult]) -> Literal["pass", "fail"]:
    return "fail" if any(r.verdict == "fail" for r in results) else "pass"

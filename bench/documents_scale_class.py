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
(`REFERENCE_SHAPE`), and `--drill-report`, the report of a passed `loom restore-drill
run` of the class-run deployment at its class by the build the server serves
(`drill_report`). Another `--shape`, or a drill report that is missing, is no such
report, or is of another class, of a drill that did not pass or of another build, stops
the run before any leg (exit 3). The report's header records the class, the reference
shape, the corpus, its width and rows, the server's build and version and the spend:
the provider cost of the bench org's calls since the start, the compute at
`--compute-usd-per-hour` over the run's hours, and the cap. Once the spend reaches
`--spend-cap-usd` the leg in progress stops, and its row and every later one are
withheld. With `--admission` the report's `admission` also carries each target a
capacity class publishes (`server/core/capacity_class.py`) with the figure that
measured it (`SOURCES`), a leg's row or a load mix entry's worst over the legs it ran
beside but the failover leg (the report's `mix`), and whether it meets it, the verdict of
each leg that runs at the class (`class_legs`, the extra legs included), the worst of its
rows that count, the memory authorities a passing failover row proved, and the restore
drill's recovery time against its bound, reset count and rebuild per vector class
(`drill_block`), with the run's verdict. It is admissible only when every one of those
legs passed, every target was measured and met, a failover row passed on each memory
authority, the run passed (no setting a sweep left moved, none that `--apply-settings`
could not store) and the drill passed; the run then prints the `capacity_class` value a
platform admin sets, and otherwise the targets, legs, authorities, run verdict and drill
that keep it from admitting its class. The bench never sets it.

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
  recall rules; the other arms are reported, and do not count. A `10m` run leaves it
  out, and refuses it when `--leg` names it.
- `stored-bytes`: the documents harness's leg of that name, on the load mix's store.
- `lexical`: keyword searches of the largest documents scope, past the pruning
  threshold, beside the mix, against their p95 and CPU bars; and each query's top 50
  against the same search with every posting scored, run alone with the threshold
  raised out of reach. Queries of the scope's most posted terms must come back capped.
- `literal`: the plan of a literal filter on each part of the largest documents scope
  must skip granules through the content text index, and literal searches beside the
  mix must read it, against their p95 bar.
- `cold`: graph, clusters and scan scopes searched beside the mix, the scan scope the
  largest the class reads codes first, warm, then after the restart hook restarted one
  replica and then every replica at once: per method, the p95 and CPU over the phase,
  and those of the searches that read a cold graph; the warm-up time of every ready
  graph scope, searched or not, the disk reads, and the page-cache share the most
  searched namespaces' vectors need. The warm baseline stores `vector_cold_read_ms`
  above its highest p99 of a search's slowest vector statement, and the restarts run
  with that value in force.
- `backfill`: an hour of documents at a hundred thousand an hour beside the mix into a
  new namespace set to `hnsw` before its first write: the rate, its one build through
  the staging table during the writes, the other graphs left intact and searched within
  their bar, and the merge CPU of a steady write after. The namespace is erased when the
  leg ends.

The `cold` and `backfill` legs wait for passes of the vector index worker, which builds
graphs and warms them again after a restart: both are withheld while no process runs it.

The legs that search through the server read each answer's `vector_methods` and
`vector_index_skipped`: a search the graph or the clusters did not rank measured the
scan, and withholds the sweep or rung it belongs to (in the filter sweep, a filter that
keeps too few of the graph's rows reads the scan as asked). A set of a method waits
until the scope serves it and its build is ready; a scope that keeps serving another
method withholds the leg. An exact search that returns nothing for a probe withholds
its leg.

Three more legs run only when `--leg` names them (`EXTRA_LEGS`, in
`bench/documents_scale_governance.py`), each beside the mix with one row:

- `failover` (`--shape-file`): a Loom server, a source worker, a replica and a zone
  stopped in turn through the shape file's actions, zone-loss races of a revocation and
  a grant, required read receipts with a replica stopped, and restrictive changes on two
  replicas.
- `labelled`: derived-shadow rows at 10% and 50% of each target, and the revoke of a
  grant to everyone behind them.
- `governance` (`--plan-rates`): the erasures, exports, evidence pack and audit chain at
  the class's size. It erases the largest collection, so it runs last.

`--leg per-item` runs the documents load test's per-item arm
(`bench/documents_scale_per_item.py`) beside the mix, through `run_arm`, and stores its row
as the arm returns it (`ARM_LEGS`). It is not a leg of the class: `--leg all` leaves it out
and an admission never needs it, while a run that names it counts its row as any other.
Its people sign in through the identity provider the run serves on `--idp-host` and
`--idp-port`, which the deployment's `oidc_issuer` names, with the same sign-in settings as
the load test's. It needs the ClickHouse authority, so on a Postgres-authority deployment
`--leg per-item` refuses the setup (exit 2) before any leg runs.

`--leg all` runs every leg that runs at the class, these included; a run without them
admits no class. The failover leg proves the memory authority of the deployment it runs
against, so a class is admitted by two admission runs, one against a deployment of each
authority: the second names the first's report with `--other-authority-report`, and its
admission needs a passing failover row of each authority (`proved_authorities`). The
first's row counts only when its report holds what the second holds itself to: the
class, a corpus that admits, the reference shape, the build the second's server serves,
every leg of the class passed (`class_legs_pass`), every target met, a passing run
verdict, and in its `admission` block a passed restore drill by that build other than
the one the second read (`other_refusals`). It must be another drill because what a
drill restores and times depends on the authority: on a ClickHouse authority deployment
it restores and times the memory authority's own store, and on a Postgres one it
reconciles the restored ClickHouse against a copy of the Postgres it does not restore.
The first run, with no other report, exits 3. The admission block's `needs` names each
authority not proved, then why the other report proved none this run lacks.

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

The restart hook. `--restart-command` is the operator's shell command, run through a
shell once per name of `--replicas` with `{replica}` replaced by the name, shell-quoted,
as the load mix runs its own: it must restart that ClickHouse replica, drop its host's
page cache, and exit 0 once ClickHouse answers again. A hook still running after
`--cold-wait-s` is stopped with every process it started, and fails its phase. The bench
takes the names from `--replicas` alone, never from the cluster. Without both, the cold
rows are withheld; a command without `{replica}`, or either flag without the other,
refuses the setup.

The legs read `system.query_log` and `system.part_log` over every replica of the
server's cluster (`ch_cluster`), since a statement or a merge is logged on the replica
that ran it; with no cluster the bench's ClickHouse knows, the connected server's alone.

After the legs, the report's `admission` lists every row's verdict, the settings a
sweep left moved and the memory authorities a passing failover row proved;
`class_legs_pass` is true only when every leg that runs at the class (`class_legs`), the
extra ones included, ran on an admitting corpus, every row that counts passed and no
setting was left moved. It does not admit the class: only an admission run's
`admissible` does. A row that does not count says `applies: false`: it has nothing to
measure in this build, or compares with no bar.

Exit 0 when every row that counts passes, 1 on a failed or unresolved row or a setting
left moved, 2 when the server, a token or the store refuses the setup, 3 for a refused
admission, a withheld run or a run in which no row counts. A row that does not count
leaves the exit status alone. An `--admission` run whose block is not admissible exits 3
whatever its rows.
`--dry-run` sends no request: it prints the legs in order, the corpus admission and each
precondition it can read offline (the legs asked run at the class, the restart hook's
flags, the tokens file, the server URL, the shape file, the earlier reports, an
admission run's shape and restore drill but for its build, the ops the extra legs need),
and exits 0 when each holds, else 3. With `--admission` it also prints a "cannot admit"
line for a leg of the class it would not run, no restart hook, a missing
`--other-authority-report`, one the run would refuse (its build compared with the
drill's) or one that proves the memory authority the shape file names; these leave the
exit status alone, since the first of a class's two runs has no other report.

    PYTHONPATH=$PWD .venv/bin/python bench/documents_scale_class.py --capacity-class 10m \\
        --corpus <listed> --corpus-dir <dir> --dim <width> --spend-cap-usd 1500 \\
        --tokens tokens.json --admission --drill-report drill.json --leg all \\
        --shape-file shape.json --plan-rates earlier.json \\
        --restart-command '<hook> {replica}' --replicas <a>,<b>,<c> \\
        --host-memory-gb <gb> --other-authority-report other-authority.json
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
import signal
import statistics
import subprocess
import sys
import threading
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, get_args

import httpx
from clickhouse_connect.driver.exceptions import ClickHouseError

from bench import documents_scale as ds
from bench import documents_scale_arms as arms
from bench import documents_scale_corpus as cf
from bench import documents_scale_load as dsl
from bench import documents_scale_per_item as dpi
from bench import vector_loaded_bytes as vlb
from bench._gate import Verdict, worst
from bench.documents_scale_remedy import probe_recalls
from bench.scale_load import (
    BASE_TS,
    EMBED_MODEL,
    LOGGED_SINCE,
    LOGGED_UNTIL,
    LoopResult,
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
from server.cli._model_files import read_model
from server.cli.restore_drill import DrillReport
from server.code.app.search.state import _POOL as CODE_POOL
from server.core import capacity_class
from server.core.backup_groups import CapacityClass
from server.core.bm25 import MIN_TERM_LEN, words_sql
from server.core.ch_errors import error_code
from server.core.event_source import ALL_EVENTS
from server.core.leg_work import SearchLeg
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
from server.knowledge.domain.bm25_prune import POSTINGS_PER_BLOCK
from server.knowledge.domain.search_match import inner_tokens
from server.knowledge.domain.vector_index import CANDIDATE_SPARE_KEYS, DOCUMENT_INDEX
from server.knowledge.store import vector_copy
from server.memory.app.retrieval.fact_sql import fact_limit
from server.memory.domain.vector_index import MEMORY_INDEX, fact_candidates
from server.memory.store import vector_index as memory_graph

if TYPE_CHECKING:
    from tests.integration._fake_idp import FakeIdP

CAPACITY_CLASSES: Final[tuple[CapacityClass, ...]] = get_args(CapacityClass)


@dataclass(frozen=True)
class ClassSize:
    """A capacity class: the vectors it holds, its largest collection and namespaces."""

    vectors: int
    largest: int
    namespaces: int


def _size(bounds: capacity_class.ClassBounds) -> ClassSize:
    assert bounds.largest_collection is not None and bounds.namespaces is not None, bounds
    return ClassSize(bounds.vectors, bounds.largest_collection, bounds.namespaces)


CLASS_SIZES: Final[Mapping[CapacityClass, ClassSize]] = MappingProxyType(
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
# The most hits a search may ask for: the page the exhaustive pass asks for.
TOP_K_MAX_SETTING: Final = "search_top_k_max"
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
# vector leg's bar while graphs are cold.
COLD_RATE: Final = 4.0
COLD_BASELINE_S: Final = 300.0
COLD_SAMPLE_S: Final = 5.0
COLD_P95_MS: Final = 1000.0
COLD: Final = "cold"
# The cold leg's restart rows (`cold_phases`).
COLD_RESTARTS: Final = ("one-replica", "every-replica")
# The server time from which a vector statement names its search's tier cold: stored
# above the warm baseline's highest p99 of a search's slowest vector statement, times the
# margin and rounded up to the step.
COLD_READ_SETTING: Final = "vector_cold_read_ms"
COLD_READ_MARGIN: Final = 1.5
COLD_READ_STEP: Final = 10
_VECTOR_LEG: Final[SearchLeg] = "knowledge_vector"
# The word each statement of a search's vector leg carries in its log comment.
VECTOR_LEG_WORD: Final = f"leg:{_VECTOR_LEG}:"
NO_HOOK: Final = "no restart hook"
HOT_SHARE: Final = 0.8  # the most searched namespaces taking this share are the hot ones
# The load mix's own back-fill stream at its design rate, the back-fill leg's rate too.
MIX_BACKFILL_DOCS_PER_S: Final = dsl.BACKFILL_DOCS_PER_HOUR / 3600
# The latencies of each load mix entry that the report's `mix` keeps the worst of.
MIX_LATENCIES: Final = ("p95_ms", "p99_ms")
# The verdicts of a mix entry's windows that let a target read it once one window passed
# it: a window too short to bound the entry's bar is `unresolved` whatever the server
# does, as `CONCURRENCY_MIX_S` is for each entry a target reads.
MIX_HOLDS: Final = frozenset({"pass", "unresolved"})
# The back-fill leg: its length, the searches of the other graph scope and their bar, the
# samples, the window a graph read must show in, and the steady write.
BACKFILL_S: Final = 3600.0
BACKFILL_SEARCH_RATE: Final = 1.0
BACKFILL_SAMPLE_S: Final = 60.0
SEARCH_P95_MS: Final = 1500.0
GRAPH_WINDOW_S: Final = 300
STEADY_S: Final = 1800.0
# The seeds of the back-fill's and the steady write's text: the steady write replaces
# documents at the back-fill's addresses, so its text must differ.
BACKFILL_SEED: Final = "backfill"
STEADY_SEED: Final = "steady"
NO_COPY_BACKFILL: Final = "no copy back-fill in this build: nothing to upgrade"
UNSTAGED: Final = "the build staged no row: it ran before the first write landed"
BACKFILL_ROWS: Final = ("writes", "search", "intact", "build", "merge")
# The load mix's corpus an admission run measures beside: the reference shape.
REFERENCE_SHAPE: Final = "full"


class SetupRefused(Exception):
    """The server, a token or the store refuses the run's setup (exit 2): checked before
    the legs run."""


class AdmissionRefused(Exception):
    """An admission run's shape or restore drill is no evidence for its class (exit 3):
    checked before the legs run."""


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
    """A leg's row. A row that counts toward neither the class's admission nor the run's
    exit status carries `applies=False`: it has nothing to measure in this build, or
    compares with no bar."""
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


def class_legs(cls: CapacityClass) -> tuple[str, ...]:
    """The legs that run at the class, in the order they run, those that run only when
    named (`EXTRA_LEGS`) included: the scan comparison runs at `100m` only."""
    return ALL_LEGS if cls == "100m" else tuple(leg for leg in ALL_LEGS if leg != "ivf-vs-scan")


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
    cls: CapacityClass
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
    shape_file: Path | None = None  # the failover leg's deployment shape
    plan_rates: Path | None = None  # the earlier report that seeds the governance leg
    # What the per-item leg reads as an arm's run (`documents_scale_arms.ArmRun`): the
    # served identity provider, what the arm keeps, the network, and the run's flags.
    idp: FakeIdP | str | None = None
    held: dict[str, Any] = field(default_factory=dict)
    transport: httpx.AsyncBaseTransport | None = None
    args: argparse.Namespace = field(default_factory=argparse.Namespace)
    _queries: list[cf.Query] = field(default_factory=list)
    _pool: Any = None

    @property
    def size(self) -> ClassSize:
        return CLASS_SIZES[self.cls]

    @property
    def org(self) -> str:
        return ds.ORG

    def entry_rate(self, entry: str) -> float:
        """The mix's arrivals a second of `entry` at its design rate."""
        rate = next(s.rate for s in mix_plan(self, 1.0).parts if s.name == dsl.SUSTAINED)
        return dsl.MIX_BY_NAME[entry].share * rate

    async def mix_window[T](
        self, name: str, seconds: float, extra: Callable[[], Awaitable[T]]
    ) -> tuple[arms.MixWindow, T]:
        """`extra` beside the load mix for `seconds` on the caller's loop
        (`run_beside_mix`)."""
        report, _mix, got = await run_beside_mix(self, seconds, extra)
        return arms.MixWindow(name, report), got

    def keep(self, path: str, value: Any) -> None:
        dsl.place(self.result, path, value)
        if self.out:
            _save(self.out, self.result)

    def beside_mix(self, mix: Row) -> None:
        """A window of the load mix beside a leg (`mix_row`) into the report's `mix`: per
        entry, how many windows sent it a call, by its verdict in each, and the worst of
        each latency over those that answered one. The next `keep` saves it."""
        seen = self.result.setdefault("mix", {})
        for name, got in mix.get("entries", {}).items():
            was = seen.setdefault(name, {"windows": {}})
            windows = was["windows"]
            windows[got["verdict"]] = windows.get(got["verdict"], 0) + 1
            for k in MIX_LATENCIES:
                if k in got:
                    was[k] = max(was.get(k, 0.0), got[k])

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

    def measured_or_set(self, name: str) -> Any:
        """The value the last leg that measured `name` planned, else the server's."""
        planned = (m.value for m in reversed(self.measured) if m.name == name)
        return next(planned, None) or self.setting(name)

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
    read. The log's sort key is bounded too, so the read skips the log's earlier parts."""
    flush_logs(ch, log="query_log")
    rows = ch.query(
        "SELECT log_comment, groupArray(query_duration_ms), "
        "groupArray(ProfileEvents['OSCPUVirtualTimeMicroseconds'] / 1000), "
        "groupArray(read_rows), groupArray(read_bytes) "
        "FROM system.query_log WHERE type = 'QueryFinish' AND log_comment IN {c:Array(String)} "
        f"AND {LOGGED_SINCE} "
        "AND event_time_microseconds >= fromUnixTimestamp64Micro({a:Int64}) GROUP BY log_comment",
        parameters={"c": list(comments), "s": int(since), "a": int(since * 1e6)},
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
            "cpu_ms_p95": round(_pct(cpus, 0.95), 2),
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


def mix_plan(
    run: ClassRun, seconds: float, backfill_docs_per_s: float = MIX_BACKFILL_DOCS_PER_S
) -> dsl.Plan:
    """The load mix at its design rates, one sustained segment of `seconds`, its back-fill
    at `backfill_docs_per_s`."""
    parts = tuple(dsl.segments(seconds, [], 0.0, dsl.SEARCH_RATE, dsl.BURST_RATE))
    left = max(0.0, run.spend.cap_usd - run.spend.total_usd)
    return dsl.Plan(parts, dsl.MIX, dsl.PEAK_RATE, backfill_docs_per_s, left, dsl.MAX_IN_FLIGHT)


async def run_beside_mix[T](
    run: ClassRun,
    seconds: float,
    extra: Callable[[], Awaitable[T]],
    *,
    backfill_docs_per_s: float = MIX_BACKFILL_DOCS_PER_S,
) -> tuple[dict[str, Any], Row, T]:
    """`extra` beside the load mix for `seconds`, its back-fill at `backfill_docs_per_s`
    (0 for a leg whose own writes are the back-fill): the mix's report, its row
    (`mix_row`), whose latencies the report's `mix` takes (`ClassRun.beside_mix`), and
    what `extra` returned. The spend is read once the mix ends, so a mix the cap stopped
    stops the leg."""
    assert run.load is not None, "the run attaches the load mix for every leg of MIXED"
    plan = mix_plan(run, seconds, backfill_docs_per_s)
    report, got = await dsl.run_mix(run.load, plan, run.mirrored, extra)
    mix = mix_row(report)
    run.beside_mix(mix)
    run.charge()
    return report, mix, got


def under_mix[T](
    run: ClassRun,
    seconds: float,
    extra: Callable[[], Awaitable[T]],
    *,
    backfill_docs_per_s: float = MIX_BACKFILL_DOCS_PER_S,
) -> tuple[Row, T]:
    """`extra` beside the load mix on a loop of its own (`run_beside_mix`): the mix's row
    and what `extra` returned."""
    _report, mix, got = asyncio.run(
        run_beside_mix(run, seconds, extra, backfill_docs_per_s=backfill_docs_per_s)
    )
    return mix, got


def mix_row(report: Mapping[str, Any]) -> Row:
    """The load mix's row beside a leg, with each entry it sent a call (`entries`): the
    entry's verdict and, once it answered one, the p95 and p99 of its answered calls. It
    is withheld only when the load did not run as scheduled: a rate shortfall, the spend
    cap or an unread spend withholds the mix's rate row (`dsl.judge`) and every entry.
    The entries the mix left out of its schedule (not built) or that sent no call
    withhold nothing; the row is the worst of the entries it judged, and names those it
    left out."""
    rate = (report.get("rows") or {}).get("rate") or row("withheld", "the mix reported no rate")
    shown = {
        "left_out": sorted(report.get("not_built") or {}),
        "in_flight": report.get("in_flight_median"),
    }
    if rate["verdict"] == "withheld":
        return row("withheld", rate["reason"], **shown)
    every = list((report.get("entries") or {}).values())
    judged = [e for e in every if e["verdict"] != "withheld"]
    verdict = worst(e["verdict"] for e in judged)
    reasons = [f"{e['name']}: {e['reason']}" for e in judged if e["verdict"] == verdict]
    said = "; ".join(reasons) if verdict != "pass" else "every entry it judged holds its bars"
    entries = {
        e["name"]: {"verdict": e["verdict"], **{k: e[k] for k in MIX_LATENCIES if e["ok"]}}
        for e in every
        if e["calls"]
    }
    return row(verdict, said, **shown, entries=entries)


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
    """What a stream of searches answered: the calls as sent, each answered one keeping
    its hits and what ranked it, whose request ids name each search's statements
    (`call_cpu_p95`), and the op's statements per call."""

    calls: Sent[tuple[dict[str, float], Ranked]]
    reads: dict[str, Any] = field(default_factory=dict)

    @property
    def hits(self) -> list[dict[str, float] | None]:
        """Each body's hits; None when it failed."""
        return [kept[0] if kept else None for kept in self.calls.kept]

    @property
    def ranked(self) -> list[Ranked | None]:
        """What ranked each body's vector leg; None when it failed."""
        return [kept[1] if kept else None for kept in self.calls.kept]

    @property
    def failed(self) -> dict[str, int]:
        return self.calls.failed

    @property
    def p95_ms(self) -> float:
        return round(_pct(self.calls.answered_ms, 0.95), 1)

    def part(self, lo: int, hi: int) -> Searched:
        """The searches of bodies `lo` to `hi`, as a stream of their own; the failures and
        the op's statements stay the whole stream's."""
        return replace(self, calls=self.calls.part(lo, hi))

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

    def part(self, lo: int, hi: int) -> Sent[T]:
        """Calls `lo` to `hi`, as a stream of their own; the failures, the shortfall and
        the window stay the whole stream's."""
        return replace(
            self,
            kept=self.kept[lo:hi],
            sent_at=self.sent_at[lo:hi],
            latency_ms=self.latency_ms[lo:hi],
            request_ids=self.request_ids[lo:hi],
        )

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
    failed: Counter[str] = Counter()
    async with run.async_http() as http:

        async def one(i: int) -> None:
            got.sent_at[i] = time.time()
            t = time.perf_counter()
            try:
                r = await http.post(
                    f"/v1/{op}", json=bodies[i], headers={"X-Request-Id": f"{got.tag}-{i}"}
                )
            except httpx.HTTPError as e:
                failed[type(e).__name__] += 1
                return
            if r.status_code != 200:
                failed[str(r.status_code)] += 1
                return
            got.latency_ms[i] = (time.perf_counter() - t) * 1000
            got.request_ids[i] = r.headers.get("X-Request-Id")
            got.kept[i] = read(r.json())

        if rate is None:
            # Each caller sends the next body once its last is answered.
            due = iter(range(n))

            async def caller() -> None:
                for i in due:
                    await one(i)

            await asyncio.gather(*(caller() for _ in range(clients)))
        else:
            loop = await open_loop_at(
                schedule([(n / rate, rate)]), MAX_IN_FLIGHT, one, span_s=n / rate, stop=stop
            )
            stopped = stop is not None and stop.is_set()
            got.shortfall = rate_shortfall(loop.window(0.0, loop.took_s) if stopped else loop)
    got.failed, got.ended = dict(failed), time.time()
    return got


async def _searches(
    run: ClassRun, bodies: Sequence[dict[str, Any]], rate: float | None, clients: int = 1
) -> Searched:
    return Searched(await _send(run, bodies, rate, clients, lambda a: (hits_of(a), Ranked.of(a))))


def searches(
    run: ClassRun, bodies: Sequence[dict[str, Any]], *, rate: float | None = None, clients: int = 1
) -> Searched:
    """Each body through `knowledge.search`: open loop at `rate`, or by `clients` callers
    each sending its next once answered; with the op's statements per call."""
    got = asyncio.run(_searches(run, bodies, rate, clients))
    flush_logs(run.ch, log="query_log")
    got.reads = op_reads(run.ch, ds.SEARCH, got.calls.started, got.calls.ended, len(bodies))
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
    """`set_methods` of one namespace: its scope's status once it serves `method`."""
    return set_methods(run, [namespace], method, cls)[namespace]


def set_methods(
    run: ClassRun, namespaces: Sequence[str], method: str, cls: VectorClass = "documents"
) -> dict[str, dict[str, Any]]:
    """Set the method of the class's scope of each namespace (`configure`), and wait until
    every scope serves it in phase `ready` (`wait_serving`): each scope's status, by
    namespace. Every set is sent before the first wait, so their builds queue together."""
    return wait_serving(run, {ns: configure(run, ns, method, cls) for ns in namespaces}, cls)


def configure(run: ClassRun, namespace: str, method: str, cls: VectorClass = "documents") -> str:
    """Set the method of the class's scope of the namespace (`SCOPES`), a graph or
    clusters after their dry run: the method the scope is to serve (`resolved`). NotBuilt
    when the server refuses the set. A dry run is refused as the set would be, by an
    answer other than 200: the scan is never refused, so it takes none."""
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
    return resolved(r.json(), method)


def wait_serving(
    run: ClassRun, serving: Mapping[str, str], cls: VectorClass = "documents"
) -> dict[str, dict[str, Any]]:
    """The status of the class's scope of each namespace of `serving` once it serves the
    method `serving` names for it in phase `ready`, by namespace. A move off a graph or
    clusters keeps them serving until the index build's check of the move passes, so a
    scan is waited for too. NotBuilt when the server refuses a status, a build or a move
    fails, no worker builds it, or no scope turns ready for `run.index_wait_s`."""
    ready: dict[str, dict[str, Any]] = {}
    waited = stalled = 0.0
    while True:
        # Every pending scope is polled before any is judged stalled: one that turned
        # ready in this poll resets the stall for the others.
        polled = {n: method_status(run, n, cls) for n in serving if n not in ready}
        for namespace, status in polled.items():
            if status.get("serving") == serving[namespace] and status.get("phase") == "ready":
                ready[namespace], stalled = status, 0.0
        for namespace, status in polled.items():
            phase = status.get("phase")
            if namespace not in ready and (stalled >= run.index_wait_s or phase == "failed"):
                raise NotBuilt(
                    f"{namespace}'s {serving[namespace]} did not serve within {stalled:,.0f} s "
                    f"(serving {status.get('serving')}, phase {phase}, reason "
                    f"{status.get('reason') or '-'})"
                )
        pending = [n for n in serving if n not in ready]
        if not pending:
            return ready
        if idle := worker_idle(run, BUILDERS[cls], grace_s=BUILDER_FIRST_PASS_S - waited):
            more = f" and {len(pending) - 1} more" if len(pending) > 1 else ""
            raise NotBuilt(f"{pending[0]}'s {serving[pending[0]]}{more} is not built: {idle}")
        time.sleep(POLL_S)
        waited += POLL_S
        stalled += POLL_S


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


def call_cpu_p95(run: ClassRun, op: str, got: Sent[Any]) -> float | None:
    """The p95 over the stream's answered calls of `op` of the ClickHouse CPU each one's
    statements used on every replica, in milliseconds (`request_cpu_ms`): a call the
    bench did not send is left out. None when the query log holds no statement of them:
    no measurement."""
    cpu = request_cpu_ms(run, op, got)
    return round(_pct(list(cpu.values()), 0.95), 2) if cpu else None


def method_cell(
    run: ClassRun, bodies: list[dict[str, Any]], exact: list[dict[str, float]], method: str = HNSW
) -> Row:
    """One cell of a sweep through `knowledge.search`: recall, p95, CPU, the p95 over the
    searches of their statements' CPU (`call_cpu_p95`) and rows read per search, the
    failures, the rules missed, and why `method` did not rank a search it should have
    ('' when it ranked every one)."""
    got = searches(run, bodies)
    recall = found_recall(got, exact)
    return {
        **recall.figures(),
        "p95_ms": got.p95_ms,
        "cpu_ms": got.reads["clickhouse_cpu_ms_per_call"],
        "cpu_ms_p95": call_cpu_p95(run, ds.SEARCH, got.calls),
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
    scan_threshold = int(run.measured_or_set(name))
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
        f"AND {LOGGED_SINCE} AND {LOGGED_UNTIL} "
        "AND event_time_microseconds BETWEEN fromUnixTimestamp64Micro({a:Int64}) "
        "AND fromUnixTimestamp64Micro({b:Int64})",
        parameters={
            "op": ds.SEARCH,
            "s": int(since),
            "u": math.ceil(until),
            "a": int(since * 1e6),
            "b": int(until * 1e6),
        },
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
    reads = op_reads(run.ch, ds.SEARCH, since, got.calls.ended, len(bodies))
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
        "over_ceiling": limits_over(graph_limits(run, since, got.calls.ended), ceiling),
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
        "SELECT Settings[{setting:String}] AS v, count() FROM system.query_log "
        f"WHERE type = 'QueryFinish' AND {which} AND {LOGGED_SINCE} AND {LOGGED_UNTIL} "
        "AND event_time_microseconds BETWEEN fromUnixTimestamp64Micro({a:Int64}) "
        "AND fromUnixTimestamp64Micro({b:Int64}) GROUP BY v",
        parameters={
            "setting": CONCURRENT_STATEMENT,
            "op": ds.SEARCH,
            "copy": CLASS_TABLES["documents"][0].copy,
            "c": comment,
            "s": int(since),
            "u": math.ceil(until),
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
        "sent": concurrent_reads(run, got.calls.started, got.calls.ended),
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


async def conflict_writes(run: ClassRun, namespace: str, n: int) -> Sent[None]:
    """`n` memory writes into the scope at `CONFLICT_RATE`, each checked for conflicts
    against its candidates. Their keys are outside the loader's, so the scope still
    counts as loaded on the next run (`ScopeLoader.own`)."""
    probes = run.probes()
    stamp = time.time_ns()
    bodies = [
        {
            "org": ds.ORG,
            "namespace": namespace,
            "agent": AGENT,
            "memory_key": f"{CONFLICT_KEY}{stamp}-{i}",
            "memory_type": "semantic",
            "value": probes[i % len(probes)].text,
        }
        for i in range(n)
    ]
    return await _send(run, bodies, CONFLICT_RATE, 1, lambda _a: None, op="memory.set")


def conflict_row(run: ClassRun, writes: Sent[None]) -> Row:
    """The writes against the conflict bar at the p95 over them of the CPU a write's
    statements used, the figure `memory_conflict_cpu_s` reads; the mean is reported.
    Withheld, with no p95, when the query log holds none of the writes' statements."""
    reads = op_reads(run.ch, "memory.set", writes.started, writes.ended, len(writes.kept))
    cpu_ms = call_cpu_p95(run, "memory.set", writes)
    figures = {
        "cpu_s_per_write": round(reads["clickhouse_cpu_ms_per_call"] / 1000, 3),
        "cpu_s_p95_per_write": None if cpu_ms is None else round(cpu_ms / 1000, 3),
        "failed": writes.failed,
        "reads": reads,
    }
    if writes.failed:
        return row("fail", f"writes failed: {writes.failed}", **figures)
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

    async def stream() -> tuple[dict[str, Any], Sent[None] | None]:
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
        "cpu_ms_p95": stats.get("cpu_ms_p95"),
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
    statement's p95 and CPU bars and the recall rules; the other arms are reported, and
    do not count."""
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
            put(f"scan.{variant}", row("pass", "reported: no bar", applies=False, **got))
    finally:
        run.scratch.drop(table)


def ivf_arm_row(variant: str, got: Row) -> Row:
    """A clusters arm's row: on the served copy (`prefix`) held to the warm vector
    statement's p95 and CPU bars and the recall rules, on the other copy reported, with no
    bar to count."""
    if variant != "prefix":
        return row("pass", "reported: no bar", applies=False, **got)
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
    exhaustive: Sequence[tuple[Key, float]], *, page: int, k: int = LEXICAL_TOP_K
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
    `STOP_SAMPLE_CHUNKS` of the scope, split as the postings view splits a chunk
    (`words_sql`); only their postings are counted, by key, never every term of the
    scope."""
    scope = "org = {org:String} AND namespace = {ns:String}"
    rows = ch.query(
        f"SELECT term, count() AS n FROM loom.chunk_terms WHERE {scope} AND term IN ("
        f"SELECT w FROM (SELECT content FROM loom.chunks WHERE {scope} "
        f"LIMIT {STOP_SAMPLE_CHUNKS}) "
        f"ARRAY JOIN arrayDistinct({words_sql('lowerUTF8(content)')}) AS w "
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
        "p95_ms": round(_pct(got.answered_ms, 0.95), 1) if got.answered_ms else None,
        "cpu_ms_p95": round(_pct(list(cpu_ms), 0.95), 1) if cpu_ms else None,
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
    *,
    page: int,
) -> Row:
    """Each judged query's pruned top 50 against its page of `page` hits with every
    posting scored, which runs past 50 to show the tie at the cut whole: `exhaustive`
    holds that page of each judged query, None for a search that failed. Every stop-word
    query must come back capped and partial. A capped corpus query is not judged, and is
    listed; so is one whose tie at the cut runs past the end of its page with every
    posting scored."""
    stop = set(stops)
    capped = [
        texts[i] for i, p in enumerate(pruned) if i not in stop and p and p.lexical == "capped"
    ]
    uncapped = [
        texts[i]
        for i in sorted(stop)
        if (p := pruned[i]) is None or (p.lexical, p.state) != ("capped", "partial")
    ]
    unanswered = [texts[i] for i, p in exhaustive.items() if p is None]
    paged = {i: p for i, p in exhaustive.items() if p is not None}
    not_exhaustive = [texts[i] for i, p in paged.items() if p.lexical != "exhaustive"]
    past = {i for i, p in paged.items() if cut_past_page(p.hits, page=page)}
    scored = {i: p for i, p in paged.items() if i not in past}
    differ = [
        texts[i]
        for i, p in scored.items()
        if (q := pruned[i]) is None or not same_top(q.hits, p.hits)
    ]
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
    page = int(run.setting(TOP_K_MAX_SETTING))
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
    judged = [i for i, p in enumerate(got.kept[: len(probes)]) if p and p.lexical != "capped"]
    pages = exhaustive_pages(run, [lexical_body(namespace, texts[i], top_k=page) for i in judged])
    put(
        "equality",
        lexical_equality(
            texts,
            got.kept,
            dict(zip(judged, pages, strict=True)),
            range(len(probes), len(texts)),
            page=page,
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
        "p95_ms": round(_pct(got.answered_ms, 0.95), 1) if got.answered_ms else None,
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
    """How a semantic search of one namespace read its vectors: what ranked its vector
    leg and why its method's index was skipped (`Ranked`), and the documents leg's tier,
    which only the answer's coverage names."""

    ranked: Ranked
    tier: str


def vector_read_of(answer: Mapping[str, Any]) -> VectorRead:
    return VectorRead(Ranked.of(answer), str(knowledge_leg_of(answer).get("tier") or ""))


def restart(command: str, replicas: Sequence[str], timeout_s: float) -> list[str]:
    """Run the restart hook for each of `replicas` at once: the shell command
    `dsl.hook_shell` makes of `command` for the replica, as the load mix runs its hook.
    A hook still running after `timeout_s` is stopped with every process it started, as
    the load mix stops its own, so no restart runs on into the next phase. Each
    failure."""

    def one(replica: str) -> str:
        try:
            # A process group of its own, which a timeout ends whole.
            proc = subprocess.Popen(
                dsl.hook_shell(command, replica),
                shell=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
        except OSError as e:
            return f"{replica}: {type(e).__name__}"
        try:
            _, err = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            return f"{replica}: still running after {timeout_s:g} s, stopped"
        if proc.returncode:
            return f"{replica}: exit {proc.returncode}: {err.strip()[:200]}"
        return ""

    with ThreadPoolExecutor(max_workers=max(1, len(replicas))) as pool:
        return [m for m in pool.map(one, replicas) if m]


def cold_phases(replicas: Sequence[str]) -> list[tuple[str, tuple[str, ...]]]:
    """The cold leg's restarts in order (`COLD_RESTARTS`): the first replica, then every
    replica at once."""
    one, every = COLD_RESTARTS
    return [(one, tuple(replicas[:1])), (every, tuple(replicas))]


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
    the phase, with its CPU; the warm-up time of each ready graph scope, searched or not
    (`warmup_s`), each of which must warm; a search of a graph scope sent while the
    server read it cold (`cold`, the searched graph scopes) must have skipped the graph
    as `cold`, and those searches' p95 and CPU are the cold path's. A graph scope of
    `cold` that no search read while cold measured no cold read: the phase is withheld.
    `scopes[i]` is search `i`'s namespace; `cpu_ms` is each request's CPU by its id;
    `unread` is each graph scope whose status reads all failed, with the last
    failure."""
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
        if COLD not in read.ranked.skipped:
            paths.append(
                f"a search of {ns} while cold read {'+'.join(read.ranked.methods) or 'no method'} "
                f"(skipped: {'+'.join(read.ranked.skipped) or 'none'})"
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
    stream's own left out, and the copy's vector column (`loom.chunk_ivf`) on one
    replica: the copy holds the full-precision vector of every namespace but a derived
    shadow, a mirror's among them, where a chunk of most namespaces holds none."""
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
        "WHERE database = 'loom' AND table = 'chunk_ivf' AND column = 'embedding' AND active"
    ).result_rows[0]
    hot_rows = int(
        run.ch.query(
            "SELECT count() FROM loom.chunk_ivf WHERE org = {org:String} "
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


def admitted_scan_rows(run: ClassRun) -> int:
    """The rows of the largest codes-first scope the class admits: the largest documents
    ladder rung at or below the scan threshold the run measured, else the server's, and
    below the largest collection, which the graph scope holds."""
    threshold = int(run.measured_or_set(THRESHOLD_SETTINGS["codes"].format("documents")))
    rungs = [n for n in ladder(run.size, "documents") if n <= threshold and n < run.size.largest]
    return max(rungs, default=LADDER[0])


def vector_statement_ms(run: ClassRun, op: str, got: Sent[Any]) -> dict[str, float]:
    """Each answered call's slowest vector-leg statement in milliseconds, by its request
    id, on every replica: the server time its reply's tier is named by."""
    rows = run.ch.query(
        "SELECT splitByChar(' ', log_comment)[2], max(query_duration_ms) "
        f"FROM {run.flushed_log('query_log')} WHERE type = 'QueryFinish' AND {LOGGED_SINCE} "
        "AND startsWith(log_comment, {c:String}) AND position(log_comment, {leg:String}) > 0 "
        "AND event_time_microseconds >= fromUnixTimestamp64Micro({a:Int64}) GROUP BY 1",
        parameters={
            "c": got.comment(op),
            "leg": VECTOR_LEG_WORD,
            "a": int(got.started * 1e6),
            "s": int(got.started),
        },
    ).result_rows
    answered = set(got.request_ids)
    return {str(rid): float(ms) for rid, ms in rows if rid in answered}


def warm_read_p99(
    scopes: Sequence[str],
    methods: Mapping[str, str],
    request_ids: Sequence[str | None],
    slowest: Mapping[str, float],
) -> dict[str, float]:
    """Each method's p99 of its searches' slowest vector statements (`slowest`, by
    request id); `scopes[i]` is search `i`'s namespace."""
    per: dict[str, list[float]] = {}
    for ns, rid in zip(scopes, request_ids, strict=True):
        if (ms := slowest.get(rid or "")) is not None:
            per.setdefault(methods[ns], []).append(ms)
    return {m: round(_pct(v, 0.99), 1) for m, v in per.items()}


def cold_read_ms(warm_p99_ms: Iterable[float]) -> int | None:
    """The `vector_cold_read_ms` to store: the highest of the methods' warm p99 times
    `COLD_READ_MARGIN`, rounded up to `COLD_READ_STEP`, within the setting's bounds, so
    that no warm read, the largest admitted codes-first scope's among them, is named
    cold; None when no statement was timed."""
    highest = max(warm_p99_ms, default=None)
    if highest is None:
        return None
    low, high = bounds_of(COLD_READ_SETTING)
    stepped = math.ceil(highest * COLD_READ_MARGIN / COLD_READ_STEP) * COLD_READ_STEP
    return int(min(max(stepped, low), high))


def cold_bodies(run: ClassRun, scopes: Sequence[str], seconds: float) -> list[dict[str, Any]]:
    texts = [q.text for q in run.probes()]
    n = int(seconds * COLD_RATE)
    return [
        search_body(scopes[i % len(scopes)], texts[i % len(texts)], coverage="full")
        for i in range(n)
    ]


class StatusSampler:
    """Each graph scope's status (`method_status`), read every `COLD_SAMPLE_S` by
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
                    kept.append((time.time(), method_status(self.run, ns)))
                except (NotBuilt, httpx.HTTPError) as e:
                    self.missed[ns] += 1
                    self.failure[ns] = str(e)[:200] or type(e).__name__
            if self._halt.wait(COLD_SAMPLE_S):
                return


def warm_baseline(run: ClassRun, methods: Mapping[str, str]) -> tuple[Row, int | None]:
    """The scopes of `methods` searched beside the mix with every graph warm: the row,
    and the `vector_cold_read_ms` its searches' vector statements give, None when the
    row is withheld or no statement was timed."""
    bodies = cold_bodies(run, list(methods), COLD_BASELINE_S)
    mix, got = under_mix(
        run, COLD_BASELINE_S, lambda: _send(run, bodies, COLD_RATE, 1, vector_read_of)
    )
    scopes = [b["namespace"] for b in bodies]
    warm = cold_phase_row(mix, got, scopes, methods, {}, {}, request_cpu_ms(run, ds.SEARCH, got))
    p99 = warm_read_p99(scopes, methods, got.request_ids, vector_statement_ms(run, ds.SEARCH, got))
    cold_read = cold_read_ms(p99.values()) if warm["verdict"] != "withheld" else None
    warm.update(
        disk_reads(run, got.started, got.ended),
        **page_cache_figures(run, got),
        vector_statement_p99_ms=p99,
        cold_read_ms=cold_read,
    )
    return warm, cold_read


def cold_phase(
    run: ClassRun, methods: Mapping[str, str], graphs: Sequence[str], replicas: Sequence[str]
) -> Row:
    """Restart `replicas`, then search the scopes of `methods` beside the mix while the
    status of each of `graphs`, every ready graph scope whether searched or not, is read
    from the hook's return on, until every graph is warm again and the baseline's length
    of searches has passed, or for `run.cold_wait_s` of them. Each graph's warm-up time
    is reported; the cold windows of the searched ones judge their searches' path."""
    scopes = list(methods)
    before = {ns: method_status(run, ns) for ns in graphs}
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
        {ns: cold_window(samples[ns]) for ns, m in methods.items() if m == HNSW},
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


def cold(run: ClassRun, put: Put) -> None:
    rows = ("warm", *(name for name, _ in cold_phases(run.replicas)))
    why = NO_HOOK
    if run.restart_command and run.replicas:
        why = worker_idle(run, GRAPH_BUILDER)
    if why:
        for name in rows:
            put(name, row("withheld", why))
        return
    graph_scope = run.scope("documents", run.size.largest)
    scan_scope = run.scope("documents", admitted_scan_rows(run))
    set_method(run, graph_scope, HNSW)
    set_method(run, scan_scope, SCAN)
    with Sweep(run, [CLUSTER_ROWS]) as hold:
        ivf_ns, _ = ivf_scope(run, hold, run.size.largest)
    methods = {graph_scope: HNSW, ivf_ns: IVF, scan_scope: SCAN}
    warm, cold_read = warm_baseline(run, methods)
    put("warm", warm)
    # Every graph that serves, ready, warms again after a restart, searched or not.
    graphs = sorted({graph_scope, *ready_graphs(run)})
    # The cold phases name tiers by the value measured, the one the plan stores.
    with Sweep(run, [COLD_READ_SETTING]) as hold:
        if cold_read is not None:
            run.measured.append(Measured(COLD_READ_SETTING, cold_read, "cold"))
            hold.set(COLD_READ_SETTING, cold_read)
        for name, replicas in cold_phases(run.replicas):
            run.charge()
            put(name, cold_phase(run, methods, graphs, replicas))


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
        if now.get("phase") != "ready" or now.get("built_at") != was.get("built_at"):
            misses.append(
                f"{ns}: phase {now.get('phase')}, built {was.get('built_at')} -> "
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


def intact_row(misses: Sequence[str], graphs: Iterable[str]) -> Row:
    """Whether the other ready `graphs` stayed intact (`intact_misses`)."""
    compared = sorted(graphs)
    if misses:
        return row("fail", f"other graphs not intact: {'; '.join(misses[:10])}", graphs=compared)
    return row("pass", f"each of {len(compared)} other graphs intact", graphs=compared)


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
    run: ClassRun,
    namespace: str,
    docs_per_hour: float,
    seconds: float,
    *,
    seed: str,
    sample: bool,
) -> Wrote:
    """Documents into `namespace` at `docs_per_hour` for `seconds` with the run's admin
    token, open loop; with `sample`, the parts every `BACKFILL_SAMPLE_S`. Call `i` writes
    the same addresses whatever the `seed`, and its text follows from the seed alone: a
    later stream of the same addresses takes a seed of its own, so that it replaces the
    documents and does not repeat them, which the server would leave unchanged."""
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
                random.Random(f"{namespace}:{seed}"),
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
            write_backfill(
                run,
                namespace,
                dsl.BACKFILL_DOCS_PER_HOUR,
                BACKFILL_S,
                seed=BACKFILL_SEED,
                sample=True,
            ),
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
    which replace documents of the back-fill with text of their own."""
    t0 = time.time()
    steady = asyncio.run(
        write_backfill(
            run, namespace, run.steady_docs_per_hour, STEADY_S, seed=STEADY_SEED, sample=False
        )
    )
    cpu_s, merges = merge_cpu_s(run, table, pid, t0, time.time())
    judged = writes_row(steady, dsl.BACKFILL_BATCH)
    judged.update(merge_cpu_s=round(cpu_s, 1), merges=merges)
    if judged["verdict"] == "pass":
        judged["reason"] = f"{cpu_s:,.1f} CPU-s over {merges} merges of the graph"
    return judged


def erase_namespace(run: ClassRun, namespace: str) -> None:
    """Set the back-fill's namespace back to the scan, so its graph leaves, and erase it:
    the bench org's own rows, which every later run would otherwise carry. A set or an
    erasure that does not complete is printed."""
    try:
        with run.http() as http:
            moved = http.post(
                "/v1/knowledge.vector_search_set",
                json={"org": ds.ORG, "namespace": namespace, "method": SCAN},
            )
            if moved.status_code != 200:
                print(
                    f"the scan set on {namespace} answered {moved.status_code}: "
                    f"{_server_says(moved)}",
                    flush=True,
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


def ready_graphs(run: ClassRun) -> dict[str, dict[str, Any]]:
    """Every documents scope of the bench org whose graph serves, ready, by the
    namespaces the graph tables hold: each one's status."""
    held = sorted(
        {
            str(ns)
            for table in DOCUMENT_INDEX.tables
            for (ns,) in run.ch.query(
                f"SELECT DISTINCT namespace FROM {table} WHERE org = {{org:String}}",
                parameters={"org": ds.ORG},
            ).result_rows
        }
    )
    statuses = {ns: method_status(run, ns) for ns in held}
    return {
        ns: s
        for ns, s in statuses.items()
        if s.get("serving") == HNSW and s.get("phase") == "ready"
    }


def backfill_into(run: ClassRun, put: Put, namespace: str, other: str) -> None:
    """The back-fill into the new `namespace`, set to `hnsw` before its first write so
    that its build runs during the writes, while `other`'s graph is searched. Every
    other ready graph must stay intact."""
    # Before the parts are read: a merge that ends while they are read is in the window.
    since = time.time()
    before = ready_graphs(run)
    parts_before = graph_parts(run.ch, list(before))
    serving = configure(run, namespace, HNSW)
    mix, wrote, got = backfill_hour(run, namespace, other)
    put("writes", writes_row(wrote, dsl.BACKFILL_BATCH, mix_withholds(mix)))
    put("search", search_row(mix, got))
    run.charge()
    status = wait_serving(run, {namespace: serving})[namespace]
    table = str(status.get("table") or "")
    pid = partition_of(run.ch, table, namespace)
    misses = intact_misses(
        before,
        {ns: method_status(run, ns) for ns in before},
        graph_mutations(run.ch, since),
        parts_replaced(parts_before, graph_parts(run.ch, list(before)), merged_from(run, since)),
        {other: graph_search_windows(run, ds.SEARCH, got)},
    )
    put("intact", intact_row(misses, before))
    put("build", built_once(run, pid, since, status))
    run.charge()
    put("merge", steady_merges(run, namespace, table, pid))


def backfill(run: ClassRun, put: Put) -> None:
    put("copy", copy_backfill_row())
    if why := worker_idle(run, GRAPH_BUILDER):
        for name in BACKFILL_ROWS:
            put(name, row("withheld", why))
        return
    other = run.scope("documents", run.size.largest)
    set_method(run, other, HNSW)
    namespace = f"class-backfill-{int(time.time())}"
    try:
        backfill_into(run, put, namespace, other)
    finally:
        erase_namespace(run, namespace)


# The extra legs live in `bench/documents_scale_governance.py`, which imports this module,
# so each is imported when it runs.
def failover(run: ClassRun, put: Put) -> None:
    from bench.documents_scale_governance import failover as leg

    leg(run, put)


def labelled(run: ClassRun, put: Put) -> None:
    from bench.documents_scale_governance import labelled as leg

    leg(run, put)


def governance(run: ClassRun, put: Put) -> None:
    from bench.documents_scale_governance import governance as leg

    leg(run, put)


def per_item(run: ClassRun, put: Put) -> None:
    """The documents load test's per-item arm as a leg, on a loop of its own: its row is
    stored as `run_arm` returns it. The spend cap, reached in one of its mix windows, stops
    it: the row it built until then is saved first, which `run_legs` withholds."""
    try:
        put("leg", asyncio.run(arms.run_arm(dpi.ARM, run, run.args)))
    except SpendCapReached:
        if (partial := dpi.row_so_far(run)) is not None:
            run.result.setdefault("legs", {}).setdefault(dpi.NAME, {})["leg"] = partial
        raise


# Run only when named, after every other leg: the governance leg erases the largest
# collection.
EXTRA_LEGS: Final = ("failover", "labelled", "governance")
ALL_LEGS: Final = (*LEGS, *EXTRA_LEGS)
# The documents load test's arms a run measures as legs when named: no leg of the class, so
# `--leg all` leaves them out and an admission never needs them. They run before the
# governance leg.
ARM_LEGS: Final = (dpi.NAME,)


# The `--leg` value that names every leg of the class, `EXTRA_LEGS` included: what a run
# that admits its class runs.
EVERY_LEG: Final = "all"


def ordered_legs(asked: Sequence[str] | None, cls: CapacityClass) -> list[str]:
    """The legs to run at the class (`class_legs`): those asked (every one but
    `EXTRA_LEGS` when none is, every one for `EVERY_LEG`), in the order of `class_legs`,
    so the governance leg runs last, with each of `ARM_LEGS` asked before it. SetupRefused
    for an asked leg that does not run at the class."""
    at_class = class_legs(cls)
    known = (*at_class, *ARM_LEGS, EVERY_LEG)
    if off := [leg for leg in dict.fromkeys(asked or ()) if leg not in known]:
        raise SetupRefused(f"not run at class {cls}: {', '.join(off)}")
    if EVERY_LEG in (asked or ()):
        wanted = {*at_class, *(leg for leg in ARM_LEGS if leg in (asked or ()))}
    else:
        wanted = set(asked or (leg for leg in at_class if leg not in EXTRA_LEGS))
    last = [leg for leg in at_class if leg == "governance"]
    order = [*(leg for leg in at_class if leg not in last), *ARM_LEGS, *last]
    return [leg for leg in order if leg in wanted]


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
    "failover": failover,
    "labelled": labelled,
    "governance": governance,
    "per-item": per_item,
}
# The legs that run beside the load mix, which needs the load test's store and tokens.
MIXED: Final = frozenset(
    {
        "thresholds",
        "metadata-filter",
        "concurrency",
        "scoped",
        "stored-bytes",
        "lexical",
        "literal",
        "cold",
        "backfill",
        *EXTRA_LEGS,
        *ARM_LEGS,
    }
)


def run_legs(run: ClassRun, legs: Sequence[str], admitted: bool) -> Verdict:
    """Each leg in order, each row kept as it is measured: the worst verdict of the rows
    that count, `withheld` when none counts. A leg the server, the store or the corpus
    cannot serve (`WITHHOLDS`) is withheld naming why; a leg that fails on an error
    fails its row and the run goes on. At the spend cap the leg in progress, its row
    keeping the misses and figures it saved, and every later one are withheld."""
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
            saved = run.result.get("legs", {}).get(leg, {}).get("leg", {})
            put("leg", {**saved, **row("withheld", SPEND_CAP)})
        except WITHHOLDS as e:
            put("leg", row("withheld", str(e)))
        except Exception as e:  # noqa: BLE001 — one leg's error fails its row, not the others
            put("leg", row("fail", f"{type(e).__name__}: {str(e)[:300]}"))
    return worst(verdicts) if verdicts else "withheld"


# The memory authorities a class is admitted on: the failover leg proves the one its
# deployment runs, so a class needs a passing failover row of each.
Authority = Literal["clickhouse", "postgres"]
AUTHORITIES: Final[tuple[Authority, ...]] = get_args(Authority)


class Authorities(NamedTuple):
    """The memory authorities a passing failover row proved for a run's class, each with
    where (`proved`), and why the other authority's report proved none this run lacks
    (`note`, '' when none was named or it proved one)."""

    proved: dict[str, str]
    note: str = ""

    @property
    def needs(self) -> list[str]:
        """Each authority of `AUTHORITIES` not proved, then the note on the other
        authority's report, if any."""
        unproved: list[str] = [a for a in AUTHORITIES if a not in self.proved]
        return [*unproved, self.note] if self.note else unproved


def failover_authority(legs: Mapping[str, Mapping[str, Any]]) -> str:
    """The memory authority a report's passing failover row proved (the one its shape
    file names); '' when the row is missing or did not pass."""
    row = (legs.get("failover") or {}).get("leg") or {}
    shape = (row.get("measured") or {}).get("shape") or {}
    return str(shape.get("authority") or "") if row.get("verdict") == "pass" else ""


def other_refusals(
    other: Mapping[str, Any],
    cls: str,
    version: str | None,
    drill: Mapping[str, Any] | None = None,
) -> list[str]:
    """Why `other`, the report `--other-authority-report` names, proves no memory
    authority for an admission run of class `cls` against build `version` that read the
    restore drill `drill` (`drill_block`, None for none), each a phrase that follows "is a
    run"; [] when it proves one. It must hold what this run holds itself to: the class, a
    corpus that is evidence (`admits`), the reference shape (`REFERENCE_SHAPE`) and the
    build, every leg of the class run and passed (`class_legs_pass`), every target met, a
    passing run verdict and a passing failover row, and a passed restore drill by that
    build other than the one this run read: on a ClickHouse authority deployment the
    drill restores and times the memory authority's own store, and on a Postgres one it
    reconciles the restored ClickHouse against a copy of the Postgres it does not restore,
    so this run's drill does not time the other deployment's recovery.
    `version` None leaves the builds unchecked: a dry run reads no server."""
    block = other.get("admission") or {}
    theirs = block.get("restore_drill") or {}
    out = []
    if other.get("class") != cls:
        out.append(f"of class {other.get('class')} not {cls}")
    # An admission run refuses a corpus that is no evidence and another shape before its
    # first leg, and ties its drill to its server's build, so no report the bench wrote
    # fails the corpus, shape or drill-build checks: they name what a hand-edited report
    # lacks.
    if other.get("admits") is not True:
        why = other.get("refusal")
        out.append(f"on a corpus that is no evidence{f' ({why})' if why else ''}")
    if other.get("shape") != REFERENCE_SHAPE:
        out.append(f"beside shape {other.get('shape')} not {REFERENCE_SHAPE}")
    served = (other.get("server") or {}).get("version")
    if version is not None and served != version:
        out.append(f"against build {served} not {version}")
    if block.get("class_legs_pass") is not True:
        out.append("with legs of the class not run or not passed")
    targets = block.get("targets") or []
    if not targets:
        out.append("with no targets read")
    elif missed := sum(t.get("met") is not True for t in targets):
        out.append(f"with {missed} of {len(targets)} targets not met or not measured")
    if block.get("run_verdict") != "pass":
        out.append(f"with run verdict {block.get('run_verdict')}")
    if theirs.get("verdict") != "passed":
        out.append("with no passed restore drill")
    elif drill is not None and theirs.get("ended_at") == drill.get("ended_at"):
        out.append("with the restore drill this run read")
    elif version is not None and served == version and theirs.get("loom_version") != version:
        out.append(f"with a restore drill of build {theirs.get('loom_version')} not {version}")
    if not failover_authority(other.get("legs") or {}):
        out.append("with no passing failover row")
    return out


def proved_authorities(
    legs: Mapping[str, Mapping[str, Any]],
    cls: str,
    other: Mapping[str, Any],
    source: str,
    version: str,
    drill: Mapping[str, Any] | None = None,
) -> Authorities:
    """Each memory authority a passing failover row proved for class `cls`, and where:
    this run's row, and the row of `other`, the report of a run of the same class against
    a deployment of the other authority (`--other-authority-report`, read from `source`,
    '' for none). That report counts only when it holds what this run, against build
    `version` with the restore drill `drill`, holds itself to (`other_refusals`), and
    only for an authority this run did not prove itself: else the note says why."""
    proved: dict[str, str] = {}
    note = ""
    ours = failover_authority(legs)
    if source:
        if why := other_refusals(other, cls, version, drill):
            note = f"{source} is a run {', '.join(why)}"
        elif (theirs := failover_authority(other["legs"])) == ours:
            note = f"{source} proves {theirs} as this run does"
        else:
            proved[theirs] = source
    if ours:
        proved[ours] = "this run"
    return Authorities(proved, note)


def roll_up(
    legs: Mapping[str, Mapping[str, Row]],
    cls: CapacityClass,
    admitted: bool,
    unrestored: Iterable[str] = (),
    authorities: Authorities | None = None,
) -> dict[str, Any]:
    """The summary of the rows every run keeps as its `admission`: every row's verdict by
    `leg.row`, the rows that do not count (`applies: false`), the legs of the class
    (`class_legs`, the extra legs included) that did not run, the settings a sweep left
    moved (`unrestored`), the memory authorities a passing failover row proved, each with
    where it was proved, and those still needed (`authorities`, `proved_authorities`), and
    whether the legs of the class pass (`class_legs_pass`): every one ran on an admitting
    corpus, every row that counts passed, and no setting was left moved, which fails the
    run whatever its rows say (`run_verdict`). A row withheld for any other reason, a
    build that lacks what it measures among them, counts: a measurement not made does not
    pass. Only an admission run's block says whether it admits its class (`admission`'s
    `admissible`), which also needs a failover row passed on each of `AUTHORITIES`."""
    rows = {f"{leg}.{name}": r for leg, named in legs.items() for name, r in named.items()}
    counted = [r["verdict"] for r in rows.values() if r.get("applies", True)]
    not_run = [leg for leg in class_legs(cls) if leg not in legs]
    moved = sorted(unrestored)
    authorities = authorities or Authorities({})
    return {
        "rows": {name: r["verdict"] for name, r in rows.items()},
        "not_counted": sorted(name for name, r in rows.items() if not r.get("applies", True)),
        "not_run": not_run,
        "unrestored": moved,
        "authorities": dict(authorities.proved),
        "needs": authorities.needs,
        "class_legs_pass": admitted
        and not not_run
        and not moved
        and bool(counted)
        and all(v == "pass" for v in counted),
    }


def read_report(path: Path | None) -> dict[str, Any]:
    """An earlier class report: {} for none; a file that does not read as a JSON object
    refuses the setup."""
    if path is None:
        return {}
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SetupRefused(f"{path}: {e}") from e
    if not isinstance(report, dict):
        raise SetupRefused(f"{path}: not a JSON object")
    return report


# --- the admission block ------------------------------------------------------------------

# A target's reading of the class run's report.
Source = Callable[[Mapping[str, Any]], float | None]


def _figure(*path: str, scale: float = 1.0) -> Source:
    """The figure at `path` under the report (or under a row), times `scale`; None where
    nothing measured it."""

    def read(report: Mapping[str, Any]) -> float | None:
        value: Any = report
        for key in path:
            value = value.get(key) if isinstance(value, Mapping) else None
        if isinstance(value, bool) or not isinstance(value, int | float):
            return None
        return float(value) * scale

    return read


def _leg(*path: str, scale: float = 1.0) -> Source:
    """The figure at `path` under the report's legs, times `scale`."""
    return _figure("legs", *path, scale=scale)


def _mix(entry: str, latency: str) -> Source:
    """The worst `latency` of the load mix's `entry` over every window a leg ran beside
    it (`ClassRun.beside_mix`). None unless a window passed the entry and each other
    window that sent it a call passed it too or could not bound its bar (`MIX_HOLDS`): a
    window that failed the entry, on a bar or on its errors, or answered none of its
    calls, leaves the target unmeasured."""
    figure = _figure("mix", entry, latency)

    def read(report: Mapping[str, Any]) -> float | None:
        windows = ((report.get("mix") or {}).get(entry) or {}).get("windows") or {}
        return figure(report) if windows.get("pass") and windows.keys() <= MIX_HOLDS else None

    return read


def _most(*reads: Source) -> Source:
    """The largest of several figures, each a bound's measurement; None unless every one
    was measured."""

    def read(report: Mapping[str, Any]) -> float | None:
        values = [r(report) for r in reads]
        return None if any(v is None for v in values) else max(v for v in values if v is not None)

    return read


def _chosen_graph(key: str, scale: float = 1.0) -> Source:
    """The figure `key` of the documents graph's cell at the `ef` and rescore multiplier
    the graph leg chose for every class (its `settings` row), times `scale`; None while
    it chose none."""
    figure = _figure(key, scale=scale)

    def read(report: Mapping[str, Any]) -> float | None:
        graph = (report.get("legs") or {}).get("graph") or {}
        chosen = graph.get("settings") or {}
        at = (chosen.get("ef"), chosen.get("rescore"))
        cells = (graph.get("documents") or {}).get("cells") or ()
        cell = next((c for c in cells if (c.get("ef"), c.get("rescore")) == at), None)
        return None if cell is None else figure(cell)

    return read


def _cold_p95(report: Mapping[str, Any]) -> float | None:
    """The slowest method's p95 over the searches of each restart of the cold leg
    (`COLD_RESTARTS`); None unless every restart measured one."""
    cold = (report.get("legs") or {}).get("cold") or {}
    p95s = [list(((cold.get(name) or {}).get("p95_ms") or {}).values()) for name in COLD_RESTARTS]
    return float(max(max(p) for p in p95s)) if all(p95s) else None


def _unmeasured(_report: Mapping[str, Any]) -> float | None:
    return None


_OTHER: Final[tuple[VectorClass, ...]] = ("entities", "tracker", "other")
# Per published target, the figure of the report that measured it in this run: a leg's
# row, or the load mix's entry over every leg it ran beside. A target nothing of this
# harness measures, or whose mix entry a window failed (`_mix`), reads None, so the run
# does not admit its class.
SOURCES: Final[Mapping[str, Source]] = MappingProxyType(
    {
        "knowledge_p95_ms": _mix("search.plain", "p95_ms"),
        "knowledge_p99_ms": _mix("search.plain", "p99_ms"),
        "unfiltered_p95_ms": _unmeasured,
        "permission_filtered_p95_ms": _mix("search.permissioned", "p95_ms"),
        "metadata_filtered_p95_ms": _most(
            *(
                _leg("metadata-filter", "documents", "chosen", "filters", f"{m} {f}", "p95_ms")
                for m in (HNSW, IVF)
                for f in FILTERS
            )
        ),
        "recall_at_10": _chosen_graph("recall_mean"),
        "link_depth1_ms": _mix("links.depth1", "p95_ms"),
        "link_3hop_ms": _mix("links.walk3", "p95_ms"),
        "sync_docs_per_hour": _leg("backfill", "writes", "docs_per_hour"),
        "backfill_days": _unmeasured,
        "vector_warm_p95_ms": _chosen_graph("p95_ms"),
        "vector_warm_cpu_s": _chosen_graph("cpu_ms_p95", scale=0.001),
        "vector_cold_p95_ms": _cold_p95,
        "lexical_p95_ms": _leg("lexical", "latency", "p95_ms"),
        "lexical_cpu_s": _leg("lexical", "latency", "cpu_ms_p95", scale=0.001),
        "literal_p95_ms": _leg("literal", "requests", "p95_ms"),
        "memory_vector_p95_ms": _leg("scoped", "memory", "p95_ms"),
        "memory_search_p95_ms": _unmeasured,
        "memory_cpu_s": _leg("scoped", "memory", "cpu_ms_p95", scale=0.001),
        "memory_conflict_cpu_s": _leg("scoped", "memory", "conflict", "cpu_s_p95_per_write"),
        "code_vector_p95_ms": _leg("scoped", "code", "p95_ms"),
        "code_search_p95_ms": _unmeasured,
        "code_cpu_s": _leg("scoped", "code", "cpu_ms_p95", scale=0.001),
        "conversations_vector_p95_ms": _leg("scoped", "conversations", "p95_ms"),
        "conversations_p95_ms": _unmeasured,
        "conversations_cpu_s": _leg("scoped", "conversations", "cpu_ms_p95", scale=0.001),
        "other_vector_p95_ms": _most(*(_leg("scoped", c, "p95_ms") for c in _OTHER)),
        "other_p95_ms": _unmeasured,
        "other_cpu_s": _most(*(_leg("scoped", c, "cpu_ms_p95", scale=0.001) for c in _OTHER)),
    }
)


def leg_verdicts(result: Mapping[str, Any]) -> dict[str, Verdict]:
    """The verdict of each leg that runs at the run's class (`class_legs`), the worst of
    its rows that count (`applies`); `withheld` for a leg the run did not reach."""
    legs = result.get("legs") or {}
    return {
        leg: worst(r["verdict"] for r in legs[leg].values() if r.get("applies", True))
        if legs.get(leg)
        else "withheld"
        for leg in class_legs(result["class"])
    }


def read_drill(path: Path | None, cls: CapacityClass) -> DrillReport:
    """The restore drill an admission run records (`--drill-report`), as far as it reads
    offline: a passed drill of the class-run deployment at its class. AdmissionRefused
    naming why the file is not one."""
    if path is None:
        raise AdmissionRefused(
            "a class run for admission needs --drill-report, the report of a passed "
            f"`loom restore-drill run --capacity-class {cls}` of this deployment"
        )
    try:
        report = read_model(path, DrillReport, "restore drill report")
    except ValueError as e:
        raise AdmissionRefused(f"--drill-report {path}: {e}") from None
    if report.capacity_class != cls:
        raise AdmissionRefused(
            f"--drill-report {path}: a drill of class {report.capacity_class}, not {cls}"
        )
    if report.verdict != "passed":
        reasons = "; ".join(report.reasons) or "no reason recorded"
        raise AdmissionRefused(f"--drill-report {path}: the drill {report.verdict}: {reasons}")
    return report


def drill_report(path: Path | None, cls: CapacityClass, version: str | None) -> DrillReport:
    """The restore drill an admission run records (`read_drill`), by the build the server
    under test serves (`version`, the one its `/v1/health` answers). AdmissionRefused
    naming why the file is not one."""
    report = read_drill(path, cls)
    if report.loom_version != version:
        raise AdmissionRefused(
            f"--drill-report {path}: the drill ran build {report.loom_version}, and the "
            f"server under test serves {version}: drill the build the class run measures"
        )
    return report


def drill_block(drill: DrillReport) -> dict[str, Any]:
    """What the admission block records of the restore drill: its recovery time against
    its class's bound, the indexes the reconcile reset and each vector class's rebuild."""
    return {
        "verdict": drill.verdict,
        "ended_at": drill.ended_at.isoformat(),
        "loom_version": drill.loom_version,
        "total_s": drill.timings.total_s,
        "bound_s": drill.bound_s,
        "index_resets": drill.index_resets,
        "index_rebuild": {
            cls: {"reset": r.reset, "rebuilt": r.rebuilt, "seconds": r.seconds}
            for cls, r in drill.index_rebuild.items()
        },
    }


def admission(
    result: Mapping[str, Any], drill: DrillReport, verdict: Verdict, authorities: Authorities
) -> dict[str, Any]:
    """The report's admission block: per published target its measured value and whether
    it meets it, the verdict of each leg that runs at the class, the memory authorities a
    passing failover row proved and those still needed, then why the other authority's
    report proved none of them (`authorities`, `proved_authorities`), the run's
    `verdict` and the restore drill. Admissible only when every one of those
    legs passed, the extra legs included, every target was measured and met, a failover
    row passed on each of `AUTHORITIES`, the run passed, which a setting a sweep left
    moved or one the plan could not store fails (`run_verdict`), and the drill passed:
    the recovery time is a class objective too."""
    targets = []
    for slo in capacity_class.SLOS:
        measured = SOURCES[slo.key](result)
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
    needs = authorities.needs
    return {
        "class": result["class"],
        "shape": result["shape"],
        "admissible": all(v == "pass" for v in verdicts.values())
        and all(t["met"] for t in targets)
        and not needs
        and verdict == "pass"
        and drill.verdict == "passed",
        "targets": targets,
        "legs": verdicts,
        "authorities": dict(authorities.proved),
        "needs": needs,
        "run_verdict": verdict,
        "restore_drill": drill_block(drill),
    }


def admission_line(block: Mapping[str, Any]) -> str:
    """What the run prints of its admission block: the value a platform admin sets, or the
    targets, legs, memory authorities, run verdict and drill that keep the class from
    being admitted."""
    if block["admissible"]:
        return f"admit: set capacity_class to {block['class']} through settings.set"
    missed = [t["key"] for t in block["targets"] if not t["met"]]
    failed = [f"{leg} ({v})" for leg, v in block["legs"].items() if v != "pass"]
    return (
        f"not admissible: targets not met or not measured: {', '.join(missed) or 'none'}; "
        f"legs not passed: {', '.join(failed) or 'none'}; "
        f"memory authorities not proved: {', '.join(block['needs']) or 'none'}; "
        f"run verdict: {block['run_verdict']}; "
        f"restore drill: {block['restore_drill']['verdict']}"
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


def replica_names(text: str) -> tuple[str, ...]:
    """The replicas `--replicas` names, comma-separated."""
    return tuple(r.strip() for r in text.split(",") if r.strip())


def hook_refusal(command: str, replicas: Sequence[str]) -> str:
    """Why the restart hook's flags refuse the setup: a command without `{replica}`, which
    would run the same command for every replica at once, or either flag without the
    other; '' when both are given or neither is."""
    if bool(command) != bool(replicas):
        return "--restart-command and --replicas go together"
    if command and "{replica}" not in command:
        return "--restart-command must hold {replica}, the replica each run restarts"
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


def run_verdict(run: ClassRun, verdicts: Iterable[str]) -> Verdict:
    """The worst of `verdicts`, or `fail` when a sweep left a setting moved, whatever the
    legs gave: a withheld run would hide that the deployment was left changed."""
    return "fail" if run.unrestored else worst(verdicts)


def dry_run(args: argparse.Namespace) -> int:
    """`--dry-run`: the legs in the order they would run, the corpus admission and every
    precondition read offline, sending no request: 0 when each holds, else 3. An
    `--admission` dry run also prints a "cannot admit" line for each thing that keeps the
    run from admitting its class whatever it measures (`cannot_admit`), which leaves the
    exit status alone: the first of a class's two runs is such a run."""
    from bench.documents_scale_governance import offline_checks, shape_authority

    refusals: list[str] = []
    cls = args.capacity_class
    try:
        legs = ordered_legs(args.leg, cls)
    except SetupRefused as e:
        refusals.append(str(e))
        asked = args.leg or ()
        every = EVERY_LEG in asked
        legs = [
            leg
            for leg in (*class_legs(cls), *ARM_LEGS)
            if leg in asked or (every and leg not in ARM_LEGS)
        ]
    if dpi.NAME in legs and (why := dpi.authority_refusal()):
        refusals.append(why)
    corpus = corpus_for(args)
    refusal = admits(corpus, args.dim) if corpus else f"{args.corpus} is not a listed corpus"
    print(f"class {cls}: {', '.join(legs) or 'no leg'}")
    print(f"corpus {args.corpus} at {args.dim} dimensions: {refusal or 'evidence'}")
    if refusal and (corpus is None or args.admission or args.apply_settings):
        refusals.append(refusal)
    if corpus is not None and not corpus.random and args.corpus_dir is None:
        refusals.append(f"corpus {corpus.name} needs --corpus-dir")
    if not (args.base_url or harness_env(args.env).get("LOOM_BASE_URL")):
        refusals.append("no server: pass --base-url or set LOOM_BASE_URL")
    replicas = replica_names(args.replicas)
    if why := hook_refusal(args.restart_command, replicas):
        refusals.append(why)
    try:
        dsl.read_tokens(args.tokens)
    except dsl.SetupRefused as e:
        refusals.append(str(e))
    if args.drill_report and not args.admission:
        refusals.append("--drill-report goes with --admission")
    # The build the server must serve, once the drill reads: a dry run sends no request.
    version: str | None = None
    ours: dict[str, Any] | None = None
    if args.admission:
        if args.shape != REFERENCE_SHAPE:
            refusals.append(
                f"a class run for admission runs on the reference shape, --shape {REFERENCE_SHAPE}"
            )
        try:
            drill = read_drill(args.drill_report, cls)
        except AdmissionRefused as e:
            refusals.append(str(e))
        else:
            version, ours = drill.loom_version, drill_block(drill)
            print(
                f"restore drill: passed at class {drill.capacity_class} by build "
                f"{drill.loom_version}, which the server must serve"
            )
    other_refused: list[str] = []
    same = ""
    try:
        other = read_report(args.other_authority_report)
    except SetupRefused as e:
        refusals.append(str(e))
    else:
        if args.other_authority_report:
            other_refused = other_refusals(other, cls, version, ours)
            found = ", ".join(other_refused)
            if not other_refused:
                theirs = failover_authority(other["legs"])
                found = f"with a passing {theirs} failover row"
                same = theirs if theirs == shape_authority(args.shape_file) else ""
                if version is None:
                    served = (other.get("server") or {}).get("version")
                    found += f" against build {served}, which the server must serve"
            print(f"other authority report: {args.other_authority_report} is a run {found}")
    extra = [leg for leg in legs if leg in EXTRA_LEGS]
    for check in offline_checks(extra, args.shape_file, args.plan_rates, cls):
        print(f"{check.leg}: {check.what}" + (f": {check.refusal}" if check.refusal else ""))
        if check.refusal:
            refusals.append(f"{check.leg}: {check.refusal}")
    if args.admission:
        hook = bool(args.restart_command and replicas)
        other_path = args.other_authority_report
        for why in cannot_admit(legs, cls, hook, other_path, other_refused, same):
            print(f"cannot admit: {why}")
    for why in refusals:
        print(f"not ready: {why}", file=sys.stderr)
    print("dry run: no request sent")
    return 3 if refusals else 0


def cannot_admit(
    legs: Sequence[str],
    cls: CapacityClass,
    hook: bool,
    other: Path | None,
    refused: Sequence[str],
    same: str,
) -> list[str]:
    """What keeps an admission run of `legs` from admitting class `cls` whatever it
    measures: a leg of the class it does not run (`--leg all` runs each), no restart hook
    (`hook` False), which withholds the cold leg's rows, no other authority's report, one
    the run refuses (`refused`, `other_refusals`), or one whose failover row proves the
    memory authority the shape file names for this run's own deployment (`same`, '' when
    they differ)."""
    out = []
    if missing := [leg for leg in class_legs(cls) if leg not in legs]:
        out.append(f"without --leg {EVERY_LEG}, {', '.join(missing)} do not run")
    if not hook:
        out.append(f"no --restart-command and --replicas: the cold leg's rows read {NO_HOOK}")
    if other is None:
        out.append(
            "no --other-authority-report: this run's failover row proves the memory "
            "authority of its own deployment alone"
        )
    elif refused:
        out.append(f"--other-authority-report {other} is a run {', '.join(refused)}")
    elif same:
        out.append(
            f"--other-authority-report {other} proves {same}, the memory authority the "
            "shape file names"
        )
    return out


def run_class(args: argparse.Namespace) -> int:
    """The class run from its parsed arguments: the exit status."""
    legs = ordered_legs(args.leg, args.capacity_class)
    if dpi.NAME in legs and (why := dpi.authority_refusal()):
        raise SetupRefused(why)
    if args.drill_report and not args.admission:
        raise SetupRefused("--drill-report goes with --admission")
    if args.admission and args.shape != REFERENCE_SHAPE:
        raise AdmissionRefused(
            f"a class run for admission runs on the reference shape, --shape {REFERENCE_SHAPE}"
        )
    corpus = corpus_for(args)
    refusal = admits(corpus, args.dim) if corpus else f"{args.corpus} is not a listed corpus"
    if refusal and (args.admission or args.apply_settings):
        print(f"{ADMISSION}: {refusal}", file=sys.stderr)
        return 3
    if corpus is None:
        raise SetupRefused(refusal)
    replicas = replica_names(args.replicas)
    if why := hook_refusal(args.restart_command, replicas):
        raise SetupRefused(why)
    env = harness_env(args.env)
    base_url = args.base_url or env.get("LOOM_BASE_URL", "")
    if not base_url:
        raise SetupRefused("no server: pass --base-url or set LOOM_BASE_URL")
    tokens = dsl.read_tokens(args.tokens)
    other = read_report(args.other_authority_report)
    server = ds.free_server(base_url, None if corpus.random else corpus)
    drill = (
        drill_report(args.drill_report, args.capacity_class, server.get("version"))
        if args.admission
        else None
    )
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
        restart_command=args.restart_command,
        replicas=replicas,
        host_memory_gb=args.host_memory_gb,
        cold_wait_s=args.cold_wait_s,
        steady_docs_per_hour=args.steady_docs_per_hour,
        out=out,
        result=header(args, corpus, refusal, server),
        shape_file=args.shape_file,
        plan_rates=args.plan_rates,
        args=args,
    )
    reads_loaded_store(run)
    run.read_settings()
    run.cluster = server_cluster(ch, run.settings)
    if MIXED & set(legs):
        attach_mix(run, tokens, run.shape)
    try:
        # Served while the legs run: the identity provider the per-item leg signs in through.
        with arms.serving_idp(args, wanted=dpi.NAME in legs) as run.idp:
            verdicts = [run_legs(run, legs, admitted=not refusal)]
        legs_run = run.result.get("legs", {})
        authorities = proved_authorities(
            legs_run,
            args.capacity_class,
            other,
            str(args.other_authority_report or ""),
            str(server.get("version") or ""),
            None if drill is None else drill_block(drill),
        )
        summary = roll_up(legs_run, args.capacity_class, not refusal, run.unrestored, authorities)
        run.keep("admission", summary)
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
    refused = False
    if drill is not None:
        block = admission(run.result, drill, verdict, authorities)
        run.keep("admission", {**summary, **block})
        print(admission_line(block), flush=True)
        refused = not block["admissible"]
    print(f"class run {args.capacity_class}: {verdict}; wrote {out}")
    return 3 if refused else exit_status(verdict)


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
    p.add_argument(
        "--drill-report",
        type=Path,
        metavar="FILE",
        help="with --admission, required: the report of a passed loom restore-drill run of "
        "this deployment at its class, by the build the server serves; refused (exit 3) "
        "before any leg runs otherwise",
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
    p.add_argument(
        "--leg",
        action="append",
        choices=(*ALL_LEGS, *ARM_LEGS, EVERY_LEG),
        help=f"a leg to run, in the listed order, or {EVERY_LEG} for every leg that runs at "
        "the class, as a run that admits its class needs; default: every leg that runs at "
        f"the class but {', '.join(EXTRA_LEGS)}; {', '.join(ARM_LEGS)} runs only when named",
    )
    arms.add_idp_args(p)
    dpi.add_args(p)
    p.add_argument(
        "--shape-file",
        type=Path,
        help="the failover leg's JSON deployment shape: its servers, workers, replicas, "
        "Keeper nodes and the argv that stops and starts each",
    )
    p.add_argument(
        "--plan-rates",
        type=Path,
        help="an earlier report whose audit and receipt rates seed the governance leg",
    )
    p.add_argument(
        "--other-authority-report",
        type=Path,
        help="the report of an admission run of the same class and build against a "
        "deployment of the other memory authority, whose passing failover row and restore "
        "drill this run's admission needs",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="print the legs and check every precondition offline, sending no request",
    )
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
        help="the cold leg's hook, a shell command with {replica} for the name: restarts "
        "that ClickHouse replica, drops its page cache and exits 0 once ClickHouse answers",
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
        return dry_run(args) if args.dry_run else run_class(args)
    except (SetupRefused, dsl.SetupRefused) as e:
        print(f"setup refused: {e}", file=sys.stderr)
        return 2
    except AdmissionRefused as e:
        print(f"admission refused: {e}", file=sys.stderr)
        return 3
    except SystemExit as e:
        if not isinstance(e.code, str):
            raise
        print(f"setup refused: {e.code}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

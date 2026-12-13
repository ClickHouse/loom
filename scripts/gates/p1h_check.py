"""Read the vector index numbers of a cell and judge each against its pass line: the memory
vector index beside the document indexes, one named check per number.

    uv run python -P -m scripts.gates.p1h_check --prometheus <url>   # every check
    uv run python -P -m scripts.gates.p1h_check --documents          # the document half

(a) Ready indexes a build pass covers: every `ready` build row of loom.memory_vector_state
    stamped within STAMP_FRESH_SECONDS, and every memory_vector_index pass in
    loom.worker_status inside PASS_BUDGET_SECONDS, beside the count of indexed namespaces.
(b) Merge cost: the CPU of each merge of loom.memory_vectors into a part of LAW_ROWS rows or
    more (system.part_log) against the measured law, beside each replica's graph build
    threads. Recorded with it: the new parts each writer's inserts made, with their rate,
    and the index inserts that failed, each of which left its rows unsent (under the
    Postgres authority, a delivery owed to the delivery worker).
(c) Cache fit: each replica's vector index cache size and the bytes it holds, its cache
    misses on document searches and on the memory build's reads against one load per graph
    part, and the builds that failed with `cache_too_small`. `--documents` reads the
    document index's half alone.
(d) The window after an erasure or a purge: per indexed namespace, the time from the newest
    erasure reset or purge request to the next ready row; rebuilds a day by reason
    (`loom.vector_index.builds`, from Prometheus); the build's and the merges' CPU.
    Recorded: (d) has no pass line.

The tool is not in the image: run it from a clone at the deployed version with the
deployment's `LOOM_*` environment. It sends SELECTs only. Each system table is read on
every replica of LOOM_CH_CLUSTER through `clusterAllReplicas`, and every replica must
answer; a server that does not know the cluster is read alone, and the run says so.

Exit codes: 0 every check passed or was recorded, 1 a check failed, 2 a check could not be
measured: nothing to judge in the window, or a read failed.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple, cast

if (_ROOT := str(Path(__file__).resolve().parents[2])) not in sys.path:  # run as a file
    sys.path.insert(0, _ROOT)

from server.core.ch_errors import error_code
from server.core.ch_names import split_table
from server.core.schema.preflight import CLUSTER_DOESNT_EXIST
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.build import PASS_BUDGET_SECONDS
from server.core.vectors.index.domain import IndexSpec, IndexState
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.vector_index import MEMORY_INDEX
from server.settings import settings

PASS = "PASS"
FAIL = "FAIL"
UNMEASURED = "NOT MEASURED"
RECORDED = "RECORDED"
EXIT = {PASS: 0, RECORDED: 0, FAIL: 1, UNMEASURED: 2}

FRESHNESS = "(a) ready indexes a build pass covers"
MERGES = "(b) merge cost"
CACHE = "(c) cache fit"
WINDOW = "(d) the window after an erasure or a purge"

# The log_comment of every statement the tool sends.
TAG = "gate.p1h_check"
# The merge law, measured on real 3,072-dim vectors merged into one graph part: 19.64 CPU-s
# for a 51,100-row part, growing with the rows to a power between 1.22 and 1.33 above it.
# A merge into a smaller part is recorded, not judged.
LAW_ROWS = 51_100
LAW_CPU_S = 19.64
LAW_EXPONENTS = (1.22, 1.33)
# How far outside that band a merge's CPU may read and still pass. part_log's CPU reads
# 5-14% below the container's, which the law was measured by.
LAW_MARGIN = 0.25
# The most namespaces or merges one line list shows.
SHOWN = 5
CACHE_SIZE = "vector_similarity_index_cache_size"
BUILD_THREADS = "max_build_vector_similarity_index_thread_pool_size"


def window(alias: str = "") -> str:
    """The rows of a system log table from the last `{hours}` hours."""
    return (
        f"{alias}event_date >= toDate(now() - toIntervalHour({{hours:UInt32}})) "
        f"AND {alias}event_time > now() - toIntervalHour({{hours:UInt32}})"
    )


SERVER_SETTINGS = (
    "SELECT hostName() AS replica, name, toUInt64OrZero(value) AS value "
    f"FROM system.server_settings WHERE name IN ('{CACHE_SIZE}', '{BUILD_THREADS}')"
)
CACHE_HELD = (
    "SELECT hostName() AS replica, toUInt64(greatest(value, 0)) AS bytes "
    "FROM system.metrics WHERE metric = 'VectorSimilarityIndexCacheBytes'"
)
# The parts that hold a graph: every other part of an index table has no skip index.
GRAPH_PARTS = (
    "SELECT hostName() AS replica, count() AS parts FROM system.parts "
    "WHERE database = {db:String} AND table IN {tables:Array(String)} AND active "
    "AND secondary_indices_uncompressed_bytes > 0 GROUP BY replica"
)
# Every part event of the index tables in the window, on every replica: with the parts held
# now, at least every part that held a graph at some time in the window.
CHURN = (
    "SELECT count() AS churn FROM system.part_log WHERE "
    + window()
    + " AND database = {db:String} AND table IN {tables:Array(String)}"
)
# The reads of the graphs by replica: document searches (a read of the document index
# outside the workers) and, with `with_build`, every statement of the memory build.
READS = (
    "SELECT hostName() AS replica, startsWith(log_comment, {build:String}) AS build, "
    "count() AS statements, sum(ProfileEvents['VectorSimilarityIndexCacheMisses']) AS misses, "
    "sum(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds']) / 1e6 "
    "AS cpu_s FROM system.query_log WHERE "
    + window()
    + " AND type = 'QueryFinish' AND ((query_kind = 'Select' AND has(tables, {chunks:String}) "
    "AND NOT startsWith(log_comment, 'worker.')) "
    "OR ({with_build:UInt8} = 1 AND startsWith(log_comment, {build:String}))) "
    "GROUP BY replica, build"
)
MERGE_ROWS = (
    "SELECT hostName() AS replica, rows, duration_ms / 1000 AS seconds, "
    "(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds']) / 1e6 "
    "AS cpu_s FROM system.part_log WHERE "
    + window()
    + " AND database = {db:String} AND table = {table:String} "
    "AND event_type = 'MergeParts' AND error = 0 ORDER BY event_time"
)
# The new parts of the index table, by the op or worker whose insert made each: the first
# word of its statement's log_comment. An async insert's part is made by its flush, which
# carries the insert's log_comment.
NEW_PARTS = (
    "SELECT if(q.writer = '', 'unattributed', q.writer) AS writer, count() AS parts "
    "FROM system.part_log AS p LEFT JOIN (SELECT query_id, "
    "any(splitByChar(' ', log_comment)[1]) AS writer FROM system.query_log WHERE "
    + window()
    + " AND type = 'QueryFinish' AND query_kind IN ('Insert', 'AsyncInsertFlush') "
    "AND has(tables, {qualified:String}) "
    "GROUP BY query_id) AS q ON p.query_id = q.query_id WHERE "
    + window("p.")
    + " AND p.database = {db:String} AND p.table = {table:String} AND p.event_type = 'NewPart' "
    "GROUP BY writer"
)
FAILED_INSERTS = (
    "SELECT splitByChar(' ', log_comment)[1] AS writer, count() AS failed "
    "FROM system.query_log WHERE "
    + window()
    + " AND type IN ('ExceptionBeforeStart', 'ExceptionWhileProcessing') "
    "AND query_kind = 'Insert' AND has(tables, {qualified:String}) GROUP BY writer"
)
PASSES = (
    "SELECT dateDiff('millisecond', pass_started, pass_finished) / 1000 AS seconds "
    "FROM loom.worker_status FINAL "
    "WHERE worker = {worker:String} AND pass_started > now() - toIntervalHour({hours:UInt32})"
)
NOW = "SELECT toUnixTimestamp64Milli(now64(3)) AS now_ms"
STATEMENTS = (
    SERVER_SETTINGS,
    CACHE_HELD,
    GRAPH_PARTS,
    CHURN,
    READS,
    MERGE_ROWS,
    NEW_PARTS,
    FAILED_INSERTS,
    PASSES,
    NOW,
)

_SYSTEM_TABLE = re.compile(r"\bsystem\.\w+")


def on_every_replica(sql: str, cluster: str) -> str:
    """`sql` with each system table read on every replica of `cluster`."""
    return _SYSTEM_TABLE.sub(lambda m: f"clusterAllReplicas('{cluster}', {m.group(0)})", sql)


def mib(n: int) -> str:
    return f"{n / 2**20:,.1f} MiB"


def named(state: IndexState) -> str:
    return f"{state.org}/{state.namespace}"


@dataclass(frozen=True)
class Check:
    name: str
    verdict: str
    lines: list[str]

    def render(self) -> str:
        return "\n".join([f"{self.name}: {self.verdict}", *(f"  {line}" for line in self.lines)])


class Merge(NamedTuple):
    replica: str
    rows: int
    seconds: float
    cpu_s: float


class Replica(NamedTuple):
    name: str
    cache_bytes: int
    held_bytes: int
    # The parts of the index tables in scope that hold a graph on this replica now.
    graph_parts: int
    searches: int
    search_misses: int
    build_reads: int
    build_misses: int


class Window(NamedTuple):
    org: str
    namespace: str
    rows: int
    # `erasure` or `purge`, whichever came last.
    event: str
    # Until the next ready row when `closed`, else since the event.
    seconds: float
    closed: bool


# (a)


def check_freshness(states: Sequence[IndexState], passes: Sequence[float]) -> Check:
    """Every ready index stamped within STAMP_FRESH_SECONDS and every build pass inside
    PASS_BUDGET_SECONDS. A namespace whose method is no longer `hnsw` is being turned off,
    and its row is not judged."""
    indexed = [s for s in states if s.method == vi.HNSW]
    ready = [s for s in indexed if s.build == vi.READY]
    stale = sorted((s for s in ready if not s.fresh()), key=lambda s: -s.build_age_ms)
    lines = [f"indexed namespaces {len(indexed):,}, ready {len(ready):,}"]
    if ready:
        oldest = max(s.build_age_ms for s in ready) / 1000
        lines.append(
            f"oldest ready stamp {oldest:,.0f} s; pass line: every ready stamp within "
            f"{vi.STAMP_FRESH_SECONDS} s"
        )
        lines += [f"stale: {named(s)} {s.build_age_ms / 1000:,.0f} s" for s in stale[:SHOWN]]
    if passes:
        lines.append(
            f"memory_vector_index passes {len(passes):,}: median "
            f"{statistics.median(passes):,.1f} s, longest {max(passes):,.1f} s; "
            f"pass line: none past {PASS_BUDGET_SECONDS:.0f} s"
        )
    else:
        lines.append("no memory_vector_index pass in the window")
    if stale or any(p > PASS_BUDGET_SECONDS for p in passes):
        return Check(FRESHNESS, FAIL, lines)
    return Check(FRESHNESS, PASS if ready and passes else UNMEASURED, lines)


# (b)


def law_band(rows: int) -> tuple[float, float]:
    """The CPU-s a merge into a part of `rows` rows may take and pass."""
    low, high = (LAW_CPU_S * (rows / LAW_ROWS) ** e for e in LAW_EXPONENTS)
    return low * (1 - LAW_MARGIN), high * (1 + LAW_MARGIN)


def _within_law(m: Merge) -> bool:
    low, high = law_band(m.rows)
    return low <= m.cpu_s <= high


def _listed(counts: Mapping[str, float], unit: Callable[[float], str]) -> str:
    return ", ".join(f"{w} {unit(n)}" for w, n in sorted(counts.items())) or "none"


def check_merges(
    merges: Sequence[Merge],
    threads: Mapping[str, int],
    new_parts: Mapping[str, int],
    failed: Mapping[str, int],
    *,
    hours: int,
) -> Check:
    """Each merge into LAW_ROWS rows or more inside the law's band; the write side
    recorded."""
    judged = [m for m in merges if m.rows >= LAW_ROWS]
    outside = [m for m in judged if not _within_law(m)]
    small = [m for m in merges if m.rows < LAW_ROWS]
    low_e, high_e = LAW_EXPONENTS
    lines = [
        f"graph build threads by replica: {_listed(threads, str)}",
        f"merges into {LAW_ROWS:,} rows or more {len(judged):,}, outside the band "
        f"{len(outside):,}; pass line: each one's CPU within {LAW_MARGIN:.0%} of "
        f"{LAW_CPU_S} CPU-s x (rows / {LAW_ROWS:,}) ^ {low_e}-{high_e}",
    ]
    for m in (outside or judged)[:SHOWN]:
        low, high = law_band(m.rows)
        lines.append(
            f"{m.replica}: {m.rows:,} rows, {m.cpu_s:,.1f} CPU-s in {m.seconds:,.1f} s; "
            f"band {low:,.1f}-{high:,.1f}"
        )
    seconds = hours * 3600
    lines += [
        f"smaller merges {len(small):,}, {sum(m.cpu_s for m in small):,.1f} CPU-s: recorded",
        f"new parts, by writer: {_listed(new_parts, lambda n: f'{n:,} ({n / seconds:.3g}/s)')}",
        f"failed index inserts, by writer: {_listed(failed, lambda n: f'{n:,}')}",
    ]
    if outside:
        return Check(MERGES, FAIL, lines)
    return Check(MERGES, PASS if judged else UNMEASURED, lines)


# (c)


def check_cache(
    replicas: Sequence[Replica], churn: int, states: Mapping[IndexSpec, Sequence[IndexState]]
) -> Check:
    """Every ready graph held on every replica after its first read, and no build failed
    with `cache_too_small`. A replica that holds its graphs misses once on each part whose
    graph it loads, so its misses stay within the graph parts it holds now plus every
    part event of the window; one that drops graphs misses again on each read."""
    lines = []
    ready = 0
    for spec, rows in states.items():
        graphs = [s for s in rows if s.method == vi.HNSW and s.build == vi.READY]
        ready += len(graphs)
        on_disk = sum(int(s.detail.get("graph_bytes") or 0) for s in graphs)
        lines.append(
            f"{spec.index_name}: ready indexes {len(graphs):,}, graphs {mib(on_disk)} on disk"
        )
    memory = MEMORY_INDEX in states
    over = []
    for r in replicas:
        loads = r.graph_parts + churn
        build = f"; memory build reads {r.build_reads:,}, misses {r.build_misses:,}"
        lines.append(
            f"{r.name}: cache {mib(r.cache_bytes)}, held {mib(r.held_bytes)}; document "
            f"searches {r.searches:,}, misses {r.search_misses:,}{build if memory else ''}; "
            f"at most {loads:,} graph loads"
        )
        if r.search_misses + r.build_misses > loads:
            over.append(r.name)
    too_small = [
        (spec, s)
        for spec, rows in states.items()
        for s in rows
        if s.method == vi.HNSW
        and s.build == vi.FAILED
        and s.detail.get("reason") == vi.CACHE_TOO_SMALL
    ]
    lines.append(f"cache_too_small builds {len(too_small):,}")
    lines += [
        f"{spec.index_name} {named(s)}: graphs {mib(int(s.detail.get('graph_bytes') or 0))}, "
        f"cache {mib(int(s.detail.get('cache_bytes') or 0))}"
        for spec, s in too_small[:SHOWN]
    ]
    lines.append(
        "pass line: no replica misses more than once per graph part, and no cache_too_small build"
    )
    if over or too_small:
        return Check(CACHE, FAIL, lines)
    reads = sum(r.searches + r.build_reads for r in replicas)
    return Check(CACHE, PASS if ready and reads else UNMEASURED, lines)


# (d)


def window_of(state: IndexState, now_ms: int) -> Window | None:
    """The window after the namespace's newest erasure reset or purge request: closed by
    the ready row of a build that began after it. None with neither."""
    events = []
    if state.reset_reason == vi.RESET_ERASURE and state.reset:
        events.append((now_ms - state.reset, vi.RESET_ERASURE))
    if state.purge_age_ms is not None:
        events.append((state.purge_age_ms, vi.PURGE))
    if not events:
        return None
    age_ms, event = min(events)
    named_by = (state.org, state.namespace, state.counted_rows(), event)
    started_ms = state.ages_ms.get(vi.STARTED_AT)
    ready_ms = state.ages_ms.get(vi.READY_AT)
    if started_ms is not None and ready_ms is not None and started_ms <= age_ms:
        return Window(*named_by, (age_ms - ready_ms) / 1000, True)
    return Window(*named_by, age_ms / 1000, False)


def _said(w: Window | None) -> str:
    if w is None:
        return "no erasure or purge"
    if w.closed:
        return f"{w.event}, ready again after {w.seconds:,.0f} s"
    return f"{w.event}, not ready again {w.seconds:,.0f} s after it"


def check_window(
    states: Sequence[IndexState],
    now_ms: int,
    rebuilds: Mapping[str, float] | None,
    build_cpu_s: float,
    merge_cpu_s: float,
    *,
    hours: int,
) -> Check:
    """The windows, the rebuilds a day by reason and the build's CPU, recorded."""
    day = 24 / hours
    indexed = [s for s in states if s.method == vi.HNSW]
    windows = [w for w in (window_of(s, now_ms) for s in indexed) if w is not None]
    closed = [w.seconds for w in windows if w.closed]
    still = [w.seconds for w in windows if not w.closed]
    lines = [
        f"namespaces with an erasure or a purge {len(windows):,}: ready again {len(closed):,}"
        + (f", longest {max(closed):,.0f} s" if closed else "")
        + f"; still building {len(still):,}"
        + (f", longest {max(still):,.0f} s so far" if still else "")
    ]
    if indexed:
        largest = max(indexed, key=lambda s: s.counted_rows())
        lines.append(
            f"largest indexed namespace {named(largest)} ({largest.counted_rows():,} rows): "
            f"{_said(window_of(largest, now_ms))}"
        )
    if rebuilds is None:
        lines.append("rebuilds a day by reason: not read (pass --prometheus)")
    else:
        said = ", ".join(f"{k} {n * day:,.1f}" for k, n in sorted(rebuilds.items()))
        lines.append(f"rebuilds a day by reason: {said or 'none'}")
    lines.append(
        f"build statements {build_cpu_s * day:,.1f} CPU-s a day; merges "
        f"{merge_cpu_s * day:,.1f} CPU-s a day"
    )
    return Check(WINDOW, UNMEASURED if rebuilds is None else RECORDED, lines)


# The reads


def prometheus_query(url: str, promql: str) -> list[dict[str, Any]]:
    """The samples of an instant query to the Prometheus HTTP API at `url`."""
    query = urllib.parse.urlencode({"query": promql})
    with urllib.request.urlopen(f"{url.rstrip('/')}/api/v1/query?{query}", timeout=30) as r:
        body = json.load(r)
    if body.get("status") != "success":
        raise RuntimeError(f"Prometheus answered {body.get('status')}: {body.get('error', '')}")
    return list(body["data"]["result"])


class Cell:
    """The statements, over a raw client; a read two checks share is sent once."""

    def __init__(
        self, ch: Any, *, hours: int, cluster: str, prometheus: str = "", job: str = ""
    ) -> None:
        self.ch, self.hours, self.cluster = ch, hours, cluster
        self.prometheus, self.job = prometheus, job
        self.db, _ = split_table(MEMORY_INDEX.index_table)
        self._memo: dict[object, Any] = {}

    def rows(self, sql: str, params: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        """The rows of one statement, each system table read on every replica."""
        if self.cluster and _SYSTEM_TABLE.search(sql):
            try:
                # every replica answers, or the read fails: a profile cannot skip one
                return self._select(
                    on_every_replica(sql, self.cluster), params, skip_unavailable_shards=0
                )
            except Exception as e:
                if error_code(e) != CLUSTER_DOESNT_EXIST:
                    raise
                print(
                    f"note: this server does not know cluster {self.cluster!r}; its own "
                    "system tables are read alone",
                    flush=True,
                )
                self.cluster = ""
        return self._select(sql, params)

    def _select(
        self, sql: str, params: Mapping[str, Any] | None, **settings_: Any
    ) -> list[dict[str, Any]]:
        result = self.ch.query(
            sql, parameters=dict(params or {}), settings={"log_comment": TAG, **settings_}
        )
        return [dict(zip(result.column_names, row, strict=True)) for row in result.result_rows]

    def _once[T](self, key: object, read: Callable[[], T]) -> T:
        if key not in self._memo:
            self._memo[key] = read()
        return cast(T, self._memo[key])

    def states(self, spec: IndexSpec) -> list[IndexState]:
        """The state of every namespace of the index, as the build reads it."""
        sql = index_state.sql(spec).build_states
        return self._once(spec, lambda: [vi.index_state(r) for r in self.rows(sql)])

    def passes(self) -> list[float]:
        rows = self.rows(PASSES, {"worker": MEMORY_INDEX.worker, "hours": self.hours})
        return [float(r["seconds"]) for r in rows]

    def server_settings(self) -> dict[str, dict[str, int]]:
        def read() -> dict[str, dict[str, int]]:
            out: dict[str, dict[str, int]] = {}
            for r in self.rows(SERVER_SETTINGS):
                out.setdefault(str(r["replica"]), {})[str(r["name"])] = int(r["value"])
            return out

        return self._once(SERVER_SETTINGS, read)

    def threads(self) -> dict[str, int]:
        return {r: s.get(BUILD_THREADS, 0) for r, s in self.server_settings().items()}

    def _index_params(self) -> dict[str, Any]:
        """The memory index table, as the system tables name it."""
        name = MEMORY_INDEX.index_name
        return {"hours": self.hours, "db": self.db, "table": name, "qualified": f"{self.db}.{name}"}

    def merges(self) -> list[Merge]:
        return self._once(
            MERGE_ROWS,
            lambda: [
                Merge(str(r["replica"]), int(r["rows"]), float(r["seconds"]), float(r["cpu_s"]))
                for r in self.rows(MERGE_ROWS, self._index_params())
            ],
        )

    def new_parts(self) -> dict[str, int]:
        rows = self.rows(NEW_PARTS, self._index_params())
        return {str(r["writer"]): int(r["parts"]) for r in rows}

    def failed_inserts(self) -> dict[str, int]:
        rows = self.rows(FAILED_INSERTS, self._index_params())
        return {str(r["writer"]) or "unattributed": int(r["failed"]) for r in rows}

    def reads(self, *, with_build: bool) -> dict[tuple[str, int], dict[str, Any]]:
        db, name = split_table(DOCUMENT_INDEX.index_table)
        params = {
            "hours": self.hours,
            "chunks": f"{db}.{name}",
            "build": f"worker.{MEMORY_INDEX.worker}",
            "with_build": int(with_build),
        }
        return self._once(
            (READS, with_build),
            lambda: {(str(r["replica"]), int(r["build"])): r for r in self.rows(READS, params)},
        )

    def replicas(self, specs: Sequence[IndexSpec], *, with_build: bool) -> list[Replica]:
        tables = [spec.index_name for spec in specs]
        sizes = self.server_settings()
        held = {str(r["replica"]): int(r["bytes"]) for r in self.rows(CACHE_HELD)}
        parts = {
            str(r["replica"]): int(r["parts"])
            for r in self.rows(GRAPH_PARTS, {"db": self.db, "tables": tables})
        }
        reads = self.reads(with_build=with_build)
        out = []
        for name in sorted({*sizes, *held, *parts, *(r for r, _ in reads)}):
            search = reads.get((name, 0), {})
            build = reads.get((name, 1), {}) if with_build else {}
            out.append(
                Replica(
                    name,
                    cache_bytes=sizes.get(name, {}).get(CACHE_SIZE, 0),
                    held_bytes=held.get(name, 0),
                    graph_parts=parts.get(name, 0),
                    searches=int(search.get("statements") or 0),
                    search_misses=int(search.get("misses") or 0),
                    build_reads=int(build.get("statements") or 0),
                    build_misses=int(build.get("misses") or 0),
                )
            )
        return out

    def churn(self, specs: Sequence[IndexSpec]) -> int:
        params = {"hours": self.hours, "db": self.db, "tables": [s.index_name for s in specs]}
        return sum(int(r["churn"]) for r in self.rows(CHURN, params))

    def build_cpu_s(self) -> float:
        reads = self.reads(with_build=True)
        return sum(float(r["cpu_s"] or 0) for (_, build), r in reads.items() if build)

    def now_ms(self) -> int:
        return int(self.rows(NOW)[0]["now_ms"])

    def rebuilds(self) -> dict[str, float] | None:
        """The memory index's builds begun again in the window, by reason; None with no
        Prometheus to read them from."""
        if not self.prometheus:
            return None
        match = f'index="{MEMORY_INDEX.index_name}"'
        if self.job:
            match += f",job={json.dumps(self.job)}"
        promql = (
            f"sum by (reason) (increase(loom_vector_index_builds_total{{{match}}}[{self.hours}h]))"
        )
        return {
            str(s["metric"].get("reason", "")): float(s["value"][1])
            for s in prometheus_query(self.prometheus, promql)
        }


def cache(cell: Cell, *, documents: bool) -> Check:
    specs = (DOCUMENT_INDEX,) if documents else (DOCUMENT_INDEX, MEMORY_INDEX)
    return check_cache(
        cell.replicas(specs, with_build=not documents),
        cell.churn(specs),
        {spec: cell.states(spec) for spec in specs},
    )


def steps(cell: Cell, *, documents: bool) -> list[tuple[str, Callable[[], Check]]]:
    """Each check by name, with the reads it takes."""
    if documents:
        return [(CACHE, lambda: cache(cell, documents=True))]
    return [
        (FRESHNESS, lambda: check_freshness(cell.states(MEMORY_INDEX), cell.passes())),
        (
            MERGES,
            lambda: check_merges(
                cell.merges(),
                cell.threads(),
                cell.new_parts(),
                cell.failed_inserts(),
                hours=cell.hours,
            ),
        ),
        (CACHE, lambda: cache(cell, documents=False)),
        (
            WINDOW,
            lambda: check_window(
                cell.states(MEMORY_INDEX),
                cell.now_ms(),
                cell.rebuilds(),
                cell.build_cpu_s(),
                sum(m.cpu_s for m in cell.merges()),
                hours=cell.hours,
            ),
        ),
    ]


def run(cell: Cell, *, documents: bool) -> int:
    verdicts = []
    for name, step in steps(cell, documents=documents):
        try:
            check = step()
        except Exception as e:  # noqa: BLE001 — a read that fails leaves its check unmeasured, never passed
            check = Check(name, UNMEASURED, [f"could not read: {type(e).__name__}: {e}"])
        print(check.render(), flush=True)
        verdicts.append(check.verdict)
    worst = FAIL if FAIL in verdicts else UNMEASURED if UNMEASURED in verdicts else PASS
    print(f"verdict {worst}", flush=True)
    return EXIT[worst]


def _hours(value: str) -> int:
    hours = int(value)
    if not 1 <= hours <= 720:
        raise argparse.ArgumentTypeError("--hours takes 1 to 720")
    return hours


def parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="p1h_check", description="Check the vector indexes of a cell at its scale."
    )
    p.add_argument(
        "--documents", action="store_true", help="the document half of the cache check alone"
    )
    # not a setting: the window the system logs are read over
    p.add_argument("--hours", type=_hours, default=24, help="hours of logs to read (1-720)")
    p.add_argument("--prometheus", default="", help="Prometheus URL, for the rebuilds a day")
    p.add_argument("--prometheus-job", default="", help="the job label of this cell's series")
    args = p.parse_args(argv)
    if args.prometheus and not args.prometheus.startswith(("http://", "https://")):
        p.error("--prometheus takes an http:// or https:// URL")
    return args


def main(argv: list[str] | None = None, ch: Any = None) -> int:
    args = parse(argv)
    if ch is None:
        try:
            from server.core.schema import migrate

            ch = migrate.client()
        except Exception as e:  # noqa: BLE001 — a refused connection is "could not measure"
            print(f"ERROR: {type(e).__name__}: {e}", flush=True)
            return 2
    cell = Cell(
        ch,
        hours=args.hours,
        cluster=settings.ch_cluster,
        prometheus=args.prometheus,
        job=args.prometheus_job,
    )
    return run(cell, documents=args.documents)


if __name__ == "__main__":
    sys.exit(main())

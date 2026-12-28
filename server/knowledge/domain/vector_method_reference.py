"""What a vector search method would cost a scope, as a set's dry run states it: the
partitions and parts, the loaded memory, the storage, the build, rebuild and cold-load
times, the dead-row rebuild cadence, the search time and the shares of the memory
budget, with a warning for each figure worth a second look.

`REFERENCE_ROWS` holds one published benchmark row per measured vector width and
namespace size: the graph's and the scan's recall@10 and p95 for the default search, on
synthetic vectors. A width or a method with no row answers no search time (warning
`no_reference`), and the method is still offered: each build checks its recall on the
scope's own vectors before a search reads it.

A dry run that names a fallback also prices it (`fallback_cost`): the share of the
namespace's searches of the last day its fallback answered, their rate, and the CPU one
search through it takes, from the rows it ranks and their width at a provisional scan
rate (`EXACT_ROWS_PER_CPU_SECOND`).

A graph is stored once more on disk, two bytes a dimension (`Array(BFloat16)`,
uncompressed), beside its quantized vectors and links, and takes its loaded bytes in
memory, the allocator's block model (`server/core/vectors/index/arena.py`): ClickHouse
loads the whole graph to search it. A clustered (`ivf`) scope adds its router to memory,
a float32 centroid per cluster, and nothing to storage: its coded copy is counted
already. A scan adds neither.

Only a benchmark change edits the constants.

Pure: no I/O.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Final, NamedTuple

from server.core.vectors.index import arena, ivf
from server.core.vectors.index import domain as vi
from server.core.vectors.index.classes import DERIVED_SCOPE, Method, VectorClass
from server.knowledge.domain import shadow_clusters
from server.knowledge.domain.vector_search_option import (
    ONE_CLUSTER,
    SHADOW_ONE_CLUSTER,
    WarningCode,
    duration_text,
    percent,
    words,
)
from server.settings import (
    VECTOR_BUDGET_SETTING,
    VECTOR_MIN_CHUNKS_SETTING,
    VECTOR_NOT_HELPING_SETTING,
    VECTOR_ORG_SHARE_SETTING,
    VECTOR_PART_BUDGET_SETTING,
)


class ReferenceRow(NamedTuple):
    """One published benchmark row: the graph and the scan on one namespace size at one
    width."""

    chunks: int
    dims: int
    recall_hnsw: float
    recall_brute_force: float
    p95_hnsw_ms: float
    p95_brute_force_ms: float


REFERENCE_ROWS: Final[tuple[ReferenceRow, ...]] = ()

# The graph table's column: two bytes a dimension.
COLUMN_BYTES_PER_DIMENSION: Final = 2
# A chunk's links in the graph beside its quantized vector, as stored: 197 bytes at
# 3,072 dimensions (`b1`), 184 at 1,024 (`i8`), on 10,000 synthetic vectors merged into
# one part.
GRAPH_LINK_BYTES_ON_DISK: Final = 200
# The rows a second the fill copies and a merge builds into a graph, on the same
# vectors at 3,072 dimensions. A build's time is an estimate: it grows with the merges
# ClickHouse runs before the parts settle.
FILL_ROWS_PER_SECOND: Final = 6000
GRAPH_ROWS_PER_SECOND: Final = 770
# The loaded bytes a second a replica reads a graph back in after a restart, taken as a
# local disk's sequential read; no benchmark row measures it yet.
COLD_LOAD_BYTES_PER_SECOND: Final = 200 << 20
# A router's centroid: float32 a dimension.
CENTROID_BYTES_PER_DIMENSION: Final = 4
# A figure past this share of its bound is a warning.
WARN_SHARE: Final = 0.8
# not a setting: the point past which a dry run warns of a cold load, not a limit on
# one; the seconds are an estimate at the fixed `COLD_LOAD_BYTES_PER_SECOND`
WARN_COLD_LOAD_SECONDS: Final = 60
# not a setting: the 7 days `server.knowledge.store.vector_index.WRITTEN_7D` counts over
# (`INTERVAL 7 DAY`); `dead_row_cadence` divides by them for the write rate
_WEEK_SECONDS: Final = 7 * 86400
# not a setting: the day `server.knowledge.store.vector_index.FALLBACK_SEARCHES` counts
# over (`INTERVAL 1 DAY`); `fallback_cost` divides by it for the search rate
_DAY_SECONDS: Final = 86400
# The rows one CPU second ranks at full precision in a scan of the coded copy at
# `EXACT_REFERENCE_DIM` dimensions; a narrower vector ranks proportionally more. A
# provisional figure on synthetic vectors, which a benchmark of the class replaces.
EXACT_ROWS_PER_CPU_SECOND: Final = 1_000_000
EXACT_REFERENCE_DIM: Final = 3072
# How many times fewer bytes a codes-first read ranks than a full-precision one: a
# BFloat16 value is 16 bits and its RaBitQ code one; the rescoring of its candidates is
# left out.
CODES_SPEEDUP: Final = 16
# not a setting: the searches of the last day below which the fallback's share is too
# few to measure it, and `fallback_cost` calls its figures estimated
FALLBACK_MEASURED_SEARCHES: Final = 100

# The warnings' sentences; each names no method id.
BELOW_MIN_SIZE: Final = (
    "This namespace has {rows} chunks. A graph pays off from {min_chunks}; below it a scan "
    "is as fast."
)
BUDGET_SHARE: Final = "The deployment's graphs would take {percent} of the index memory budget."
# A caller who is not a platform admin reads no figure of other orgs' graphs.
BUDGET_MOST: Final = "The deployment's graphs would take most of the index memory budget."
ORG_SHARE: Final = "Your organization would use {percent} of its share of loaded memory."
PART_BUDGET: Final = "The table would hold {parts} of its {budget} active parts."
COLD_LOAD: Final = (
    "A replica takes about {duration} to load the graph after a restart, and the first "
    "searches wait for it."
)
NO_REFERENCE: Final = "No benchmark row measures this method at this size and vector width."
SCOPED_GRAPH: Final = (
    "This scope gets a graph of its own, loaded beside every other graph of the namespace."
)
DEFAULT_NOT_BUILT: Final = (
    "No graph or clusters are built yet for a scope that follows the class default, "
    "{default}: it is read by a scan of its vectors, and a graph it holds is dropped."
)
RARELY_SERVED: Final = (
    "{percent} of this scope's searches in the last hour were filtered, key-range or "
    "version-resolved, which a graph does not serve: they would still scan."
)
INDEX_ROWS_EXPIRE: Final = (
    "The graph's rows expire with their chunks, {window} after they are written: a TTL "
    "merge of the graph table removes them, and a row still there {grace} past its expiry "
    "starts a rebuild within {audit} more."
)


class Caution(NamedTuple):
    code: WarningCode
    setting: str | None
    text: str


class Budget(NamedTuple):
    """The memory budget a change is weighed against: its bytes, the org's share of it,
    the loaded bytes of the deployment's and the org's graphs, and the scope's own
    graph, which the change replaces."""

    limit: int
    share: float
    deployment: int
    org: int
    own: int


class FallbackCost(NamedTuple):
    """What the searches a graph cannot serve cost through a fallback
    (`fallback_cost`)."""

    share: float
    searches_per_second: float
    cpu_seconds_per_search: float
    cpu_seconds_per_second: float
    source: str


class DryRun(NamedTuple):
    method: Method
    partitions: int
    parts: int
    table_parts: int
    part_budget: int
    memory_bytes: int
    storage_bytes: int
    build_seconds: int
    rebuild_seconds: int
    cold_load_seconds: int
    dead_row_rebuild_seconds: int | None
    p95_ms: float | None
    cpu_ms_per_search: float | None
    org_share: float | None
    deployment_share: float | None
    clusters: int | None
    warnings: tuple[Caution, ...]
    fallback_cost: FallbackCost | None = None


class Scope(NamedTuple):
    """What a dry run reads of the scope: its class and id, its live rows and the rows
    written in the last 7 days (each counted as superseding an older version), the
    vector width, quantization and connectivity of its graphs, its graph's parts now,
    the active parts of the table the method's index lives in, the dead-row rule of its
    plane (a share of the graph's rows, and an age past which any dead row rebuilds it,
    or None), the days after their time its graph's rows expire (0: never) and how long
    one may stay past its expiry for the graph table's TTL merge
    (`build.read_ttl_grace_s`, read only when they expire). For a derived shadow's
    clusters, its copy rows by label set (`set_rows`), each set clustered on its own
    rows; None for every other scope."""

    cls: VectorClass
    scope: str
    rows: int
    written_7d: int
    dim: int
    quantization: str
    connections: int
    own_parts: int
    table_parts: int
    dead_rows_share: float
    dead_rows_seconds: int | None
    expiry_days: int
    ttl_grace_s: int
    set_rows: Mapping[int, int] | None = None


def reference(*, chunks: int, dims: int) -> ReferenceRow | None:
    """The published row at `dims` nearest `chunks` in size, the smaller of two as
    near; None when the benchmark has no row at that width."""
    rows = [row for row in REFERENCE_ROWS if row.dims == dims]
    if not rows:
        return None
    return min(rows, key=lambda row: (abs(row.chunks - chunks), row.chunks))


def clusters(
    method: Method,
    *,
    rows: int,
    dim: int,
    scan_rows: int,
    target: int,
    set_rows: Mapping[int, int] | None = None,
) -> int | None:
    """The clusters an `ivf` build trains for a scope of `rows` vectors, as the build
    counts them: of its rows (`ivf.clusters_for`), or, for a derived shadow's (`set_rows`,
    its rows by label set), of each set that holds the class's scan threshold
    (`shadow_clusters.plan`). None where it trains none, below the threshold or with no
    such set, so the scope is read as one cluster or each set whole, and for another
    method."""
    if method != vi.IVF:
        return None
    if set_rows is not None:
        return shadow_split(set_rows, dim=dim, scan_rows=scan_rows, target=target)[0] or None
    if rows < scan_rows:
        return None
    return ivf.clusters_for(rows, target, dim)[0]


def shadow_split(
    set_rows: Mapping[int, int], *, dim: int, scan_rows: int, target: int
) -> tuple[int, int]:
    """The clusters an `ivf` build of a derived shadow trains within its label sets
    (`set_rows`, its rows by set), each set that holds the class's scan threshold apart
    (`shadow_clusters.plan`), and the rows of every other set, set 0 among them, which
    train none and which every read takes whole."""
    runs = shadow_clusters.plan(set_rows, min_rows=scan_rows, target_rows=target, dim=dim, first=1)
    clustered = {run.set_id for run in runs}
    whole = sum(n for set_id, n in set_rows.items() if set_id not in clustered)
    return sum(run.clusters for run in runs), whole


def memory_bytes(method: Method, scope: Scope, *, routed: int | None) -> int:
    """The loaded bytes `method` takes for the scope: one merged graph of its rows, a
    router of `routed` clusters, or nothing for a scan."""
    if method == vi.HNSW:
        return arena.model_bytes(scope.rows, scope.dim, scope.quantization, scope.connections)
    return (routed or 0) * scope.dim * CENTROID_BYTES_PER_DIMENSION


def dead_row_cadence(scope: Scope) -> int | None:
    """Seconds until a graph's dead rows pass its plane's rule at the scope's write rate:
    the rule's share of its rows superseded, at most the rule's age; None with no write
    in 7 days."""
    if scope.written_7d <= 0:
        return None
    rate = scope.written_7d / _WEEK_SECONDS
    seconds = math.ceil(scope.dead_rows_share * scope.rows / rate)
    return seconds if scope.dead_rows_seconds is None else min(seconds, scope.dead_rows_seconds)


def dry_run(
    method: Method,
    scope: Scope,
    *,
    budget: Budget | None,
    platform_admin: bool,
    part_budget: int,
    min_chunks: int,
    scan_rows: int,
    scan_setting: str,
    target_cluster_rows: int,
) -> DryRun:
    """What setting `method` on the scope would cost, and the warnings worth reading
    first. `budget` is None when the memory budget could not be read; the shares are
    then None too. The deployment's share is a platform admin's alone: it sums other
    orgs' graphs."""
    rows, dim = scope.rows, scope.dim
    routed = clusters(
        method,
        rows=rows,
        dim=dim,
        scan_rows=scan_rows,
        target=target_cluster_rows,
        set_rows=scope.set_rows,
    )
    loaded = memory_bytes(method, scope, routed=routed)
    partitions = parts = storage = build = 0
    if method == vi.HNSW:
        partitions = parts = 1
        stored = dim * COLUMN_BYTES_PER_DIMENSION + arena.QUANTIZED_BYTES[scope.quantization](dim)
        storage = rows * (stored + GRAPH_LINK_BYTES_ON_DISK)
        build = round(rows / FILL_ROWS_PER_SECOND + rows / GRAPH_ROWS_PER_SECOND)
    elif routed is not None:
        partitions = parts = ivf.BAND_PARTITIONS
        build = round((ivf.sample_rows_for(routed) + rows) / FILL_ROWS_PER_SECOND)
    table_parts = scope.table_parts - scope.own_parts + parts if parts else 0
    cold = round(loaded / COLD_LOAD_BYTES_PER_SECOND)
    row = reference(chunks=rows, dims=dim) if scope.cls == "documents" else None
    p95 = None
    if row is not None and method == vi.HNSW:
        p95 = row.p95_hnsw_ms
    elif row is not None and method in ("exact", "codes_first"):
        p95 = row.p95_brute_force_ms
    org_share = deployment_share = None
    if budget is not None:
        need = loaded - budget.own
        allowance = budget.share * budget.limit
        org_share = (budget.org + need) / allowance if allowance else 0.0
        if platform_admin:
            deployment_share = (budget.deployment + need) / budget.limit if budget.limit else 0.0
    dry = DryRun(
        method=method,
        partitions=partitions,
        parts=parts,
        table_parts=table_parts,
        part_budget=part_budget,
        memory_bytes=loaded,
        storage_bytes=storage,
        build_seconds=build,
        rebuild_seconds=build,
        cold_load_seconds=cold,
        dead_row_rebuild_seconds=dead_row_cadence(scope) if method == vi.HNSW else None,
        p95_ms=p95,
        cpu_ms_per_search=None,
        org_share=org_share,
        deployment_share=deployment_share,
        clusters=routed,
        warnings=(),
    )
    cautions = _cautions(
        dry,
        scope,
        budget=budget,
        platform_admin=platform_admin,
        min_chunks=min_chunks,
        scan_rows=scan_rows,
        scan_setting=scan_setting,
    )
    return dry._replace(warnings=cautions)


def fallback_cost(
    fallback: str, *, rows: int, dim: int, read_rows: int, searches: int, fell_back: int
) -> FallbackCost:
    """What `fallback` costs the scope's searches: `exact` ranks its `rows` at full
    precision; `copy` ranks the codes of `read_rows` of them (the whole copy, or the
    rows its probed clusters hold), `CODES_SPEEDUP` times faster. The share is the
    namespace's `fell_back` of its `searches` of the last day, estimated while they are
    fewer than FALLBACK_MEASURED_SEARCHES."""
    per_row = dim / (EXACT_ROWS_PER_CPU_SECOND * EXACT_REFERENCE_DIM)
    if fallback == "exact":
        cpu = rows * per_row
    else:
        cpu = min(rows, read_rows) * per_row / CODES_SPEEDUP
    share = min(1.0, fell_back / searches) if searches else 0.0
    rate = searches / _DAY_SECONDS
    return FallbackCost(
        share=share,
        searches_per_second=rate,
        cpu_seconds_per_search=cpu,
        cpu_seconds_per_second=share * rate * cpu,
        source="measured" if searches >= FALLBACK_MEASURED_SEARCHES else "estimated",
    )


def rarely_served(dry: DryRun, filtered: float | None, cut: float) -> DryRun:
    """`dry` of a graph, warning `rarely_served` when the share of the scope's searches
    the threshold watch last found filtered (`filtered`: None under its fewest reads, or
    with no finding) reaches `cut`, the share past which a built graph reads as not
    helping."""
    if filtered is None or filtered < cut:
        return dry
    text = RARELY_SERVED.format(percent=f"{percent(filtered)}%")
    caution = Caution("rarely_served", VECTOR_NOT_HELPING_SETTING, text)
    return dry._replace(warnings=(*dry.warnings, caution))


def unbuilt_default(scan: DryRun, default: Method) -> DryRun:
    """The dry run of a cleared override whose class default, `default`, is a graph or
    clusters. No build reads a cleared override yet, so the scope is read by a scan:
    `scan`, the dry run of the class's scan, states what it costs, under the method the
    scope is then configured with and a warning that says so."""
    text = DEFAULT_NOT_BUILT.format(default=words(default))
    caution = Caution("default_not_built", None, text)
    return scan._replace(method=default, warnings=(caution, *scan.warnings))


def _cautions(
    dry: DryRun,
    scope: Scope,
    *,
    budget: Budget | None,
    platform_admin: bool,
    min_chunks: int,
    scan_rows: int,
    scan_setting: str,
) -> tuple[Caution, ...]:
    """The warnings of a dry run, in the order the answer lists them."""
    method, rows, loaded = dry.method, scope.rows, dry.memory_bytes
    warnings: list[Caution] = []
    if method == vi.HNSW and scope.cls == "documents" and rows < min_chunks:
        text = BELOW_MIN_SIZE.format(rows=f"{rows:,}", min_chunks=f"{min_chunks:,}")
        warnings.append(Caution("below_min_size", VECTOR_MIN_CHUNKS_SETTING, text))
    if method == vi.HNSW and scope.scope:
        warnings.append(Caution("scoped_graph", None, SCOPED_GRAPH))
    if loaded and budget is not None and budget.limit:
        share = (budget.deployment + loaded - budget.own) / budget.limit
        if share > WARN_SHARE:
            text = (
                BUDGET_SHARE.format(percent=f"{percent(share)}%") if platform_admin else BUDGET_MOST
            )
            warnings.append(Caution("budget_share", VECTOR_BUDGET_SETTING, text))
        if dry.org_share is not None and dry.org_share > WARN_SHARE:
            text = ORG_SHARE.format(percent=f"{percent(dry.org_share)}%")
            warnings.append(Caution("org_share", VECTOR_ORG_SHARE_SETTING, text))
    if dry.parts and dry.table_parts > WARN_SHARE * dry.part_budget:
        text = PART_BUDGET.format(parts=f"{dry.table_parts:,}", budget=f"{dry.part_budget:,}")
        warnings.append(Caution("part_budget", VECTOR_PART_BUDGET_SETTING, text))
    if dry.cold_load_seconds > WARN_COLD_LOAD_SECONDS:
        text = COLD_LOAD.format(duration=duration_text(dry.cold_load_seconds))
        warnings.append(Caution("cold_load", None, text))
    if dry.p95_ms is None:
        warnings.append(Caution("no_reference", None, NO_REFERENCE))
    if method == vi.IVF and dry.clusters is None:
        one = SHADOW_ONE_CLUSTER if scope.scope == DERIVED_SCOPE else ONE_CLUSTER
        text = one.format(rows=f"{scan_rows:,} rows")
        warnings.append(Caution("one_cluster", scan_setting, text))
    if method == vi.HNSW and scope.expiry_days:
        text = INDEX_ROWS_EXPIRE.format(
            window=duration_text(scope.expiry_days * 86400),
            grace=duration_text(scope.ttl_grace_s),
            audit=duration_text(vi.AUDIT_SECONDS),
        )
        warnings.append(Caution("index_rows_expire", None, text))
    return tuple(warnings)

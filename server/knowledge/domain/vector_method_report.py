"""The threshold report of a vector scope: its share of its method's threshold, whether
its graph helps its searches, and the methods that would bring it back under the
report share.

A scope is one (class, namespace, scope) whose rows a vector search scans or reads
through a graph. Its share is that of the method it serves now, whose rows
`ScopeFacts.rows` counts:

- `exact`: rows over the exact threshold;
- `codes_first`: rows over the scan threshold;
- `ivf`: the rows of the clusters a read probes over the scan threshold, or its
  clusters over the router's 32,768-cluster cap, the larger; a copy not yet clustered
  reads whole, as one cluster. A derived shadow's read is priced for a reader of every
  label set: it routes its probes within each clustered set apart, each set's read cut
  at the scan threshold, and reads every other set whole;
- `hnsw`: the largest of the graph's loaded bytes over the org's share of the index
  memory budget, its parts over the part budget, and its rebuild time over 22 hours.

A memory scope whose vector share is below the report share reads the share of its
write-time conflict check's p95 over 200 ms where that is larger: a wall time stands in
for CPU time, since the read is single-threaded.
The projected p95 and CPU per search scale the class's bounds by the share, so a scope
at its threshold is projected at them.

The state moves with hysteresis: from `clear` to `report` at the report share and to
`over` at the check share; from `report` back to `clear` only below the clear share; from
`over` back to `report` below the check share.

A graph is not helping when it had at least 100 reads in the window, of which the
not-helping share or more were filtered, key-range or version-resolved, or when its rows
fall below half the graph minimum. It stays so while its rows are below the minimum or,
from 100 reads, half that share of them are filtered; it clears otherwise, and once the
scope no longer holds a built graph. A scope that never built one is never flagged: a
document namespace configured `hnsw` below the minimum serves the scan, as it should.
Nor is a scope no set writes (`READ_ONLY`), memory's `chunks`: its graph is built while
either memory scope asks for one, and only a set of those scopes changes it.

The methods recommended are the scope's scan (the class's, `codes_first` where its base
column carries a codec, else `exact`; a derived shadow's own), `hnsw` and `ivf`, cheapest
first, each where the class serves it.
A graph or clusters that would help but that the deployment refuses now are withheld,
and the judgement names the refusal (`GraphRefusal`). Whether a new graph would help
weighs its own modelled bytes against the org's share of the memory budget; the budget's
refusal of a graph or of an `ivf` router, which also counts the graphs already held, is
the watch's to name. Whether `ivf` would help weighs the clusters a build of the scope's
copy trains, read at the settings' probes; below the scan threshold a build trains none,
so `ivf` is not named there. A derived shadow's label sets cluster apart: a set below the
threshold, set 0 among them, trains none and is read whole beside the clustered sets,
each read at the settings' probes. A graph in place does not hold `ivf` back: a move to
it keeps the graph serving until its recall check passes. A scope whose configured
method is still to serve and that a set of it would queue no build for (`PendingBuild`)
is recommended nothing: a set of it changes nothing, and a set of anything else would
replace the build under way. Nor is a scope no set writes: a mirror, whose method is
fixed, and the scopes `READ_ONLY` lists, memory's `chunks` among them.

A scope whose searches are mostly filtered, key-range or version-resolved and that no
graph serves is `rarely_served`: a graph would serve few of its searches, which a dry
run of `hnsw` warns of.

Pure: no I/O.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from pydantic import BaseModel

from server.core.capacity_class import CONFLICT_P95_MS, TARGETS
from server.core.vectors.index import ivf
from server.core.vectors.index.classes import Method, VectorClass
from server.knowledge.domain.vector_search_option import READ_ONLY

ReportState = Literal["clear", "report", "over"]
Binding = Literal[
    "vector_rows",
    "ivf_clusters",
    "conflict_scan",
    "graph_memory",
    "graph_parts",
    "graph_rebuild",
    "filtered_share",
    "below_minimum",
]
Flag = Literal["method_threshold_passed", "method_not_helping"]
RateSource = Literal["ledger", "default"]
# The phase of the scope's configured method while it serves nothing yet and a set of it
# would queue no build, so changes nothing: a graph `queued`, `building` or `held`, or
# `building` while it waits for its copy's clusters, clusters `queued` or `building`
# (trained, filled or checked), or a move to a scan or to clusters whose recall check has
# not passed (`moving`), the method it moves from serving meanwhile. A failed build or
# move is none, nor is a build a set would queue: a set starts it, so the scope is told
# the method.
PendingBuild = Literal["queued", "building", "held", "moving"]
# Why a graph or clusters are refused for a scope now, on the facts
# `knowledge.vector_search_set` refuses `hnsw` or `ivf` on: every index turned off, a live
# process below the migration the set waits for, the oldest ClickHouse replica below
# Loom's floor or its version unread (a graph's alone), a document namespace's index to
# place anew while every index table it could take is at its part budget or the org's
# share of it, or their parts unread (a graph's alone), or the memory budget or the org's
# share of it.
GraphRefusal = Literal[
    "indexes_off", "fleet_upgrading", "clickhouse_release", "part_budget", "memory_budget"
]
ScopeKind = Literal["namespace", "memory", "derived", "mirror"]
# One clustered label set of a derived shadow, as (rows, clusters): its clusters are
# trained on its own rows, and a read routes its probes within each set apart
# (`shadow_clusters.ranges`).
SetClusters = tuple[int, int]
# The words of a scope's threshold and not-helping slots.
CLEAR: Final = "clear"
OPEN: Final = "open"
# The watch writes a scope's slots again at least this often while it judges the scope.
# not a setting: every reader's expiry of the slots (`EXPIRED_S`) is derived from it
REWRITE_S: Final = 3600.0
# Slots older than two rewrites are of a scope the watch no longer judges (its rows are
# gone, or its org takes no work): they read as never evaluated.
EXPIRED_S: Final = 2 * REWRITE_S

# The fewest reads in the window that give a scope a measured rate and a filtered share;
# a scope with fewer is counted at this many, so its rate never falls as its reads grow.
MIN_READS: Final = 100
# The longest a graph rebuild may take: 22 hours.
# not a setting: the binding's words on every surface name the 22-hour bound
REBUILD_BOUND_S: Final = 79_200.0


class BuildEstimate(BaseModel):
    """What building the first recommended method takes for a scope's rows: an HNSW
    index, or the clusters of an `ivf` copy."""

    # Bytes the index table adds on disk: the vectors a second time, and the graph; 0 for
    # `ivf`, whose coded copy is there already.
    storage_bytes: int
    # Bytes the index takes once loaded: the allocator's block model of one graph of the
    # scope's rows in ClickHouse's vector index cache, or an `ivf` router's centroids.
    memory_bytes: int
    # Seconds the build takes, at least.
    build_seconds: int


@dataclass(frozen=True)
class ScopeFacts:
    """What the watch read of one scope in one pass."""

    org: str
    # The namespace whose control sets the scope: a mirror's owner, a shadow's target.
    namespace: str
    cls: VectorClass
    scope: str
    kind: ScopeKind
    configured: Method
    serving: Method
    # The scope's scan, which a set of `brute_force` serves (`methods.scope_scan`): the
    # class's, `codes_first` where its base column carries a Quantized codec, else
    # `exact`; a derived shadow's, that of the base table that holds its rows.
    scan: Method
    # A set can give the scope a graph: its class serves `hnsw`. Memory's `chunks` scope
    # has a graph of its own, which follows the private and shared scopes, and no set of
    # its own (`READ_ONLY`).
    graphed: bool
    # Why a graph is refused for the scope now; None when it is not.
    graph_refused: GraphRefusal | None
    # Physical rows the serving method scans or its graph holds.
    rows: int
    # The scope holds a built graph: a graph serves it, or keeps serving while a rebuild
    # or a method change runs.
    graph_built: bool
    # The phase of the scope's configured method while it serves nothing yet and a set of
    # it would queue no build; None otherwise, as on a failed build or move, which a set
    # starts again.
    pending_build: PendingBuild | None = None
    # A set of `ivf` would serve the scope: its class serves `ivf`, and a set writes the
    # scope (not `READ_ONLY`): a namespace's whole one, a memory scope or the documents
    # or memory scope `derived`.
    ivf_settable: bool = False
    # Why a set of `ivf` is refused for the scope now; None when it is not.
    ivf_refused: GraphRefusal | None = None
    # Vector legs over the scope in the window, and those that were filtered, key-range
    # or version-resolved.
    reads: int = 0
    filtered: int = 0
    conflict_p95_ms: float | None = None
    # The graph's loaded bytes, its active parts and the time a rebuild of it takes.
    loaded_bytes: int = 0
    parts: int = 0
    rebuild_s: float = 0.0
    # The loaded bytes a graph of the scope's rows would take, as the budget models it.
    model_bytes: int = 0
    # The clusters of the `ivf` generation the scope serves, and the probes its reads
    # take; 0 clusters for a copy not yet clustered, which reads whole.
    clusters: int = 0
    probes: int = 0
    # A derived shadow's label sets that generation clusters, which a read routes within
    # one at a time (`SetClusters`); None for every other scope.
    clustered_sets: tuple[SetClusters, ...] | None = None
    # The clusters an `ivf` build of the scope's copy trains (`ivf.clusters_for`): of a
    # memory scope's, both memory scopes' rows, which one build of the namespace clusters
    # together (`methods.build_scope`); 0 below the scan threshold, where the copy reads
    # as one cluster. A read probes the scope's own rows of those clusters. A derived
    # shadow's, of each label set that holds the scan threshold (`shadow_clusters.plan`).
    ivf_build_clusters: int = 0
    # The label sets of a derived shadow that build clusters, as `clustered_sets`.
    ivf_build_sets: tuple[SetClusters, ...] | None = None
    rate_source: RateSource = "default"


@dataclass(frozen=True)
class Thresholds:
    """The settings a pass judges by, read once per pass."""

    scan_rows: Mapping[VectorClass, int]
    exact_rows: Mapping[VectorClass, int]
    report: float
    check: float
    clear: float
    not_helping: float
    # `knowledge_vector_index_min_chunks`: the rows below which no graph is offered.
    min_rows: int
    # Bytes one org's graphs may take: the budget times the org's share; 0 when every
    # index is turned off, which leaves the memory term unjudged.
    graph_memory: int
    part_budget: int
    # The clusters a new `ivf` generation's reads probe: `vector_ivf_probes`.
    ivf_probes: int


@dataclass(frozen=True)
class Prev:
    """What the scope's slots said before this pass."""

    state: ReportState = "clear"
    not_helping: bool = False
    rarely_served: bool = False


@dataclass(frozen=True)
class Judgement:
    """One scope's report for one pass."""

    state: ReportState
    not_helping: bool
    # The share of the binding's bound, which `binding` names.
    share: float
    binding: Binding | None
    projected_p95_ms: float
    cpu_ms_per_search: float
    filtered_share: float | None
    recommended: tuple[Method, ...]
    # The refusal that kept a graph or clusters that would help out of `recommended`, the
    # graph's first; None when none was kept out.
    graph_refused: GraphRefusal | None
    # The scope's searches are mostly filtered and no graph serves it (`rarely_served`).
    rarely_served: bool = False

    @property
    def listed(self) -> bool:
        """Whether the report lists the scope."""
        return self.state != "clear" or self.not_helping

    @property
    def kept(self) -> bool:
        """Whether the scope's slots say something a reader acts on: it is listed, or a
        dry run of `hnsw` warns that it is rarely served."""
        return self.listed or self.rarely_served


def flags(state: str, not_helping: bool) -> list[Flag]:
    """The flags of a scope in `state`, whose graph is or is not helping."""
    out: list[Flag] = []
    if state != "clear":
        out.append("method_threshold_passed")
    if not_helping:
        out.append("method_not_helping")
    return out


def filtered_share(f: ScopeFacts) -> float | None:
    """The share of the scope's reads that were filtered; None under `MIN_READS`."""
    return f.filtered / f.reads if f.reads >= MIN_READS else None


def _graph_share(f: ScopeFacts, t: Thresholds) -> tuple[float, Binding]:
    terms: list[tuple[float, Binding]] = [
        (f.loaded_bytes / t.graph_memory if t.graph_memory > 0 else 0.0, "graph_memory"),
        (f.parts / t.part_budget, "graph_parts"),
        (f.rebuild_s / REBUILD_BOUND_S, "graph_rebuild"),
    ]
    return max(terms, key=lambda term: term[0])


def rows_share(cls: VectorClass, method: Method, rows: int, t: Thresholds) -> float:
    """The share of a scan method's threshold that `rows` reach."""
    bound = t.exact_rows[cls] if method == "exact" else t.scan_rows[cls]
    return rows / bound


def ivf_share(
    rows: int,
    clusters: int,
    probes: int,
    scan_rows: int,
    sets: Sequence[SetClusters] | None = None,
) -> tuple[float, Binding]:
    """An `ivf` read's share, with the term that binds it: the rows it reads over the
    scan threshold, or its clusters over the router's cap, the larger. It reads the
    `probes` clusters of `rows` spread over `clusters`, or the whole copy with no more
    clusters than probes or none yet. A derived shadow's read (`sets`, its clustered
    label sets) is priced for a reader of every set: each set's routed read
    (`set_read`) beside the rows of every other set, which it reads whole."""
    if sets is None:
        read = rows * probes / clusters if clusters > probes else rows
    else:
        whole = max(rows - sum(n for n, _k in sets), 0)
        read = whole + sum(set_read(n, k, probes, scan_rows) for n, k in sets)
    terms: list[tuple[float, Binding]] = [
        (read / scan_rows, "vector_rows"),
        (clusters / ivf.MAX_CLUSTERS, "ivf_clusters"),
    ]
    return max(terms, key=lambda term: term[0])


def set_read(rows: int, clusters: int, probes: int, scan_rows: int) -> float:
    """The rows a read routed within one label set of `rows` spread evenly over
    `clusters` takes: as many of its `probes` clusters as stay within the scan
    threshold, the nearest at least, as the clamp keeps them (`ivf.clamp`). A set with
    no cluster is read whole."""
    if rows <= 0 or clusters <= 0:
        return max(rows, 0)
    kept = max(1, min(probes, clusters, scan_rows * clusters // rows))
    return rows * kept / clusters


def method_share(f: ScopeFacts, t: Thresholds) -> tuple[float, Binding]:
    """The serving method's share of its threshold, with the term that binds it."""
    if f.serving == "hnsw":
        return _graph_share(f, t)
    if f.serving == "ivf":
        return ivf_share(f.rows, f.clusters, f.probes, t.scan_rows[f.cls], f.clustered_sets)
    return rows_share(f.cls, f.serving, f.rows, t), "vector_rows"


def threshold_share(f: ScopeFacts, t: Thresholds) -> tuple[float, Binding]:
    """`method_share`, or for a memory scope under the report share its conflict check's
    share of its bound where that is larger."""
    share, binding = method_share(f, t)
    if f.cls != "memory" or share >= t.report or f.conflict_p95_ms is None:
        return share, binding
    conflict = f.conflict_p95_ms / CONFLICT_P95_MS
    return (conflict, "conflict_scan") if conflict > share else (share, binding)


def next_state(prev: ReportState, share: float, t: Thresholds) -> ReportState:
    """The threshold state after `prev` at `share`."""
    if share >= t.check:
        return "over"
    if prev == "clear":
        return "report" if share >= t.report else "clear"
    if prev == "over":
        return "report"
    return "clear" if share < t.clear else "report"


def not_helping_next(prev_open: bool, f: ScopeFacts, t: Thresholds) -> bool:
    """Whether the scope's graph is not helping after this pass; never for a scope no set
    writes (`READ_ONLY`), whose graph only a set of the scopes it follows changes."""
    if not f.graph_built or (f.cls, f.scope) in READ_ONLY:
        return False
    if not prev_open:
        return _graph_would_open(f, t)
    share = filtered_share(f)
    return f.rows < t.min_rows or (share is not None and share >= 0.5 * t.not_helping)


def _not_helping_binding(prev_open: bool, f: ScopeFacts, t: Thresholds) -> Binding:
    """The term that opens or holds the scope's not-helping: its filtered share where it
    reaches the cut the rule applies (the not-helping share to open, half of it to stay
    open), else its rows, below the graph minimum."""
    share = filtered_share(f)
    cut = 0.5 * t.not_helping if prev_open else t.not_helping
    return "filtered_share" if share is not None and share >= cut else "below_minimum"


def graph_share_at(f: ScopeFacts, t: Thresholds) -> float:
    """The share of its bounds a new graph of the scope's rows would take: its modelled
    loaded bytes over the org's share of the memory budget, or its rebuild time over 22
    hours. With every index turned off no budget weighs the bytes: the rebuild alone
    decides, and the watch names the refusal (`indexes_off`)."""
    memory = f.model_bytes / t.graph_memory if t.graph_memory > 0 else 0.0
    return max(memory, f.rebuild_s / REBUILD_BOUND_S)


def _graph_would_open(f: ScopeFacts, t: Thresholds) -> bool:
    """Whether a graph of the scope would read as not helping at once."""
    return _mostly_filtered(f, t) or f.rows < 0.5 * t.min_rows


def _mostly_filtered(f: ScopeFacts, t: Thresholds) -> bool:
    """Whether the not-helping share or more of the scope's reads, from `MIN_READS`, were
    filtered: the cut that opens a graph's not-helping."""
    share = filtered_share(f)
    return share is not None and share >= t.not_helping


def rarely_served(f: ScopeFacts, t: Thresholds) -> bool:
    """Whether a graph would serve few of the scope's searches: a scope an admin sets
    that a graph could serve but none does, whose reads are mostly filtered by the
    not-helping cut."""
    return (
        f.graphed
        and f.kind in ("namespace", "memory")
        and f.serving != "hnsw"
        and _mostly_filtered(f, t)
    )


def recommend(f: ScopeFacts, t: Thresholds, state: ReportState, not_helping: bool) -> list[Method]:
    """The methods that would change the scope and bring it back under the report share,
    cheapest first: the scope's scan (`ScopeFacts.scan`) where its share at the scope's
    rows is below the report share, then `hnsw` where a new graph would help
    (`_graph_helps`), refused or not: `judge` withholds a refused one, then `ivf` where
    its clusters would (`_ivf_helps`). A not-helping scope whose threshold is clear lists
    the scan whatever its share, since most of its reads scan already, and a clear scope
    lists nothing otherwise. The serving method changes nothing. A mirror's method is
    fixed, whatever its class, no set writes a scope `READ_ONLY` lists, and a scope whose
    configured method is still to serve (`ScopeFacts.pending_build`) has its build under
    way: each lists none."""
    if f.kind == "mirror" or (f.cls, f.scope) in READ_ONLY or f.pending_build is not None:
        return []
    scan = [f.scan] if f.scan != f.serving else []
    if state == "clear":
        return scan if not_helping else []
    out = [m for m in scan if rows_share(f.cls, m, f.rows, t) < t.report]
    if _graph_helps(f, t, not_helping):
        out.append("hnsw")
    if _ivf_helps(f, t):
        out.append("ivf")
    return out


def _graph_helps(f: ScopeFacts, t: Thresholds, not_helping: bool) -> bool:
    """Whether a new graph would change the scope and help it: a graph can serve the
    scope, none serves it now, the scope is no shadow, the graph would not read as not
    helping at once, and its share of its bounds is below the report share. A configured
    `hnsw` that serves the scan by the class default stays a candidate while no build of
    it is asked for, which a set of `hnsw` asks for."""
    return (
        f.graphed
        and f.serving != "hnsw"
        and f.kind != "derived"
        and not not_helping
        and not _graph_would_open(f, t)
        and graph_share_at(f, t) < t.report
    )


def _ivf_helps(f: ScopeFacts, t: Thresholds) -> bool:
    """Whether clustering the scope's copy would change the scope and help it: a set of
    `ivf` would serve it (`ScopeFacts.ivf_settable`), it serves another method, a build of
    its copy trains clusters (the copy is past the scan threshold), and a read of the
    scope's rows of them at the settings' probes, a derived shadow's within each label
    set they cluster, is below the report share, refused or not: `judge` withholds a
    refused one. A configured `ivf` that serves the scan by the class default stays a
    candidate while no build of it is asked for, which a set of `ivf` asks for."""
    share, _ = ivf_share(
        f.rows, f.ivf_build_clusters, t.ivf_probes, t.scan_rows[f.cls], f.ivf_build_sets
    )
    return f.ivf_settable and f.ivf_build_clusters > 0 and f.serving != "ivf" and share < t.report


def judge(f: ScopeFacts, t: Thresholds, prev: Prev) -> Judgement:
    """The scope's report for this pass after `prev`."""
    share, binding = threshold_share(f, t)
    state = next_state(prev.state, share, t)
    not_helping = not_helping_next(prev.not_helping, f, t)
    shown: Binding | None = binding
    if state == "clear":
        shown = _not_helping_binding(prev.not_helping, f, t) if not_helping else None
    target = TARGETS[f.cls]
    would = recommend(f, t, state, not_helping)
    withheld = {
        m: why
        for m, why in (("hnsw", f.graph_refused), ("ivf", f.ivf_refused))
        if m in would and why is not None
    }
    return Judgement(
        state=state,
        not_helping=not_helping,
        share=round(share, 4),
        binding=shown,
        projected_p95_ms=round(share * target.p95_ms, 1),
        cpu_ms_per_search=round(share * target.cpu_s * 1000.0, 1),
        filtered_share=None if (fs := filtered_share(f)) is None else round(fs, 4),
        recommended=tuple(m for m in would if m not in withheld),
        graph_refused=next(iter(withheld.values()), None),
        rarely_served=rarely_served(f, t),
    )


def reads_per_hour(f: ScopeFacts, window_s: float) -> float:
    """The scope's vector reads an hour over the window, counting at least `MIN_READS`."""
    return max(f.reads, MIN_READS) * 3600.0 / window_s


def scan_cpu_shares[K](cost: Mapping[K, float]) -> dict[K, float]:
    """Each scope's share of the deployment's scan CPU, from its CPU an hour, rounded down
    to four places, so the shares sum to at most 1; all 0 when nothing costs anything."""
    total = sum(cost.values())
    if total <= 0:
        return dict.fromkeys(cost, 0.0)
    return {key: math.floor(value / total * 10_000) / 10_000 for key, value in cost.items()}

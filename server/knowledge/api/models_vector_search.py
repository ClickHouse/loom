"""Wire models of a namespace's document vector search method: the choice between
brute force and an HNSW index, and the status of the index.

`brute_force` (the default; a namespace that never set the method reads as it): brute
force (full scan). Compares the query with every chunk of the namespace. Highest
recall; time grows with the namespace.

`hnsw`: HNSW index. Takes candidates from a graph index, then ranks them exactly.
Approximate; faster on a large namespace; stores the vectors a second time and uses
ClickHouse memory. Filtered searches still use brute force.

The set is closed: any other word is refused as an invalid value.

The status also carries what the threshold watch last found of the namespace's whole
document scope: its share of its method's threshold, whether its graph helps its
searches, and the methods that would bring it back under the report share.
`knowledge.vector_search_report` lists every scope past the report share, or whose graph
is not helping, ranked by its share of the deployment's scan CPU.

The status also reports each vector class's default method, a platform setting. A
document search ranks a namespace with no `method` row by the documents default; a memory
search and a write's conflict check candidate read rank a scope with no memory `method`
row by the memory default. Either ranks an `hnsw` default by the class's scan: a graph is
built only for a namespace whose row says `hnsw`. No search reads the other defaults.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from server.core.input_bounds import ClosedModel
from server.core.vectors.index import classes
from server.knowledge.domain.vector_method_report import (
    Binding,
    Flag,
    GraphRefusal,
    PendingBuild,
    RateSource,
    ReportState,
    ScopeKind,
)
from server.knowledge.domain.vector_search_option import Method, Reason, State
from server.operations.reply_shape import ReplyChars


class VectorSearchStatusInput(ReplyChars):
    """Read a namespace's document vector search method and the status of its index."""

    org: str
    namespace: str


class VectorSearchSetInput(BaseModel):
    """Set a namespace's document vector search method. Setting the method the
    namespace holds changes nothing, except `hnsw` on a failed build, which starts the
    build again."""

    org: str
    namespace: str
    # 'brute_force' is never refused. 'hnsw' is refused, with the sentence in the
    # error, while the status answers `eligible: false`.
    method: Method
    # True changes nothing and answers the status, with the estimate, the reference
    # figures and the refusal a real call would get.
    dry_run: bool = False


class VectorSearchEstimate(BaseModel):
    """What an HNSW index of the namespace's live chunks takes."""

    # Bytes the index table adds on disk: the vectors a second time, and the graph.
    storage_bytes: int
    # Bytes the graph takes in ClickHouse's vector index cache once loaded: the
    # allocator's block model of one graph of the namespace's live chunks.
    memory_bytes: int
    # Seconds the build takes, at least.
    build_seconds: int


class VectorSearchReference(BaseModel):
    """The published benchmark row nearest the namespace's size, at the deployment's
    vector width, for the default search, on synthetic vectors."""

    chunks: int
    dims: int
    # recall@10 against the exact top ten.
    recall_hnsw: float
    recall_brute_force: float
    p95_hnsw_ms: float
    p95_brute_force_ms: float


class ReplicaWarmth(BaseModel):
    """One ClickHouse replica and whether it holds the namespace's index loaded."""

    # The replica's host name for a platform admin; for anyone else its place, from 1,
    # among the replicas in host-name order.
    replica: str
    # Whether the replica has loaded the index since it started, with no cache miss
    # since. Searches read the index only while every replica has.
    warm: bool
    # When the index worker found the index loaded on the replica; null before that.
    warmed_at: datetime | None = None
    # Seconds from the replica's last restart until the index worker found the index
    # loaded on it; null when the replica has not restarted since the index was ready.
    warmup_seconds: float | None = None


class VectorClassDefault(BaseModel):
    """One vector class and its default method, a platform setting."""

    # The class: documents, memory, code, conversations, entities, tracker or other.
    vector_class: classes.VectorClass
    # The class's default method. A search of documents or of memory ranks a namespace
    # with no `method` row of its class by it, an `hnsw` default by the class's scan; no
    # search reads the other classes' defaults.
    method: classes.Method
    # The class's tables read exactly although the method is codes_first: their vector
    # column carries no Quantized codec.
    exact_tables: list[str] = Field(default_factory=list, max_length=32)


class VectorSearchStatusOutput(BaseModel):
    # What was chosen; 'brute_force' for a namespace that never set it.
    method: Method
    # 'off': no index. 'ready': the index a search reads is built. 'failed': the build
    # failed. 'building': the index is not built yet, or is of another model or width.
    state: State
    # Whether a search of the namespace that sets only its query uses the index now.
    serving: bool
    # Why that search does not use the index, for a namespace whose method is 'hnsw':
    # '' when it serves, else building, merging, page_size, filtered, unverified,
    # erasure, fleet_upgrading, recall_check_failed, queued (the build waits for a free
    # build slot), held (its graphs would pass the vector index memory budget, or fit
    # and its recall check waits for a build slot), warming (a ClickHouse replica has
    # not loaded it, or read it too slowly) or disabled.
    reason: Reason = ""
    # One sentence on what `reason` means and what ends it; '' when the index serves.
    detail: str = ""
    # The embedding model the build is of, or would be.
    embedding_model: str
    # The vector width, in dimensions, the build is of, or would be.
    embedding_dim: int
    # The namespace's live chunks of that model.
    chunks_live: int
    # The rows the index holds.
    chunks_indexed: int = 0
    # The share, 0 to 1, of the index's rows whose chunk is no longer live.
    dead_share: float = 0.0
    # The parts the index is stored in.
    parts: int = 0
    # recall@10 of the index against the exact scan on 30 of the namespace's own
    # chunks, from the last build; null before a build checked it.
    checked_recall: float | None = None
    # When the build was first ready; null before that.
    built_at: datetime | None = None
    # When the index build last verified the index; null unless the state is 'ready'.
    verified_at: datetime | None = None
    # The index's bytes on disk.
    index_bytes: int = 0
    # The bytes the index's graphs take in ClickHouse's vector index cache once loaded,
    # as the build last counted them, or the block model of their parts where it has not.
    memory_bytes: int = 0
    # How memory_bytes was counted: 'observed' (the cache's growth when the build loaded
    # the graphs) or 'block_capacity' (the allocator's block model of their parts).
    memory_counted_by: Literal["observed", "block_capacity"] = "block_capacity"
    # Each ClickHouse replica and whether it holds the index loaded, for an index a
    # search may read; empty otherwise.
    replicas: list[ReplicaWarmth] = Field(default_factory=list)
    # The setting that holds or queues the build: vector_index_memory_budget_bytes,
    # vector_index_memory_org_share_max, vector_index_builds_in_flight or
    # vector_index_builds_in_flight_per_org; '' when none does.
    budget_limit: str = ""
    # What an index of the namespace's live chunks would take.
    estimate: VectorSearchEstimate
    # Null until the benchmark has a row at the deployment's vector width.
    reference: VectorSearchReference | None = None
    # Whether 'hnsw' may be set now.
    eligible: bool
    # The sentence a set to 'hnsw' is refused with; '' when eligible.
    refusal: str = ""
    # Every vector class with its default method, in the order documents, memory, code,
    # conversations, entities, tracker, other. Deployment-wide: no namespace's data.
    class_defaults: list[VectorClassDefault] = Field(default_factory=list, max_length=7)
    # What the threshold watch last found of the namespace's whole document scope, each
    # null (and `recommended` and `flags` empty) while the scope has never been listed:
    # the watch has not evaluated it, or has found it clear each time. Null again once
    # the watch no longer evaluates it.
    # `clear`, `report` (past vector_method_report_share of its method's threshold) or
    # `over` (past vector_method_check_share).
    threshold_state: ReportState | None = None
    # The method the watch judged the scope on: the one its reads used then.
    evaluated_method: classes.Method | None = None
    # The phase of the graph the namespace's `method` row set, while it serves nothing
    # yet: `queued`, `building` or `held`. A set of `hnsw` changes nothing then, so it is
    # not recommended.
    pending_build: PendingBuild | None = None
    # Why a graph that would bring the scope back under the report share is refused now,
    # so `recommended` leaves `hnsw` out: `fleet_upgrading` (a server below this release),
    # `clickhouse_release` (a ClickHouse replica below Loom's floor, or its version
    # unread), `below_minimum` (fewer live chunks than the graph minimum) or
    # `chunk_retention`.
    graph_refused: GraphRefusal | None = None
    # The share of the bound `binding` names: 1.0 is at it.
    share: float | None = None
    # What `share` is a share of: `vector_rows` (the serving method's row threshold),
    # `conflict_scan` (a memory scope's write-time conflict check p95 bound),
    # `graph_memory`, `graph_parts` or `graph_rebuild` (a graph's memory, part and rebuild
    # bounds); for a graph not helping with its threshold clear, `filtered_share` or
    # `below_minimum`.
    binding: Binding | None = None
    # Every method this release serves that would bring the scope back under the report
    # share, cheapest first: the class's scan (`codes_first` where its vector column
    # carries a codec, else `exact`), then `hnsw`; empty when none would. A scope whose
    # threshold is clear lists the scan while its graph is not helping, and nothing
    # otherwise.
    recommended: list[classes.Method] = Field(default_factory=list, max_length=4)
    # The physical rows the serving method scans or its graph holds.
    scope_vectors: int | None = None
    # The p95 latency of one search, projected from `share`.
    projected_p95_ms: float | None = None
    # The CPU time of one search, projected from `share`.
    cpu_ms_per_search: float | None = None
    # The share of the scope's vector reads in the last hour that were filtered,
    # key-range or version-resolved; null under 100 reads.
    filtered_share: float | None = None
    # The scope's share of the deployment's scan CPU.
    scan_cpu_share: float | None = None
    # `ledger` when the rates come from 100 reads or more in the last hour, `default`
    # (counted as 100 reads in the hour) otherwise.
    rate_source: RateSource | None = None
    # `method_threshold_passed` and `method_not_helping`, each when it holds.
    flags: list[Flag] = Field(default_factory=list, max_length=2)
    # When the watch last evaluated the scope.
    evaluated_at: datetime | None = None


class VectorSearchSetOutput(VectorSearchStatusOutput):
    # Whether the call wrote a state row; always false on a dry run.
    changed: bool = False


class VectorSearchReportInput(ClosedModel):
    """List the vector scopes past their method's report share, or whose graph is not
    helping their searches, ranked by their share of the deployment's scan CPU."""

    # The org whose scopes are listed; null lists every org's, for a platform admin only.
    org: str | None = Field(default=None, max_length=128)
    # Only this vector class's scopes; null lists every class.
    vector_class: classes.VectorClass | None = None
    # `next_cursor` of the page before; null for the first page.
    cursor: str | None = Field(default=None, max_length=1024)
    # Entries a page holds, 1 to 200.
    page_size: int = Field(default=50, ge=1, le=200)


class VectorSearchReportEntry(BaseModel):
    """One scope past its report share, or whose graph is not helping."""

    org: str
    # The namespace whose control sets the scope: a mirror's owning namespace (scope
    # `mirror`) and a derived shadow's target (scope `derived`).
    namespace: str
    # `repository@branch` for a code branch's namespace; empty elsewhere.
    label: str = ""
    vector_class: classes.VectorClass
    # `''` for the whole namespace, `private`, `shared` or `chunks` for a memory scope,
    # `mirror` or `derived`.
    scope: str
    scope_kind: ScopeKind
    # The method set for the scope, and the one its reads use now.
    configured: classes.Method
    serving: classes.Method
    # The phase of the graph the scope's own `method` row set, while it serves nothing
    # yet: `queued`, `building` or `held`. A set of `hnsw` changes nothing then, so it is
    # not recommended.
    pending_build: PendingBuild | None = None
    # Why a graph that would bring the scope back under the report share is refused now,
    # so `recommended` leaves `hnsw` out: `fleet_upgrading` (a server below this release),
    # `clickhouse_release` (a ClickHouse replica below Loom's floor, or its version
    # unread), `below_minimum` (fewer live chunks than the graph minimum) or
    # `chunk_retention`.
    graph_refused: GraphRefusal | None = None
    # `clear`, `report` or `over`.
    threshold_state: ReportState
    not_helping: bool
    # The share of the bound `binding` names.
    share: float
    binding: Binding
    # The scope's share of the deployment's scan CPU, the same for every caller.
    scan_cpu_share: float
    scope_vectors: int
    projected_p95_ms: float
    cpu_ms_per_search: float
    filtered_share: float | None = None
    rate_source: RateSource
    # Every method this release serves that would bring the scope back under the report
    # share, cheapest first: the class's scan (`codes_first` where its vector column
    # carries a codec, else `exact`), then `hnsw`; empty for a mirror, whose method is
    # fixed, and for a scope no served method brings under it. A not-helping scope whose
    # threshold is clear lists the scan.
    recommended: list[classes.Method] = Field(default_factory=list, max_length=4)
    # What a change to the first recommended method takes: an HNSW index's estimate;
    # null for a scan, which builds nothing, and with no recommendation.
    cost: VectorSearchEstimate | None = None
    flags: list[Flag] = Field(default_factory=list, max_length=2)
    evaluated_at: datetime


class VectorSearchReportOutput(BaseModel):
    # In the order of their scan CPU share, highest first.
    entries: list[VectorSearchReportEntry] = Field(default_factory=list, max_length=200)
    # The cursor of the next page; null on the last.
    next_cursor: str | None = None
    # When the threshold watch last completed a pass; null before its first, or when
    # it could not be read (`degraded` then names `watch_unread`). Older than three of
    # its intervals, `degraded` names `watch_stale`.
    last_pass_at: datetime | None = None
    # vector_method_report_share: the share past which a scope is listed.
    report_share: float

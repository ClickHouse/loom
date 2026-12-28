"""Wire models of a namespace's vector search method per vector class and scope: the
choice of method, the dry run of what a change costs, and the status of every class.

The methods are `exact` (a full-precision scan), `codes_first` (a scan of the
compressed codes, rescored at full precision), `hnsw` (a graph index: candidates from a
graph, ranked exactly; approximate, faster on a large scope, loaded in ClickHouse
memory) and `ivf` (the compressed codes grouped into clusters, of which a search reads
the nearest). A set also takes `brute_force`, the scope's scan method, and `default`,
which clears the scope's override so it follows the scope's default: the class default,
or a derived shadow's scan.

The classes are `documents`, `memory`, `code`, `conversations`, `entities`, `tracker`
and `other`. Each has a default method, a platform setting, and each scope of it an
override. The status lists a class's scopes only where the namespace holds its vectors
or set its method. Memory's scopes are `private` and `shared`, and `chunks`, the
namespace's memory chunks, which takes the first of `hnsw`, `ivf`, `codes_first` and
`exact` that either is configured with. The `derived` scope of the documents, memory and
conversations classes is the namespace's derived shadow, read through each reader's
label predicate: it follows the scan by default and refuses `hnsw`; the documents scope
takes `exact`, `codes_first` or `ivf`, clusters trained within each label set, the
conversations scope `exact` or `codes_first`, and memory's follows the memory scan, which
no set changes.

A search ranks a document namespace with no `method` row by the documents default: `ivf`
there by the scan, since a namespace that follows an `ivf` default gets no clusters
build, and `hnsw` by the scan until the namespace passes the graph minimum and its graph
is built. A document namespace whose graph is asked for, set to `hnsw` or built by
default, reads its fallback while that graph cannot serve a search: `copy`, its coded
copy (through its clusters once they are verified), or `exact`, a full-precision scan;
the scope's choice, else the deployment's `vector_graph_fallback`. Past the class's scan
threshold its coded copy is clustered, and a graph that did not serve when its first
clusters build was queued serves only once they are verified. A filtered search reads a
namespace's `hnsw` index while its filters keep at least
`vector_filter_postfilter_min_share` of the namespace's rows, and its scan otherwise. A
memory search and a write's conflict check candidate read rank a scope with no memory
`method` row by the memory default, and `hnsw` there by the scan; an `exact` memory
default also turns the codes-first read of a memory search's main fact leg off. A search
of another class ranks a scope with no `method` row by its class's default, and `hnsw`
there by the scan.

Each scope also carries, for an admin of the namespace, what the threshold watch last
found of it (`threshold`): its share of its method's threshold, whether its graph helps
its searches, and the methods that would bring it back under the report share.
`knowledge.vector_search_report` lists every scope past the report share, or whose graph
is not helping, ranked by its share of the deployment's scan CPU.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from server.core.read_envelope import Applied
from server.core.vectors.index.classes import Method, VectorClass
from server.core.vectors.index.methods import MethodPhase
from server.knowledge.domain.vector_copy import CopyState
from server.knowledge.domain.vector_method_report import (
    Binding,
    BuildEstimate,
    Flag,
    GraphRefusal,
    PendingBuild,
    RateSource,
    ReportState,
    ScopeKind,
)
from server.knowledge.domain.vector_search_option import (
    RequestedFallback,
    RequestedMethod,
    WarningCode,
)
from server.operations.reply_shape import ReplyResume


class VectorSearchStatusInput(ReplyResume):
    """Read a namespace's vector search method of every class and scope."""

    org: str
    namespace: str
    # One class alone, listed with its scopes whatever the namespace holds; null for
    # every class, each listed with its scopes only where the namespace holds its vectors.
    vector_class: VectorClass | None = None


class VectorSearchSetInput(BaseModel):
    """Set the vector search method of one class and scope of a namespace, what a
    documents scope reads while its graph cannot serve, or both. Setting the method a
    scope holds changes nothing, except on a failed build, which is begun again; a call
    that sets only the fallback writes nothing else."""

    org: str
    namespace: str
    # The class whose method is set.
    vector_class: VectorClass = "documents"
    # '' for the whole namespace; private or shared for memory; agent:<agent> for one
    # agent's conversations; derived for the derived shadow; mirror for mirrored
    # sources, which take no method. The derived shadow of documents takes exact,
    # codes_first or ivf, of conversations exact or codes_first, and never hnsw.
    scope: str = Field("", max_length=512)
    # exact, codes_first, hnsw or ivf; brute_force for the scope's scan method; default
    # to clear the scope's override, so it follows the scope's default (the class
    # default; a derived shadow's scan). Null leaves the method as it is.
    method: RequestedMethod | None = None
    # What a documents scope reads while its graph cannot serve a search: copy, its coded
    # copy (through its clusters once they are verified), or exact, a full-precision
    # scan. Null leaves it as it is. Refused for any other class, whose scopes take the
    # exact path, and for the derived shadow, which takes no graph.
    fallback: RequestedFallback | None = None
    # True states what the change costs and writes nothing.
    dry_run: bool = False


class DryRunWarning(BaseModel):
    """A figure of a dry run worth reading before the change is applied."""

    code: WarningCode
    # The setting the figure is weighed against; null when none is.
    setting: str | None = None
    # One sentence on it.
    text: str


class FallbackCost(BaseModel):
    """What the searches a graph cannot serve cost through the fallback a call names."""

    # The share of the namespace's searches of the last 24 hours its fallback answered.
    share: float = Field(ge=0, le=1)
    # The namespace's searches per second over the last 24 hours.
    searches_per_second: float = Field(ge=0)
    # CPU seconds one search through the fallback takes, from the scope's live rows and
    # vector width.
    cpu_seconds_per_search: float = Field(ge=0)
    # share x searches_per_second x cpu_seconds_per_search.
    cpu_seconds_per_second: float = Field(ge=0)
    # measured from the last 24 hours' searches; estimated while they number fewer than
    # 100.
    source: Literal["measured", "estimated"]


class DryRun(BaseModel):
    """What setting a method on a scope would cost. Nothing is built by it."""

    # The method the call sets, with brute_force and default resolved.
    method: Method
    # Index partitions and parts the scope would hold after the build.
    partitions: int
    parts: int
    # Active parts of the table the scope's index lives in after the build, and the
    # bound they count toward: that table's part budget. A set of the fallback alone that
    # cannot read the table's count holds the scope's own parts alone, and one that cannot
    # read its budget vector_index_part_budget.
    table_parts: int
    part_budget: int
    # Bytes the scope's index takes loaded in ClickHouse memory: the allocator's block
    # model of a graph, or a router of float32 centroids; 0 for a scan.
    memory_bytes: int
    # Bytes the index adds on disk.
    storage_bytes: int
    # Seconds the build takes, at least, and the rebuild after an erasure or purge.
    build_seconds: int
    rebuild_seconds: int
    # Seconds a replica takes to load the index after a restart.
    cold_load_seconds: int
    # Seconds until a graph's dead rows pass the plane's dead-row rule at the scope's
    # write rate of the last 7 days; null for another method or with no write.
    dead_row_rebuild_seconds: int | None = None
    # Projected p95 of a search, and CPU milliseconds a search takes; null with no
    # benchmark row for the method at the scope's size.
    p95_ms: float | None = None
    cpu_ms_per_search: float | None = None
    # The org's loaded bytes over its share of the memory budget after the change; null
    # when the budget could not be read.
    org_share: float | None = None
    # The deployment's loaded bytes over the memory budget after the change; null for
    # anyone but a platform admin.
    deployment_share: float | None = None
    # ivf: the clusters the build trains; null below the class's scan threshold, where
    # the scope is read as one cluster, and for another method.
    clusters: int | None = None
    # What the fallback the call names costs; null for a call that names none.
    fallback_cost: FallbackCost | None = None
    warnings: list[DryRunWarning] = Field(default_factory=list)


class ScopeWarning(BaseModel):
    """A fact of a scope's state worth reading, in one sentence."""

    code: WarningCode
    text: str


class VectorIvfStatus(BaseModel):
    """The clusters of a scope configured or serving `ivf`, beside the scope's own
    generation, cluster count and recall."""

    # Why there are fewer clusters than rows / vector_ivf_target_cluster_rows: 'router'
    # (the router's cap of 32,768), 'sample_memory' (the training sample's memory) or ''.
    clusters_capped_by: str = ""
    # Clusters a search probes besides the fresh tier, and the codes it rescores as a
    # multiple of its candidates: the larger of the setting and the build's recall check.
    probes: int = 0
    codes_multiplier: int = 0
    # recall@10 of the clusters against the exact scan of the copy, strictly by key,
    # from the last check; null before one.
    checked_recall_strict: float | None = None
    # The first partition of the scope's own band of the coded copy; 0 for the shared
    # buckets. Admin only.
    band: int = 0
    # The setting that kept the scope in the shared buckets; '' with a band. Admin only.
    band_held_by: str = ""


class VectorCopyStatus(BaseModel):
    """The namespace's coded copy of a class's vectors, which its searches read.

    It holds every vector of the namespace's live chunks of the serving model."""

    # 'ready': every chunk write stores its vector in the copy first. 'waiting', 'queued'
    # and 'backfilling' are the states of a copy still being filled, which only an older
    # server answers during a rolling upgrade.
    state: CopyState
    # The namespace's live chunk rows of the serving model, each of which has its copy
    # row: `copied` equals `total`.
    copied: int = 0
    total: int = 0
    # Whole percent of copied over total, rounded down: 100 once ready. The CLI and the
    # dashboard print this figure.
    progress: int = Field(default=0, ge=0, le=100)
    started_at: datetime | None = None
    ready_at: datetime | None = None
    # Why a copy that was ready is filled again; '' from this server, which never fills
    # a copy again.
    reason: str = ""


class ReplicaWarmth(BaseModel):
    """One ClickHouse replica and whether it holds the scope's graph loaded."""

    # The replica's host name for a platform admin; for anyone else its place, from 1,
    # among the replicas in host-name order.
    replica: str
    # Whether the replica has loaded the graph since it started, with no cache miss since.
    warm: bool
    # When the index worker found the graph loaded on the replica; null before that.
    warmed_at: datetime | None = None
    # Seconds from the replica's last restart until the index worker found the graph
    # loaded on it; null when the replica has not restarted since the graph was ready.
    warmup_seconds: float | None = None


class VectorPartBudget(BaseModel):
    """The active parts of the index table that holds, or would hold, the namespace's
    index, against the part budget. A platform admin's read alone: the figures are the
    deployment's."""

    # The index table, named without its database.
    table: str
    # Its active parts, on the ClickHouse replica that answered.
    parts: int
    # That table's part budget: the active parts it may take, vector_index_part_budget
    # or half its max_parts_in_total where that is less.
    budget: int
    # The share, 0 and up, of the org's allowance in that table its partitions' parts
    # take: they over vector_index_parts_per_org_max times the budget.
    share: float


class ScopeThreshold(BaseModel):
    """What the threshold watch last found of a scope."""

    # `clear`, `report` (past vector_method_report_share of its method's threshold) or
    # `over` (past vector_method_check_share).
    threshold_state: ReportState
    # The method the watch judged the scope on: the one its reads used then.
    evaluated_method: Method
    # The phase of the scope's configured method while it serves nothing yet and a set of
    # it would queue no build: a graph `queued`, `building` or `held` (`building` while it
    # waits for its copy's clusters), clusters `queued` or `building`, or a move to a scan
    # or to clusters whose recall check has not passed (`moving`). A set changes nothing
    # then, so no method is recommended. A failed build or move is none: a set of its
    # method starts it again.
    pending_build: PendingBuild | None = None
    # Why a graph or clusters that would bring the scope back under the report share are
    # withheld, so `recommended` leaves `hnsw` or `ivf` out, the graph's refusal first:
    # `indexes_off` (every vector index turned off), `fleet_upgrading` (a server below
    # this release), `clickhouse_release` (a ClickHouse replica below Loom's floor, or its
    # version unread; a graph's alone), `part_budget` (a document namespace's index to
    # place anew while every index table it could take is at its part budget or the org's
    # share of it, or their parts unread; a graph's alone) or `memory_budget` (the graph
    # or the `ivf` router past the vector index memory budget or the org's share of it).
    graph_refused: GraphRefusal | None = None
    # The share of the bound `binding` names: 1.0 is at it.
    share: float
    # What `share` is a share of: `vector_rows` (the serving method's row threshold),
    # `ivf_clusters` (an `ivf` router's 32,768-cluster cap), `conflict_scan` (a memory
    # scope's write-time conflict check p95 bound),
    # `graph_memory`, `graph_parts` or `graph_rebuild` (a graph's memory, part and rebuild
    # bounds); for a graph not helping with its threshold clear, `filtered_share` or
    # `below_minimum`; null for a scope clear with its graph helping.
    binding: Binding | None = None
    # Every method this release serves that would bring the scope back under the report
    # share, cheapest first: the scope's scan (the class's, `codes_first` where its vector
    # column carries a codec, else `exact`; a derived shadow's own, that of the table
    # holding its rows), then `hnsw`, then `ivf`; empty when none would, as
    # the report's `recommended` is. A scope whose threshold is clear lists the scan while
    # its graph is not helping, and nothing otherwise.
    recommended: list[Method] = Field(default_factory=list, max_length=4)
    # The physical rows the serving method scans or its graph holds; for memory's
    # `derived`, those of the shadow's largest scope.
    scope_vectors: int
    # The p95 latency of one search, projected from `share`.
    projected_p95_ms: float
    # The CPU time of one search, projected from `share`.
    cpu_ms_per_search: float
    # The share of the scope's vector reads in the last hour that were filtered,
    # key-range or version-resolved; null under 100 reads.
    filtered_share: float | None = None
    # The scope's share of the deployment's scan CPU.
    scan_cpu_share: float
    # `ledger` when the rates come from 100 reads or more in the last hour, `default`
    # (counted as 100 reads in the hour) otherwise.
    rate_source: RateSource
    # `method_threshold_passed` and `method_not_helping`, each when it holds.
    flags: list[Flag] = Field(default_factory=list, max_length=2)
    # When the watch last evaluated the scope.
    evaluated_at: datetime


class ScopeStatus(BaseModel):
    """One scope's method and the state of its index. A viewer reads the sizes of the
    documents class's whole-namespace scope only."""

    # '' for the whole namespace; private, shared or chunks for memory, where chunks
    # follows the other two and no set writes it; agent:<agent>, read by a viewer as
    # agent#<n>; mirror for the documents of the namespace's mirrored sources, whose
    # method no set changes; derived for the namespace's derived shadow.
    scope: str
    # A display name where the scope id does not say it: `<repository>@<branch>` for the
    # code class's whole-namespace scope of a namespace that indexes a branch; ''
    # otherwise.
    label: str = ""
    # The method chosen (the override, or the class default), and the one searches use
    # now.
    configured: Method
    serving: Method
    # ready, queued, building, verifying, held, failed, backfilling, clustering,
    # warming or below_minimum.
    phase: MethodPhase
    # Where `configured` comes from: the class default, the scope's override, or an
    # override an upgrade wrote.
    source: Literal["default", "override", "upgrade"]
    # Why `serving` differs from `configured`, why the index waits, or why its newest
    # build failed while what served before still serves, as a word, or mirror_remedy
    # for the mirror scope, whose method is fixed; '' for none.
    reason: str = ""
    # One sentence on `reason`; the CLI and the dashboard print it as it is.
    detail: str = ""
    # Whole percent while the index builds; null otherwise.
    progress: int | None = Field(default=None, ge=0, le=100)
    # documents: what a search reads while the scope's graph cannot serve it: copy, its
    # coded copy (through its clusters once they are verified), or exact, a
    # full-precision scan; null for another class and for the derived shadow, which
    # takes no graph.
    fallback: RequestedFallback | None = None
    # recall@10 of the index against the exact scan, from its last check; for ivf, the
    # check of the serving generation or of a build under way or failed, so null while a
    # ready build serves no generation.
    recall: float | None = None
    # ivf: the clusters of the generation the build keeps, which searches read only
    # while `serving` is ivf, never at budget 0; null at generation 0.
    clusters: int | None = None
    # ivf: the serving centroid generation; 0 while the copy is read as one cluster.
    generation: int | None = None
    # ivf: rows of no cluster, which every search reads. Admin only.
    fresh_rows: int | None = None
    # ivf: upkeep of the clusters is under way or due.
    recentre_due: bool = False
    # Live rows of the scope, not past their expiry under a retention, and the rows its
    # index holds. For the scope `derived`, an admin's, the shadow's vectors of the class
    # a scan of it ranks; memory's sums the shadow's private, shared and chunks scopes,
    # where `threshold.scope_vectors` counts the largest of them alone, as the watch
    # judges it. The scope `mirror`'s are a platform admin's alone: they count copies
    # whose access lists may leave the namespace's admin out.
    rows: int | None = None
    indexed_rows: int | None = None
    # The share, 0 to 1, of the index's rows whose source row is no longer live.
    dead_share: float | None = None
    # The parts and partitions the index is stored in. Admin only.
    parts: int | None = None
    partitions: int | None = None
    # Bytes the index takes loaded in ClickHouse memory, and how they were counted:
    # 'observed' (the cache's growth when the build loaded the graphs) or
    # 'block_capacity' (the allocator's block model of their parts).
    memory_bytes: int | None = None
    memory_counted_by: Literal["observed", "block_capacity"] | None = None
    # Bytes the index takes on disk.
    storage_bytes: int | None = None
    # The setting that holds or queues the build; '' when none does.
    budget_limit: str = ""
    # When the index was first ready, and when its build last verified it.
    built_at: datetime | None = None
    verified_at: datetime | None = None
    # Each ClickHouse replica and whether it holds the graph loaded, for a graph a search
    # may read, which searches read only while every replica holds it: the documents
    # class's whole-namespace scope configured hnsw; empty otherwise.
    replicas: list[ReplicaWarmth] = Field(default_factory=list)
    # The index table the graph is in, named without its database: the documents class's
    # whole-namespace scope configured hnsw, or moving off it while its graph serves;
    # null otherwise.
    table: str | None = None
    # The part figures of that table, or for a namespace not placed yet of the table it
    # would take, or of the one with the fewest active parts while its build is held;
    # null for anyone but a platform admin, for a scope not configured hnsw unless a move
    # off it keeps its graph serving, and when unread.
    part_budget: VectorPartBudget | None = None
    # The clusters of a scope configured or serving ivf.
    ivf: VectorIvfStatus | None = None
    # Method -> the sentence a set to it is refused with now, whatever the scope's
    # size: a method the class does not serve, a graph of an agent's scope, a
    # deployment state, or a graph or clusters a set queues at budget 0. Memory's
    # `chunks` holds none, the mirror's graph and clusters carry its remedy sentence,
    # and a derived shadow's graph the label predicate's. Admin only.
    refused: dict[str, str] = Field(default_factory=dict)
    warnings: list[ScopeWarning] = Field(default_factory=list, max_length=16)
    # What the threshold watch last found of the scope, for an admin of the namespace. Null
    # for a viewer, and while the watch has nothing to report of the scope: it has not
    # evaluated it lately, or found it clear, its graph helping and its searches not
    # mostly filtered.
    threshold: ScopeThreshold | None = None


class ClassStatus(BaseModel):
    """One vector class of the namespace: its default and its scopes."""

    vector_class: VectorClass
    # The class's default method, a platform setting.
    default: Method
    # The class's tables read exactly although the method is codes_first: their vector
    # column carries no Quantized codec.
    exact_tables: list[str] = Field(default_factory=list, max_length=32)
    # The embedding model and the vector width the class's index is of, or would be.
    embedding_model: str
    embedding_dim: int
    # The namespace's coded copy of the class's vectors; null where it has none.
    vector_copy: VectorCopyStatus | None = None
    # Empty where the namespace holds none of the class's vectors and never set its
    # method, unless the class was asked for.
    scopes: list[ScopeStatus] = Field(default_factory=list)


class OrgBudget(BaseModel):
    """The org's use of the vector index budgets now."""

    # The org's loaded bytes over its share of the memory budget; null while the budget
    # is switched off (vector_index_memory_budget_bytes is 0).
    memory_share: float | None = None
    # The org's active parts in the index table the namespace's document index is in,
    # over its allowance there (vector_index_parts_per_org_max times
    # vector_index_part_budget), or the one the graph a move off it keeps serving is in;
    # null before the index is placed, and when unread.
    parts_share: float | None = None


class VectorSearchStatusOutput(BaseModel):
    # Every vector class, in the order documents, memory, code, conversations, entities,
    # tracker, other; the one class the input names in `vector_class`, when it names one.
    classes: list[ClassStatus] = Field(default_factory=list, max_length=7)
    # Whether the caller may change the class defaults: a platform admin.
    can_change_defaults: bool = False
    # The org's use of the budgets, for a namespace admin; null for a viewer, and when
    # the budget could not be read.
    org_budget: OrgBudget | None = None


class VectorSearchSetOutput(VectorSearchStatusOutput):
    # The status after the call: every vector class, as the status answers it; a dry
    # run answers its own class alone.
    classes: list[ClassStatus] = Field(default_factory=list, max_length=7)
    # What the change costs, answered by every call: a dry run and an apply alike.
    dry_run: DryRun
    # Whether the call wrote a state row; always false on a dry run.
    changed: bool = False
    # How brute_force or default was served: the method it resolved to.
    applied: list[Applied] = Field(default_factory=list, max_length=2)


class VectorSearchReportInput(BaseModel):
    """List the vector scopes past their method's report share, or whose graph is not
    helping their searches, ranked by their share of the deployment's scan CPU."""

    # The org whose scopes are listed; null lists every org's, for a platform admin only.
    org: str | None = Field(default=None, max_length=128)
    # Only this vector class's scopes; null lists every class.
    vector_class: VectorClass | None = None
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
    vector_class: VectorClass
    # `''` for the whole namespace, `private`, `shared` or `chunks` for a memory scope,
    # `mirror` or `derived`.
    scope: str
    scope_kind: ScopeKind
    # The method set for the scope, and the one its reads use now.
    configured: Method
    serving: Method
    # The phase of the scope's configured method while it serves nothing yet and a set of
    # it would queue no build: a graph `queued`, `building` or `held` (`building` while it
    # waits for its copy's clusters), clusters `queued` or `building`, or a move to a scan
    # or to clusters whose recall check has not passed (`moving`). A set changes nothing
    # then, so no method is recommended. A failed build or move is none: a set of its
    # method starts it again.
    pending_build: PendingBuild | None = None
    # Why a graph or clusters that would bring the scope back under the report share are
    # withheld, so `recommended` leaves `hnsw` or `ivf` out, the graph's refusal first:
    # `indexes_off` (every vector index turned off), `fleet_upgrading` (a server below
    # this release), `clickhouse_release` (a ClickHouse replica below Loom's floor, or its
    # version unread; a graph's alone), `part_budget` (a document namespace's index to
    # place anew while every index table it could take is at its part budget or the org's
    # share of it, or their parts unread; a graph's alone) or `memory_budget` (the graph
    # or the `ivf` router past the vector index memory budget or the org's share of it).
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
    # share, cheapest first: the scope's scan (the class's, `codes_first` where its vector
    # column carries a codec, else `exact`; a derived shadow's own, that of the table
    # holding its rows), then `hnsw`, then `ivf`. A not-helping scope whose threshold is
    # clear lists the scan. Empty for a scope no set writes (a mirror, whose method is
    # fixed, memory's `chunks`, which follows the `private` and `shared` scopes, and
    # memory's `derived`, which the memory scan ranks), for one whose configured method
    # is still to serve (`pending_build`), where every method that would help is
    # withheld (`graph_refused`), and where none would; each surface says which in a
    # recommendation's place.
    recommended: list[Method] = Field(default_factory=list, max_length=4)
    # What a change to the first recommended method takes: an HNSW index's or an `ivf`
    # copy's clusters' estimate; null for a scan, which builds nothing, and with no
    # recommendation.
    cost: BuildEstimate | None = None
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

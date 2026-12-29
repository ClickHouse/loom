"""knowledge.vector_search_set and knowledge.vector_search_status: a namespace's vector
search method per vector class and scope, and what a change of it costs.

A set names a class, a scope of it and a method, what a documents scope reads while
its graph cannot serve (`fallback`: `copy` or `exact`, `methods.fallback_of`), or both.
`brute_force` is the scope's scan method and `default` the scope's default, each named
in `applied`: the class's, or on the scope `derived` the shadow's scan for both
(`methods.scope_scan`, `methods.scope_default`); `default` writes the word `default`,
which clears the scope's override so it follows a later change of the default too.
Every refusal comes before any write, and a dry run meets the same ones:

- 422 `nothing_to_set` for a set that names neither, `fallback_not_offered` for a
  fallback on any class but documents, whose scopes take the exact path, and on the
  scope `derived`, which takes no graph (`rules.fallback_refusal`);
- 422 `invalid_scope` for documents' `mirror` on a namespace with no live access mirror,
  and `mirror_remedy` for `hnsw` or `ivf` on it: a namespace's mirrored sources take no
  graph or clusters;
- 422 for the scope `derived`, the namespace's derived shadow, which takes a scan, and
  on documents and memory clusters trained within its label sets (`shadow_clusters`,
  `memory_shadow_clusters`) (`rules.derived_refusal`): `no_derived_scope` on a class no
  shadow holds rows of, and `label_predicate` for `hnsw`, whose graph cannot apply the
  per-reader label predicate; `ivf` on conversations is `method_unavailable`
  (`methods.SERVED`);
- 422 `scope_not_settable` for a scope the status lists and no set writes
  (`rules.READ_ONLY`: memory's `chunks`, which follows its two scopes, and documents'
  `mirror`, whose method is fixed);
- 422 `invalid_scope` for a scope the class does not take (memory takes `private`,
  `shared` and `derived`), `method_unavailable` for a method this release does not
  serve for the class (`methods.SERVED`) and for `hnsw` on an agent's conversations
  scope, whose graph is the namespace's (`rules.agent_graph`);
- 409 `not_eligible` while the deployment cannot serve a graph or clusters of the
  namespace (`rules.refusal`), a fact that cannot be read included, and for a graph
  whose build would place the namespace's index anew (`rules.kept_table`: an index not
  placed in an index table yet, or a failed one with no graph slot row) while every
  table it could take is at the part budget, or at the org's share of it
  (`placement.choose`): its build would be held;
- 422 `budget_exceeded` or `org_share_exceeded` when the graph or router a change
  queues would pass the vector index memory budget or the org's share of it, beside the
  loaded bytes of every graph a search may load (`budget.weigh`). At budget 0 every
  graph and router is refused. A build that would wait for a build slot is no refusal:
  it waits `queued`;
- 503 `rollout_incomplete` until every server reads the method slots, for a write, and
  for one that queues a graph or sets a memory scope until every server runs its
  index's migration (`IndexSpec.migration`): a memory graph holds key rows and is a
  scope's, and a server below it reads no scope's own row. That migration is at or above
  the one from which every server writes memory's coded copies
  (`vector_copy.MEMORY_COPY_MIGRATION`), so memory's `ivf` waits for no other. A cleared
  override that queues the class default's graph, or keeps the one an `hnsw` override
  asked for, and a set of another method over the class default's graph, also wait for
  that graph's gate (`vi.DEFAULT_GRAPH_MIGRATION`, `methods.Switch.default_graph_gated`):
  a server below it reads a graph with no override as none, copies no index row into it
  and turns it off. A derived shadow's `ivf` waits for the migration from which every
  erasure drops its clusters (`vector_copy.SHADOW_CLUSTERS_MIGRATION`), memory's also
  for the one from which every writer copies a shadow's memories into their label sets
  and every erasure deletes them with the clusters (`vector_copy.MEMORY_SHADOW_MIGRATION`).

`methods.plan` reads the scope's state now and `methods.switch` writes it: a reset
first for a graph of the documents class's whole-namespace scope, a `queued` build row
naming the method and the one reads use until it is built, then the `method` row. A
move of that scope to `exact`, `codes_first` or `ivf` keeps the method it moves from
serving, its graph included, until the index worker's check of the move passes
(`methods.method_from`, reason `moving`); a failed check keeps it serving with the
reason `recall_check_failed`. A memory scope's graph is its own partitions'
(`MEMORY_INDEX.scopes`): its set writes the scope's own reset, build and `method` rows,
and is weighed against that scope's graph. Setting the configured method again writes
nothing, except on a failed build, which is queued again. A fallback is written to the
scope's `fallback` row (`methods.set_fallback`) only when it changes; a set of the
fallback alone writes no other row, meets none of a method's refusals and answers the dry
run of the configured method, with what the fallback costs (`DryRun.fallback_cost`: the
share of the namespace's searches of the last day it answered, their rate and the CPU one
takes, `reference.fallback_cost`). A dry run (`reference.dry_run`) states the change's
parts, memory, storage, build, rebuild and cold-load times, dead-row rebuild cadence,
search time and budget shares, with a warning for each figure worth reading first; a
memory graph's figures are those of the rows the scope's build copies, and a graph's of
the classes code, conversations, entities, tracker and other those of the rows its build
copies. A graph of a scope whose searches the threshold watch found mostly filtered
(`vector_method_not_helping_share` or more of 100 reads or more) warns `rarely_served`.
A set of `default` on the documents class's whole-namespace scope whose class
default is `hnsw` over another method's override queues that graph's build as a set of
`hnsw` does
(`methods.builds_default`), whatever the namespace's size, and is weighed and refused as
one; over an `hnsw` override it keeps the graph that override asked for, whose build row
names `hnsw`. Over no `method` row or a cleared one while no graph is asked for it
queues nothing: the namespace already follows the default, and the build's discovery
asks for its graph past the graph minimum. Such a set costs the class's scan, as does
every other cleared override whose class default is a graph or clusters, and says so
(`methods.Switch.asks_index`), except on an agent scope while the namespace-wide
`method` row says `hnsw`: that scope reads the namespace's graph, whose one build fills
its partition, and queues nothing (`methods.Switch.namespace_graph`).

The status answers one `ClassStatus` per class with its default, and one `ScopeStatus`
per scope where the namespace holds the class's vectors (`methods.classes_present`) or a
`method` or `build` row of it: the namespace-wide scope, and each scope with a row of
its own; for memory, `private`, `shared` and `chunks`, whose reason is
`follows_memory_scopes` unless its chunk graph is not built yet. Documents, memory and
conversations list `derived` where the namespace's derived shadow holds rows of the
class (`methods.classes_present`, which reads the namespace's tables and its shadow's in
one statement; `methods.shadow_classes`, of that class alone, for a status of one class)
or the scope holds its `method` row: its own method, the shadow's scan by default, and
for an admin the shadow's vectors of the class and the methods it refuses
(`_derived_scope`). A status that names a class answers that class alone, with its
scopes whatever the namespace holds. A scope's method is `methods.method_for`'s. The
documents class's whole-namespace scope also carries its fallback, and reads what its
index holds (the graph's parts and loaded bytes, or the clusters) and whether a search
that sets only its query reads it now, by asking the read path's own plan
(`vector_index_read.default_search_skip`). Its loaded bytes are the figure the
namespace's `build` row records as its own, else the block model of its parts: a row the
release before this one wrote as failed for the index cache sums every org's graphs. For
a graph a search may read it lists each ClickHouse replica and whether that replica
holds the graph loaded (`replicas`, from the build's warm-ups:
`server/core/vectors/index/warm.py`), and a ready graph some replica has not loaded is
in phase `warming`; a host name is deployment data, so only a platform admin reads it,
and anyone else the replica's place in host-name order. It names the index table the
graph is in (`table`), and to a platform admin that table's active parts against its
part budget (`part_budget`), or for a namespace not placed yet those of the table it
would take. A move off the graph names the table of the graph it keeps serving, with
those figures, until that graph stops serving. Clusters that follow the class
default are no build's, and say so: the class's scan serving, phase `queued`, reason
`default_not_built`, and no build time, verification, recall or clusters. A graph that
follows the class default is the build's once the build's discovery, or a set of the
class default over another method, asked for it; until then the class's scan serves, in
phase `below_minimum` (reason `below_min_size`) or, past the graph minimum, `queued`
while a source's back-fill settles (reason `backfill_pending`) or while its graph would
pass the memory budget (reason `over_budget`), with no build time, verification or
recall. A graph that waits for its copy's clusters (`methods.clustered_enough`, reason
`copy_not_clustered`) reports the phase, progress, recall and budget limit of their
build, from its `clusters` row. A memory scope whose `ivf` serves or clusters reports
the clusters and progress of its namespace's one copy build, from that build's
`generation` and `build` rows. A whole-namespace scope the upgrade kept on its scan
(source `upgrade`, `vector_index_upgrade`) that holds the graph minimum's chunks warns
`kept_by_upgrade` while its class default is a graph or clusters. With every index
switched off (budget 0), a scope of any class whose method, or the method it serves, is a
graph or clusters is served by its scan, reason `disabled`, in the phase its rows hold:
no search reads them and no build moves them on. The class also carries its coded copy
(`vector_copy`).

A namespace admin's status carries the org's use of the memory budget and, once the
namespace's index is placed or while a move off its graph keeps it serving, of its part
allowance in that index table (`org_budget`), each scope's refusals, and on each scope
what the vector method threshold watch last found of it (`threshold`, from the watch's
slots, one read per state table): null while the watch has nothing to report of the
scope and, with `degraded` naming `threshold_unread`, when its slots cannot be read. What
the watch advises is an admin's to read (the rule `vector_search_report` states). A
viewer's (`rules.redact`) holds the sizes of the documents class's whole-namespace scope
alone, and reads each agent scope as `agent#<n>`. The code class's whole-namespace scope
of a namespace that indexes a repository's branch is labelled `<repository>@<branch>`,
the name both ops take for it (`server/transport/namespace_resolve.py`).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, cast

from server.auth import authz, machines
from server.auth.context import current_auth
from server.auth.machines import fleet_at
from server.code.domain.index.repos import RegistryUnread, repo_for_namespace
from server.core.background import gather_or_cancel
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import as_aware_utc
from server.core.error_summary import error_summary
from server.core.errors import PreconditionFailedError, ValidationError
from server.core.logging_config import log_value
from server.core.naming import is_reserved_name, shadow_of
from server.core.read_envelope import Applied
from server.core.schema import preflight, vector_index_ddl
from server.core.vectors.index import (
    budget,
    classes,
    ivf,
    methods,
    placement,
    thresholds,
    vector_centroids,
    warm,
)
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.build import read_ttl_grace_s
from server.core.vectors.index.classes import (
    CHUNKS_SCOPE,
    CLASS_INDEXES,
    CLASS_TABLES,
    DERIVED_SCOPE,
    MEMORY_SCOPES,
    SHADOWED_CLASSES,
    VECTOR_CLASSES,
    Method,
    VectorClass,
)
from server.embedding import get_embedder
from server.identity.app import retention_stamp
from server.knowledge.api.models_vector_search import (
    ClassStatus,
    DryRun,
    DryRunWarning,
    FallbackCost,
    OrgBudget,
    ReplicaWarmth,
    ScopeStatus,
    ScopeThreshold,
    ScopeWarning,
    VectorCopyStatus,
    VectorIvfStatus,
    VectorPartBudget,
    VectorSearchSetInput,
    VectorSearchSetOutput,
    VectorSearchStatusInput,
    VectorSearchStatusOutput,
)
from server.knowledge.app import (
    mirrors,
    vector_index_read,
    vector_ivf_build,
    vector_search_report,
)
from server.knowledge.app.vector_ivf_maintenance import COUNTED_AT, FRESH_ROWS, OVERSIZED
from server.knowledge.domain import shadow_clusters as shadow_domain
from server.knowledge.domain import vector_copy
from server.knowledge.domain import vector_index as document_index
from server.knowledge.domain import vector_method_reference as reference
from server.knowledge.domain import vector_search_option as rules
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_copy as copy_repo
from server.knowledge.store import vector_index as repo
from server.knowledge.store import vector_method_watch as watch_store
from server.memory.app import class_index_build
from server.memory.app import shadow_clusters as memory_shadow_clusters
from server.memory.app import vector_index_build as memory_vector_index_build
from server.memory.app.provenance import writer_actor
from server.memory.domain import vector_index as memory_index
from server.memory.domain.vector_copy import MEMORY_SHADOW_MIGRATION
from server.memory.domain.vector_index import (
    INDEX_SPECS,
    MEMORY_CHUNK_INDEX,
    scope_spec,
    state_spec,
)
from server.observability import degradations
from server.operations.base import Role
from server.settings import VECTOR_PART_BUDGET_SETTING, settings

log = logging.getLogger(__name__)

# What the agent scopes a viewer reads are numbered by: a key derived from the server's
# secret, so no caller can order the agent ids it guesses as the status does.
_AGENT_KEY_LABEL: Final = b"vector-search-agent-scopes"
# A scope's fields at the value a viewer reads in place of a hidden one.
_SCOPE_DEFAULTS: Final = {
    name: field.get_default(call_default_factory=True)
    for name, field in ScopeStatus.model_fields.items()
    if not field.is_required()
}
# The methods a deployment state can refuse a scope.
_INDEXED: Final[tuple[Method, ...]] = (vi.HNSW, vi.IVF)
# The reasons an `ivf` build's row gives a scope: its copy is read as one cluster, its
# build failed, or it waits for ClickHouse to apply the deletes of the rows it moved.
_IVF_REASONS: Final = frozenset(
    {
        vector_ivf_build.ONE_CLUSTER,
        vi.RECALL_CHECK_FAILED,
        vi.DELETES_UNAPPLIED,
        rules.REASON_DELETES_PENDING,
    }
)
# The reasons of a graph whose `building` row reports no progress of its own: a build
# that waits.
_NOT_BUILDING: Final = frozenset({vi.QUEUED, vi.HELD})


async def _read[T](what: str, reading: Awaitable[T]) -> T | None:
    """A fact the status or a refusal reads; None when it cannot be read, which
    refuses a graph or clusters and leaves the figure out."""
    try:
        return await reading
    except Exception as e:  # noqa: BLE001 — an unreadable fact refuses the index, never fails the status
        log.warning("vector search option: %s unreadable: %s", what, error_summary(e))
        return None


async def _fact[T](what: str, reading: Awaitable[T], *, strict: bool) -> T | None:
    """A fact a dry run reads: raised when it cannot be read and `strict`, else None
    (`_read`)."""
    return await reading if strict else await _read(what, reading)


# What the threshold watch last found of each scope, by class and scope.
_Watched = Mapping[VectorClass, Mapping[str, ScopeThreshold]]


async def _thresholds(org: str, namespace: str, classes: Sequence[VectorClass]) -> _Watched:
    """What the threshold watch last found of each scope of each of `classes` in the
    namespace, by class and scope, from one read of each state table their slots are in.
    Empty, and `degraded` names `threshold_unread`, when they cannot be read."""
    if not classes:
        return {}
    try:
        found = await watch_store.namespace_slots(org, namespace, classes)
    except Exception as e:  # noqa: BLE001 — unread slots leave the field null, never fail the status
        log.warning("vector search option: threshold slots unreadable: %s", error_summary(e))
        degradations.partial("knowledge", "threshold_unread")
        return {}
    return {cls: _class_thresholds(rows) for cls, rows in found.items()}


def _class_thresholds(rows: Sequence[watch_store.SlotRow]) -> dict[str, ScopeThreshold]:
    """What the watch found of each scope of a class, from the class's slot rows."""
    slots: dict[str, dict[str, watch_store.SlotRow]] = defaultdict(dict)
    for r in rows:
        kind, _, rest = r.slot.partition("/")
        slots[rest.partition("/")[2]][kind] = r  # `<kind>/<class>/<scope>`: a class holds no `/`
    return {
        scope: held
        for scope, by_kind in slots.items()
        if (held := vector_search_report.scope_threshold(by_kind)) is not None
    }


def _platform() -> bool:
    """Whether the caller may change the deployment's settings: a platform admin, or
    anyone while auth is off, as the settings route admits them."""
    return not settings.auth_actually_required() or authz.is_platform_admin(current_auth())


async def _admin(org: str, namespace: str) -> bool:
    """Whether the caller administers the namespace; a refusal that could not be
    verified reads as no."""
    return await authz.row_reach(org, namespace, Role.ADMIN) is True


def _graph_table(cls: VectorClass) -> str:
    """The class's graph table, which the budget names a graph by; '' for a class
    with none."""
    graphs = classes.graph_tables(cls)
    return graphs[0] if graphs else ""


async def _weigh(
    org: str, namespace: str, cls: VectorClass, scope: str = "", rebuilt: tuple[str, ...] = ()
) -> budget.Weight | None:
    """The memory budget a change of the scope is weighed against, beside the scope's own
    graph where its index builds scopes apart and the graphs it builds again too
    (`rebuilt`); None when unread. A derived shadow's scope has no graph of its own, so
    its change replaces none of the namespace's."""
    own = "" if scope == DERIVED_SCOPE else _graph_table(cls)
    weighing = budget.weigh(org, namespace, own, specs=INDEX_SPECS, scope=scope, rebuilt=rebuilt)
    return await _read("vector index budget", weighing)


def _rebuilt(change: methods.Switch) -> tuple[str, ...]:
    """The index tables whose graph of the namespace `change` builds again beside its
    scope's: the chunk index's, when a memory set queues the chunk graph too
    (`methods.Switch.followers`)."""
    return (MEMORY_CHUNK_INDEX.index_table,) if CHUNKS_SCOPE in change.followers else ()


async def _facts(org: str, namespace: str, *, budget_read: bool) -> rules.Facts:
    """The deployment states that decide whether a graph or clusters may be set, with
    no part refusal: no class but documents places its index (`_placed_facts`)."""
    version = await _read("ClickHouse version", preflight.oldest_replica_version(get_client()))
    return rules.Facts(
        namespace_is_reserved=is_reserved_name(namespace),
        clickhouse_version=version,
        clickhouse_refusal="" if version is None else preflight.floor_refusal(version),
        budget_read=budget_read,
        part_budget=settings.vector_index_part_budget,
        org_parts_max=settings.vector_index_parts_per_org_max,
    )


def _placed_facts(facts: rules.Facts, chosen: placement.Placement | None) -> rules.Facts:
    """`facts` for the documents class: the part refusal of `chosen`, where the
    namespace's index is or a new placement of it would go, None when it could not be
    read, the part budget of the tables it read and whether half their
    max_parts_in_total bounds it (`rules.half_limit_binds`)."""
    if chosen is None:
        return facts._replace(part_refusal=None)
    limit = max(chosen.budgets.values(), default=facts.part_budget)
    half = rules.half_limit_binds(chosen.budgets.values(), settings.vector_index_part_budget)
    return facts._replace(part_refusal=chosen.limit, part_budget=limit, half_limit=half)


def _parts_table(docs: _Documents) -> str | None:
    """The index table whose parts the namespace's graph holds: the one it is placed in
    (`_Documents.placed`), or while a move off the graph keeps it serving, the one its
    slot names, the first with none; None otherwise."""
    if docs.placed:
        return docs.placed
    if docs.index.serving_graph() is not None:
        return DOCUMENT_INDEX.table_of(docs.index.placed)
    return None


async def _choose(org: str) -> placement.Placement | None:
    """Where a new placement of an index of the org would go now (`placement.choose`);
    None when the fleet or a part count could not be read."""
    ready = await _read("fleet", fleet_at(get_client(), DOCUMENT_INDEX.tables_migration))
    if ready is None:
        return None
    return await _read(
        "vector index parts", placement.choose(DOCUMENT_INDEX, org, fleet_ready=ready)
    )


def _budget_table(placed: str | None, chosen: placement.Placement | None) -> str | None:
    """The index table the namespace's index is in, or the one a new placement would
    take, the one with the fewest active parts when none has room; None when neither
    could be read."""
    table = placed or (chosen.table if chosen is not None else None)
    if table is None and chosen is not None and chosen.parts:
        table = min(chosen.parts, key=chosen.parts.__getitem__)
    return table


async def _held_at_half_limit(limit: str) -> bool:
    """Whether a build held behind `limit`, vector_index_part_budget, is held by half the
    max_parts_in_total of every table a placement offers now, under the setting
    (`rules.half_limit_binds`); False for another limit, or when a table's part budget
    could not be read."""
    if limit != VECTOR_PART_BUDGET_SETTING:
        return False
    budgets = []
    for table in placement.offered(DOCUMENT_INDEX):
        read = await _read("vector index part budget", budget.table_budget(DOCUMENT_INDEX, table))
        if read is None:
            return False
        budgets.append(read)
    return rules.half_limit_binds(budgets, settings.vector_index_part_budget)


async def _part_budget(
    reads: _AdminReads, placed: str | None, chosen: placement.Placement | None
) -> VectorPartBudget | None:
    """The part figures of the table the namespace's index is in, or of the table a new
    placement would take (`_budget_table`); None when they could not be read. A table's
    parts the placement read are not read again, nor the org's the status read."""
    table = _budget_table(placed, chosen)
    if table is None:
        return None
    parts = None if chosen is None else chosen.parts.get(table)
    if parts is None:
        parts = await _read("vector index parts", budget.table_parts(DOCUMENT_INDEX, table))
    limit = await reads.part_budget(table)
    share = await reads.parts_share(table)
    if parts is None or limit is None or share is None:
        return None
    return VectorPartBudget(
        table=table.removeprefix("loom."), parts=parts, budget=limit, share=share
    )


@dataclass(frozen=True)
class _Documents:
    """What the documents class reads beyond its state rows: the namespace's state, the
    serving model and its query width, the width and the quantization the graph table
    declares (with none, the deployment's width and the quantization a table created now
    declares for it), the live chunk rows an index holds (`rows`: under a retention,
    those not past their expiry, `days` after their time) and those the coded copy holds
    (`live`: every one until a TTL merge removes it), and the index table its index is in
    (`placed`, None before it is placed: `rules.placed_table`)."""

    index: vi.IndexState
    model: str
    width: int
    dims: int
    quantization: str
    rows: int
    live: int
    days: int
    placed: str | None


async def _documents(org: str, namespace: str) -> _Documents:
    embedder = get_embedder()
    model = embedder.model_name
    width, declared = await index_state.declared_index(DOCUMENT_INDEX)
    dims = width or settings.embedding_dim
    quantization = declared or vector_index_ddl.quantization(dims, "documents")
    # A build copies no chunk past its expiry (`server/knowledge/store/vector_index.py`).
    scope = (org, namespace)
    days = (await retention_stamp.index_ttl_days(DOCUMENT_INDEX.index_table, {scope}))[scope]
    live = await repo.live_chunks(org, namespace, model=model)
    rows = await repo.live_chunks(org, namespace, model=model, days=days) if days else live
    index = await index_state.fresh_build_state(DOCUMENT_INDEX, org, namespace)
    placed = rules.placed_table(index)
    return _Documents(index, model, embedder.dim, dims, quantization, rows, live, days, placed)


def _stamp_time(value: Any) -> datetime | None:
    """A time a state row's detail holds, as a UTC datetime; None for no such time."""
    ms = vi.stamp_ms(value)
    return None if ms is None else vi.from_epoch_ms(ms)


def _recall(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) else None


def _figure(recall: Any) -> str:
    """A measured recall as a sentence prints it: `0.91`."""
    return "" if (value := _recall(recall)) is None else f"{value:.2f}"


def _loaded(index: vi.IndexState, part_rows: list[int], docs: _Documents) -> tuple[int, str]:
    """The namespace's graphs' loaded bytes and how they were counted: the figure its
    build row records as its own, else the block model of its parts at the index's
    declared width and quantization (`docs`). A row the release before this one wrote
    records none of its own (`IndexState.loaded_bytes`), so its figure, which can sum
    every org's graphs, is never reported."""
    recorded = index.loaded_bytes()
    if recorded is None:
        modelled = budget.graph_model_bytes(part_rows, docs.dims, docs.quantization)
        return modelled, budget.BLOCK_CAPACITY
    observed = index.detail.get(vi.LOADED_BY) == budget.OBSERVED
    return recorded, budget.OBSERVED if observed else budget.BLOCK_CAPACITY


def _when(epoch: object) -> datetime | None:
    """A replica's clock reading in epoch seconds as a time; None when there is none."""
    return datetime.fromtimestamp(float(epoch), UTC) if isinstance(epoch, int | float) else None


async def _replicas(index: vi.IndexState) -> list[ReplicaWarmth]:
    """Each replica of the cluster and whether it holds the namespace's graphs loaded, as
    the build's warm-ups recorded it against the replicas' starts now. With the
    replicas unread, the replicas the warm-ups recorded, none of them warm, as no search
    reads the graphs then, and `degraded` says so. A platform admin reads each host name,
    anyone else its place in host-name order."""
    reps = await warm.replicas()
    if reps is None:
        degradations.partial("knowledge", "vector_replicas_unread")
    known = {r.replica: r for r in reps or ()}
    names = sorted(known) if reps is not None else sorted(index.detail.get(vi.WARM) or {})
    hosts = authz.is_platform_admin(current_auth())
    out = []
    for place, name in enumerate(names, start=1):
        found = warm.entry(index.detail, name) or {}
        ms = found.get("ms")
        out.append(
            ReplicaWarmth(
                replica=name if hosts else str(place),
                warm=name in known and warm.warm_on(index.detail, known[name]),
                warmed_at=_when(found.get("at")),
                warmup_seconds=ms / 1000 if isinstance(ms, int | float) else None,
            )
        )
    return out


async def _not_serving(
    org: str, namespace: str, docs: _Documents, state: methods.MethodState, *, disabled: bool
) -> str:
    """Why a search that sets only its query does not read the graph of a namespace whose
    `method` row names `hnsw`, or that asks for its class default's graph; '' when it
    reads it (`rules.not_serving`). A server below `vi.DEFAULT_GRAPH_MIGRATION`
    writes no index row of a graph asked for with no `hnsw` method row, so that gate is
    the graph's fleet gate too (`index_state.Verified.below_ms`)."""
    skip, below_age_ms = "", None
    if not disabled:
        skip = await vector_index_read.default_search_skip(
            org, namespace, model=docs.model, width=docs.width, ch=get_client()
        )
        verified = await index_state.verified_states(DOCUMENT_INDEX, org)
        below_age_ms = None if verified is None else verified.below_ms(docs.index)
    by_default = docs.index.asks_default_graph()
    gate = vi.DEFAULT_GRAPH_MIGRATION if by_default else DOCUMENT_INDEX.migration
    fleet_ready = await fleet_at(get_client(), gate)
    reason = rules.not_serving(
        docs.index, skip, disabled=disabled, fleet_ready=fleet_ready, below_age_ms=below_age_ms
    )
    if reason == vi.SKIP_BUILDING and docs.index.build in ("", vi.OFF):
        # No build row, or one turned off: nothing is being built.
        return state.reason or reason
    return reason


async def _copied(
    org: str, namespace: str, index: vi.IndexState, *, model: str, indexed: int
) -> int:
    """The rows a graph build has copied: none until its drop runs, while both tables may
    still hold an earlier build's rows; the staging table's from its fill until its swap
    (`vi.STAGING_PHASES`), while the index table holds only the graph that keeps serving
    or what writers added since the drop; the index table's, `indexed`, from the swap
    on."""
    phase = index.detail.get("phase") if index.detail.get(vi.STAGING) else None
    if phase == vi.PHASE_DROP:
        return 0
    if phase in vi.STAGING_PHASES:
        return await repo.staged_rows(org, namespace, model=model)
    return indexed


async def _graph(
    org: str,
    namespace: str,
    docs: _Documents,
    state: methods.MethodState,
    reads: _AdminReads | None,
) -> dict[str, Any]:
    """The fields of the documents whole-namespace scope configured `hnsw`: what its
    build holds, and whether a search that sets only its query reads the graph; for a
    graph that waits for its copy's clusters, their build's phase, progress, recall and
    limit (`_clusters_build`). The query width is the serving embedder's: a graph
    declared for another width is read by no search. The graph's own width is the one
    the table declares. A platform admin's (`reads` given) also holds the part figures
    of the graph's table."""
    index = docs.index
    disabled = budget.switched_off()
    model = str(index.detail.get("model") or docs.model)
    parts = await repo.parts(
        org, namespace, model=model, table=docs.placed or DOCUMENT_INDEX.index_table
    )
    # A scope that follows the class default with no build asked for: the method says
    # why (`methods.method_from`). A graph the build rows describe is none a search
    # reads, so its build's phase, times and recall are not reported.
    unasked = state.reason in methods.UNASKED
    # A graph past the scan threshold that waits for its copy's clusters: its clusters
    # build's phase, progress, recall and limit are reported in place of the graph's.
    waits = state.reason == methods.COPY_NOT_CLUSTERED and not disabled
    if unasked and not disabled:
        reason: str = state.reason or ""
    elif waits:
        reason = rules.REASON_COPY_NOT_CLUSTERED
    else:
        reason = await _not_serving(org, namespace, docs, state, disabled=disabled)
    serving = methods.class_scan("documents") if reason else vi.HNSW
    if not reason:
        # A rebuild whose searches still read the graph it is to replace says why it
        # has not replaced it: held for the budget, with the setting that holds it, or
        # failed.
        reason = rules.rebuild_reason(index)
    phase: methods.MethodPhase = state.phase
    if reason == rules.REASON_WARMING and index.build == vi.READY:
        # A ready graph some replica has not loaded: searches read it once every one has.
        # The graph a rebuild keeps serving keeps the rebuild's phase and progress.
        phase = "warming"
    built = {} if unasked else index.detail
    ready = not (disabled or unasked) and rules.graph_ready(
        index, model=docs.model, width=docs.width
    )
    memory_bytes, counted_by = _loaded(index, parts["part_rows"], docs)
    # A row the release before this one wrote as failed for the index cache names none.
    limit = str(index.detail.get(vi.LIMIT) or "") if reason in (vi.QUEUED, vi.HELD) else ""
    progress = None
    if phase == "building" and reason not in _NOT_BUILDING:
        copied = await _copied(org, namespace, index, model=model, indexed=parts["n"])
        progress = rules.progress(copied, docs.rows)
    # A graph a search may read: ready, or one a build keeps serving.
    readable = ready or (index.serving_graph() is not None and not (disabled or unasked))
    return {
        "serving": serving,
        "phase": phase,
        "reason": reason,
        "detail_facts": {
            "limit": limit,
            "recall": built.get("checked_recall"),
            "half_limit": reason == vi.HELD and await _held_at_half_limit(limit),
        },
        "progress": progress,
        "recall": _recall(built.get("checked_recall")),
        "indexed_rows": parts["n"],
        "dead_share": int(index.detail.get("dead") or 0) / parts["n"] if parts["n"] else 0.0,
        "parts": parts["parts"],
        "partitions": parts["partitions"],
        "memory_bytes": memory_bytes,
        "memory_counted_by": counted_by,
        "storage_bytes": parts["disk_bytes"],
        "budget_limit": limit,
        "built_at": _stamp_time(built.get(vi.READY_AT)),
        "verified_at": (
            as_aware_utc(index.build_written_at) if ready and index.build_written_at else None
        ),
        "replicas": await _replicas(index) if readable else [],
        "table": docs.placed.removeprefix("loom.") if docs.placed else None,
        "part_budget": (
            await _part_budget(reads, docs.placed, await reads.chosen(docs))
            if reads is not None and _platform()
            else None
        ),
        **(await _clusters_build(org, namespace) if waits else {}),
    }


async def _clusters_build(org: str, namespace: str) -> dict[str, Any]:
    """The phase, progress, recall and budget limit of the clusters build a graph waits
    for (`methods.clustered_enough`), from its `clusters` row read now, as a graph build's
    are reported: queued, with the setting that holds it; clustering, with the share of
    the copy's rows its rewrite moved into their clusters; verifying; or failed, with the
    recall its check found."""
    rows = await index_state.read_slots(
        DOCUMENT_INDEX, [methods.CLUSTERS_SLOT], org=org, namespace=namespace
    )
    row = rows[0] if rows else {}
    detail = row.get("detail") or {}
    phase = methods.clusters_phase(str(row.get("value") or ""))
    limit = str(detail.get(vi.LIMIT) or "") if phase == "queued" else ""
    progress = None
    if phase == "clustering":
        progress = rules.progress(int(detail.get("rewritten") or 0), int(detail.get("rows") or 0))
    return {
        "phase": phase,
        "progress": progress,
        "recall": _recall(detail.get("recall")),
        "budget_limit": limit,
        "detail_facts": {"limit": limit, "recall": detail.get("recall")},
    }


def _served(
    rows: Mapping[str, Mapping[str, Any]],
) -> tuple[int, Mapping[str, Any], Mapping[str, Any]]:
    """Of a documents namespace's rows by slot: the generation its `generation` row
    serves (0 with none), that row's detail and its `maintenance` row's, both empty with
    no generation."""
    row = rows.get(methods.GENERATION_SLOT) or {}
    generation = methods.generation_of(str(row.get("value") or ""))
    if not generation:
        return 0, {}, {}
    return generation, row["detail"], (rows.get(methods.MAINTENANCE_SLOT) or {}).get("detail") or {}


def _probed(served: Mapping[str, Any], counted: Mapping[str, Any]) -> tuple[int, int]:
    """What a clustered read of a serving generation probes, by its `generation` row's
    detail (`served`) and its `maintenance` row's (`counted`): the clusters, the setting
    or more where the build's recall check raised them, and the rows of no cluster, which
    every read probes too, under one key on two rows: the `generation` row's count from
    its build, or the `maintenance` row's once it counted since that training."""
    fresh = served.get(FRESH_ROWS)
    if FRESH_ROWS in counted and (vi.stamp_ms(counted.get(COUNTED_AT)) or 0) >= (
        vi.stamp_ms(served.get("trained_at")) or 0
    ):
        fresh = counted[FRESH_ROWS]
    return max(settings.vector_ivf_probes, int(served.get("probes") or 0)), int(fresh or 0)


async def _clusters(org: str, namespace: str, docs: _Documents) -> dict[str, Any]:
    """The fields of the documents whole-namespace scope configured or serving `ivf`:
    its serving generation, as its `generation` row records it, its build's reason (why
    the copy is read as one cluster, why the build failed or what it waits for), progress
    and recall, its upkeep, as its `maintenance` and `recentre` rows record it, and its
    band of the coded copy. A build row of another method's build is no state of it. A
    build that clusters reports the share of the copy's rows its rewrite moved into their
    clusters, as a graph's wait for its copy's clusters reports theirs
    (`_clusters_build`)."""
    rows = {
        str(r["slot"]): r
        for r in await index_state.read_slots(
            DOCUMENT_INDEX,
            [
                methods.GENERATION_SLOT,
                methods.MAINTENANCE_SLOT,
                methods.RECENTRE_SLOT,
                methods.TABLE_SLOT,
            ],
            org=org,
            namespace=namespace,
        )
    }
    generation, served, counted = _served(rows)
    probes, fresh = _probed(served, counted)
    upkeep = rows.get(methods.MAINTENANCE_SLOT) or {}
    oldest = (
        (await vector_centroids.generation_span(org, namespace, "documents", ""))[0]
        if generation
        else 0
    )
    index = docs.index
    built = index.detail if index.detail.get("method") == vi.IVF else {}
    build = index.build if built else ""
    reason, checked, facts = _ivf_build(build, built, served, read=rules.ivf_read(generation))
    clusters = int(served["clusters"]) if served.get("clusters") else None
    band = (rows.get(methods.TABLE_SLOT) or {}).get("detail") or {}
    progress = None
    if build == vi.CLUSTERING:
        progress = rules.progress(int(built.get("rewritten") or 0), int(built.get("rows") or 0))
    out: dict[str, Any] = {
        "detail_facts": facts,
        "progress": progress,
        "recall": _recall(checked.get("recall")),
        "clusters": clusters,
        "generation": generation,
        "fresh_rows": fresh,
        "recentre_due": bool(upkeep.get("value"))
        or int(counted.get(OVERSIZED) or 0) > 0
        or bool(generation and (rows.get(methods.RECENTRE_SLOT) or {}).get("value"))
        or 0 < oldest < generation,
        "partitions": ivf.BAND_PARTITIONS if int(band.get("band") or 0) else None,
        "memory_bytes": (clusters or 0) * docs.dims * reference.CENTROID_BYTES_PER_DIMENSION,
        "ivf": VectorIvfStatus(
            clusters_capped_by=str(served.get(methods.CLUSTERS_CAPPED_BY) or ""),
            probes=probes,
            codes_multiplier=max(
                settings.vector_ivf_codes_multiplier, int(served.get("codes_multiplier") or 0)
            ),
            checked_recall_strict=_recall(checked.get("recall_strict")),
            band=int(band.get("band") or 0),
            band_held_by=str(band.get("band_held_by") or ""),
        ),
    }
    if reason:
        out["reason"] = reason
    return out


# The `build` and `generation` rows' details of each memory copy build a class's status
# read, by its build scope (`methods.build_scope`), then by slot.
_CopyBuilds = dict[str, dict[str, dict[str, Any]]]


async def _memory_clusters(
    org: str, namespace: str, scope: str, state: methods.MethodState, builds: _CopyBuilds
) -> dict[str, Any]:
    """The clusters a memory scope's `ivf` serves and its build's progress while it
    clusters, from the rows of the copy build that fills the scope's copy
    (`methods.build_scope`), as the documents scope reports them (`_clusters`): the
    clusters its `generation` row records of the serving generation, none for a copy read
    as one cluster, and the share of the copy's rows its rewrite moved into their
    clusters, from the `rewritten` and `rows` its `build` row records. `private` and
    `shared` read the namespace's one build, which fills both scopes' copy, and `chunks`
    the chunk copy's own (`build/memory/chunks`), whose rows record the same fields. Each
    build's rows are read once into `builds`."""
    unit = methods.build_scope("memory", scope, vi.IVF)
    build = methods.slot("build", "memory", unit)
    generation = methods.slot("generation", "memory", unit)
    if (rows := builds.get(unit)) is None:
        read = await index_state.read_slots(
            scope_spec("memory", scope), [build, generation], org=org, namespace=namespace
        )
        rows = builds[unit] = {str(r["slot"]): r["detail"] for r in read}
    built = rows.get(build) or {}
    progress = None
    if state.phase == "clustering" and built.get("method") == vi.IVF:
        progress = rules.progress(int(built.get("rewritten") or 0), int(built.get("rows") or 0))
    clusters = int((rows.get(generation) or {}).get("clusters") or 0) if state.generation else 0
    return {"progress": progress, "clusters": clusters or None}


def _ivf_build(
    build: str, built: Mapping[str, Any], served: Mapping[str, Any], *, read: str
) -> tuple[str, Mapping[str, Any], dict[str, Any]]:
    """What an `ivf` scope's build row (`build`, and `built`, its detail when it names
    `ivf`, else {}) and the record of its serving generation (`served`) say: the build's
    reason of `_IVF_REASONS` ('' for none), why the copy is read as one cluster, why the
    build failed or what it waits for; the record whose recall the scope reports, the
    serving generation's, or that of a check under way or failed (a ready build's is
    the generation's it served, which a user erasure may have deleted); and the
    reason's detail facts, with `read`, what searches read, for a failed build."""
    reason = str(built.get("reason") or "") if build in (vi.READY, vi.FAILED) else ""
    waiting = int(built.get(vector_ivf_build.WAITING) or 0)
    if budget.clusters_in_flight(build) and waiting:
        reason = rules.REASON_DELETES_PENDING
    facts = {
        "recall": built.get("recall"),
        "floor": vi.RECALL_FLOOR_METHOD,
        "read": read if build == vi.FAILED else "",
        "deletes": f"{waiting:,}",
    }
    checked = served or (built if build != vi.READY else {})
    return (reason if reason in _IVF_REASONS else ""), checked, facts


async def _document_set_rows(org: str, namespace: str) -> tuple[int, dict[int, int]]:
    """The live chunks of the namespace's derived shadow at the serving model, which a
    scan of it ranks (`_shadow_rows`), and its copy rows of each label set, set 0 among
    them: read together, neither outliving the other's failure."""
    rows, set_rows = await gather_or_cancel(
        _shadow_rows(org, namespace, "documents"),
        copy_repo.set_rows(org, shadow_of(namespace), model=get_embedder().model_name),
    )
    return cast(int, rows), cast(dict[int, int], set_rows)


async def _memory_set_rows(org: str, namespace: str) -> tuple[int, dict[int, int]]:
    """The rows memory's build copies of each label set of the namespace's derived
    shadow at the serving model, a value row and a key row of each live memory
    (`memory_shadow_clusters.source_set_rows`), and all of them: the copy holds none of
    the shadow's memories before the set, so these are the shadow's rows too."""
    model = get_embedder().model_name
    set_rows = await memory_shadow_clusters.source_set_rows(org, namespace, model=model)
    return sum(set_rows.values()), set_rows


@dataclass(frozen=True)
class _DerivedIvf:
    """A class's derived scope's `ivf`: its `build`, `generation` and `recentre` rows
    under its target, None for a class whose deletes leave no clusters to re-centre; and
    what a dry run plans it by (`set_rows`): the shadow's rows, then those of each label
    set, set 0 among them, as its build plans them, since a set clusters on its own rows
    alone."""

    build: str
    generation: str
    recentre: str | None
    set_rows: Callable[[str, str], Awaitable[tuple[int, dict[int, int]]]]


_DERIVED_IVF: Final[Mapping[VectorClass, _DerivedIvf]] = {
    "documents": _DerivedIvf(
        methods.SHADOW_BUILD_SLOT,
        methods.SHADOW_GENERATION_SLOT,
        methods.SHADOW_RECENTRE_SLOT,
        _document_set_rows,
    ),
    "memory": _DerivedIvf(
        methods.MEMORY_SHADOW_BUILD_SLOT,
        methods.MEMORY_SHADOW_GENERATION_SLOT,
        None,
        _memory_set_rows,
    ),
}


async def _derived_ivf_fields(org: str, namespace: str, cls: VectorClass) -> dict[str, Any]:
    """The fields of the documents or memory scope `derived` configured or serving
    `ivf`, from its target's rows of the scope (`shadow_clusters`,
    `memory_shadow_clusters`): the generation its `generation` row names, with the
    clusters, probes and recall its check settled on and its label sets' fresh tiers as
    last counted (`shadow_domain.fresh_rows`), whether a delete outside the lease left
    documents clusters to re-centre, and its build's reason (why it failed or what it
    waits for), recall and progress while it clusters: the share of the rows of the
    label sets it clusters that its rewrite moved, over the rows its build row records
    (`shadow_domain.clustered_rows`), since no row of set 0 or of a set read whole moves.
    A build row of another method's build is no state of it."""
    derived = _DERIVED_IVF[cls]
    rows = {
        str(r["slot"]): r
        for r in await index_state.read_slots(
            state_spec(cls),
            [s for s in (derived.build, derived.generation, derived.recentre) if s is not None],
            org=org,
            namespace=namespace,
        )
    }
    row = rows.get(derived.generation) or {}
    generation = methods.generation_of(str(row.get("value") or ""))
    served = row["detail"] if generation else {}
    held = rows.get(derived.build) or {}
    built = held["detail"] if held and held["detail"].get("method") == vi.IVF else {}
    build = str(held["value"]) if built else ""
    reason, checked, facts = _ivf_build(
        build, built, served, read=rules.ivf_read(generation, label_sets=True)
    )
    progress = None
    if build == vi.CLUSTERING:
        progress = rules.progress(int(built.get("rewritten") or 0), int(built.get("rows") or 0))
    out: dict[str, Any] = {
        "detail_facts": facts,
        "progress": progress,
        "recall": _recall(checked.get("recall")),
        "clusters": int(served["clusters"]) if served.get("clusters") else None,
        "generation": generation,
        "fresh_rows": (
            sum(shadow_domain.fresh_rows(served, built, generation).values()) if generation else 0
        ),
        "recentre_due": bool(
            generation and derived.recentre and (rows.get(derived.recentre) or {}).get("value")
        ),
        "ivf": VectorIvfStatus(
            probes=max(settings.vector_ivf_probes, int(served.get("probes") or 0))
        ),
    }
    if reason:
        out["reason"] = reason
    return out


async def _copy(org: str, namespace: str, *, model: str, rows: int) -> VectorCopyStatus | None:
    """The namespace's coded copy: `ready`, since it is complete (`vector_copy`,
    `vector_copy_state`), with the namespace's live chunk rows of the serving `model`
    (`rows`), and when its `copy/documents` row says it began and became ready. None for a
    derived shadow, whose copy may lack rows until its fill (`shadow_copy`), and for a
    namespace with no live chunk."""
    if not rows or not vector_copy.complete(namespace):
        return None
    held = await index_state.read_slots(
        DOCUMENT_INDEX, [methods.COPY_SLOT], org=org, namespace=namespace
    )
    detail = held[0]["detail"] if held and held[0]["detail"].get("model") == model else {}
    return VectorCopyStatus(
        state="ready",
        copied=rows,
        total=rows,
        progress=100,
        started_at=_stamp_time(detail.get(vi.STARTED_AT)),
        ready_at=_stamp_time(detail.get(vi.READY_AT)),
    )


async def _scope(
    org: str,
    namespace: str,
    cls: VectorClass,
    scope: str,
    *,
    docs: _Documents | None,
    refused: dict[str, str],
    reads: _AdminReads | None,
    threshold: ScopeThreshold | None,
    builds: _CopyBuilds,
) -> ScopeStatus:
    """One scope's status, with what the threshold watch found of it (`threshold`). The
    documents whole-namespace scope (`docs` given) also reads what its index holds, and
    for an admin (`reads`) the part figures; a documents or memory scope `derived`
    configured or serving `ivf`, its target's rows of the scope, read once
    (`_derived_ivf_fields`); any other memory scope whose `ivf` serves or clusters, its
    copy build's clusters and progress, from that build's rows `builds` holds once a
    scope of the class read them (`_memory_clusters`). With every index
    switched off, any scope on a graph or clusters is served by its scan
    (`methods.served_scan`), reason `disabled`, in the phase its rows hold."""
    state = await methods.method_for(org, namespace, cls, scope, spec=scope_spec(cls, scope))
    read_only = rules.READ_ONLY.get((cls, scope))
    # A read-only scope names why it follows others, unless what it serves has a reason
    # of its own: a graph not built yet, or a state that could not be read.
    reason: str = state.reason or ""
    if read_only and state.reason in (None, "method_not_served"):
        reason = read_only.reason
    fields: dict[str, Any] = {"reason": reason}
    facts: dict[str, Any] = {}
    if cls == "documents" and scope != DERIVED_SCOPE:  # a derived shadow takes no graph
        fields["fallback"] = state.fallback
    if docs is not None:
        fields["rows"] = docs.rows
        # A move to the configured method whose check has not passed: the method it moves
        # from serves meanwhile, and the target holds no state of its own yet.
        move = docs.index.move()
        checking = (
            move is not None and move.target == state.configured and docs.index.build != vi.READY
        )
        clustered = state.serving == vi.IVF or (state.configured == vi.IVF and not checking)
        if state.configured == vi.IVF and state.source == "default" and not checking:
            # `method_for` serves the class's scan, since no build reads the class
            # default: a generation or build an earlier `ivf` row left is none of its
            # own.
            fields["reason"] = rules.REASON_DEFAULT_NOT_BUILT
        elif clustered:
            fields.update(await _clusters(org, namespace, docs))
        if state.configured == vi.HNSW:
            fields.update(await _graph(org, namespace, docs, state, reads))
        if checking:
            fields.update(_move_check(docs.index))
            if docs.index.serving_graph() is not None and (table := _parts_table(docs)):
                # The graph the move keeps serving, in the table its slot names, and to a
                # platform admin that table's part figures, as for a graph configured.
                fields["table"] = table.removeprefix("loom.")
                if reads is not None and _platform():
                    fields["part_budget"] = await _part_budget(reads, table, None)
        facts = fields.pop("detail_facts", {})
    elif (
        scope == DERIVED_SCOPE
        and cls in _DERIVED_IVF
        and vi.IVF in {state.serving, state.configured}
    ):
        fields.update(await _derived_ivf_fields(org, namespace, cls))
        facts = fields.pop("detail_facts", {})
    elif cls == "memory" and (state.serving == vi.IVF or state.phase == "clustering"):
        fields.update(await _memory_clusters(org, namespace, scope, state, builds))
    if budget.switched_off() and (state.configured in _INDEXED or state.serving in _INDEXED):
        # With every index turned off no search reads a graph or clusters, and no build
        # begins, moves or clusters one (`build.disable`, `vector_index_read.plan`,
        # `memory_vector_leg`): the scope's scan serves, whatever its rows say, in the
        # phase they hold.
        fields.update(serving=methods.served_scan(cls, scope), reason=rules.REASON_DISABLED)
    serving = fields.pop("serving", state.serving)
    phase = fields.pop("phase", state.phase)
    reason = fields["reason"]
    detail = rules.detail(
        reason,
        scope=scope,
        serving=serving,
        configured=state.configured,
        limit=facts.get("limit", ""),
        half_limit=facts.get("half_limit", False),
        recall=_figure(facts.get("recall")),
        floor=facts.get("floor", vi.RECALL_FLOOR),
        rows=f"{thresholds.scan_rows(cls):,}",
        setting=thresholds.setting(cls),
        read=facts.get("read", ""),
        deletes=facts.get("deletes", ""),
    )
    return ScopeStatus(
        scope=scope,
        label=_branch_label(org, namespace) if cls == "code" and not scope else "",
        configured=state.configured,
        serving=serving,
        phase=phase,
        source=state.source,
        detail=detail,
        refused=refused,
        warnings=_kept(state, docs),
        threshold=threshold,
        **fields,
    )


def _branch_label(org: str, namespace: str) -> str:
    """`<repository>@<branch>` of the repository branch the namespace indexes, the name a
    caller addresses it by; '' for a namespace that indexes none, and while the
    repository registry is unread."""
    try:
        cfg = repo_for_namespace(org, namespace)
    except RegistryUnread:
        return ""
    return f"{cfg.repo}@{cfg.git_branch}" if cfg and cfg.git_branch else ""


def _kept(state: methods.MethodState, docs: _Documents | None) -> list[ScopeWarning]:
    """The `kept_by_upgrade` warning of the documents whole-namespace scope (`docs`
    given) that the upgrade kept on its scan although it holds the graph minimum's
    chunks and its class default is a graph or clusters; none otherwise. A set of the
    class default, or of any method, replaces the upgrade's row, and the warning leaves."""
    default = methods.class_default(state.cls)
    if docs is None or state.source != "upgrade" or default not in _INDEXED:
        return []
    if docs.rows < settings.knowledge_vector_index_min_chunks:
        return []
    text = rules.detail(rules.KEPT_BY_UPGRADE, configured=state.configured, default=default)
    return [ScopeWarning(code=rules.KEPT_BY_UPGRADE, text=text)]


def _move_check(index: vi.IndexState) -> dict[str, Any]:
    """The fields of a move to a scan or to clusters whose check has not passed
    (`vi.IndexState.move`): the recall its check measured, and once it failed, the
    reason, with the floor the recall missed."""
    recall = _recall(index.detail.get("recall"))
    out: dict[str, Any] = {} if recall is None else {"recall": recall}
    if index.build == vi.FAILED:
        out["reason"] = vi.RECALL_CHECK_FAILED
        out["detail_facts"] = {"recall": recall, "floor": vi.RECALL_FLOOR_METHOD}
    return out


def _exact_tables(cls: VectorClass, default: Method) -> list[str]:
    """The class's tables a `codes_first` default reads exactly: their vector column
    carries no Quantized codec. A class whose vectors are copied is read in its copy
    (`classes.scanned_columns`)."""
    if default != "codes_first":
        return []
    return sorted(
        {t for t, col in classes.scanned_columns(cls) if methods.scan_method(t, col) == "exact"}
    )


async def _class(
    org: str,
    namespace: str,
    cls: VectorClass,
    *,
    held: set[str],
    listed: bool,
    admin: bool,
    reads: _AdminReads | None,
    docs: _Documents | None,
    watched: Mapping[str, ScopeThreshold],
) -> ClassStatus:
    """One class's status: its default, and its scopes when `listed` or when it holds a
    scope's state row (`held`), in the order of `rules.listed_scopes`: memory's
    `private`, `shared` and `chunks`, and for every other class the namespace-wide scope
    first, then the held scopes in order. The documents class of a namespace with a live
    access mirror lists its scope `mirror` last, alone when the namespace holds neither
    (its mirrored sources' documents live in the mirror). `docs` is the documents class's
    reads, which `_status` made, and None for any other class. An admin's scopes
    (`reads`) also carry each method's refusal and what the threshold watch found of them
    (`watched`, by scope)."""
    default = methods.class_default(cls)
    embedder = get_embedder()
    out = ClassStatus(
        vector_class=cls,
        default=default,
        exact_tables=_exact_tables(cls, default),
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dim,
    )
    if docs is not None:
        indexed = docs.index.asks_graph()
        out.embedding_model = (
            str(docs.index.detail.get("model") or docs.model) if indexed else docs.model
        )
        out.embedding_dim = (
            int(docs.index.detail.get("width") or docs.dims) if indexed else docs.dims
        )
        out.vector_copy = await _copy(org, namespace, model=docs.model, rows=docs.live)
    if listed or held:
        scopes = rules.listed_scopes(cls, held)
        refused = await _refused(cls, scopes, reads, docs) if reads is not None else {}
        builds: _CopyBuilds = {}
        for scope in scopes:
            if scope == DERIVED_SCOPE:
                out.scopes.append(
                    await _derived_scope(
                        org,
                        namespace,
                        cls,
                        admin=admin,
                        refused=refused.get(scope, {}),
                        threshold=watched.get(scope),
                    )
                )
                continue
            whole = docs if not scope else None
            out.scopes.append(
                await _scope(
                    org,
                    namespace,
                    cls,
                    scope,
                    docs=whole,
                    refused=refused.get(scope, {}),
                    reads=reads,
                    threshold=watched.get(scope),
                    builds=builds,
                )
            )
    if cls == "documents" and (mirrored := await _mirror_scope(org, namespace, admin=admin)):
        out.scopes.append(mirrored)
    if not admin:
        out.scopes = _redacted(cls, out.scopes)
    return out


async def _mirror_scope(org: str, namespace: str, *, admin: bool) -> ScopeStatus | None:
    """The documents scope `mirror` of a namespace with a live access mirror: its
    mirrored sources, read by compressed scan with the per-row access check, the one
    method no set changes (`methods.method_from`). It names the scope, never the
    mirror. An admin's also holds the methods it refuses. Its live chunk rows are read for
    a platform admin alone, since they count copies whose access lists may leave a
    namespace admin out. None for a namespace with no mirror, and while its mirror cannot
    be read."""
    mirror = await _read("access mirror", mirrors.live_mirror(org, namespace))
    if not mirror:
        return None
    state = methods.method_from(None, mirror, "documents", rules.MIRROR_SCOPE)
    rows = None
    if admin and _platform():
        model = get_embedder().model_name
        rows = await _read("mirror rows", repo.live_chunks(org, mirror, model=model))
    return ScopeStatus(
        scope=rules.MIRROR_SCOPE,
        configured=state.configured,
        serving=state.serving,
        phase=state.phase,
        source=state.source,
        reason=rules.REASON_MIRROR_REMEDY,
        detail=rules.detail(rules.REASON_MIRROR_REMEDY),
        rows=rows,
        refused=dict.fromkeys(_INDEXED, rules.MIRROR_REMEDY) if admin else {},
    )


async def _derived_scope(
    org: str,
    namespace: str,
    cls: VectorClass,
    *,
    admin: bool,
    refused: dict[str, str],
    threshold: ScopeThreshold | None,
) -> ScopeStatus:
    """The scope `derived` of the class: the namespace's derived shadow, whose method
    row is the namespace's under that scope (`methods.state_address`). The documents or
    memory scope configured or serving `ivf` also holds its clusters and its build's
    reason (`_derived_ivf_fields`). An
    admin's also holds the shadow's vectors of the class (`_shadow_rows`, null while
    unread), the methods the set refuses (`refused`, `_refused`'s), and what the
    threshold watch found of it (`threshold`), which the watch reports under the scope
    `derived` of the target."""
    status = await _scope(
        org,
        namespace,
        cls,
        DERIVED_SCOPE,
        docs=None,
        refused=refused,
        reads=None,
        threshold=threshold,
        builds={},  # a derived shadow has no copy
    )
    if admin:
        status.rows = await _read("derived shadow rows", _shadow_rows(org, namespace, cls))
    return status


async def _shadow_rows(org: str, namespace: str, cls: VectorClass) -> int:
    """The vectors of the class the namespace's derived shadow holds at the serving
    model, which a scan of it ranks: its live chunks; for memory, a value vector of each
    live memory, a key vector beside it of the same width and its chunks, each scope's
    and the chunks' counted at once, none outliving another's failure; its conversation
    turns. Memory's is the sum of the shadow's three scopes, which its searches rank;
    the threshold watch judges the shadow by the rows of the largest of them alone
    (`threshold.scope_vectors`)."""
    shadow = shadow_of(namespace)
    if cls == "documents":
        return await repo.live_chunks(org, shadow, model=get_embedder().model_name)
    if cls == "memory":
        counts = await gather_or_cancel(
            *(
                memory_vector_index_build.graph_rows(org, shadow, scope, chunks=False)
                for scope in MEMORY_SCOPES
            ),
            memory_vector_index_build.chunk_graph_rows(org, shadow),
        )
        return sum(counts)
    return await class_index_build.graph_rows(cls, org, shadow)


async def _refused(
    cls: VectorClass, scopes: Sequence[str], reads: _AdminReads, docs: _Documents | None
) -> dict[str, dict[str, str]]:
    """Each settable scope's refusals, by method, as the set answers them: a method this
    release does not serve for the class (`methods.SERVED`), a graph of an agent's scope
    (`rules.agent_graph`), and a graph or clusters the deployment refuses now
    (`rules.refusal`), the documents graph also for the part budget of the table its
    reads `docs` place it in, then at budget 0 any graph or clusters a set queues
    (`_budget_refusal`): a set of `ivf` on a scope whose namespace's one `ivf` build
    another scope asks for queues none (`methods.Switch.namespace_copy`). A scope no set
    writes (`rules.READ_ONLY`) holds none: the set refuses it whatever the method. The
    derived shadow's scope refuses a graph ahead of every other refusal
    (`rules.DERIVED_REFUSALS`)."""
    settable = [s for s in scopes if (cls, s) not in rules.READ_ONLY]
    served = methods.SERVED[cls]
    unserved: dict[str, str] = {
        m: rules.unavailable(cls, m) for m in methods.METHODS if m not in served
    }
    indexed = [m for m in _INDEXED if m in served]
    facts = await reads.facts(docs)
    # Budget 0 refuses every graph and router a set queues, of any size.
    off = rules.SWITCHED_OFF if reads.weight is not None and reads.weight.limit == 0 else ""
    filled = (
        await methods.copy_filled_scopes(reads.org, reads.namespace, cls, spec=state_spec(cls))
        if off and vi.IVF in indexed
        else frozenset()
    )

    def of(scope: str) -> dict[str, str]:
        out = dict(unserved)
        for m in indexed:
            switched_off = "" if m == vi.IVF and scope in filled else off
            if text := rules.agent_graph(scope, m) or rules.refusal(facts, m) or switched_off:
                out[m] = text
        return out

    refused = {scope: of(scope) for scope in settable}
    if DERIVED_SCOPE in scopes:
        derived = {m: text for m, (_, text) in rules.DERIVED_REFUSALS.items()}
        refused[DERIVED_SCOPE] = refused.get(DERIVED_SCOPE, {}) | derived
    return refused


def _redacted(cls: VectorClass, scopes: list[ScopeStatus]) -> list[ScopeStatus]:
    """The scopes as a viewer reads them (`rules.redact`): the sizes of the documents
    whole-namespace scope alone, and each agent scope as `agent#<n>`. The agent scopes
    fill their places in the list in the order of their labels, so the list orders no
    agent ids either."""
    key = hmac.new(settings.jwt_secret.encode(), _AGENT_KEY_LABEL, hashlib.sha256).digest()
    labels = rules.agent_labels((s.scope for s in scopes), key=key)
    by_scope = {s.scope: s for s in scopes}
    agents = iter(labels)
    out = []
    for place in scopes:
        s = by_scope[next(agents)] if place.scope in labels else place
        whole = cls == "documents" and not s.scope
        kept = rules.redact(s.model_dump(), whole_documents=whole, defaults=_SCOPE_DEFAULTS)
        kept["scope"] = labels.get(s.scope, s.scope)
        out.append(ScopeStatus.model_validate(kept))
    return out


# The (class, scope) an index keeps its own `build` and purge rows under in another
# index's state (`IndexSpec.own_slots`): no setting names it, since the index follows that
# state's `method` row, so the status lists it as no scope.
_OWN_SLOTS: Final = frozenset(
    tuple(spec.own_slots.split("/", 1)) for spec in INDEX_SPECS if spec.own_slots
)


async def _scopes(
    org: str, namespace: str, classes: Sequence[VectorClass]
) -> dict[VectorClass, set[str]]:
    """The scopes of each class that hold a state row: one walk of the namespace's
    slots for each state table the classes' slots are in, without the slots of an index
    that follows a class's method (`_OWN_SLOTS`)."""
    held: dict[VectorClass, set[str]] = {}
    for spec in dict.fromkeys(state_spec(cls) for cls in classes):
        of = [cls for cls in classes if state_spec(cls) == spec]
        held.update(await methods.scopes_of(org, namespace, of, spec=spec))
    return {cls: {s for s in scopes if (cls, s) not in _OWN_SLOTS} for cls, scopes in held.items()}


@dataclass
class _AdminReads:
    """What an admin's status reads beyond a viewer's: the memory budget, None when
    unread, and the deployment states that refuse a method and the org's parts and the
    part budget of a graph table, each read once when first asked for: an answer with no
    scope, and a change that asks for no graph or clusters, read none."""

    org: str
    namespace: str
    weight: budget.Weight | None
    _states: rules.Facts | None = None
    _chosen: placement.Placement | None = None
    _chose: bool = False
    _org_parts: dict[str, int | None] = field(default_factory=dict)
    _budgets: dict[str, int | None] = field(default_factory=dict)

    async def part_budget(self, table: str) -> int | None:
        """The part budget of the documents graph table `table` (`budget.part_budget`),
        read once; None when unread."""
        if table not in self._budgets:
            reading = budget.table_budget(DOCUMENT_INDEX, table)
            self._budgets[table] = await _read("vector index part budget", reading)
        return self._budgets[table]

    async def parts_share(self, table: str) -> float | None:
        """The share of the org's part allowance in the documents graph table `table`
        its partitions' parts take (`rules.parts_share`); None when unread."""
        if table not in self._org_parts:
            reading = budget.org_parts(DOCUMENT_INDEX, table, self.org)
            self._org_parts[table] = await _read("vector index parts", reading)
        mine = self._org_parts[table]
        limit = await self.part_budget(table)
        if mine is None or limit is None:
            return None
        return rules.parts_share(limit, settings.vector_index_parts_per_org_max, mine)

    async def chosen(self, docs: _Documents) -> placement.Placement | None:
        """Where a set of a graph keeps the namespace's index (`rules.kept_table`), or else
        where a new placement of it would go now (`_choose`), read once; None when
        unread."""
        if not self._chose:
            kept = rules.kept_table(docs.index)
            self._chosen = placement.Placement(kept) if kept else await _choose(self.org)
            self._chose = True
        return self._chosen

    async def facts(self, docs: _Documents | None) -> rules.Facts:
        """The deployment states, and for the documents class, whose reads `docs` holds,
        where its index is or would be placed (`_placed_facts`). No other class places
        its index, so none is refused for the part budget."""
        if self._states is None:
            budget_read = self.weight is not None
            self._states = await _facts(self.org, self.namespace, budget_read=budget_read)
        if docs is None:
            return self._states
        return _placed_facts(self._states, await self.chosen(docs))


async def _admin_reads(
    org: str, namespace: str, cls: VectorClass, scope: str = "", rebuilt: tuple[str, ...] = ()
) -> _AdminReads:
    """The budget a change of `scope` of `cls` is weighed against, with the graphs it
    builds again too (`rebuilt`). The budget's limit and the org's graphs, all the
    status reads of it, are the same for every class."""
    return _AdminReads(org, namespace, await _weigh(org, namespace, cls, scope, rebuilt))


async def _status(
    org: str,
    namespace: str,
    *,
    admin: bool,
    asked: VectorClass | None = None,
    only: VectorClass | None = None,
    docs: _Documents | None = None,
    reads: _AdminReads | None = None,
    watched: _Watched | None = None,
) -> dict[str, Any]:
    """The status of every class, each listing its scopes where the namespace holds its
    vectors or a state row of it, and `asked` whatever it holds; or of `only`, which
    lists its scopes whatever the namespace holds. While what the namespace holds
    cannot be read, every class lists its scopes. `docs` is the documents class's
    reads, when the caller made them after its last write, and `reads` and `watched`
    an admin's reads the caller made, which no write changes. An admin's also carries
    the org's use of the memory budget and each scope's refusals, from one read of the
    budget, its use of the part allowance in the graph table the namespace's index is
    in, and what the threshold watch found of each scope listed, from one read of each
    state table (`_thresholds`). A class the namespace's derived shadow holds rows of
    lists the scope `derived`; while those cannot be read, only where the scope holds
    its `method` row."""
    classes = (only,) if only else VECTOR_CLASSES
    present = shadowed = None
    if only is None:
        found = await _read("vector classes", methods.classes_present(org, namespace))
        if found is not None:
            present, shadowed = found.own, found.shadowed
    elif only in SHADOWED_CLASSES:
        shadowed = await _read(
            "derived shadow classes", methods.shadow_classes(org, namespace, only)
        )
    held = await _scopes(org, namespace, classes)
    for cls in (shadowed or frozenset()) & held.keys():
        held[cls].add(DERIVED_SCOPE)
    listed = {cls: cls == asked or present is None or cls in present for cls in classes}
    if not admin:
        reads, watched = None, {}
    else:
        if reads is None:
            reads = await _admin_reads(org, namespace, "documents")
        if watched is None:
            shown = [cls for cls in classes if listed[cls] or held[cls]]
            watched = await _thresholds(org, namespace, shown)
    if docs is None and "documents" in classes:
        docs = await _documents(org, namespace)
    out = [
        await _class(
            org,
            namespace,
            cls,
            held=held[cls],
            listed=listed[cls],
            admin=admin,
            reads=reads,
            docs=docs if cls == "documents" else None,
            watched=watched.get(cls, {}),
        )
        for cls in classes
    ]
    org_budget = None
    if reads is not None and (weight := reads.weight) is not None:
        share = settings.vector_index_memory_org_share_max
        table = _parts_table(docs) if docs is not None else None
        org_budget = OrgBudget(
            memory_share=rules.memory_share(weight.limit, share, weight.org),
            # Of the graph table the namespace's index is in: the one class table its
            # scopes use under the part allowance.
            parts_share=await reads.parts_share(table) if table else None,
        )
    return {"classes": out, "can_change_defaults": _platform(), "org_budget": org_budget}


async def handle_vector_search_status(input: VectorSearchStatusInput) -> VectorSearchStatusOutput:
    admin = await _admin(input.org, input.namespace)
    status = await _status(input.org, input.namespace, admin=admin, only=input.vector_class)
    return VectorSearchStatusOutput(**status)


# --- The set ---


async def _dry_run_rows(
    org: str, namespace: str, change: methods.Switch, method: Method, docs: _Documents | None
) -> int:
    """Count rows for the effective method, which can be a scan after clearing an override."""
    cls = change.cls
    if change.scope == DERIVED_SCOPE:
        return await _shadow_rows(org, namespace, cls)
    if method == vi.HNSW and cls == "memory":
        return await memory_vector_index_build.graph_rows(
            org, namespace, change.scope, chunks=bool(_rebuilt(change))
        )
    if method == vi.IVF and cls == "memory":
        return await memory_vector_index_build.copy_rows(org, namespace)
    if method == vi.HNSW and cls in CLASS_INDEXES:
        return await class_index_build.graph_rows(cls, org, namespace)
    return docs.rows if docs is not None else 0


async def _dry_run(
    org: str,
    namespace: str,
    change: methods.Switch,
    reads: _AdminReads,
    docs: _Documents | None,
    watched: Mapping[str, ScopeThreshold],
    *,
    sets_method: bool,
) -> reference.DryRun:
    """What `change` costs, a graph's with what the threshold watch found of the class's
    scopes (`watched`, by scope). The documents class (`docs`, its rows) also reads, for a
    graph, its rows written in the last 7 days, its own graph's parts when the graph is
    built again in their place, and the TTL merge grace of the graph table the set keeps
    it in or would place it in (`rules.kept_table`, `_budget_table`) when its rows expire; the
    parts of a table the placement counted are not read again. A memory graph is priced
    by the rows the scope's build copies, a value row of each head of the scope and a key
    row of each key vector of the build's width, and the chunk graph's rows when the set
    builds it again too (`_rebuilt`, `vector_index_build.graph_rows`), memory's clusters
    by the rows of both scopes, which the namespace's one coded copy takes
    (`vector_index_build.copy_rows`), and a graph of another class by the live rows of
    the build's width of its base tables, every agent's of a conversation
    (`class_index_build.graph_rows`); a scan reads none, as it costs nothing more, but
    for a derived shadow's, which states the scan of the shadow's own vectors alone: a
    conversation search reads the shadow's turns in its target's statement, so a set of
    `exact` on conversations' `derived` also takes every search that reads the shadow to
    full precision over the target's turns (`class_index.nearest`), which it does not
    price. A derived shadow's clusters are planned over its rows of each label set, as
    its build plans them (`_DerivedIvf.set_rows`). Each graph is priced at the
    quantization its class's graph table declares. The table whose parts it counts gives
    the part budget too (`budget.part_budget`). A cleared override whose class default
    is a graph or clusters costs the class's scan, which reads the scope
    (`reference.unbuilt_default`), but where it leaves the documents default's graph
    asked for, or the namespace's graph that fills the scope's partition
    (`methods.Switch.unbuilt_default`): no build reads the word `default` as clusters,
    or as a graph but those, and a namespace that follows that default with none asked
    for gets its graph from the build's discovery, past the graph minimum. A set of the
    fallback alone (`sets_method` false) meets none of a method's refusals, so a count
    of the parts of the table it counts, the graph's or the copy's, that it cannot read
    leaves the table's other parts out, and a part budget it cannot read is
    vector_index_part_budget."""
    cls, method = change.cls, change.method
    unbuilt = change.unbuilt_default or (change.value == vi.DEFAULT and method == vi.IVF)
    if unbuilt:
        method = methods.class_scan(cls)
    if docs is not None:
        dims, quantization = docs.dims, docs.quantization
    else:
        dims = get_embedder().dim
        _, declared = await index_state.declared_index(state_spec(cls))
        quantization = declared or vector_index_ddl.quantization(dims, cls)
    set_rows: dict[int, int] | None = None
    if change.scope == DERIVED_SCOPE and method == vi.IVF:
        rows, set_rows = await _DERIVED_IVF[cls].set_rows(org, namespace)
    else:
        rows = await _dry_run_rows(org, namespace, change, method, docs)
    written = own_parts = table_parts = grace_s = 0
    part_table = ""
    counted: int | None = None
    if method == vi.HNSW and (graph := _graph_table(cls)):
        if docs is not None:
            chosen = await reads.chosen(docs)
            graph = _budget_table(rules.kept_table(docs.index), chosen) or graph
            counted = None if chosen is None else chosen.parts.get(graph)
            written = await repo.written_7d(org, namespace, model=docs.model)
            if change.current.configured == vi.HNSW:
                own = await repo.parts(org, namespace, model=docs.model, table=graph)
                own_parts = int(own["parts"])
            if docs.days:
                grace_s = await read_ttl_grace_s(graph)
        part_table = graph.removeprefix("loom.")
    elif method == vi.IVF and (copy := CLASS_TABLES[cls][0].copy):
        part_table = copy.removeprefix("loom.")
    part_budget = settings.vector_index_part_budget
    if part_table:
        if counted is None:
            reading = budget.parts_used(part_table)
            counted = await _fact("vector index parts", reading, strict=sets_method)
        table_parts = own_parts if counted is None else counted
        reading = budget.part_budget(part_table)
        limit = await _fact("vector index part budget", reading, strict=sets_method)
        part_budget = part_budget if limit is None else limit
    memory = cls == "memory"
    scope = reference.Scope(
        cls=cls,
        scope=change.scope,
        rows=rows,
        written_7d=written,
        dim=dims,
        quantization=quantization,
        connections=vector_index_ddl.MAX_CONNECTIONS,
        own_parts=own_parts,
        table_parts=table_parts,
        dead_rows_share=memory_index.DEAD_ROWS_SHARE if memory else document_index.DEAD_ROWS_SHARE,
        dead_rows_seconds=None if memory else document_index.DEAD_ROWS_SECONDS,
        expiry_days=docs.days if docs is not None else 0,
        ttl_grace_s=grace_s,
        set_rows=set_rows,
    )
    held = None
    if (weight := reads.weight) is not None:
        share = settings.vector_index_memory_org_share_max
        held = reference.Budget(weight.limit, share, weight.deployment, weight.org, weight.own)
    dry = reference.dry_run(
        method,
        scope,
        budget=held,
        platform_admin=_platform(),
        part_budget=part_budget,
        min_chunks=settings.knowledge_vector_index_min_chunks,
        scan_rows=thresholds.scan_rows(cls),
        scan_setting=thresholds.setting(cls),
        target_cluster_rows=settings.vector_ivf_target_cluster_rows,
    )
    if unbuilt:
        return reference.unbuilt_default(dry, change.method)
    return _rarely_served(dry, method, watched.get(change.scope))


def _rarely_served(
    dry: reference.DryRun, method: Method, found: ScopeThreshold | None
) -> reference.DryRun:
    """`dry`, a graph's with the warning `rarely_served` where what the threshold watch
    last found of the scope (`found`) says most of its searches were filtered."""
    if method != vi.HNSW or found is None:
        return dry
    cut = settings.vector_method_not_helping_share
    return reference.rarely_served(dry, found.filtered_share, cut)


def _budget_refusal(
    change: methods.Switch, dry: reference.DryRun, weight: budget.Weight | None
) -> ValidationError | None:
    """The 422 of a change that asks for a graph or router past the memory budget or
    the org's share of it; None for any other change, and for an unread budget, which
    the deployment refusals answer."""
    if not change.asks_index or weight is None:
        return None
    limit = weight.passed(dry.memory_bytes)
    if limit is None:
        return None
    reason, text = rules.budget_refusal(
        limit,
        switched_off=weight.limit == 0,
        need=dry.memory_bytes,
        used=dry.org_share or 0.0,
        share=settings.vector_index_memory_org_share_max,
    )
    return ValidationError(text, reason=reason)


def _applied(requested: str, served: Method) -> list[Applied]:
    """How `brute_force` or `default` was served: the method it resolved to."""
    if requested in (vi.BRUTE_FORCE, vi.DEFAULT):
        return [Applied(field="method", requested=requested, served=served)]
    return []


def _wire(dry: reference.DryRun) -> DryRun:
    fields = dry._asdict()
    fields["warnings"] = [DryRunWarning(**w._asdict()) for w in dry.warnings]
    if dry.fallback_cost is not None:
        fields["fallback_cost"] = FallbackCost(**dry.fallback_cost._asdict())
    return DryRun(**fields)


async def _fallback_cost(
    org: str, namespace: str, fallback: str, current: methods.MethodState, docs: _Documents
) -> reference.FallbackCost | None:
    """What `fallback` costs the documents scope's searches: by its live rows, or under
    `copy` with a verified generation (`MethodState.generation`) the rows a clustered
    read of it probes (`_probed`), and the namespace's searches of the last day; None
    when they cannot be read."""
    searched = await _read("searches of the last day", repo.fallback_searches(org, namespace))
    if searched is None:
        return None
    searches, fell_back = searched
    read_rows = docs.rows
    if fallback == "copy" and current.generation:
        held = await _read(
            "the serving generation",
            index_state.read_slots(
                DOCUMENT_INDEX,
                [methods.GENERATION_SLOT, methods.MAINTENANCE_SLOT],
                org=org,
                namespace=namespace,
            ),
        )
        if held is None:
            return None
        _, served, counted = _served({str(r["slot"]): r for r in held})
        probes, fresh = _probed(served, counted)
        read_rows = probes * settings.vector_ivf_target_cluster_rows + fresh
    return reference.fallback_cost(
        fallback,
        rows=docs.rows,
        dim=docs.dims,
        read_rows=read_rows,
        searches=searches,
        fell_back=fell_back,
    )


def _asked_method(input: VectorSearchSetInput) -> tuple[Method, bool] | None:
    """The method a set names, and whether it clears the scope's override; None for a
    set of the fallback alone, which answers the dry run of the scope's configured
    method (`_configured_method`). Raises the refusal of a method the class or the scope
    does not take."""
    cls, scope = input.vector_class, input.scope
    if input.method is None:
        return None
    method = rules.resolve(
        input.method,
        scan=methods.scope_scan(cls, scope),
        default=methods.scope_default(cls, scope),
    )
    if method not in methods.SERVED[cls]:
        raise ValidationError(rules.unavailable(cls, method), reason="method_unavailable")
    if text := rules.agent_graph(scope, input.method):
        raise ValidationError(text, reason="method_unavailable")
    return method, input.method == vi.DEFAULT


def _configured_method(
    input: VectorSearchSetInput, values: index_state.SlotValues
) -> tuple[Method, bool]:
    """The scope's configured method as `values` hold it, and whether it follows the
    class default."""
    current = methods.method_from(values, input.namespace, input.vector_class, input.scope)
    return current.configured, current.source == "default"


async def _refuse_mirror(org: str, namespace: str, method: str | None) -> None:
    """The refusals of a set of the documents scope `mirror` ahead of its read-only one,
    dry run or not, before any read of its state: a namespace with no live mirror has
    no such scope, and a graph or clusters are not a mirror's in this release. Any other
    method is refused as the scope's read-only one (`rules.READ_ONLY`). Nothing is
    written under the owner's address or the mirror's."""
    if not await mirrors.live_mirror(org, namespace):
        raise ValidationError(rules.NO_MIRROR, reason="invalid_scope")
    if method in _INDEXED:
        raise ValidationError(rules.MIRROR_REMEDY, reason=rules.REASON_MIRROR_REMEDY)


async def _refuse_request(input: VectorSearchSetInput) -> None:
    """The refusals of a set that read none of the class's state, in the order a caller
    meets them: nothing to set, the documents scope `mirror`, a derived shadow's refusal
    (`rules.derived_refusal`), a read-only scope, a scope the class does not take, and a
    fallback the class or the scope does not read (`rules.fallback_refusal`)."""
    cls, scope = input.vector_class, input.scope
    if input.method is None and input.fallback is None:
        raise ValidationError(rules.NOTHING_TO_SET, reason="nothing_to_set")
    if cls == "documents" and scope == rules.MIRROR_SCOPE:
        await _refuse_mirror(input.org, input.namespace, input.method)
    if scope == DERIVED_SCOPE and (derived := rules.derived_refusal(cls, input.method)):
        reason, text = derived
        raise ValidationError(text, reason=reason)
    if read_only := rules.READ_ONLY.get((cls, scope)):
        raise ValidationError(read_only.refusal, reason="scope_not_settable")
    if not rules.valid_scope(cls, scope):
        raise ValidationError(rules.invalid_scope(cls, scope), reason="invalid_scope")
    if input.fallback is not None and (no_fallback := rules.fallback_refusal(cls, scope)):
        raise ValidationError(no_fallback, reason="fallback_not_offered")


async def handle_vector_search_set(input: VectorSearchSetInput) -> VectorSearchSetOutput:
    """Set, or with `dry_run` weigh, the method of one class and scope, what a documents
    scope reads while its graph cannot serve (`fallback`), or both. The answer is the
    status after the call: of the asked class alone on a dry run. A set of the fallback
    alone answers the dry run of the configured method, meets none of a method's
    refusals and writes the `fallback` row alone, so a failed build is not queued
    again."""
    org, namespace, cls, scope = input.org, input.namespace, input.vector_class, input.scope
    await _refuse_request(input)
    asked = _asked_method(input)
    spec = state_spec(cls)
    # One read of the org's state now, with sequential consistency, for the plan and the
    # fallback's write.
    values = await index_state.fresh_slot_values(spec, org)
    method, clear = asked or _configured_method(input, values)
    change = await methods.plan(
        org, namespace, cls, scope, method, clear=clear, spec=spec, values=values
    )
    sets_method = input.method is not None
    reads = await _admin_reads(org, namespace, cls, scope, _rebuilt(change))
    # A cleared override is refused only where it queues its class default's graph: no
    # build reads the word `default` as any other. A set of the fallback alone is never
    # refused: it queues nothing. The deployment states refuse before the documents
    # class's reads, which the part budget's refusal then needs: where the index is or
    # would be placed.
    indexed = sets_method and (change.value in _INDEXED or change.asks_index)
    if indexed and (refusal := rules.refusal(await reads.facts(None), method)):
        raise PreconditionFailedError(refusal, reason="not_eligible")
    # A derived shadow's scope ranks the shadow's rows, not the namespace's documents.
    docs = (
        await _documents(org, namespace) if cls == "documents" and scope != DERIVED_SCOPE else None
    )
    # Only a graph is placed, so only a set of `hnsw`, or a cleared override that queues
    # the class default's graph, reads the part counts placement weighs.
    graph = sets_method and (change.value == vi.HNSW or (change.asks_index and method == vi.HNSW))
    hnsw_docs = graph and docs is not None
    if hnsw_docs and (refusal := rules.refusal(await reads.facts(docs), method)):
        raise PreconditionFailedError(refusal, reason="not_eligible")
    # One read of the watch's slots serves the dry run and the status after it, which
    # reads the asked class alone on a dry run; the set writes none of them.
    watched = await _thresholds(org, namespace, (cls,) if input.dry_run else VECTOR_CLASSES)
    dry = await _dry_run(
        org, namespace, change, reads, docs, watched.get(cls, {}), sets_method=sets_method
    )
    if input.fallback is not None and docs is not None:
        cost = await _fallback_cost(org, namespace, input.fallback, change.current, docs)
        dry = dry._replace(fallback_cost=cost)
    if sets_method and (refused := _budget_refusal(change, dry, reads.weight)):
        raise refused
    changed = False
    if not input.dry_run:
        # A set that queues a build waits for the index's migration too, as the build
        # does: a memory graph holds key rows, which a process below it does not write,
        # and is a scope's, which a process below it builds as the namespace's; it is at
        # or above the migration of memory's coded copies, which `ivf` reads. So does
        # every set of a scope built apart: such a process builds and drops the
        # namespace's graph by the namespace-wide `method` row alone, and would keep
        # serving the graph of a scope set to a scan. One that leaves a graph with no
        # override asked for, or sets another method over one, waits for that graph's
        # gate: a process below it reads the graph as none and copies no index row into
        # it.
        needed = methods.METHOD_SLOTS_MIGRATION
        if sets_method and (change.asks_index or spec.builds_scope(cls, scope)):
            needed = max(needed, spec.migration)
        if sets_method and scope == DERIVED_SCOPE and change.value == vi.IVF:
            # A process below it deletes a shadow's copy rows on an erasure and leaves its
            # clusters' centroids; below memory's, it writes a shadow's memories with no
            # copy row too.
            needed = max(needed, vector_copy.SHADOW_CLUSTERS_MIGRATION)
            if cls == "memory":
                needed = max(needed, MEMORY_SHADOW_MIGRATION)
        if sets_method and change.default_graph_gated:
            needed = max(needed, vi.DEFAULT_GRAPH_MIGRATION)
        await machines.require_fleet(get_client(), needed)
        actor = writer_actor() or "-"
        if sets_method and await methods.switch(org, namespace, change, spec=spec, actor=actor):
            changed = True
            log.info(
                "vector search method %s/%s %s %s: %s",
                log_value(org),
                log_value(namespace),
                cls,
                log_value(scope),
                change.value,
            )
        if input.fallback is not None and await methods.set_fallback(
            org, namespace, cls, scope, input.fallback, spec=spec, actor=actor, values=values
        ):
            changed = True
            log.info(
                "vector search fallback %s/%s %s %s: %s",
                log_value(org),
                log_value(namespace),
                cls,
                log_value(scope),
                input.fallback,
            )
    # The answer reads the rows the call wrote, which another replica may serve, or with
    # none written the documents class's reads the dry run made. No write changes the
    # budget or the deployment states.
    with own_write_reads() if changed else nullcontext():
        status = await _status(
            org,
            namespace,
            admin=True,
            asked=cls,
            only=cls if input.dry_run else None,
            docs=None if changed else docs,
            reads=reads,
            watched=watched,
        )
    applied = _applied(input.method, method) if input.method is not None else []
    return VectorSearchSetOutput(**status, dry_run=_wire(dry), changed=changed, applied=applied)

"""Judges every vector scope against its serving method's threshold and writes the
threshold report's slots. Each pass sizes every vector scope, counts its vector reads and
its write-time conflict check from the last hour of the ledger, judges it
(`domain.vector_method_report`), and writes its `threshold` and `not_helping` slots where
they changed or are an hour old. It changes no method: an admin does, from the report.

A scope is reported under the address its control sets it by. A mirror's rows go under
the namespace that owns it, with scope `mirror`, its slots kept under the mirror's own
name; a derived shadow's go under its target, with scope `derived`, slots and all. A code
store's rows have no control of their own and are left out. Memory's `chunks` scope
follows the method of the memory scopes and no set writes it (`READ_ONLY`): it is judged
on what it serves, its chunk graph or its chunk copy's clusters read from the chunk
index's own state, and told no method. A scope serving `ivf` is judged by the clusters
and probes its serving generation's `generation` row records, a memory scope's the
namespace's, whose one build clusters both memory scopes' rows, and a derived shadow's
its target's of the scope `derived`, whose method rows hold a memory shadow's method for
both its memory scopes. A documents or memory shadow's clusters are trained within its
label sets, so the pass reads its copy rows by label set once it reaches the scan
threshold (a memory shadow's, those its build copies until it serves them): a set below
it, set 0 among them, trains none and every read takes it whole, and a read routes its
probes within each set the generation row's runs cluster.

A recommendation names the scope's scan as it reads (`methods.scope_scan`): the class's,
`codes_first` where the base column carries a codec, else `exact`, and a derived shadow's
its own, that of the base table holding its rows, which a set of `brute_force` on the
scope `derived` writes. It never names `hnsw` where `knowledge.vector_search_set`
would refuse the graph: every index turned off, a process below the migration a set of
it waits for, a ClickHouse release below the floor or unread, a document namespace's
index to place anew while every index table it could take is at its part budget or the
org's share of it or their parts are unread, or a graph past the memory budget or the
org's share of it beside the graphs already held. Nor is `ivf` named where
the set would refuse it: every index off, below the set's migration (for a derived
shadow, also the one from which every erasure drops its clusters, and for a memory
shadow the one from which every writer copies its memories), or a router past
that budget or share beside the graphs already held; a graph in place does not hold it
back, since a move to it keeps the graph serving until its recall check passes. The slot
names the refusal of either in `graph_refused` instead. A memory scope's `ivf` clusters
the namespace's one coded copy of both memory scopes' rows, so it is weighed and priced
on those. A set weighs a namespace's document graph by its live chunks of the serving
model, a memory scope's graph, which a build unit of its own fills, by the rows its build
copies and, where the set builds the namespace's chunk graph again beside it (neither
memory scope asks for a graph yet), the chunk graph's too, and a graph of another class
by the live rows of its base tables a build copies; the pass weighs them so, and reads
them only for a scope it would tell `hnsw`. Each scope's method rows and graph figures
are read from its own index (`Scope.spec`), and its width and quantization from its
class's. A scope whose configured method serves nothing yet, and for which a set of that
method would queue no build (`methods.plan`), names its phase in `pending_build` and is
told nothing else: a graph or clusters still to build, a graph that waits for its copy's
clusters, or a move whose recall check has not passed. A failed build or move, or a class
default's graph or clusters that no build reads yet, is told the method: a set starts its
build.

A scope's slots are written while they say something a reader acts on
(`Judgement.kept`): it is listed, or a dry run of `hnsw` warns that it is rarely served.
A scope with nothing to report writes its slots once, as it turns so, and they expire.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.auth.machines import fleet_at
from server.core import leases, naming, org_registry
from server.core.background import bounded_gather
from server.core.ch import get_client, set_query_tag
from server.core.datetimes import utc_now
from server.core.error_summary import error_summary
from server.core.schema import preflight, vector_index_ddl
from server.core.vectors.index import budget, classes, methods, placement, thresholds
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import (
    CHUNKS_SCOPE,
    DERIVED_SCOPE,
    MEMORY_SCOPES,
    VECTOR_CLASSES,
    Method,
    VectorClass,
)
from server.core.vectors.index.domain import IndexSpec, ReportSlot
from server.embedding import get_embedder
from server.identity.app import retention_stamp
from server.knowledge.domain import shadow_clusters
from server.knowledge.domain import vector_method_reference as reference
from server.knowledge.domain import vector_method_report as report
from server.knowledge.domain import vector_search_option as rules
from server.knowledge.domain.vector_copy import SHADOW_CLUSTERS_MIGRATION
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import mirrors
from server.knowledge.store import vector_copy as copy_repo
from server.knowledge.store import vector_index as chunk_index
from server.knowledge.store import vector_method_watch as store
from server.memory.app import class_index_build
from server.memory.app import shadow_clusters as memory_shadow_clusters
from server.memory.app import vector_index_build as memory_vector_index_build
from server.memory.domain.vector_copy import MEMORY_SHADOW_MIGRATION
from server.memory.domain.vector_index import (
    INDEX_SPECS,
    MEMORY_CHUNK_INDEX,
    MEMORY_INDEX,
    scope_spec,
    state_spec,
)
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "knowledge_vector_method_watch"
LEASE: Final = "vector_method_watch"
LEASE_TTL_S: Final = 600.0  # not a setting: the takeover wait of a lease the pass renews
# Inside the lease's work share (0.4 of its TTL).
MAX_PASS_SECONDS: Final = 200  # not a setting: bounded by the lease's work share
# The ledger window the rates and the conflict check's p95 are read over.
# not a setting: the report's rates and the docs read per hour
WINDOW_S: Final = 3600
# The reads of the orgs' states, or of the namespaces' graph rows, in flight at once.
_STATE_READS: Final = 8
# The class-wide graph refusals that refuse a set of `ivf` too: its router needs the
# memory budget, and the set waits for the same migration.
_IVF_REFUSALS: Final[frozenset[report.GraphRefusal]] = frozenset({"indexes_off", "fleet_upgrading"})
# The phase a configured method still to serve names (`report.PendingBuild`), by its
# `methods.MethodPhase`: clusters trained, filled or checked, and a graph that waits for
# its copy's clusters to be so, are `building`.
_PENDING: Final[Mapping[methods.MethodPhase, report.PendingBuild]] = {
    "queued": "queued",
    "building": "building",
    "held": "held",
    "clustering": "building",
    "verifying": "building",
}

# The migration every process runs before a set of a derived shadow's `ivf`, by the
# class whose shadow rows it clusters: the one from which every erasure drops a shadow's
# clusters, and for memory the one from which every writer copies a shadow's memories.
_SHADOW_IVF_MIGRATIONS: Final[Mapping[VectorClass, int]] = {
    "documents": SHADOW_CLUSTERS_MIGRATION,
    "memory": max(SHADOW_CLUSTERS_MIGRATION, MEMORY_SHADOW_MIGRATION),
}

ScopeKey = tuple[VectorClass, str, str, str]  # (class, org, namespace, scope)
# (class, org, shadow): a derived shadow's rows of one class.
ShadowKey = tuple[VectorClass, str, str]
# (class, org, namespace, `generation` slot): the clusters an `ivf` scope reads.
Route = tuple[VectorClass, str, str, str]


class _Routed(NamedTuple):
    """What the `generation` row of the clusters a scope serving `ivf` reads records: its
    clusters, the probes its reads take, the larger of the settings' and its build's
    recall check's, and a derived shadow's runs of cluster ids by label set."""

    clusters: int = 0
    probes: int = 0
    runs: tuple[shadow_clusters.SetRun, ...] = ()


_GraphIndex = tuple[int, str]  # (vector width, quantization) of a class's graphs
_CLASS_OF: Final[Mapping[str, VectorClass]] = {c: c for c in VECTOR_CLASSES}


class GraphUnit(NamedTuple):
    """The graph a set of `hnsw` builds for a scope: its build unit, a memory scope's own
    or, for every other class, the namespace's (scope ''), and whether the set builds the
    namespace's chunk graph again beside it (`methods.Switch.followers`)."""

    cls: VectorClass
    org: str
    namespace: str
    scope: str
    chunks: bool


class Address(NamedTuple):
    """Where a scope is reported and where its slots live."""

    namespace: str
    scope: str
    kind: report.ScopeKind
    slot_namespace: str
    slot_scope: str


def address(
    cls: VectorClass, org: str, namespace: str, scope: str, owners: Mapping[tuple[str, str], str]
) -> Address | None:
    """The address of a scope's rows; None for a code store's, or a mirror the registry
    names no live owner for."""
    if naming.is_store_name(namespace):
        return None
    if naming.is_mirror_name(namespace):
        owner = owners.get((org, namespace))
        return None if owner is None else Address(owner, "mirror", "mirror", namespace, scope)
    if naming.is_shadow(namespace):
        target = naming.target_of(namespace)
        return Address(target, "derived", "derived", target, "derived")
    kind: report.ScopeKind = "memory" if cls == "memory" else "namespace"
    return Address(namespace, scope, kind, namespace, scope)


class Scope(NamedTuple):
    """One sized scope, at its address."""

    cls: VectorClass
    org: str
    namespace: str  # where its rows live
    scope: str
    rows: int
    graphed: bool  # a graph table can hold its rows (`store.Sized.graphed`)
    at: Address

    @property
    def spec(self) -> IndexSpec:
        """The index whose state holds the scope's method and build rows (`scope_spec`)."""
        return scope_spec(self.cls, self.scope)


def _thresholds(graph_memory: int) -> report.Thresholds:
    return report.Thresholds(
        scan_rows={c: thresholds.scan_rows(c) for c in VECTOR_CLASSES},
        exact_rows={c: thresholds.exact_rows(c) for c in VECTOR_CLASSES},
        report=settings.vector_method_report_share,
        check=settings.vector_method_check_share,
        clear=settings.vector_method_clear_share,
        not_helping=settings.vector_method_not_helping_share,
        min_rows=settings.knowledge_vector_index_min_chunks,
        graph_memory=graph_memory,
        part_budget=settings.vector_index_part_budget,
        ivf_probes=settings.vector_ivf_probes,
    )


async def _graph_memory() -> int:
    """The bytes one org's graphs may take: 0 with every index off."""
    if budget.switched_off():
        return 0
    return int(await budget.limit_bytes() * settings.vector_index_memory_org_share_max)


async def _refused_graphs() -> dict[VectorClass, report.GraphRefusal]:
    """Each class whose graphs are refused everywhere now, with the first fact
    `knowledge.vector_search_set` refuses `hnsw` on: every index turned off, a live
    process below the migration the set waits for (the method slots' or the class's
    index migration, the later), then the oldest ClickHouse replica below Loom's floor
    or unread."""
    graphed = [cls for cls in VECTOR_CLASSES if "hnsw" in methods.SERVED[cls]]
    if budget.switched_off():
        return dict.fromkeys(graphed, "indexes_off")
    ch = get_client()
    try:
        floor = preflight.floor_refusal(await preflight.oldest_replica_version(ch))
    except Exception as e:  # noqa: BLE001 — an unread release refuses graphs, never fails the pass
        log.warning("vector method watch: ClickHouse release unread: %s", error_summary(e))
        floor = "unread"
    out: dict[VectorClass, report.GraphRefusal] = {}
    for cls in graphed:
        if not await fleet_at(ch, max(methods.METHOD_SLOTS_MIGRATION, state_spec(cls).migration)):
            out[cls] = "fleet_upgrading"
        elif floor:
            out[cls] = "clickhouse_release"
    return out


async def _graph_rows(units: Sequence[GraphUnit]) -> list[int]:
    """The rows of each build unit's graph as the set prices it: the namespace's live
    document chunks of the serving model, those not past their expiry where its chunks
    expire, read under the size reads' bounds; a memory scope's graph's rows its build
    copies, and the chunk graph's where the set builds that again too
    (`vector_index_build.graph_rows`); another class's graph's live rows of its base
    tables a build copies (`class_index_build.graph_rows`)."""
    docs = {(u.org, u.namespace) for u in units if u.cls == "documents"}
    days = await retention_stamp.index_ttl_days(DOCUMENT_INDEX.index_table, docs) if docs else {}
    model = get_embedder().model_name
    return await bounded_gather(
        _STATE_READS,
        [
            chunk_index.live_chunks(
                u.org,
                u.namespace,
                model=model,
                days=days[u.org, u.namespace],
                settings=store.SIZE_SETTINGS,
            )
            if u.cls == "documents"
            else memory_vector_index_build.graph_rows(u.org, u.namespace, u.scope, chunks=u.chunks)
            if u.cls == "memory"
            else class_index_build.graph_rows(u.cls, u.org, u.namespace)
            for u in units
        ],
    )


async def _budget_refusals(
    graphs: Collection[GraphUnit],
    routers: Mapping[GraphUnit, int],
    indexes: Mapping[IndexSpec, _GraphIndex],
) -> tuple[set[GraphUnit], set[GraphUnit]]:
    """The build units whose graph (`graphs`), and those whose `ivf` router of the loaded
    bytes `routers` names, `knowledge.vector_search_set` refuses for the memory budget or
    the org's share of it: a graph of its rows (`_graph_rows`) at its class's width and
    quantization (`indexes`), or the router, beside the graphs already held (`_weigh`).
    One weigh of a unit serves both."""
    units = sorted({*graphs, *routers})
    if not units:
        return set(), set()
    told = sorted(graphs)
    rows = await _graph_rows(told) if told else []
    found = await bounded_gather(_STATE_READS, [_weigh(u) for u in units])
    weights = dict(zip(units, found, strict=True))
    no_graph = {
        u
        for u, n in zip(told, rows, strict=True)
        if weights[u].passed(budget.graph_model_bytes([n], *indexes[state_spec(u.cls)]))
    }
    return no_graph, {u for u, need in routers.items() if weights[u].passed(need)}


async def _part_refusals(units: Iterable[GraphUnit]) -> set[GraphUnit]:
    """The document build units among `units` whose graph `knowledge.vector_search_set`
    refuses for the part budget: a namespace whose index a set would place anew
    (`rules.kept_table`: not placed in an index table yet, or failed with no graph slot
    row) while a new placement of its org's index is held (`_placement_held`). No other
    class places its index. One read of each org's build states serves its namespaces."""
    docs = [u for u in units if u.cls == "documents"]
    if not docs:
        return set()
    orgs = sorted({u.org for u in docs})
    found = await bounded_gather(
        _STATE_READS, [index_state.org_build_states(DOCUMENT_INDEX, org) for org in orgs]
    )
    kept = {(i.org, i.namespace) for states in found for i in states if rules.kept_table(i)}
    placing = [u for u in docs if (u.org, u.namespace) not in kept]
    held = await _placement_held({u.org for u in placing})
    return {u for u in placing if u.org in held}


async def _placement_held(orgs: Collection[str]) -> set[str]:
    """The orgs a new placement of a documents index is held for now, as the set reads it
    (`placement.choose`): every index table offered is at its part budget or the org's
    share of it, or the fleet or a part count cannot be read, which the set refuses too.
    One count of each table serves every org."""
    if not orgs:
        return set()
    try:
        ready = await fleet_at(get_client(), DOCUMENT_INDEX.tables_migration)
    except Exception as e:  # noqa: BLE001 — an unread fleet refuses graphs, never fails the pass
        log.warning("vector method watch: fleet unread: %s", error_summary(e))
        return set(orgs)
    counted = placement.Counted()
    held: set[str] = set()
    for org in sorted(orgs):
        try:
            chosen = await placement.choose(DOCUMENT_INDEX, org, fleet_ready=ready, counted=counted)
        except Exception as e:  # noqa: BLE001 — unread parts refuse the graph, never fail the pass
            log.warning("vector method watch: index parts unread: %s", error_summary(e))
            chosen = placement.Placement(None)
        if chosen.table is None:
            held.add(org)
    return held


async def _weigh(unit: GraphUnit) -> budget.Weight:
    """What a set of `unit`'s graph or router is weighed against, as
    `knowledge.vector_search_set` weighs it (`budget.weigh`): the graphs of every index of
    the deployment, those it replaces counting as its own, the build unit's and, where the
    set builds it again too, the namespace's chunk graph. Raises when the budget cannot be
    read."""
    rebuilt = (MEMORY_CHUNK_INDEX.index_table,) if unit.chunks else ()
    own = classes.graph_tables(unit.cls)[0]
    return await budget.weigh(
        unit.org, unit.namespace, own, specs=INDEX_SPECS, scope=unit.scope, rebuilt=rebuilt
    )


async def _pending_build(
    s: Scope, state: methods.MethodState, values: index_state.SlotValues
) -> report.PendingBuild | None:
    """The phase of the scope's configured method while it serves nothing yet and a set
    of it would queue no build (`methods.plan`, `methods.Switch.builds`), so changes
    nothing: a move to a scan or to clusters whose recall check has not passed (`moving`,
    under an override or a cleared one alike, since its `build` row is the set's), a
    graph or clusters still to build, trained, filled or checked, whichever row or class
    default asked for them (a memory scope's copy, which another scope's set asked for,
    included), or a graph that waits for its copy's clusters. A graph counts only where
    one can serve the scope (`Scope.graphed`). None otherwise: a failed build or move, a
    build a set would queue (a class default's that no build reads yet), and a scope no
    set writes (`READ_ONLY`). A graph that serves while its build runs is the one the
    build replaces, until its swap."""
    if state.reason == "moving":
        return "moving"
    phase = _PENDING.get(state.phase)
    if (
        phase is None
        or state.serving == state.configured
        or (state.configured == "hnsw" and not s.graphed)
        or (s.cls, s.scope) in rules.READ_ONLY
    ):
        return None
    ns, scope = _method_at(s)
    change = await methods.plan(
        s.org,
        ns,
        s.cls,
        scope,
        state.configured,
        clear=False,
        spec=s.spec,
        values=values,
    )
    return None if change.builds else phase


def _scopes(sizes: Iterable[store.Sized], owners: Mapping[tuple[str, str], str]) -> list[Scope]:
    """Each sized scope at its address; of several at one address (a shadow's memory
    scopes), the largest."""
    kept: dict[tuple[VectorClass, str, str, str], Scope] = {}
    for s in sizes:
        at = address(s.cls, s.org, s.namespace, s.scope, owners)
        if at is None:
            continue
        key = (s.cls, s.org, at.slot_namespace, at.slot_scope)
        if key not in kept or kept[key].rows < s.rows:
            kept[key] = Scope(s.cls, s.org, s.namespace, s.scope, s.rows, s.graphed, at)
    return list(kept.values())


def _reads(
    legs: Iterable[tuple[str, str, int]], owners: Mapping[tuple[str, str], str]
) -> dict[ScopeKey, tuple[int, int]]:
    """(reads, filtered reads) by the slot address of their scope. A leg note is
    `namespace|class|scope|method|skipped|would_skip|stage`; one of another shape (a
    later release's) is skipped. A conversation's agent scope counts as its namespace's
    whole one, whose graph one build fills for every agent and which the pass sizes."""
    out: dict[ScopeKey, tuple[int, int]] = {}
    for org, leg, n in legs:
        parts = leg.rsplit("|", 6)
        cls = _CLASS_OF.get(parts[1]) if len(parts) == 7 else None
        if cls is None:
            continue
        agent = cls == "conversations" and parts[2].startswith(methods.AGENT_SCOPE)
        at = address(cls, org, parts[0], "" if agent else parts[2], owners)
        if at is None:
            continue
        key: ScopeKey = (cls, org, at.slot_namespace, at.slot_scope)
        reads, filtered = out.get(key, (0, 0))
        out[key] = (reads + n, filtered + (n if parts[5] != "-" else 0))
    return out


async def _values(
    keys: Collection[tuple[str, IndexSpec]],
) -> dict[tuple[str, IndexSpec], index_state.SlotValues | None]:
    """The slot values of each (org, index), read `_STATE_READS` at a time."""
    ordered = sorted(keys, key=lambda k: (k[0], k[1].index_table))
    found = await bounded_gather(
        _STATE_READS, [index_state.slot_values(spec, org) for org, spec in ordered]
    )
    return dict(zip(ordered, found, strict=True))


async def _loaded(org: str, spec: IndexSpec) -> dict[tuple[str, str], int]:
    """The loaded bytes each build unit's graphs record as its own, of one index, by
    (namespace, scope)."""
    found = await index_state.org_build_states(spec, org)
    return {(s.namespace, s.scope): b for s in found if (b := s.loaded_bytes()) is not None}


async def _loaded_by(
    keys: Collection[tuple[str, IndexSpec]],
) -> dict[tuple[str, IndexSpec], dict[tuple[str, str], int]]:
    """`_loaded` of each (org, index), read `_STATE_READS` at a time."""
    ordered = sorted(keys, key=lambda k: (k[0], k[1].index_table))
    found = await bounded_gather(_STATE_READS, [_loaded(org, spec) for org, spec in ordered])
    return dict(zip(ordered, found, strict=True))


def _generation_slot(s: Scope) -> str:
    """The `generation` row of the clusters a scope serving `ivf` reads, under the
    namespace of its slots (`methods.build_scope`): the namespace-wide one, which one
    build of a memory namespace's clusters writes for both its scopes, memory's
    `chunks`' own, its chunk copy's, or a documents or memory shadow's target's of the
    scope `derived` (`methods.SHADOW_GENERATION_SLOT`,
    `methods.MEMORY_SHADOW_GENERATION_SLOT`)."""
    return methods.slot("generation", s.cls, methods.build_scope(s.cls, s.at.slot_scope, "ivf"))


def _clustered_shadow(s: Scope) -> bool:
    """Whether the scope is a documents or memory shadow's, whose copy rows a set of
    `ivf` clusters within their label sets (`shadow_clusters`,
    `memory_shadow_clusters`)."""
    return s.at.kind == "derived" and s.cls in _SHADOW_IVF_MIGRATIONS


def _method_at(s: Scope) -> tuple[str, str]:
    """The (namespace, scope) whose rows hold the scope's method: a derived shadow's
    target's scope `derived`, which holds a memory shadow's method for both its memory
    scopes; the scope's own otherwise."""
    return (s.at.namespace, DERIVED_SCOPE) if s.at.kind == "derived" else (s.namespace, s.scope)


async def _set_rows(v: _Served, *, model: str) -> dict[int, int]:
    """A shadow's copy rows of `model` by label set: a documents shadow's in its copy; a
    memory shadow's in its copy once it serves `ivf`, whose build filled it and whose
    writers keep it (`memory_shadow_clusters.copy_set_rows`), else those its build
    copies, a value row and a key row of each live memory
    (`memory_shadow_clusters.source_set_rows`), since no copy holds them yet."""
    s = v.scope
    if s.cls != "memory":
        return await copy_repo.set_rows(s.org, s.namespace, model=model)
    if v.serving == "ivf":
        return await memory_shadow_clusters.copy_set_rows(s.org, s.namespace, model=model)
    target = naming.target_of(s.namespace)
    return await memory_shadow_clusters.source_set_rows(s.org, target, model=model)


async def _shadow_sets(
    served: Iterable[_Served], t: report.Thresholds, *, model: str
) -> dict[ShadowKey, dict[int, int]]:
    """The copy rows of `model` by label set of each documents or memory shadow at or
    past the scan threshold, by (class, org, shadow), read `_STATE_READS` at a time: a
    smaller one's sets train no clusters."""
    shadows = {
        (v.scope.cls, v.scope.org, v.scope.namespace): v
        for v in served
        if _clustered_shadow(v.scope) and v.scope.rows >= t.scan_rows[v.scope.cls]
    }
    keys = sorted(shadows)
    found = await bounded_gather(_STATE_READS, [_set_rows(shadows[k], model=model) for k in keys])
    return dict(zip(keys, found, strict=True))


async def _shadows_settable(served: Iterable[_Served]) -> dict[VectorClass, bool]:
    """Whether every process runs the migration a set of a derived shadow's `ivf`
    waits for (`_SHADOW_IVF_MIGRATIONS`), by each class with such a shadow."""
    wanted = sorted({v.scope.cls for v in served if _clustered_shadow(v.scope)})
    ch = get_client()
    return {cls: await fleet_at(ch, _SHADOW_IVF_MIGRATIONS[cls]) for cls in wanted}


async def _routes(served: Iterable[_Served]) -> dict[Route, _Routed]:
    """What the `generation` row of the generation each scope serving `ivf` reads
    records, by its `Route`: one read of the state table of each class with such a
    scope."""
    wanted: dict[VectorClass, set[str]] = defaultdict(set)
    for v in served:
        if v.serving == "ivf":
            wanted[v.scope.cls].add(_generation_slot(v.scope))
    probes = settings.vector_ivf_probes
    out: dict[Route, _Routed] = {}
    for cls, slots in wanted.items():
        for r in await index_state.read_slots(state_spec(cls), sorted(slots)):
            if methods.generation_of(str(r["value"] or "")):
                detail = r["detail"]
                out[cls, str(r["org"]), str(r["namespace"]), str(r["slot"])] = _Routed(
                    int(detail.get("clusters") or 0),
                    max(probes, int(detail.get("probes") or 0)),
                    tuple(shadow_clusters.runs_of(detail.get(shadow_clusters.SETS))),
                )
    return out


async def _indexes() -> dict[IndexSpec, _GraphIndex]:
    """The vector width and the quantization of each index that holds a class's graph:
    those its table declares, else the embedder's width and the quantization a table
    created now declares for it."""
    found = await asyncio.gather(*(index_state.declared_index(spec) for spec in store.STATE_SPECS))
    dim = settings.embedding_dim
    return {
        spec: (width, q) if width else (dim, vector_index_ddl.quantization(dim, spec.vector_class))
        for spec, (width, q) in zip(store.STATE_SPECS, found, strict=True)
    }


def _dry_run(
    method: Method,
    cls: VectorClass,
    rows: int,
    index: _GraphIndex,
    set_rows: Mapping[int, int] | None = None,
) -> reference.DryRun:
    """What a set of `method` costs a scope of `rows` vectors at the width and the
    quantization `index` with no graph or clusters yet, a derived shadow's clusters
    planned over its rows by label set (`set_rows`), as the method op's dry run figures
    it (`reference.dry_run`)."""
    dims, quantization = index
    scope = reference.Scope(
        cls=cls,
        scope="",
        rows=rows,
        written_7d=0,
        dim=dims,
        quantization=quantization,
        connections=vector_index_ddl.MAX_CONNECTIONS,
        own_parts=0,
        table_parts=0,
        dead_rows_share=0.0,
        dead_rows_seconds=None,
        expiry_days=0,
        ttl_grace_s=0,
        set_rows=set_rows,
    )
    return reference.dry_run(
        method,
        scope,
        budget=None,
        platform_admin=False,
        part_budget=settings.vector_index_part_budget,
        min_chunks=settings.knowledge_vector_index_min_chunks,
        scan_rows=thresholds.scan_rows(cls),
        scan_setting=thresholds.setting(cls),
        target_cluster_rows=settings.vector_ivf_target_cluster_rows,
    )


def _estimate(dry: reference.DryRun) -> report.BuildEstimate:
    return report.BuildEstimate(
        storage_bytes=dry.storage_bytes,
        memory_bytes=dry.memory_bytes,
        build_seconds=dry.build_seconds,
    )


def _ivf_estimate(j: _Judged) -> report.BuildEstimate:
    """What a set of `ivf` builds for the scope: the clusters of the rows its copy holds
    (`_Judged.copy_rows`), a derived shadow's within its label sets, whose router's
    loaded bytes the budget weighs."""
    return _estimate(_dry_run("ivf", j.facts.cls, j.copy_rows, j.graph, j.sets))


def _cost(j: _Judged) -> dict[str, int] | None:
    """What a change to the first recommended method takes: the graph's estimate, or the
    clusters' (`_ivf_estimate`); None for a scan, which builds nothing, and with no
    recommendation."""
    verdict = j.judgement
    first = verdict.recommended[0] if verdict.listed and verdict.recommended else None
    if first == "hnsw":
        return j.estimate.model_dump()
    if first == "ivf":
        return _ivf_estimate(j).model_dump()
    return None


def _prev(
    rows: Mapping[str, store.SlotRow], cls: VectorClass, scope: str, now: datetime
) -> report.Prev:
    """What the scope's slots said before this pass; nothing once they are
    `report.EXPIRED_S` old, which every reader takes as never evaluated."""
    held = rows.get(store.slot(store.THRESHOLD, cls, scope))
    hurt = rows.get(store.slot(store.NOT_HELPING, cls, scope))
    found = [r for r in (held, hurt) if r is not None]
    if not found:
        return report.Prev()
    newest = max(found, key=lambda r: r.written_at)
    if (now - newest.written_at).total_seconds() >= report.EXPIRED_S:
        return report.Prev()
    state: report.ReportState = "clear"
    match held.value if held is not None else "":
        case "report":
            state = "report"
        case "over":
            state = "over"
    not_helping = hurt is not None and hurt.value == report.OPEN
    return report.Prev(state, not_helping, newest.detail.get("rarely_served") is True)


def _due(rows: Mapping[str, store.SlotRow], j: _Judged, now: datetime) -> bool:
    """Whether the scope's slots are written this pass: what they say changed (its state,
    its graph's help, whether it is rarely served), or the scope is kept
    (`Judgement.kept`) and its advice (the methods recommended, the phase of a method
    still to serve, the refusal of a graph withheld) changed, so a set shows
    at the next pass, or its slots are `report.REWRITE_S` old. A scope with nothing to
    report writes none, and the slots it holds expire."""
    s, verdict, prev = j.scope, j.judgement, j.prev
    if (verdict.state, verdict.not_helping, verdict.rarely_served) != (
        prev.state,
        prev.not_helping,
        prev.rarely_served,
    ):
        return True
    if not verdict.kept:
        return False
    held = [
        r
        for k in (store.THRESHOLD, store.NOT_HELPING)
        if (r := rows.get(store.slot(k, s.cls, s.at.slot_scope))) is not None
    ]
    advice = {
        "recommended": list(verdict.recommended),
        "pending_build": j.facts.pending_build,
        "graph_refused": verdict.graph_refused,
    }
    return any(
        (now - r.written_at).total_seconds() >= report.REWRITE_S
        or any(r.detail.get(k) != v for k, v in advice.items())
        for r in held
    )


class _Judged(NamedTuple):
    scope: Scope
    facts: report.ScopeFacts
    prev: report.Prev
    judgement: report.Judgement
    # The graph a set of `hnsw` builds for the scope, as a dry run of `hnsw` figures it.
    estimate: report.BuildEstimate
    # The vector width and the quantization of the scope's plane.
    graph: _GraphIndex
    # The graph build unit a set of `hnsw` builds for the scope (`_told_graph`).
    unit: GraphUnit
    # The rows a set of `ivf` clusters: a memory namespace's private and shared scopes'
    # together, which one build clusters into one copy; the scope's own otherwise.
    copy_rows: int
    # A documents or memory shadow's copy rows by label set, which a build clusters set
    # by set; None for every other scope.
    sets: Mapping[int, int] | None


async def run_once() -> dict[str, int]:
    """One pass under the watch's lease; {} when another process holds it."""
    async with leases.holding(LEASE, ttl_s=LEASE_TTL_S) as held:
        if not held:
            thresholds.record_levels(None)
            return {}
        return await _pass()


async def _pass() -> dict[str, int]:
    t = _thresholds(await _graph_memory())
    refused = await org_registry.work_refused()
    model = get_embedder().model_name
    sized = await store.scope_rows(model=model)
    sizes = list(org_registry.taken(sized, refused, lambda s: s.org))
    keys = [(s.org, s.namespace) for s in sizes if naming.is_mirror_name(s.namespace)]
    owners = await mirrors.owners_of(keys, live_only=True)
    scopes = _scopes(sizes, owners)
    graphs = await store.graph_rows()
    reads = _reads(await store.ledger_legs(window_s=WINDOW_S), owners)
    conflicts = await store.conflict_p95(window_s=WINDOW_S)
    slots: dict[tuple[str, str], dict[str, store.SlotRow]] = defaultdict(dict)
    for r in await store.report_slots():
        slots[r.org, r.namespace][r.slot] = r
    values = await _values({(s.org, s.spec) for s in scopes})
    no_graph = await _refused_graphs()
    indexes = await _indexes()
    served = await _served(scopes, values, graphs)
    graphed = {(v.scope.org, v.scope.spec) for v in served if v.graph is not None}
    loaded = await _loaded_by(graphed)
    routes = await _routes(served)
    shadow_sets = await _shadow_sets(served, t, model=model)
    shadows_settable = await _shadows_settable(served)
    copies, chunk_rows = _memory_rows(scopes)
    rebuilt = await _chunk_graph_rebuilt(served, values)
    judged: list[_Judged] = []
    now = utc_now()
    for v in served:
        s, at, graph = v.scope, v.scope.at, v.graph
        rows = graph.rows if graph is not None else s.rows
        n, filtered = reads.get((s.cls, s.org, at.slot_namespace, at.slot_scope), (0, 0))
        index = indexes[state_spec(s.cls)]
        unit = GraphUnit(
            s.cls, s.org, s.namespace, _unit_scope(s), (s.org, s.namespace, s.scope) in rebuilt
        )
        # A graph a set builds beside the chunk graph is priced with it, as the set prices it.
        priced = rows + chunk_rows.get((s.org, s.namespace), 0) if unit.chunks else rows
        est = _estimate(_dry_run("hnsw", s.cls, priced, index))
        loaded_bytes = 0
        if graph is not None:
            held = loaded[s.org, s.spec].get((s.namespace, _unit_scope(s)))
            loaded_bytes = est.memory_bytes if held is None else held
        class_refusal = no_graph.get(s.cls)
        copy_rows = copies.get((s.org, s.namespace), s.rows) if s.scope in MEMORY_SCOPES else s.rows
        ivf = _ivf_of(
            v,
            routes,
            copy_rows=copy_rows,
            dims=index[0],
            t=t,
            refusal=class_refusal,
            shadow_sets=shadow_sets,
            shadows_settable=shadows_settable,
        )
        f = report.ScopeFacts(
            org=s.org,
            namespace=at.namespace,
            cls=s.cls,
            scope=at.scope,
            kind=at.kind,
            configured=v.configured,
            serving=v.serving,
            scan=methods.scope_scan(s.cls, at.scope),
            graphed=s.graphed and "hnsw" in methods.SERVED[s.cls],
            graph_refused=class_refusal,
            rows=rows,
            graph_built=v.serving == "hnsw",
            pending_build=v.pending,
            ivf_settable=ivf.settable,
            ivf_refused=ivf.refused,
            reads=n,
            filtered=filtered,
            conflict_p95_ms=conflicts.get((s.org, s.namespace)) if s.scope == "private" else None,
            loaded_bytes=loaded_bytes,
            parts=graph.parts if graph is not None else 0,
            rebuild_s=float(est.build_seconds),
            model_bytes=est.memory_bytes,
            clusters=ivf.routed.clusters,
            probes=ivf.routed.probes,
            clustered_sets=ivf.clustered_sets,
            ivf_build_clusters=ivf.build_clusters,
            ivf_build_sets=ivf.build_sets,
            rate_source="ledger" if n >= report.MIN_READS else "default",
        )
        prev = _prev(slots.get((s.org, at.slot_namespace), {}), s.cls, at.slot_scope, now)
        verdict = report.judge(f, t, prev)
        judged.append(_Judged(s, f, prev, verdict, est, index, unit, copy_rows, ivf.sets))
    judged = await _withhold_refused(judged, t, indexes)
    shares = report.scan_cpu_shares(
        {
            i: j.judgement.cpu_ms_per_search * report.reads_per_hour(j.facts, WINDOW_S)
            for i, j in enumerate(judged)
        }
    )
    writes = _writes(judged, shares, slots, now)
    if writes:
        await store.write_slots(writes)
    thresholds.record_levels(_levels(judged))
    return {
        "scopes": len(judged),
        "listed": sum(j.judgement.listed for j in judged),
        "written": len(writes) // 2,
    }


class _Served(NamedTuple):
    """One scope with the method it is judged on."""

    scope: Scope
    configured: Method
    serving: Method
    # The phase of its configured method while that serves nothing yet (`_pending_build`).
    pending: report.PendingBuild | None
    # The `ivf` generation it reads; 0 for none.
    generation: int
    # Its graph's rows and parts while it serves `hnsw`.
    graph: store.Graph | None


async def _served(
    scopes: Iterable[Scope],
    values: Mapping[tuple[str, IndexSpec], index_state.SlotValues | None],
    graphs: Mapping[tuple[str, str, str, str], store.Graph],
) -> list[_Served]:
    """Each scope whose org's state was read, with its configured and serving method
    (`methods.method_from` over its own index's state, `Scope.spec`), as a search reads
    it: an unread state says nothing of the scope's method. A mirror's method is fixed:
    the class's scan. A namespace that follows an `ivf` class default serves the scan,
    whatever generation an earlier row left, and a memory scope that follows one the
    namespace's clusters while the other scope's row asks for them. A graph that serves
    is sized in the one table it serves from (`MethodState.table`), so an index moving
    between tables counts once."""
    out: list[_Served] = []
    for s in scopes:
        found = values[s.org, s.spec]
        if found is None:
            continue
        if s.at.kind == "mirror":
            scan = methods.class_scan(s.cls)
            out.append(_Served(s, scan, scan, None, 0, None))
            continue
        ns, scope = _method_at(s)
        state = methods.method_from(found, ns, s.cls, scope)
        graph = None
        if state.serving == "hnsw" and state.table:
            graph = graphs.get((state.table, s.org, s.namespace, s.scope))
        pending = await _pending_build(s, state, found)
        out.append(_Served(s, state.configured, state.serving, pending, state.generation, graph))
    return out


def _memory_rows(
    scopes: Iterable[Scope],
) -> tuple[dict[tuple[str, str], int], dict[tuple[str, str], int]]:
    """Each memory namespace's rows of its private and shared scopes together, which its
    one coded copy clusters (`methods.build_scope`), and of its chunks, by (org,
    namespace)."""
    copies: dict[tuple[str, str], int] = defaultdict(int)
    chunks: dict[tuple[str, str], int] = {}
    for s in scopes:
        if s.at.kind != "memory":
            continue
        if s.scope in MEMORY_SCOPES:
            copies[s.org, s.namespace] += s.rows
        else:
            chunks[s.org, s.namespace] = s.rows
    return copies, chunks


async def _chunk_graph_rebuilt(
    served: Iterable[_Served],
    values: Mapping[tuple[str, IndexSpec], index_state.SlotValues | None],
) -> set[tuple[str, str, str]]:
    """The memory scopes, by (org, namespace, scope), a set of `hnsw` on which builds the
    namespace's chunk graph again beside its own, as the set plans it (`methods.plan`,
    `methods.Switch.followers`): neither memory scope asks for a graph before it, or the
    chunk graph's build failed. Only a scope no graph serves is planned: a set of `hnsw`
    there plans no move, so reads nothing more."""
    out: set[tuple[str, str, str]] = set()
    for v in served:
        s = v.scope
        if s.at.kind != "memory" or s.scope not in MEMORY_SCOPES or v.serving == "hnsw":
            continue
        if (found := values.get((s.org, MEMORY_INDEX))) is None:
            continue
        change = await methods.plan(
            s.org,
            s.namespace,
            "memory",
            s.scope,
            "hnsw",
            clear=False,
            spec=MEMORY_INDEX,
            values=found,
        )
        if CHUNKS_SCOPE in change.followers:
            out.add((s.org, s.namespace, s.scope))
    return out


class _Ivf(NamedTuple):
    """What a scope's report weighs of `ivf` (`report.ScopeFacts`), and a documents or
    memory shadow's copy rows by label set (`_Judged.sets`)."""

    routed: _Routed
    clustered_sets: tuple[report.SetClusters, ...] | None
    settable: bool
    refused: report.GraphRefusal | None
    build_clusters: int
    build_sets: tuple[report.SetClusters, ...] | None
    sets: Mapping[int, int] | None


def _ivf_of(
    v: _Served,
    routes: Mapping[Route, _Routed],
    *,
    copy_rows: int,
    dims: int,
    t: report.Thresholds,
    refusal: report.GraphRefusal | None,
    shadow_sets: Mapping[ShadowKey, Mapping[int, int]],
    shadows_settable: Mapping[VectorClass, bool],
) -> _Ivf:
    """The `ivf` facts of a scope: the generation it reads (`_routes`), whether a set of
    `ivf` would serve it, the class's `refusal` of it, and what a build of its
    `copy_rows` vectors of `dims` dimensions trains (`_ivf_build`). A documents or memory
    shadow's are read set by set (`shadow_sets`), and a set of its `ivf` is refused with
    `fleet_upgrading` until `shadows_settable` says so of its class."""
    s = v.scope
    route = (s.cls, s.org, s.at.slot_namespace, _generation_slot(s))
    routed = routes.get(route, _Routed()) if v.generation else _Routed()
    settable = "ivf" in methods.SERVED[s.cls] and (s.cls, s.at.scope) not in rules.READ_ONLY
    refused = refusal if refusal in _IVF_REFUSALS else None
    sets = None
    clustered: tuple[report.SetClusters, ...] | None = None
    if _clustered_shadow(s):
        # A shadow below the scan threshold, whose sets the pass does not read, or whose
        # copy holds no row yet, trains no clusters: every read takes it whole.
        sets = shadow_sets.get((s.cls, s.org, s.namespace)) or {0: s.rows}
        # The label sets its serving generation clusters, at the rows they hold now.
        clustered = tuple((sets.get(r.set_id, 0), r.clusters) for r in routed.runs)
        if refused is None and not shadows_settable.get(s.cls, False):
            refused = "fleet_upgrading"
    built = _ivf_build(s.cls, copy_rows, dims, t, sets) if settable else (0, None)
    return _Ivf(routed, clustered, settable, refused, *built, sets)


def _ivf_build(
    cls: VectorClass,
    rows: int,
    dims: int,
    t: report.Thresholds,
    sets: Mapping[int, int] | None,
) -> tuple[int, tuple[report.SetClusters, ...] | None]:
    """The clusters an `ivf` build of `rows` vectors of `dims` dimensions trains, as the
    method op's dry run counts them, and the label sets they cluster: no clusters below
    the scan threshold, where the copy reads as one cluster. A derived shadow's
    (`sets`, its rows by label set) are trained within each set that holds the threshold
    (`reference.clustered_sets`), and its other sets, set 0 among them, are read whole;
    every other scope's clusters no sets (None)."""
    scan_rows, target = t.scan_rows[cls], settings.vector_ivf_target_cluster_rows
    if sets is not None:
        built = reference.clustered_sets(sets, dim=dims, scan_rows=scan_rows, target=target)
        return sum(k for _n, k in built), built
    found = reference.clusters("ivf", rows=rows, dim=dims, scan_rows=scan_rows, target=target)
    return found or 0, None


def _unit_scope(s: Scope) -> str:
    """The scope of the build unit whose graph serves a scope: a memory scope's own, the
    namespace's ('') for every other class and for memory's chunks, whose index builds the
    namespace whole."""
    return s.scope if s.cls == "memory" and s.scope in MEMORY_SCOPES else ""


def _told_graph(j: _Judged) -> GraphUnit | None:
    """The graph a scope the pass tells `hnsw` would build; None for a scope told no
    graph."""
    return j.unit if "hnsw" in j.judgement.recommended else None


def _told_router(j: _Judged) -> GraphUnit | None:
    """The build unit a set of `ivf` on a scope the pass tells it is weighed as: the
    scope's graph unit, with no chunk graph built again, which only a set of `hnsw`
    builds; None for a scope told no clusters."""
    return j.unit._replace(chunks=False) if "ivf" in j.judgement.recommended else None


async def _withhold_refused(
    judged: list[_Judged],
    t: report.Thresholds,
    indexes: Mapping[IndexSpec, _GraphIndex],
) -> list[_Judged]:
    """`judged`, with each scope told `hnsw` or `ivf` judged again where the set refuses
    its graph for the part budget (`_part_refusals`), or its graph or its router for the
    memory budget or the org's share of it beside the graphs already held
    (`_budget_refusals`): that method is withheld and the refusal named, the part
    budget's first, which the set meets first. A graph refused for its parts is not
    weighed."""
    graphs = {k for j in judged if (k := _told_graph(j)) is not None}
    no_parts = await _part_refusals(graphs)
    routers = {
        k: _ivf_estimate(j).memory_bytes for j in judged if (k := _told_router(j)) is not None
    }
    no_graph, no_router = await _budget_refusals(graphs - no_parts, routers, indexes)
    out: list[_Judged] = []
    for j in judged:
        f = j.facts
        graph = _told_graph(j)
        if graph in no_parts:
            f = replace(f, graph_refused="part_budget")
        elif graph in no_graph:
            f = replace(f, graph_refused="memory_budget")
        if _told_router(j) in no_router:
            f = replace(f, ivf_refused="memory_budget")
        if f is not j.facts:
            j = j._replace(facts=f, judgement=report.judge(f, t, j.prev))
        out.append(j)
    return out


def _writes(
    judged: Sequence[_Judged],
    shares: Mapping[int, float],
    slots: Mapping[tuple[str, str], Mapping[str, store.SlotRow]],
    now: datetime,
) -> list[ReportSlot]:
    """Both slots of each scope due this pass (`_due`), with the pass's detail."""
    out: list[ReportSlot] = []
    for i, j in enumerate(judged):
        s, verdict = j.scope, j.judgement
        held = slots.get((s.org, s.at.slot_namespace), {})
        if not _due(held, j, now):
            continue
        detail = json.dumps(_detail(j, shares[i], now), sort_keys=True, separators=(",", ":"))
        for kind, value in (
            (store.THRESHOLD, verdict.state),
            (store.NOT_HELPING, report.OPEN if verdict.not_helping else report.CLEAR),
        ):
            slot = store.slot(kind, s.cls, s.at.slot_scope)
            out.append(ReportSlot(s.org, s.at.slot_namespace, s.cls, slot, value, detail))
    return out


def _detail(judged: _Judged, scan_share: float, now: datetime) -> dict[str, Any]:
    """What both of a scope's slots record of the pass. A mirror's method is fixed: it
    carries no recommendation and no cost."""
    f, j = judged.facts, judged.judgement
    return {
        "vector_class": f.cls,
        "namespace": f.namespace,
        "scope": f.scope,
        "scope_kind": f.kind,
        "configured": f.configured,
        "serving": f.serving,
        "pending_build": f.pending_build,
        "graph_refused": j.graph_refused,
        "share": j.share,
        "binding": j.binding,
        "recommended": list(j.recommended),
        "projected_p95_ms": j.projected_p95_ms,
        "cpu_ms_per_search": j.cpu_ms_per_search,
        "filtered_share": j.filtered_share,
        "reads": f.reads,
        "scope_vectors": f.rows,
        "rate_source": f.rate_source,
        "scan_cpu_share": scan_share,
        "rarely_served": j.rarely_served,
        "cost": _cost(judged),
        "evaluated_at": now.isoformat(),
    }


def _levels(judged: Iterable[_Judged]) -> thresholds.Levels:
    share: dict[tuple[str, str], float] = {}
    rows: dict[tuple[str, str], int] = defaultdict(int)
    not_helping: dict[str, int] = dict.fromkeys(VECTOR_CLASSES, 0)
    for j in judged:
        key = (j.facts.cls, j.facts.serving)
        share[key] = max(share.get(key, 0.0), j.judgement.share)
        rows[key] += j.facts.rows
        not_helping[j.facts.cls] += j.judgement.not_helping
    return thresholds.Levels(share, dict(rows), not_helping)


async def run_pass() -> dict[str, int]:
    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER) as rec:
        counts = await run_once()
        if counts:  # a pass that stood aside for another's lease declares none
            pass_context.public_counts(**counts)
        rec.outcome = counts
    return counts

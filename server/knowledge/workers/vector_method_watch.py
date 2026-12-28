"""Judges every vector scope against its serving method's threshold and writes the
threshold report's slots. Each pass sizes every vector scope, counts its vector reads and
its write-time conflict check from the last hour of the ledger, judges it
(`domain.vector_method_report`), and writes its `threshold` and `not_helping` slots where
they changed or are an hour old. It changes no method: an admin does, from the report.

A scope is reported under the address its control sets it by. A mirror's rows go under
the namespace that owns it, with scope `mirror`, its slots kept under the mirror's own
name; a derived shadow's go under its target, with scope `derived`, slots and all. A code
store's rows have no control of their own and are left out. Memory's `chunks` scope
follows the method of the memory scopes and no set writes it, so no recommendation names
`hnsw` for it. A scope serving `ivf` is judged by the clusters and probes its serving
generation's `generation` row records.

A recommendation names the class's scan as it reads (`codes_first` where the base column
carries a codec, else `exact`), and never `hnsw` where `knowledge.vector_search_set`
would refuse the graph: every index turned off, a process below the migration a set of
it waits for, a ClickHouse release below the floor or unread, or a graph past the memory
budget or the org's share of it beside the graphs already held. The slot names the
refusal in `graph_refused` instead. `ivf` is never named with every index off or below
the set's migration; a graph in place does not hold it back, since a move to it keeps the
graph serving until its recall check passes. A set weighs a namespace's document graph by
its live chunks of the serving model, a memory scope's graph, which a build unit of its
own fills, by the rows its build copies, and a graph of another class by the live rows of
its base tables a build copies; the pass weighs them so, and reads them only for a scope
it would tell `hnsw`. Each class's method rows, graph
figures and widths are read from its own index (`state_spec`). A scope whose own set chose
a method that serves nothing yet names its phase in `pending_build` and is told nothing
else: a graph still to build, or a move whose recall check has not passed; a set changes
nothing then, but for a failed build or move, which a set starts again.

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
from server.core.vectors.index import budget, methods, thresholds
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import VECTOR_CLASSES, Method, VectorClass
from server.core.vectors.index.domain import IndexSpec, ReportSlot
from server.embedding import get_embedder
from server.identity.app import retention_stamp
from server.knowledge.domain import vector_method_reference as reference
from server.knowledge.domain import vector_method_report as report
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import mirrors
from server.knowledge.store import vector_index as chunk_index
from server.knowledge.store import vector_method_watch as store
from server.memory.app import class_index_build
from server.memory.app import vector_index_build as memory_vector_index_build
from server.memory.domain.vector_index import INDEX_SPECS, state_spec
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
# The graph refusals that refuse a set of `ivf` too: its router needs the memory budget,
# and the set waits for the same migration.
_IVF_REFUSALS: Final[frozenset[report.GraphRefusal]] = frozenset({"indexes_off", "fleet_upgrading"})

ScopeKey = tuple[VectorClass, str, str, str]  # (class, org, namespace, scope)
# (class, org, namespace, scope): one graph build unit, a memory scope's own or, for
# every other class, the namespace's (scope '').
GraphKey = tuple[VectorClass, str, str, str]
_CLASS_OF: Final[Mapping[str, VectorClass]] = {c: c for c in VECTOR_CLASSES}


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


async def _graph_rows(keys: Sequence[GraphKey]) -> list[int]:
    """The rows of each build unit's graph as the set prices it: the namespace's live
    document chunks of the serving model, those not past their expiry where its chunks
    expire, read under the size reads' bounds; a memory scope's graph's rows its build
    copies (`vector_index_build.graph_rows`); another class's graph's live rows of its
    base tables a build copies (`class_index_build.graph_rows`)."""
    docs = {(org, ns) for cls, org, ns, _ in keys if cls == "documents"}
    days = await retention_stamp.index_ttl_days(DOCUMENT_INDEX.index_table, docs) if docs else {}
    model = get_embedder().model_name
    return await bounded_gather(
        _STATE_READS,
        [
            chunk_index.live_chunks(
                org, ns, model=model, days=days[org, ns], settings=store.SIZE_SETTINGS
            )
            if cls == "documents"
            else memory_vector_index_build.graph_rows(org, ns, scope, chunks=False)
            if cls == "memory"
            else class_index_build.graph_rows(cls, org, ns)
            for cls, org, ns, scope in keys
        ],
    )


async def _namespace_refusals(
    keys: Collection[GraphKey], widths: Mapping[IndexSpec, int]
) -> dict[GraphKey, report.GraphRefusal]:
    """The refusal of each build unit's graph on its own size, as
    `knowledge.vector_search_set` weighs it: its rows (`_graph_rows`) at its index's
    width (`widths`) past the memory budget or the org's share of it beside the graphs
    already held (`budget.refusal`). A graph that fits is left out."""
    if not keys:
        return {}
    ordered = sorted(keys)
    rows = await _graph_rows(ordered)
    sized = [
        budget.BuildRequest(org, ns, cls, rows=n, dim=widths[state_spec(cls)])
        for (cls, org, ns, _), n in zip(ordered, rows, strict=True)
    ]
    passed = await bounded_gather(
        _STATE_READS, [budget.refusal(b, specs=INDEX_SPECS) for b in sized]
    )
    return {key: "memory_budget" for key, setting in zip(ordered, passed, strict=True) if setting}


def _pending_build(state: methods.MethodState, *, graphed: bool) -> report.PendingBuild | None:
    """The phase of the method the scope's own set chose, while it serves nothing yet: a
    move to a scan or to clusters whose recall check has not passed (`moving`, under an
    override or a cleared one alike, since its `build` row is the set's), or, where a
    graph can serve the scope (`graphed`), the graph its `method` row set. A set of the
    same method changes nothing then. None otherwise, and on a failed build or move, which
    a set starts again."""
    if state.reason == "moving":
        return "moving"
    if not graphed or state.source != "override" or state.configured != "hnsw":
        return None
    if state.serving == "hnsw":  # a graph serves: the one it replaces, until its swap
        return None
    match state.phase:
        case "queued" | "building" | "held" as phase:
            return phase
    return None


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
    orgs: Collection[str],
) -> dict[tuple[str, IndexSpec], index_state.SlotValues | None]:
    """Each org's slot values of each index whose state table holds a class's method rows
    (`state_spec`), read `_STATE_READS` at a time."""
    keys = [(org, spec) for org in orgs for spec in store.STATE_SPECS]
    found = await bounded_gather(
        _STATE_READS, [index_state.slot_values(spec, org) for org, spec in keys]
    )
    return dict(zip(keys, found, strict=True))


async def _loaded(org: str, spec: IndexSpec) -> dict[tuple[str, str], int]:
    """The loaded bytes each build unit's graphs record as its own, of one index, by
    (namespace, scope)."""
    found = await index_state.org_build_states(spec, org)
    return {(s.namespace, s.scope): b for s in found if (b := s.loaded_bytes()) is not None}


async def _loaded_by(
    keys: Collection[tuple[str, IndexSpec]],
) -> dict[tuple[str, IndexSpec], dict[tuple[str, str], int]]:
    """`_loaded` of each (org, index), read `_STATE_READS` at a time."""
    ordered = sorted(keys, key=lambda k: (k[0], k[1].state_table))
    found = await bounded_gather(_STATE_READS, [_loaded(org, spec) for org, spec in ordered])
    return dict(zip(ordered, found, strict=True))


async def _routes() -> dict[tuple[VectorClass, str, str], tuple[int, int]]:
    """The clusters of each namespace's serving `ivf` generation of each class that
    serves `ivf`, by (class, org, namespace), and the probes its reads take, the larger of
    the settings' and its build's recall check's, from its namespace-wide `generation`
    row, which one build of a memory namespace's clusters writes for both its scopes
    (`methods.build_scope`)."""
    probes = settings.vector_ivf_probes
    out: dict[tuple[VectorClass, str, str], tuple[int, int]] = {}
    for cls in (c for c in VECTOR_CLASSES if "ivf" in methods.SERVED[c]):
        for r in await index_state.read_slots(state_spec(cls), [methods.slot("generation", cls)]):
            if methods.generation_of(str(r["value"] or "")):
                out[cls, str(r["org"]), str(r["namespace"])] = (
                    int(r["detail"].get("clusters") or 0),
                    max(probes, int(r["detail"].get("probes") or 0)),
                )
    return out


async def _widths() -> dict[IndexSpec, int]:
    """The vector width of each index that holds a class's graph: the declared one, else
    the embedder's."""
    found = await asyncio.gather(*(index_state.declared_width(spec) for spec in store.STATE_SPECS))
    return {
        spec: width or settings.embedding_dim
        for spec, width in zip(store.STATE_SPECS, found, strict=True)
    }


def _dry_run(method: Method, cls: VectorClass, rows: int, dims: int) -> reference.DryRun:
    """What a set of `method` costs a scope of `rows` vectors of `dims` dimensions with
    no graph or clusters yet, as the method op's dry run figures it (`reference.dry_run`)."""
    scope = reference.Scope(
        cls=cls,
        scope="",
        rows=rows,
        written_7d=0,
        dim=dims,
        quantization=vector_index_ddl.quantization(dims),
        connections=vector_index_ddl.MAX_CONNECTIONS,
        own_parts=0,
        table_parts=0,
        dead_rows_share=0.0,
        dead_rows_seconds=None,
        expiry_days=0,
        ttl_grace_s=0,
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


def _cost(j: _Judged) -> dict[str, int] | None:
    """What a change to the first recommended method takes: the graph's or the clusters'
    estimate of the scope's rows; None for a scan, which builds nothing, and with no
    recommendation."""
    verdict = j.judgement
    first = verdict.recommended[0] if verdict.listed and verdict.recommended else None
    if first == "hnsw":
        return j.estimate.model_dump()
    if first == "ivf":
        return _estimate(_dry_run("ivf", j.facts.cls, j.facts.rows, j.width)).model_dump()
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
    # A graph of the scope's rows, as a dry run of `hnsw` figures it.
    estimate: report.BuildEstimate
    # The vector width of the scope's plane.
    width: int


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
    sized = await store.scope_rows(model=get_embedder().model_name)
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
    values = await _values({s.org for s in scopes})
    no_graph = await _refused_graphs()
    widths = await _widths()
    served = _served(scopes, values, graphs)
    graphed = {(v.scope.org, state_spec(v.scope.cls)) for v in served if v.graph is not None}
    loaded = await _loaded_by(graphed)
    routes = await _routes() if any(v.serving == "ivf" for v in served) else {}
    judged: list[_Judged] = []
    now = utc_now()
    for v in served:
        s, at, graph = v.scope, v.scope.at, v.graph
        spec = state_spec(s.cls)
        rows = graph.rows if graph is not None else s.rows
        n, filtered = reads.get((s.cls, s.org, at.slot_namespace, at.slot_scope), (0, 0))
        width = widths[spec]
        est = _estimate(_dry_run("hnsw", s.cls, rows, width))
        loaded_bytes = 0
        if graph is not None:
            held = loaded[s.org, spec].get((s.namespace, _unit_scope(s)))
            loaded_bytes = est.memory_bytes if held is None else held
        route = (s.cls, s.org, s.namespace)
        clusters, probes = routes.get(route, (0, 0)) if v.generation else (0, 0)
        ivf_settable = (
            "ivf" in methods.SERVED[s.cls]
            and at.kind == "namespace"
            and no_graph.get(s.cls) not in _IVF_REFUSALS
        )
        f = report.ScopeFacts(
            org=s.org,
            namespace=at.namespace,
            cls=s.cls,
            scope=at.scope,
            kind=at.kind,
            configured=v.configured,
            serving=v.serving,
            scan=methods.class_scan(s.cls),
            graphed=s.graphed and "hnsw" in methods.SERVED[s.cls],
            graph_refused=no_graph.get(s.cls),
            rows=rows,
            graph_built=v.serving == "hnsw",
            pending_build=v.pending,
            ivf_settable=ivf_settable,
            reads=n,
            filtered=filtered,
            conflict_p95_ms=conflicts.get((s.org, s.namespace)) if s.scope == "private" else None,
            loaded_bytes=loaded_bytes,
            parts=graph.parts if graph is not None else 0,
            rebuild_s=float(est.build_seconds),
            model_bytes=est.memory_bytes,
            clusters=clusters,
            probes=probes,
            ivf_build_clusters=_ivf_build_clusters(s.cls, rows, width, t) if ivf_settable else 0,
            rate_source="ledger" if n >= report.MIN_READS else "default",
        )
        prev = _prev(slots.get((s.org, at.slot_namespace), {}), s.cls, at.slot_scope, now)
        judged.append(_Judged(s, f, prev, report.judge(f, t, prev), est, width))
    judged = await _withhold_refused(judged, t, widths)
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
    # The phase of the graph its own `method` row set, while it serves nothing yet.
    pending: report.PendingBuild | None
    # The `ivf` generation it reads; 0 for none.
    generation: int
    # Its graph's rows and parts while it serves `hnsw`.
    graph: store.Graph | None


def _served(
    scopes: Iterable[Scope],
    values: Mapping[tuple[str, IndexSpec], index_state.SlotValues | None],
    graphs: Mapping[ScopeKey, store.Graph],
) -> list[_Served]:
    """Each scope whose org's state was read, with its configured and serving method
    (`methods.method_from`): an unread state says nothing of the scope's method. A
    mirror's method is fixed: the class's scan. A search reads clusters only for a
    `method` row that names `ivf`, so a scope that follows an `ivf` class default serves
    the scan, whatever generation an earlier row left."""
    out: list[_Served] = []
    for s in scopes:
        found = values[s.org, state_spec(s.cls)]
        if found is None:
            continue
        if s.at.kind == "mirror":
            scan = methods.class_scan(s.cls)
            out.append(_Served(s, scan, scan, None, 0, None))
            continue
        state = methods.method_from(found, s.namespace, s.cls, s.scope)
        serving, generation = state.serving, state.generation
        if serving == "ivf" and state.source == "default":
            serving, generation = methods.class_scan(s.cls), 0
        graph = graphs.get((s.cls, s.org, s.namespace, s.scope)) if serving == "hnsw" else None
        pending = _pending_build(state, graphed=s.graphed)
        out.append(_Served(s, state.configured, serving, pending, generation, graph))
    return out


def _ivf_build_clusters(cls: VectorClass, rows: int, dims: int, t: report.Thresholds) -> int:
    """The clusters an `ivf` build of `rows` vectors of `dims` dimensions trains, as the
    method op's dry run counts them; 0 below the scan threshold, where the copy reads as
    one cluster."""
    found = reference.clusters(
        "ivf",
        rows=rows,
        dim=dims,
        scan_rows=t.scan_rows[cls],
        target=settings.vector_ivf_target_cluster_rows,
    )
    return found or 0


def _unit_scope(s: Scope) -> str:
    """The scope of the build unit whose graph serves a scope: a memory scope's own, the
    namespace's ('') for every other class."""
    return s.scope if s.cls == "memory" else ""


def _told_graph(j: _Judged) -> GraphKey | None:
    """The graph build unit of a scope the pass tells `hnsw`; None for a scope told no
    graph."""
    s = j.scope
    told = "hnsw" in j.judgement.recommended
    return (s.cls, s.org, s.namespace, _unit_scope(s)) if told else None


async def _withhold_refused(
    judged: list[_Judged],
    t: report.Thresholds,
    widths: Mapping[IndexSpec, int],
) -> list[_Judged]:
    """`judged`, with each scope told `hnsw` judged again where its graph's own size is
    refused (`_namespace_refusals`): the graph is withheld and the refusal named."""
    told = {k for j in judged if (k := _told_graph(j)) is not None}
    refusals = await _namespace_refusals(told, widths)
    out: list[_Judged] = []
    for j in judged:
        key = _told_graph(j)
        why = refusals.get(key) if key is not None else None
        if why is not None:
            f = replace(j.facts, graph_refused=why)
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

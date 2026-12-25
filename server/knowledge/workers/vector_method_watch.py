"""The vector method threshold watch. Each pass sizes every vector scope, counts its
vector reads and its write-time conflict check from the last hour of the ledger, judges
it against its serving method's threshold (`domain.vector_method_report`), and writes its
`threshold` and `not_helping` slots where they changed or are an hour old. It changes no
method: an admin does, from the report.

A scope is reported under the address its control sets it by. A mirror's rows go under
the namespace that owns it, with scope `mirror`, its slots kept under the mirror's own
name; a derived shadow's go under its target, with scope `derived`, slots and all. A code
store's rows have no control of their own and are left out, as is a scope serving a
method no share is measured for (`ivf`). Memory's `chunks` scope has no graph table, so
no recommendation names `hnsw` for it.

A recommendation never names `hnsw` where a graph would be refused on the facts
`knowledge.vector_search_set` refuses it on (a ClickHouse release below the floor, a
process below the index's migration, a chunk retention, a namespace below the graph
minimum), `codes_first` where it reads as `exact`, nor a graph the scope's own row
already set that is still to serve.
"""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.auth.machines import fleet_at
from server.core import leases, naming, org_registry
from server.core.background import bounded_gather
from server.core.ch import get_client, set_query_tag
from server.core.datetimes import utc_now
from server.core.error_summary import error_summary
from server.core.repo_base import _CHClient
from server.core.schema import preflight, vector_index_ddl
from server.core.vectors.index import budget, methods, thresholds
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import VECTOR_CLASSES, Method, VectorClass
from server.core.vectors.index.domain import ReportSlot
from server.identity.app import retention_stamp
from server.knowledge.domain import vector_method_reference as reference
from server.knowledge.domain import vector_method_report as report
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import mirrors
from server.knowledge.store import vector_method_watch as store
from server.memory.domain.vector_index import MEMORY_INDEX, state_spec
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "knowledge_vector_method_watch"
LEASE: Final = "vector_method_watch"
LEASE_TTL_S: Final = 600.0
# Inside the lease's work share (0.4 of its TTL).
MAX_PASS_SECONDS: Final = 200
# The ledger window the rates and the conflict check's p95 are read over.
WINDOW_S: Final = 3600
# The orgs' state reads in flight at once.
_STATE_READS: Final = 8

ScopeKey = tuple[VectorClass, str, str, str]  # (class, org, namespace, scope)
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
    )


async def _graph_memory(ch: _CHClient | None) -> int:
    """The bytes one org's graphs may take: 0 with every index off."""
    if budget.switched_off():
        return 0
    return int(await budget.limit_bytes(ch=ch) * settings.vector_index_memory_org_share_max)


async def _refused_graphs(ch: _CHClient) -> set[VectorClass]:
    """The classes whose graphs are refused everywhere now, on the facts
    `knowledge.vector_search_set` refuses `hnsw` on: every graph class while the oldest
    ClickHouse replica is below Loom's floor or cannot be asked, each while a live process
    is below its index's migration, and documents under the deployment's chunk
    retention."""
    try:
        floor = preflight.floor_refusal(await preflight.oldest_replica_version(ch))
    except Exception as e:  # noqa: BLE001 — an unread release refuses graphs, never fails the pass
        log.warning("vector method watch: ClickHouse release unread: %s", error_summary(e))
        floor = "unread"
    out: set[VectorClass] = set()
    for cls in VECTOR_CLASSES:
        if "hnsw" in methods.SERVED[cls] and (
            floor or not await fleet_at(ch, state_spec(cls).migration)
        ):
            out.add(cls)
    if settings.retention_chunks_days > 0:
        out.add("documents")
    return out


async def _retained(scopes: Iterable[Scope]) -> set[tuple[str, str]]:
    """The (org, namespace) of each namespace's documents under a retention of its own or
    its org's, which refuses its graph as `knowledge.vector_search_set` does."""
    keys = {
        (s.org, s.namespace) for s in scopes if s.cls == "documents" and s.at.kind == "namespace"
    }
    if not keys:
        return set()
    found = await retention_stamp.stamps(keys)
    return {k for k, st in found.items() if st.retention_days or st.org_retention_days}


def _offered(
    s: Scope,
    t: report.Thresholds,
    no_graph: Collection[VectorClass],
    retained: Collection[tuple[str, str]],
) -> frozenset[Method]:
    """The methods the scope could move to now: its class's served methods, less
    `codes_first` where the class's base column carries no codec (it reads as `exact`
    there), and less `hnsw` where no graph table holds the scope's rows or a graph is
    refused: everywhere (`no_graph`), or for a namespace's documents below the graph
    minimum or under a retention, as `knowledge.vector_search_set` refuses it."""
    out = set(methods.SERVED[s.cls])
    if methods.class_scan(s.cls) == "exact":
        out.discard("codes_first")
    refused_here = s.cls == "documents" and (
        s.rows < t.min_rows or (s.org, s.namespace) in retained
    )
    if not s.graphed or s.cls in no_graph or refused_here:
        out.discard("hnsw")
    return frozenset(out)


def _pending_build(state: methods.MethodState) -> report.PendingBuild | None:
    """The phase of the graph the scope's own `method` row set, while it serves nothing
    yet: a set of `hnsw` changes nothing then. None otherwise, and on a failed build,
    which a set starts again."""
    if state.source != "override" or state.serving == "hnsw":
        return None
    phase = state.phase
    match phase:
        case "queued" | "building" | "held":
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
    later release's) is skipped."""
    out: dict[ScopeKey, tuple[int, int]] = {}
    for org, leg, n in legs:
        parts = leg.rsplit("|", 6)
        cls = _CLASS_OF.get(parts[1]) if len(parts) == 7 else None
        at = None if cls is None else address(cls, org, parts[0], parts[2], owners)
        if cls is None or at is None:
            continue
        key: ScopeKey = (cls, org, at.slot_namespace, at.slot_scope)
        reads, filtered = out.get(key, (0, 0))
        out[key] = (reads + n, filtered + (n if parts[5] != "-" else 0))
    return out


async def _values(
    orgs: Collection[str],
) -> dict[tuple[str, bool], index_state.SlotValues | None]:
    """Each org's slot values, of memory's state table (True) and of the chunk one, read
    `_STATE_READS` at a time."""
    keys = [(org, memory) for org in orgs for memory in (True, False)]
    found = await bounded_gather(
        _STATE_READS,
        [index_state.slot_values(MEMORY_INDEX if m else DOCUMENT_INDEX, org) for org, m in keys],
    )
    return dict(zip(keys, found, strict=True))


async def _loaded(org: str, memory: bool, ch: _CHClient | None) -> dict[str, int]:
    """The loaded bytes each namespace's graphs record as its own, of one plane."""
    spec = MEMORY_INDEX if memory else DOCUMENT_INDEX
    found = await index_state.org_build_states(spec, org, ch=ch)
    return {s.namespace: b for s in found if (b := s.loaded_bytes()) is not None}


def _estimate(rows: int, dims: int) -> reference.Estimate:
    return reference.estimate(
        chunks=rows,
        dims=dims,
        quantization=vector_index_ddl.quantization(dims),
        connections=vector_index_ddl.MAX_CONNECTIONS,
    )


def _cost(j: report.Judgement, rows: int, dims: int) -> dict[str, int] | None:
    """What a change to the first recommended method takes: an HNSW index's estimate;
    None for a scan, which builds nothing, and with no recommendation."""
    if j.listed and j.recommended and j.recommended[0] == "hnsw":
        return _estimate(rows, dims)._asdict()
    return None


def _prev(rows: Mapping[str, store.SlotRow], cls: VectorClass, scope: str) -> report.Prev:
    held = rows.get(store.slot(store.THRESHOLD, cls, scope))
    hurt = rows.get(store.slot(store.NOT_HELPING, cls, scope))
    state: report.ReportState = "clear"
    match held.value if held is not None else "":
        case "report":
            state = "report"
        case "over":
            state = "over"
    return report.Prev(state, hurt is not None and hurt.value == report.OPEN)


def _due(rows: Mapping[str, store.SlotRow], j: _Judged, now: datetime) -> bool:
    """Whether the scope's slots are written this pass: its state or its advice (the
    methods recommended, the phase of a graph still to serve) changed, so a set shows at
    the next pass, or its slots exist and are `report.REWRITE_S` old. A scope never
    listed holds none."""
    s, verdict = j.scope, j.judgement
    if (verdict.state, verdict.not_helping) != (j.prev.state, j.prev.not_helping):
        return True
    held = [
        r
        for k in (store.THRESHOLD, store.NOT_HELPING)
        if (r := rows.get(store.slot(k, s.cls, s.at.slot_scope))) is not None
    ]
    advice = {"recommended": list(verdict.recommended), "pending_build": j.facts.pending_build}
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
    dims: int


async def run_once(*, ch: _CHClient | None = None) -> dict[str, int]:
    """One pass under the watch's lease; {} when another process holds it."""
    async with leases.holding(LEASE, ttl_s=LEASE_TTL_S, ch=ch) as held:
        if not held:
            thresholds.record_levels(None)
            return {}
        return await _pass(ch)


async def _pass(ch: _CHClient | None) -> dict[str, int]:
    t = _thresholds(await _graph_memory(ch))
    refused = await org_registry.work_refused()
    sizes = list(org_registry.taken(await store.scope_rows(ch=ch), refused, lambda s: s.org))
    keys = [(s.org, s.namespace) for s in sizes if naming.is_mirror_name(s.namespace)]
    owners = await mirrors.owners_of(keys, live_only=True, ch=ch)
    scopes = _scopes(sizes, owners)
    graphs = await store.graph_rows(ch=ch)
    namespace_graphs = _namespace_graph_rows(graphs)
    reads = _reads(await store.ledger_legs(window_s=WINDOW_S, ch=ch), owners)
    conflicts = await store.conflict_p95(window_s=WINDOW_S, ch=ch)
    slots: dict[tuple[str, str], dict[str, store.SlotRow]] = defaultdict(dict)
    for r in await store.report_slots(ch=ch):
        slots[r.org, r.namespace][r.slot] = r
    values = await _values({s.org for s in scopes})
    no_graph = await _refused_graphs(ch or get_client())
    retained = set() if "documents" in no_graph else await _retained(scopes)
    widths = {
        True: await index_state.declared_width(MEMORY_INDEX, ch=ch) or settings.embedding_dim,
        False: await index_state.declared_width(DOCUMENT_INDEX, ch=ch) or settings.embedding_dim,
    }
    loaded: dict[tuple[str, bool], dict[str, int]] = {}
    judged: list[_Judged] = []
    for s in scopes:
        memory = s.cls == "memory"
        found = values[s.org, memory]
        if found is None:  # an unread state says nothing of the scope's method
            continue
        at = s.at
        state = methods.method_from(found, s.namespace, s.cls, s.scope)
        configured, serving = state.configured, state.serving
        pending = _pending_build(state) if s.graphed else None
        if at.kind == "mirror":
            configured = serving = methods.class_scan(s.cls)
            pending = None
        if serving not in report.JUDGED:  # no share is measured for it (`JUDGED`)
            continue
        graph = graphs.get((s.cls, s.org, s.namespace, s.scope)) if serving == "hnsw" else None
        rows = graph.rows if graph is not None else s.rows
        n, filtered = reads.get((s.cls, s.org, at.slot_namespace, at.slot_scope), (0, 0))
        dims = widths[memory]
        est = _estimate(rows, dims)
        loaded_bytes = 0
        if graph is not None:
            if (s.org, memory) not in loaded:
                loaded[s.org, memory] = await _loaded(s.org, memory, ch)
            held = loaded[s.org, memory].get(s.namespace)
            loaded_bytes = (
                est.memory_bytes if held is None else _part_of(held, s, graph, namespace_graphs)
            )
        f = report.ScopeFacts(
            org=s.org,
            namespace=at.namespace,
            cls=s.cls,
            scope=at.scope,
            kind=at.kind,
            configured=configured,
            serving=serving,
            offered=_offered(s, t, no_graph, retained),
            rows=rows,
            graph_built=serving == "hnsw",
            pending_build=pending,
            reads=n,
            filtered=filtered,
            conflict_p95_ms=conflicts.get((s.org, s.namespace)) if s.scope == "private" else None,
            loaded_bytes=loaded_bytes,
            parts=graph.parts if graph is not None else 0,
            rebuild_s=float(est.build_seconds),
            model_bytes=est.memory_bytes,
            rate_source="ledger" if n >= report.MIN_READS else "default",
        )
        prev = _prev(slots.get((s.org, at.slot_namespace), {}), s.cls, at.slot_scope)
        judged.append(_Judged(s, f, prev, report.judge(f, t, prev), dims))
    shares = report.scan_cpu_shares(
        {
            i: j.judgement.cpu_ms_per_search * report.reads_per_hour(j.facts, WINDOW_S)
            for i, j in enumerate(judged)
        }
    )
    writes = _writes(judged, shares, slots, utc_now())
    if writes:
        await store.write_slots(writes, ch=ch)
    thresholds.record_levels(_levels(judged))
    return {
        "scopes": len(judged),
        "listed": sum(j.judgement.listed for j in judged),
        "written": len(writes) // 2,
    }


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
        detail = json.dumps(
            _detail(j.facts, verdict, shares[i], j.dims, now), sort_keys=True, separators=(",", ":")
        )
        for kind, value in (
            (store.THRESHOLD, verdict.state),
            (store.NOT_HELPING, report.OPEN if verdict.not_helping else report.CLEAR),
        ):
            slot = store.slot(kind, s.cls, s.at.slot_scope)
            out.append(ReportSlot(s.org, s.at.slot_namespace, s.cls, slot, value, detail))
    return out


def _namespace_graph_rows(
    graphs: Mapping[ScopeKey, store.Graph],
) -> dict[tuple[VectorClass, str, str], int]:
    """The graph rows of each (class, org, namespace), its scopes summed."""
    out: dict[tuple[VectorClass, str, str], int] = defaultdict(int)
    for (cls, org, namespace, _), g in graphs.items():
        out[cls, org, namespace] += g.rows
    return out


def _part_of(
    held: int,
    s: Scope,
    graph: store.Graph,
    namespace_graphs: Mapping[tuple[VectorClass, str, str], int],
) -> int:
    """A memory scope's part of its namespace's loaded bytes, by its share of the
    namespace's graph rows: one build fills both scopes' partitions."""
    if s.cls != "memory":
        return held
    total = namespace_graphs.get((s.cls, s.org, s.namespace), 0)
    return held * graph.rows // total if total else held


def _detail(
    f: report.ScopeFacts, j: report.Judgement, scan_share: float, dims: int, now: datetime
) -> dict[str, Any]:
    """What both of a scope's slots record of the pass. A mirror's method is fixed: it
    carries no recommendation and no cost."""
    return {
        "vector_class": f.cls,
        "namespace": f.namespace,
        "scope": f.scope,
        "scope_kind": f.kind,
        "configured": f.configured,
        "serving": f.serving,
        "pending_build": f.pending_build,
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
        "cost": _cost(j, f.rows, dims),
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

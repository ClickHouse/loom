"""A document vector search's read plan, and its read through a namespace's vector index.

**The plan.** Each namespace of a request is ranked by its method, from one read of the
org's slots (`methods.method_from`): `exact` and `codes_first` by their scan of
`loom.chunks`, `hnsw` through its graph. A scan is named as it reads: `codes_first`
reads full precision, and is named `exact`, while the codes do not apply to the table.
A graph is read only where it can return the request's page whole; every other
namespace whose method is `hnsw` is ranked by its scan, the class's scan method, and
named with the reason:

- the request asks for brute force (`requested`: every namespace takes the exact scan),
  reads a past record time (`version_resolved`) or hidden chunks (`filtered`);
- the graph is not built (`building`);
- no `ready` row vouches for it (`unverified`), a replica of the cluster has not loaded
  it since that replica started or missed it in its cache since (`cold`, as the build's
  warm-ups record it: `server/core/vectors/index/warm.py`), a source of the namespace is
  withheld (`filtered`), or this process saw a read of it fail (`failed`) or pass
  `vector_index_read_timeout_ms` (`cold`) in the last 30 s;
- the request needs more candidates than `vector_index_candidate_ceiling` (`page_size`);
- the label removals the request does not hold leave less than
  `vector_filter_postfilter_min_share` of the graph's rows (`permission`), or the
  request's filters keep less than that of what the removals leave (`filtered`), each
  by a count of the namespace's chunk rows, the graph's own unit, that stops at a
  quarter second and is kept a minute;
- the rows the graphs rescore pass the bound (`merging`).

A namespace whose `hnsw` is the class default, with no `method` row, is ranked by its
scan with no reason: a build begins only for a namespace whose `method` row says `hnsw`
(`state.indexed_namespaces`), so no graph is planned for it.

A graph read under filters, or under removals the count says hide rows, asks for
`vector_filter_fetch_multiplier` times its candidates, at most the ceiling. Removals that
were not read name no entry to count: the read asks for its usual candidates under the
label predicate, and a page they leave short takes the refill and the fallback below.

The index proposes keys with exact distances, and `loom.chunks` decides what is
returned: the keyed read applies the leg's own scope, its filters and label predicate
included, so a wrong or stale index row can cost recall or a fallback and cannot add a
row. A filter is never put on the graph's own statement, which would turn the index
off.

**The read.** The candidate statement returns the nearest index rows of a group of
graph namespaces with their exact distances, each flagged when its version is retired.
The process drops the flagged rows and a key's second row and reads the nearest keys
from `loom.chunks` under the leg's scope: the page and some spare keys, divided by the
share of rows the plan expects the filters to keep, and once more the rest of the
candidates when that leaves the page short. Each row takes its distance from the
candidate statement. The page is whole when it is full, or when the index returned
fewer rows than asked for and every unflagged key was read. When a full page of live
rows is among the nearest candidates, every live chunk nearer than the last of them is
among those candidates too: an index row whose chunk is gone costs a spare key or a
fallback, never a miss. A filtered read whose page is short asks the graph once more at
the ceiling, where the rows its group rescores there stay under the bound, and reads
only the keys the first read did not; still short, or with no such refill, its
namespaces take their scan, named `filtered` (`permission` when only label removals
filter it). Fewer rows than asked for, and fewer than the builds counted when they
vouched for the indexes, are no page: the index table loses rows only by a partition
drop, so such an index is empty or being filled again, and the scan answers.

Each candidate statement has `vector_index_read_timeout_ms`. A read past it is
answered by the scan in the same request, with no second wait, and names its namespaces
`cold`: a graph that slow is being loaded. A process keeps the namespaces it skips in
memory and can lose them: the next read of a broken index fails again and is answered by
the scan.

A search one of whose namespaces read cold notes it for the request's ledger row
(`request_work.note_vector_fallback`), and the coverage of its documents leg says
`tier: cold` (`leg_tier`).
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import logging
import math
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Final, NamedTuple

from server.core import label_scope, request_work
from server.core.ch_errors import TIMEOUT_EXCEEDED_CODE, error_code
from server.core.error_summary import error_summary
from server.core.errors import BackendTimeoutError
from server.core.logging_config import log_value
from server.core.read_envelope import VectorLeg
from server.core.ttl_cache import TtlCache
from server.core.vectors.index import budget, methods, warm
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import Method, VectorClass
from server.core.vectors.index.methods import MethodState
from server.core.vectors.search_settings import codes_read
from server.knowledge.app import copy_freshness, search
from server.knowledge.domain.vector_index import (
    CANDIDATE_SPARE_KEYS,
    DOCUMENT_INDEX,
    ChunkKey,
    nearest_unretired,
)
from server.knowledge.store import source_candidates
from server.knowledge.store import vector_index as repo
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# The method word the answer's `vector_methods` names a scan by.
_LEGACY_METHODS: Final[Mapping[str, str]] = {"exact": vi.BRUTE_FORCE, "codes_first": vi.BRUTE_FORCE}


@dataclass
class Report:
    """What ranked the vector legs of one request, by namespace. A later leg over a
    namespace replaces the earlier one: a search that fetches a deeper page of the
    same namespaces serves that page alone."""

    # The path that ranked each searched namespace: its method, or the scan.
    ranked: dict[str, Method] = field(default_factory=dict)
    # Each namespace ranked otherwise than by its method, with the reason.
    skipped: dict[str, str] = field(default_factory=dict)

    def vector_methods(self) -> list[str]:
        """The methods as `vector_methods` names them: both scans as `brute_force`."""
        return sorted({_LEGACY_METHODS.get(m, m) for m in self.ranked.values()})

    def vector_index_skipped(self) -> list[tuple[str, str]]:
        return sorted(self.skipped.items())

    def legs(self) -> list[VectorLeg]:
        """One `coverage.legs[].vector` entry per namespace searched, by name."""
        return [
            VectorLeg(namespace=ns, method=method, skipped=self.skipped.get(ns))
            for ns, method in sorted(self.ranked.items())
        ]


_report: contextvars.ContextVar[Report | None] = contextvars.ContextVar(
    "loom_vector_index_report", default=None
)


@contextmanager
def reporting() -> Iterator[Report]:
    """Record what ranks every vector leg run inside the block, in the report it
    yields. Outside such a block a leg records nothing."""
    report = Report()
    token = _report.set(report)
    try:
        yield report
    finally:
        _report.reset(token)


@dataclass(frozen=True)
class LegPlan:
    """How one vector leg ranks one namespace."""

    namespace: str
    # The path the leg takes: `hnsw` through the graph, else the scan it names.
    method: Method
    # Why the namespace is not ranked by its method; None when it is.
    skipped: str | None = None
    # The candidates a graph leg asks for.
    count: int = 0
    # The reason a graph page left short by what filters the read falls to the scan with:
    # `filtered` under the request's filters, `permission` under label removals alone;
    # None when nothing filters the read, and a short page is a failed read.
    fallback: str | None = None
    # The share of the graph's rows the plan expects the filters and removals to keep.
    share: float = 1.0
    # The index rows the build counted when it vouched for the graph.
    rows: int = 0
    # The rows a read of `CANDIDATE_COUNT` candidates rescores, as the build recorded them.
    rescored: int = 0
    # Why a graph could not serve this read whatever the namespace's method: its filters
    # or label removals (`filtered`, `permission`) or a past record time
    # (`version_resolved`). None on a read its graph serves, post-filtered or not, on one
    # the plan took from a serving graph for any other reason, and when nothing would
    # keep the read from a graph. A scan runs no share count, so on a namespace a scan
    # serves any filter or removal counts.
    would_skip: str | None = None


@dataclass(frozen=True)
class Plan:
    """How one vector leg ranks its namespaces, one `LegPlan` each in the request's
    order."""

    legs: tuple[LegPlan, ...]

    def graph(self) -> tuple[LegPlan, ...]:
        """The legs read through a graph."""
        return tuple(leg for leg in self.legs if leg.method == "hnsw")

    def by_method(self) -> dict[Method, tuple[str, ...]]:
        """The namespaces each scan ranks."""
        out: dict[Method, list[str]] = {}
        for leg in self.legs:
            if leg.method != "hnsw":
                out.setdefault(leg.method, []).append(leg.namespace)
        return {method: tuple(names) for method, names in out.items()}

    def leg(self, namespace: str) -> LegPlan:
        return next(leg for leg in self.legs if leg.namespace == namespace)

    def failed(self, fell: Mapping[str, str]) -> Plan:
        """The plan once the graph reads of the namespaces `fell` names gave no whole
        page: each takes its scan, named with the reason `fell` gives it."""
        return Plan(
            tuple(
                _scanned(leg, fell[leg.namespace]) if leg.namespace in fell else leg
                for leg in self.legs
            )
        )


def _scan_method() -> Method:
    """The scan a document namespace whose graph does not serve a read takes, as it
    reads now: the class's scan, named `exact` while the codes do not apply to
    `loom.chunks` (`codes_read`), which `search._scan` then reads at full precision."""
    if methods.class_scan("documents") == "codes_first" and codes_read("loom.chunks"):
        return "codes_first"
    return "exact"


# The skips that say a filter, label removals or a past record time keep the read from a
# graph, whatever the namespace's method.
FILTER_SKIPS: Final = frozenset({vi.SKIP_FILTERED, vi.SKIP_PERMISSION, vi.SKIP_VERSION_RESOLVED})


def _scanned(leg: LegPlan, reason: str) -> LegPlan:
    """`leg`, planned on its graph, sent to its scan for `reason`: a page its filters left
    short is a read the graph does not serve, a failed read one it would."""
    would = reason if reason in FILTER_SKIPS else None
    return LegPlan(leg.namespace, _scan_method(), reason, would_skip=would)


def with_would_skip(leg: LegPlan, would: str) -> LegPlan:
    """`leg` with why a graph could not serve it: nothing on a leg its graph reads; on a
    scan, the filter that sent it there, else `would`. A caller passes the request's own
    reason as `would` for a namespace that serves a scan, and '' for one whose graph
    serves: a graph read the plan took to the scan for another reason (a failed or
    unverified graph, a page past the ceiling) is one the graph would serve."""
    why = None
    if leg.method != "hnsw":
        why = (leg.skipped if leg.skipped in FILTER_SKIPS else None) or would or None
    return leg if why == leg.would_skip else dataclasses.replace(leg, would_skip=why)


# The namespaces whose index this process does not read for `INDEX_SKIP_SECONDS`, each
# with why: its read failed, or passed its time limit.
_skips: TtlCache[tuple[str, str], str] = TtlCache(
    vi.INDEX_SKIP_SECONDS, name="knowledge.index_skips", maxsize=10_000
)
# The share of a namespace's index rows the request's filters, or the label removals it
# does not hold, keep, by (org, namespace, model, digest of the terms and their values).
_shares: TtlCache[tuple[str, str, str, str], float] = TtlCache(
    vi.FILTER_SHARE_SECONDS, name="knowledge.index_filter_shares", maxsize=10_000
)


def reset_skips() -> None:
    """Tests only."""
    _skips.clear()
    _shares.clear()


def _skipped(org: str, namespace: str) -> str:
    """Why this process does not read the namespace's index now; '' when it may."""
    return _skips.get((org, namespace)) or ""


def _request_reason(q: search.HybridSearchQuery) -> str:
    """Why no graph serves this request, whatever its namespaces' state; '' when one
    may. The index holds the chunks live now and no hidden one (`vector_index._INDEXABLE`)."""
    if q.brute_force:
        return vi.SKIP_REQUESTED
    if q.record_ns is not None:
        return vi.SKIP_VERSION_RESOLVED
    if q.include_hidden:
        return vi.SKIP_FILTERED
    return ""


def _not_served(state: MethodState) -> str | None:
    """Why a namespace whose method is `hnsw` is not read through its graph; None when no
    graph is planned for it: its `hnsw` is the class default, and a build begins only for
    a namespace whose `method` row says `hnsw`."""
    return None if state.source == "default" else vi.SKIP_BUILDING


def _graph_count(q: search.HybridSearchQuery) -> int | None:
    """The candidates a graph read of the request asks for; None past the ceiling."""
    count = vi.candidate_count(max(int(q.top_k), 1))
    return None if count > settings.vector_index_candidate_ceiling else count


def _rescored(legs: Iterable[LegPlan], count: int = 0) -> float:
    """The rows reads of `legs` rescore at full precision, each at its own count, or at
    `count` when one is given. The builds recorded their estimates for their own count."""
    return sum(vi.rescored_by(leg.rescored, count or leg.count) for leg in legs)


def _refill(legs: Sequence[LegPlan]) -> int:
    """The candidates a group of filtered legs whose page came back short asks the graph
    for once more: the ceiling, where that adds candidates and the rows the group
    rescores there stay under the bound; 0 otherwise, and the page falls to the scan."""
    ceiling = settings.vector_index_candidate_ceiling
    if legs[0].count < ceiling and _rescored(legs, ceiling) < vi.RESCORING_BOUND_ROWS:
        return ceiling
    return 0


def _readable(scope: label_scope.LabelScope, namespace: str, params: dict[str, Any]) -> str:
    """The label condition on the namespace's own rows under `scope`, bound in `params`:
    the rows the removals the request does not hold leave it, and no shadow row."""
    own = dataclasses.replace(label_scope.without_shadows(scope), targets=(namespace,))
    return label_scope.namespaces_sql(own, params, prefix="kept")


async def plan(q: search.HybridSearchQuery, ch: search._CHClient, *, removals: bool = True) -> Plan:
    """How the vector leg ranks each of the request's namespaces, why a namespace whose
    method is `hnsw` is not read through its graph, and why a graph could not serve each
    read (`LegPlan.would_skip`). An unreadable state serves every namespace's scan.
    `removals=False` plans for a caller who holds every label entry: what a namespace
    serves whoever asks."""
    names = tuple(dict.fromkeys(q.namespaces))
    reason = _request_reason(q)
    off = budget.switched_off()
    scan = _scan_method()
    # One read of the org's slots for every namespace: an unreadable state costs one
    # read and one warning, and serves each namespace its scan.
    values = await index_state.slot_values(DOCUMENT_INDEX, q.org)
    legs: dict[str, LegPlan] = {}
    graph: list[str] = []
    scans: list[str] = []  # the namespaces a scan serves, whatever the request
    for ns in names:
        state = methods.method_from(values, ns, "documents")
        if off or state.serving != "hnsw":
            scans.append(ns)
        if q.brute_force:
            legs[ns] = LegPlan(ns, "exact", vi.SKIP_REQUESTED)
        elif off or "hnsw" not in (state.configured, state.serving):
            # A deployment that turned its graphs off serves every namespace its scan;
            # any scan but `exact` is the class's, named as it reads now.
            legs[ns] = LegPlan(ns, "exact" if state.serving == "exact" else scan)
        elif state.serving != "hnsw":
            legs[ns] = LegPlan(ns, scan, _not_served(state))
        elif reason:
            legs[ns] = LegPlan(ns, scan, reason)
        else:
            graph.append(ns)
    if graph:
        served = await _graph_legs(q, graph, ch, scan=scan, removals=removals)
        legs.update((leg.namespace, leg) for leg in served)
    would = await _scan_would_skips(q, scans, removals=removals)
    return Plan(tuple(with_would_skip(legs[ns], would.get(ns, "")) for ns in names))


async def _scan_would_skips(
    q: search.HybridSearchQuery, scans: Sequence[str], *, removals: bool
) -> dict[str, str]:
    """Why a graph could not serve the request's read of each namespace a scan serves: a
    past record time, hidden chunks or its filters, else the label removals of the
    namespace it does not hold; none when nothing would. A scan runs no share count, so
    any filter or removal counts. The label scope is the request's over its namespaces,
    as `_graph_legs` reads it."""
    if not scans:
        return {}
    if q.record_ns is not None:
        return dict.fromkeys(scans, vi.SKIP_VERSION_RESOLVED)
    if q.include_hidden or search._filters(q)[0]:
        return dict.fromkeys(scans, vi.SKIP_FILTERED)
    if not removals:
        return {}
    scope = await label_scope.scope(q.org, q.namespaces)
    return {ns: vi.SKIP_PERMISSION for ns in scans if scope.unheld.get(ns)}


async def _graph_legs(
    q: search.HybridSearchQuery,
    graph: list[str],
    ch: search._CHClient,
    *,
    scan: Method,
    removals: bool,
) -> list[LegPlan]:
    """The legs of the namespaces whose graph serves: those the plan reads through it,
    under the request's filters and its label `removals` or not, and those it sends to
    `scan`."""
    verified = await index_state.verified_states(DOCUMENT_INDEX, q.org)
    if verified is None:
        return [LegPlan(ns, scan, vi.SKIP_UNVERIFIED) for ns in graph]
    out, kept = await _refused(q, graph, verified, ch, scan=scan)
    base = _graph_count(q)
    if base is None:
        return [*out, *(LegPlan(ns, scan, vi.SKIP_PAGE_SIZE) for ns in kept)]
    scope = await label_scope.scope(q.org, q.namespaces) if removals else None
    filters, bound = search._filters(q)
    legs = await asyncio.gather(
        *(
            _leg(q, ns, state, base, scope, filters, bound, scan=scan, ch=ch)
            for ns, state in kept.items()
        )
    )
    read = [leg for leg in legs if leg.method == "hnsw"]
    out += [leg for leg in legs if leg.method != "hnsw"]
    if _rescored(read) >= vi.RESCORING_BOUND_ROWS:
        return [*out, *(LegPlan(leg.namespace, scan, vi.SKIP_MERGING) for leg in read)]
    post_count = vi.postfilter_count(base)
    cut_reads = sum(leg.count == post_count for leg in read if leg.fallback)
    if cut_reads and post_count == settings.vector_index_candidate_ceiling:
        log.debug(
            "vector index read: org %s, %d filtered graph reads at the candidate ceiling",
            log_value(q.org),
            cut_reads,
        )
    return [*out, *read]


async def _refused(
    q: search.HybridSearchQuery,
    graph: list[str],
    verified: index_state.Verified,
    ch: search._CHClient,
    *,
    scan: Method,
) -> tuple[list[LegPlan], dict[str, vi.IndexState]]:
    """The namespaces of `graph` whose graph may not serve the request, each sent to
    `scan` with why, and the states of the others."""
    # The term that leaves withheld copies out is a filter the graph cannot count: the
    # namespaces it names are scanned. The leg's WHERE reads the same kept stamps.
    # A graph is read only once every replica holds it: an unread list holds none.
    held, reps = await asyncio.gather(
        copy_freshness.withheld(q.org, q.namespaces, ch=ch), warm.replicas(ch=ch)
    )
    narrowed = {namespace for namespace, _source in held.pairs} | held.unread
    out: list[LegPlan] = []
    kept: dict[str, vi.IndexState] = {}
    for ns in graph:
        state = verified.states.get(ns)
        if state is None:
            why = vi.SKIP_BUILDING
        else:
            why = verified.refusal(ns, model=q.embedding_model, width=len(q.query_vec))
        if not why and ns in narrowed:
            why = vi.SKIP_FILTERED
        if not why:
            why = _skipped(q.org, ns)
        # Last: `cold` names only a scan the graph's warm-up would have spared.
        if not why and state is not None and not warm.is_warm(state.detail, reps):
            why = vi.SKIP_COLD
        if state is None or why:
            out.append(LegPlan(ns, scan, why))
        else:
            kept[ns] = state
    return out, kept


async def _leg(
    q: search.HybridSearchQuery,
    namespace: str,
    state: vi.IndexState,
    base: int,
    scope: label_scope.LabelScope | None,
    filters: list[str],
    bound: dict[str, Any],
    *,
    scan: Method,
    ch: search._CHClient,
) -> LegPlan:
    """The leg of a namespace whose graph may serve the request at `base` candidates,
    by the share of its rows the request reads: the rows the label removals of `scope`
    it does not hold leave, which under `vector_filter_postfilter_min_share` send it to
    `scan` as `permission`, then those its `filters` keep of them, as `filtered`."""
    rows = state.counted_rows()
    cut = settings.vector_filter_postfilter_min_share
    terms, params = list(filters), dict(bound)
    share = 1.0
    if scope is not None and scope.unheld.get(namespace):
        # Counted in the graph's own rows, not taken from the summary: its estimates count
        # the heads of every labelled table, and a document is many chunk rows.
        label: dict[str, Any] = {}
        term = _readable(scope, namespace, label)
        readable = await _kept_share(q, namespace, rows, [term], label, ch)
        if readable is None or readable < cut:
            return LegPlan(namespace, scan, vi.SKIP_PERMISSION)
        share = readable
        terms.append(term)
        params |= label
    if filters:
        kept = await _kept_share(q, namespace, rows, terms, params, ch)
        if kept is None or kept < cut:
            return LegPlan(namespace, scan, vi.SKIP_FILTERED)
        share = kept
    rescored = state.rescored_rows()
    if not terms and not (scope is not None and scope.summary_unread):
        return LegPlan(namespace, "hnsw", count=base, rows=rows, rescored=rescored)
    # Removals that hide no row, or were not read, ask for no more candidates: the refill
    # covers a page they leave short.
    return LegPlan(
        namespace,
        "hnsw",
        count=vi.postfilter_count(base) if filters or share < 1.0 else base,
        fallback=vi.SKIP_FILTERED if filters else vi.SKIP_PERMISSION,
        share=share,
        rows=rows,
        rescored=rescored,
    )


async def _kept_share(
    q: search.HybridSearchQuery,
    namespace: str,
    rows: int,
    terms: list[str],
    params: dict[str, Any],
    ch: search._CHClient,
) -> float | None:
    """The share of the namespace's `rows` index rows that `terms`, with their `params`,
    keep, at most 1; None when it is unknown: no count of the graph's rows, or a count
    that failed."""
    if rows <= 0:
        return None
    # `since` is counted back from now, a new value at every request: the key takes the
    # request's `since_seconds` in its place.
    values = {name: q.since_seconds if name == "since" else v for name, v in params.items()}
    key = (q.org, namespace, q.embedding_model, vi.filter_digest(terms, values))
    share = _shares.get(key)
    if share is not None:
        return share
    try:
        n = await repo.filter_matches(
            q.org, namespace, model=q.embedding_model, filters=terms, params=params, ch=ch
        )
    except Exception as e:  # noqa: BLE001 — an unread count is answered by the scan, which is always right
        log.warning(
            "filter count failed for org %s; its namespace is scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        return None
    # The count reads every version under the terms and `rows` are the build's: a
    # namespace grown since, or holding retired versions, can count more than `rows`.
    share = min(1.0, n / rows)
    _shares.put(key, share)
    return share


async def default_search_skip(
    org: str, namespace: str, *, model: str, width: int, ch: search._CHClient
) -> str:
    """Why a search of the namespace that sets no field but its query is not read through
    its graph now; '' when it is. The answer is `plan`'s for the rows that search asks
    its vector leg for, so the status of an index and a search decide by one function."""
    # Here, not at the top: `knowledge_search` imports this module.
    from server.knowledge.app.knowledge_search import default_vector_leg_rows

    q = search.HybridSearchQuery(
        org=org,
        namespaces=(namespace,),
        embedding_model=model,
        query_vec=[0.0] * width,
        top_k=default_vector_leg_rows(org, namespace),
    )
    # A status says what the namespace serves, whoever reads it: no caller's removals.
    leg = (await plan(q, ch, removals=False)).leg(namespace)
    if leg.method == "hnsw":
        return ""
    return leg.skipped or vi.SKIP_BUILDING


def record(
    plan: Plan, *, op: str = "knowledge", cls: VectorClass = "documents", scope: str = ""
) -> None:
    """Record how a vector leg was ranked, in the request's report: the path of each
    namespace and the reason of each ranked otherwise than by its method. A skip that is
    no part of how the method works is named in `degraded` under `op`, without counting
    against a provider: one namespace's index does not mark the deployment. Nothing
    outside `reporting()`. Memory search's fact leg records here too, as the memory
    class's `scope` (`memory_vector_leg.record`): no request runs a document leg and a
    memory leg under one report. Each leg is also noted for the ledger
    (`request_work.note_vector_leg`), which the threshold watch counts reads from, and a
    namespace that read cold is noted for the request's ledger row."""
    if any(leg.skipped == vi.SKIP_COLD for leg in plan.legs):
        request_work.note_vector_fallback(vi.SKIP_COLD)
    for leg in plan.legs:
        request_work.note_vector_leg(
            leg.namespace, cls, scope, leg.method, leg.skipped, leg.would_skip
        )
    report = _report.get()
    if report is None:
        return
    for leg in plan.legs:
        report.ranked[leg.namespace] = leg.method
        if leg.skipped:
            report.skipped[leg.namespace] = leg.skipped
        else:
            report.skipped.pop(leg.namespace, None)
    skipped = {leg.skipped for leg in plan.legs}
    for reason in sorted(vi.NOTED_SKIPS.intersection(skipped)):
        degradations.partial(op, "vector_index_fallback", reason)


class GraphPage(NamedTuple):
    """What the graph reads of a plan returned: the page of each group of graph legs
    that read one, and the namespaces of those that did not, each with why. The caller
    ranks those by their scan."""

    hits: list[search.ChunkHit]
    fell: dict[str, str]


class _Read(NamedTuple):
    # The page; None when the candidates gave no whole page.
    hits: list[search.ChunkHit] | None
    # The graph returned every candidate asked for.
    full: bool
    # The graph read passed `vector_index_read_timeout_ms`.
    timed_out: bool = False


@dataclass
class _Found:
    """The keyed reads of one group of graph legs: the scope they read under, the chunks
    they found and every key they read, so that a refill reads only the keys it adds."""

    where: list[str]
    params: dict[str, Any]
    hits: list[search.ChunkHit] = field(default_factory=list)
    keys: set[ChunkKey] = field(default_factory=set)

    @classmethod
    async def under(
        cls, q: search.HybridSearchQuery, legs: Sequence[LegPlan], ch: search._CHClient
    ) -> _Found:
        """No read yet, under the leg's scope over the namespaces of `legs`."""
        namespaces = tuple(leg.namespace for leg in legs)
        where, params = await search._where(dataclasses.replace(q, namespaces=namespaces), ch)
        # The keyed read ranks nothing: it takes no query vector and no limit of the leg.
        return cls(where, {name: v for name, v in params.items() if name not in ("q", "top_k")})

    async def read(self, nearest: Mapping[ChunkKey, float], ch: search._CHClient) -> None:
        """Read the keys of `nearest` that no earlier read of the group read."""
        fresh = {key: distance for key, distance in nearest.items() if key not in self.keys}
        self.keys.update(fresh)
        self.hits += await _keyed(fresh, self.where, self.params, ch)


def _timed_out(e: BaseException) -> bool:
    """Whether a read ended at its time limit: ClickHouse's, or this process's."""
    return isinstance(e, BackendTimeoutError) or error_code(e) == TIMEOUT_EXCEEDED_CODE


async def _whole_page(
    q: search.HybridSearchQuery,
    legs: Sequence[LegPlan],
    ch: search._CHClient,
    count: int,
    found: _Found,
) -> _Read:
    """A graph read of `legs` at `count` candidates: the live chunks among the nearest
    candidates, with those an earlier read of the group found (`found`), nearest first.
    A graph read that passes its time limit gives no page; any other failure, of it or
    of the keyed reads of the chunks, is the caller's."""
    limit = int(q.top_k)
    try:
        candidates = await repo.candidates(
            q.org,
            tuple(leg.namespace for leg in legs),
            model=q.embedding_model,
            vector=q.query_vec,
            count=count,
            candidate_list=max(settings.vector_hnsw_ef_search, count),
            seconds=settings.vector_index_read_timeout_ms / 1000,
            ch=ch,
        )
    except Exception as e:
        if not _timed_out(e):
            raise
        warm.note_read_timeout(DOCUMENT_INDEX.index_name)
        log.warning(
            "vector index read timed out for org %s; its namespaces are scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        return _Read(None, False, timed_out=True)
    full = len(candidates) >= count
    if len(candidates) < min(count, sum(leg.rows for leg in legs)):
        return _Read(None, full)  # a partition was dropped since the builds counted the rows
    # A read under filters reads as many keys as the share it expects them to keep needs.
    share = min(leg.share for leg in legs)
    nearest, more = nearest_unretired(candidates, math.ceil((limit + CANDIDATE_SPARE_KEYS) / share))
    await found.read(nearest, ch)
    if len(found.hits) < limit and more and legs[0].fallback:
        nearest, more = nearest_unretired(candidates, count)
        await found.read(nearest, ch)
    hits = found.hits
    hits.sort(key=lambda h: (h.distance, h.namespace, h.source_uri, h.chunk_idx, h.doc_version))
    # Fewer candidates than asked for are the whole of the indexes.
    if len(hits) < limit and (more or full):
        return _Read(None, full)
    return _Read(hits, full)


async def _keyed(
    nearest: Mapping[ChunkKey, float],
    where: list[str],
    params: dict[str, Any],
    ch: search._CHClient,
) -> list[search.ChunkHit]:
    """The chunks at the keys of `nearest` under the leg's scope, each with its
    candidate's distance, 64 keys a statement."""
    keys = list(nearest)
    batches = await asyncio.gather(
        *(
            source_candidates.chunks_at(
                keys[at : at + 64], source_candidates.HIT_FIELDS, where, params, ch=ch
            )
            for at in range(0, len(keys), 64)
        )
    )
    return [
        search.vector_hit(row, nearest[source_candidates.chunk_key(row)[:4]])
        for batch in batches
        for row in batch
    ]


async def page(q: search.HybridSearchQuery, plan: Plan, ch: search._CHClient) -> GraphPage:
    """The request's page over the plan's graph legs: for each group of legs that ask
    for one count, the top-K live chunks by cosine distance, then by key. A group whose
    read failed or gave no whole page falls to its scan as `failed`, and one whose graph
    read passed `vector_index_read_timeout_ms` as `cold`: the process then skips those
    namespaces' indexes for `INDEX_SKIP_SECONDS`, for the same reason. A filtered group
    whose page stays short at the ceiling, or for which the rescoring bound allows no
    refill, falls with its legs' `fallback`, and its indexes are read again."""
    groups: dict[tuple[int, str | None], list[LegPlan]] = {}
    for leg in plan.graph():
        groups.setdefault((leg.count, leg.fallback), []).append(leg)
    reads = await asyncio.gather(*(_group_page(q, legs, ch) for legs in groups.values()))
    hits: list[search.ChunkHit] = []
    fell: dict[str, str] = {}
    for legs, got in zip(groups.values(), reads, strict=True):
        if isinstance(got, str):
            fell.update(dict.fromkeys((leg.namespace for leg in legs), got))
        else:
            hits += got
    return GraphPage(hits, fell)


async def _group_page(
    q: search.HybridSearchQuery, legs: list[LegPlan], ch: search._CHClient
) -> list[search.ChunkHit] | str:
    """One group's page, or why it fell to the scan."""
    fallback = legs[0].fallback
    try:
        found = await _Found.under(q, legs, ch)
        got = await _whole_page(q, legs, ch, legs[0].count, found)
        refill = _refill(legs) if got.hits is None and fallback and got.full else 0
        if refill:
            got = await _whole_page(q, legs, ch, refill, found)  # once
    except Exception as e:  # noqa: BLE001 — a failed index read is answered by the scan
        log.warning(
            "vector index read failed for org %s; its namespaces are scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        got = _Read(None, False)
    if got.hits is not None:
        return got.hits[: int(q.top_k)]
    if fallback and got.full:
        return fallback
    why = vi.SKIP_COLD if got.timed_out else vi.SKIP_FAILED
    for leg in legs:
        _skips.put((q.org, leg.namespace), why)
    return why


def leg_tier(legs: Sequence[VectorLeg]) -> str | None:
    """The `tier` of a documents leg that ranked `legs`: `cold` when a namespace read its
    scan because its graph was not loaded everywhere or read too slowly; None otherwise."""
    return vi.SKIP_COLD if any(leg.skipped == vi.SKIP_COLD for leg in legs) else None

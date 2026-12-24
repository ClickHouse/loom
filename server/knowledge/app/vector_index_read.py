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
- no `ready` row vouches for it (`unverified`), a source of the namespace is withheld
  (`filtered`), or this process saw a read of it fail in the last 30 s (`failed`);
- the request needs more candidates than `vector_index_candidate_ceiling` (`page_size`);
- the label removals the request does not hold leave less than
  `vector_filter_postfilter_min_share` of the graph's rows (`permission`), by the
  summary's estimates; or the request's filters do (`filtered`), by a count of the
  rows they keep that stops at a quarter second and is kept a minute;
- the rows the graphs rescore pass the bound (`merging`).

A namespace whose `hnsw` is the class default, with no `method` row, is ranked by its
scan with no reason: a build begins only for a namespace whose `method` row says `hnsw`
(`state.indexed_namespaces`), so no graph is planned for it.

A graph read under filters or removals asks for `vector_filter_fetch_multiplier` times
its candidates, at most the ceiling. Every leg also carries why a graph would not serve
the request whatever the namespace's method (`LegPlan.would_skip`), which coverage
never shows.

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
the ceiling; still short, its namespaces take their scan, named `filtered`. Fewer rows
than asked for, and fewer than the builds counted when they vouched for the indexes,
are no page: the index table loses rows only by a partition drop, so such an index is
empty or being filled again, and the scan answers.

A process keeps the namespaces it skips in memory and can lose them: the next read of
a broken index fails again and is answered by the scan.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import hashlib
import json
import logging
import math
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Final, NamedTuple

from server.core import label_scope
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.read_envelope import VectorLeg
from server.core.ttl_cache import TtlCache
from server.core.vectors.index import budget, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import Method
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
# How long a filter count of a namespace plans the searches that send the same filters.
# not a setting: a stale count costs a filtered read its refill or its scan, never a row.
_SHARE_SECONDS: Final = 60.0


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
    # Why a graph would not serve this request, whatever the namespace's method
    # (`vi.FILTER_SKIPS`); None where the graph served. Coverage never shows it.
    would_skip: str | None = None
    # A graph leg's candidates, whether it reads under the request's filters or label
    # removals, the share of the graph's rows the plan expects those to keep, and the
    # index rows the build counted when it vouched for the graph.
    count: int = 0
    postfilter: bool = False
    share: float = 1.0
    rows: int = 0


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


def _scanned(leg: LegPlan, reason: str) -> LegPlan:
    """`leg` sent to its scan for `reason`."""
    would = reason if reason in vi.FILTER_SKIPS else leg.would_skip
    return LegPlan(leg.namespace, _scan_method(), reason, would)


# The namespaces whose index this process does not read for `INDEX_SKIP_SECONDS`.
_skips: TtlCache[tuple[str, str], bool] = TtlCache(
    vi.INDEX_SKIP_SECONDS, name="knowledge.index_skips", maxsize=10_000
)
# The share of a namespace's index rows the request's filters keep, by (org, namespace,
# model, digest of the filters and their values).
_shares: TtlCache[tuple[str, str, str, str], float] = TtlCache(
    _SHARE_SECONDS, name="knowledge.index_filter_shares", maxsize=10_000
)


def reset_skips() -> None:
    """Tests only."""
    _skips.clear()
    _shares.clear()


def _skipped(org: str, namespace: str) -> bool:
    return (org, namespace) in _skips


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


def _postfilter_count(base: int) -> int:
    """The candidates of a graph read under filters or removals:
    `vector_filter_fetch_multiplier` times `base`, at most the ceiling."""
    want = math.ceil(base * settings.vector_filter_fetch_multiplier)
    return min(want, settings.vector_index_candidate_ceiling)


async def plan(q: search.HybridSearchQuery, ch: search._CHClient, *, removals: bool = True) -> Plan:
    """How the vector leg ranks each of the request's namespaces, and why a namespace
    whose method is `hnsw` is not read through its graph. An unreadable state serves
    every namespace's scan. `removals=False` plans for a caller who holds every label
    entry: what a namespace serves whoever asks."""
    names = tuple(dict.fromkeys(q.namespaces))
    reason = _request_reason(q)
    off = budget.switched_off()
    scan = _scan_method()
    # One read of the org's slots for every namespace: an unreadable state costs one
    # read and one warning, and serves each namespace its scan.
    values = await index_state.slot_values(DOCUMENT_INDEX, q.org)
    legs: dict[str, LegPlan] = {}
    graph: list[str] = []
    for ns in names:
        state = methods.method_from(values, ns, "documents")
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
    filters, bound = search._filters(q)
    if graph:
        served = await _graph_legs(q, graph, filters, bound, ch, scan=scan, removals=removals)
        legs.update((leg.namespace, leg) for leg in served)
    # A scan leg counts no share: any filter marks it, so the figure errs high.
    would = reason or (vi.SKIP_FILTERED if filters else None)
    return Plan(tuple(_would(legs[ns], would) for ns in names))


def _would(leg: LegPlan, would: str | None) -> LegPlan:
    """`leg` with its `would_skip`: its own reason when that is a request's, none on a
    graph read, else what the request makes of any graph."""
    if leg.skipped in vi.FILTER_SKIPS:
        return dataclasses.replace(leg, would_skip=leg.skipped)
    return dataclasses.replace(leg, would_skip=None if leg.method == "hnsw" else would)


async def _graph_legs(
    q: search.HybridSearchQuery,
    graph: list[str],
    filters: list[str],
    bound: dict[str, Any],
    ch: search._CHClient,
    *,
    scan: Method,
    removals: bool,
) -> list[LegPlan]:
    """The legs of the namespaces whose graph serves: those the plan reads through it,
    under the request's `filters` (bound in `bound`) and its label `removals` or not,
    and those it sends to `scan`."""
    verified = await index_state.verified_states(DOCUMENT_INDEX, q.org)
    if verified is None:
        return [LegPlan(ns, scan, vi.SKIP_UNVERIFIED) for ns in graph]
    # The term that leaves withheld copies out is a filter the graph cannot count: the
    # namespaces it names are scanned. The leg's WHERE reads the same kept stamps.
    held = await copy_freshness.withheld(q.org, q.namespaces, ch=ch)
    narrowed = {namespace for namespace, _source in held.pairs} | held.unread
    out: list[LegPlan] = []
    kept: list[str] = []
    for ns in graph:
        if ns not in verified.states:
            why = vi.SKIP_BUILDING
        else:
            why = verified.refusal(ns, model=q.embedding_model, width=len(q.query_vec))
        if not why and ns in narrowed:
            why = vi.SKIP_FILTERED
        if not why and _skipped(q.org, ns):
            why = vi.SKIP_FAILED
        if why:
            out.append(LegPlan(ns, scan, why))
        else:
            kept.append(ns)
    base = _graph_count(q)
    if base is None:
        return [*out, *(LegPlan(ns, scan, vi.SKIP_PAGE_SIZE) for ns in kept)]
    rows = {ns: verified.states[ns].counted_rows() for ns in kept}
    cut = settings.vector_filter_postfilter_min_share
    # The label removals first: a namespace they send to its scan takes no filter count.
    left: dict[str, float | None] = dict.fromkeys(kept)
    if removals:
        scope = await label_scope.scope(q.org, q.namespaces)
        left = {ns: label_scope.removal_share(scope, ns, rows[ns]) for ns in kept}
    for ns in [ns for ns, share in left.items() if share is not None and share < cut]:
        out.append(LegPlan(ns, scan, vi.SKIP_PERMISSION))
        kept.remove(ns)
    shares: dict[str, float | None] = dict.fromkeys(kept, 1.0)
    if filters:
        found = await asyncio.gather(
            *(_filter_share(q, ns, rows[ns], filters, bound, ch) for ns in kept)
        )
        shares = dict(zip(kept, found, strict=True))
    post_count = _postfilter_count(base)
    read: list[LegPlan] = []
    for ns in kept:
        share, removed = shares[ns], left[ns]
        if share is None or share < cut:
            out.append(LegPlan(ns, scan, vi.SKIP_FILTERED))
        elif removed is None and not filters:
            read.append(LegPlan(ns, "hnsw", count=base, rows=rows[ns]))
        else:
            planned = share if removed is None else min(share, removed)
            read.append(
                LegPlan(ns, "hnsw", count=post_count, postfilter=True, share=planned, rows=rows[ns])
            )
    # The builds recorded the estimate for their own candidate count; these reads' are larger.
    rescored = sum(
        vi.rescored_by(verified.states[leg.namespace].rescored_rows(), leg.count) for leg in read
    )
    if rescored >= vi.RESCORING_BOUND_ROWS:
        return [*out, *(LegPlan(leg.namespace, scan, vi.SKIP_MERGING) for leg in read)]
    post_reads = sum(leg.postfilter for leg in read)
    if post_reads and post_count == settings.vector_index_candidate_ceiling:
        log.debug(
            "vector index read: org %s, %d filtered graph reads at the candidate ceiling",
            log_value(q.org),
            post_reads,
        )
    return [*out, *read]


async def _filter_share(
    q: search.HybridSearchQuery,
    namespace: str,
    rows: int,
    filters: list[str],
    bound: dict[str, Any],
    ch: search._CHClient,
) -> float | None:
    """The share of the namespace's `rows` index rows the request's filters keep, at
    most 1; None when it is unknown: no count of the graph's rows, or a count that
    failed."""
    if rows <= 0:
        return None
    # `since` is counted back from now, a new value at every request: the key takes the
    # request's `since_seconds` in its place.
    values = sorted((name, value) for name, value in bound.items() if name != "since")
    text = json.dumps([filters, values, q.since_seconds], default=str)
    key = (q.org, namespace, q.embedding_model, hashlib.sha256(text.encode()).hexdigest())
    share = _shares.get(key)
    if share is not None:
        return share
    try:
        n = await repo.filter_matches(
            q.org, namespace, model=q.embedding_model, filters=filters, params=bound, ch=ch
        )
    except Exception as e:  # noqa: BLE001 — an unread count is answered by the scan, which is always right
        log.warning(
            "filter count failed for org %s; its namespace is scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        return None
    # The count reads every version under the filters and `rows` are the build's: a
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


def record(plan: Plan) -> None:
    """Record how a vector leg was ranked, in the request's report: the path of each
    namespace and the reason of each ranked otherwise than by its method. A skip that is
    no part of how the method works is named in `degraded`, without counting against a
    provider: one namespace's index does not mark the deployment. Nothing outside
    `reporting()`."""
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
        degradations.partial("knowledge", "vector_index_fallback", reason)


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


async def _whole_page(
    q: search.HybridSearchQuery, legs: Sequence[LegPlan], ch: search._CHClient, count: int
) -> _Read:
    """The two statements of a graph read of `legs` at `count` candidates: the live
    chunks among the nearest candidates, nearest first, read under the leg's scope."""
    namespaces = tuple(leg.namespace for leg in legs)
    limit = int(q.top_k)
    candidates = await repo.candidates(
        q.org,
        namespaces,
        model=q.embedding_model,
        vector=q.query_vec,
        count=count,
        candidate_list=max(settings.vector_hnsw_ef_search, count),
        seconds=vi.SEARCH_READ_SECONDS,
        ch=ch,
    )
    full = len(candidates) >= count
    if len(candidates) < min(count, sum(leg.rows for leg in legs)):
        return _Read(None, full)  # a partition was dropped since the builds counted the rows
    where, params = await search._where(dataclasses.replace(q, namespaces=namespaces), ch)
    # The keyed read ranks nothing: it takes no query vector and no limit of the leg.
    params = {name: value for name, value in params.items() if name not in ("q", "top_k")}
    # A read under filters reads as many keys as the share it expects them to keep needs.
    share = min(leg.share for leg in legs)
    nearest, more = nearest_unretired(candidates, math.ceil((limit + CANDIDATE_SPARE_KEYS) / share))
    hits = await _keyed(nearest, where, params, ch)
    if len(hits) < limit and more and legs[0].postfilter:
        rest, more = nearest_unretired(candidates, count)
        hits += await _keyed({k: d for k, d in rest.items() if k not in nearest}, where, params, ch)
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
    read failed, passed its time limit or gave no whole page falls to its scan: the
    process then skips those namespaces' indexes for `INDEX_SKIP_SECONDS`. A filtered
    group whose page stays short at the ceiling falls with `filtered` (or `permission`
    when only label removals filter it), and its indexes are read again."""
    groups: dict[tuple[int, bool], list[LegPlan]] = {}
    for leg in plan.graph():
        groups.setdefault((leg.count, leg.postfilter), []).append(leg)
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
    count, post = legs[0].count, legs[0].postfilter
    ceiling = settings.vector_index_candidate_ceiling
    try:
        got = await _whole_page(q, legs, ch, count)
        if got.hits is None and post and got.full and count < ceiling:
            got = await _whole_page(q, legs, ch, ceiling)  # the refill, once
    except Exception as e:  # noqa: BLE001 — a failed index read is answered by the scan
        log.warning(
            "vector index read failed for org %s; its namespaces are scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        got = _Read(None, False)
    if got.hits is not None:
        return got.hits[: int(q.top_k)]
    if post and got.full:
        return vi.SKIP_FILTERED if search._filters(q)[0] else vi.SKIP_PERMISSION
    for leg in legs:
        _skips.put((q.org, leg.namespace), True)
    return vi.SKIP_FAILED

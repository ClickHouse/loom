"""A document vector search through a namespace's vector index, its clusters or its
coded copy: which namespaces of a request it reads so, the reads' statements, and the
record of what ranked the leg.

The index proposes keys with exact distances, and `loom.chunks` decides what is
returned: the keyed read applies the leg's own scope again, so a wrong or stale index
row can cost recall or a fallback and cannot add a row. Any search the index cannot
answer in full is answered by the scan of `loom.chunks`, and the answer says so.

**A namespace's index is read** when the cached state says its method is `hnsw` and a
`ready` row vouches for it (`IndexState.refusal`), and this process saw no read of it
fail in the last 30 s. **A request reads an index** when it carries no filter, does not
ask for brute force, asks for no more candidates than ClickHouse searches a graph for,
and the rows its indexes rescore for that many candidates stay under the bound. A
filter is applied to the rows a graph returned, which gives short, wrong pages, and a
source prefix is a sort-key range, which turns ClickHouse's index off: the scan filters
before it ranks. The copies a read leaves out (`copy_freshness`) are such a filter, so a
namespace that holds a withheld source, or whose stamps could not be read, is scanned; so
is one whose rows the label condition leaves out for the caller (`LabelScope.leaves_out`),
every namespace while the org's removals are unread. Both take the reason `filtered`, so
a reader cannot tell rows hidden from it apart from a withheld copy.

**The read.** The candidate statement returns the nearest index rows of the request's
indexed namespaces with their exact distances, each flagged when its version is
retired. The process drops the flagged rows and a key's second row and keeps the
nearest page and some spare keys. The keyed read fetches those keys from `loom.chunks`
under the leg's scope; each row takes its distance from the candidate statement. The
page is whole when it is full, or when the index returned fewer rows than asked for
and every unflagged key was read. When a full page of live rows is among the nearest
candidates, every live chunk nearer than the last of them is among those candidates
too: an index row whose chunk is gone costs a spare key or a fallback, never a miss.
Fewer rows than asked for, and fewer than the builds counted when they vouched for the
indexes, are no page: the index table loses rows only by a partition drop, so such an
index is empty or being filled again, and the scan answers.

**A namespace is read through its clusters** when its `method` row says `ivf`, its coded
copy is complete (its `copy/documents` row says `ready`) and the request may read an
index. The class default enters no namespace: one with no row is scanned, as no build
clusters it. One candidate statement per namespace reads the copy, codes first,
NAMESPACES_AT_ONCE of them at once: the clusters nearest the query, the clusters the
build emptied and the fresh tier, or the whole copy as one cluster while the namespace
has no serving centroids. A probe set whose rows would pass the scan threshold is
clamped (`ivf.clamp`), and the answer's `applied` names it. The keyed read of the hits
is the index read's. A failed statement, or a page short of rows the probed clusters
still held, is answered by the scan. So is a namespace whose read came back short and
whose `copy/documents` row, read again in one statement for all such namespaces, no
longer says its copy is complete: an embedding rebuild's publication clears that row
and empties the copy, while the cached state says `ready` until it is read again. An
`ivf` namespace the scan ranks is named with its reason, as an `hnsw` one is: its copy
is not complete (`building`), it holds a withheld copy (`filtered`), its clustered read
failed in the last `INDEX_SKIP_SECONDS` (`failed`), or the request reads no index.

**A namespace is read through its copy** when it is served by a scan (`codes_first` or
`exact`, by `methods.method_for`, or the class's scan for a namespace with no `method`
row), its coded copy is complete for the request's model, and the request carries no
filter but `shared_only`, does not ask for brute force or hidden chunks, reads at no
past time and asks for no more candidates than the index read. The copies one request
reads so hold no more rows together than the scan threshold (`thresholds.scan_rows`), by
the `total` each one's `copy/documents` row records, taken in the request's order: a
read of a whole copy runs under the clustered read's time limit, which holds for as many
rows as that read's probes are cut to, and the scan ranks the namespaces past it. One
candidate statement for each way such namespaces are served, codes first or at full
precision, reads their copy with the request's label condition and `shared_only`'s
`user_id` term, and the keyed read of the hits is the index read's: the vectors are
rescored from the copy, and only the hits' rows are read from `loom.chunks`. The label
condition is applied before the statement ranks, so a namespace whose rows it leaves out
for the caller is read through its copy all the same; one that holds a withheld copy is
scanned, since only the keyed read leaves those rows out. A failed statement, or a page
short of rows the copy still held, is answered by the scan, and so are the searches of
those namespaces for `INDEX_SKIP_SECONDS` after; each reports them skipped with
`failed`. No namespace is read so until every live replica runs the back-fill's gate
migration (`COPY_BACKFILL_MIGRATION`): from that build on, an embedding rebuild's
publication clears the copies' `copy/documents` rows `vi.SEARCH_HOLD_SECONDS` before it
empties the copies, so no search reads an emptied copy as complete, and a statement
short of its candidates holds every row of its copies the request may see. The answer
names a namespace read through its copy `brute_force`, as a scan.

A process keeps the namespaces it skips in memory and can lose them: the next read of
a broken index fails again and is answered by the scan.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import logging
from collections.abc import Iterator, Mapping
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Final, NamedTuple

from server.auth import machines
from server.core import label_scope, search_legs
from server.core.background import bounded_gather
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.read_envelope import Applied
from server.core.ttl_cache import TtlCache
from server.core.vectors.index import domain as vi
from server.core.vectors.index import ivf, methods, thresholds
from server.core.vectors.index import state as index_state
from server.knowledge.app import copy_freshness, ivf_routers, search, vector_copy_fill
from server.knowledge.domain.vector_copy import COPY_BACKFILL_MIGRATION
from server.knowledge.domain.vector_index import (
    CANDIDATE_SPARE_KEYS,
    DOCUMENT_INDEX,
    ChunkKey,
    nearest_unretired,
)
from server.knowledge.store import source_candidates
from server.knowledge.store import vector_copy as copy_repo
from server.knowledge.store import vector_index as repo
from server.observability import degradations
from server.settings import settings

# The scan methods a namespace's copy serves, as `methods.method_for` names them.
CODES_FIRST = "codes_first"
EXACT = "exact"
# The setting a clamped probe set names, and what the answer's `applied` names: the
# clustered read's probes, which no input field sets.
CLAMP_SETTING = thresholds.setting("documents")
PROBES_FIELD = "probes"
# not a setting: one search's clustered reads at once; the ClickHouse pool bounds the total
NAMESPACES_AT_ONCE: Final = 4

log = logging.getLogger(__name__)

# The keys one keyed read of `page` takes.
# not a setting: the statements the read of the namespaces an audience cut sends at once
# are counted from it (`keyed_reads`).
_KEYED_BATCH = 64


@dataclass
class Report:
    """What ranked the vector legs of one request, by namespace. A later leg over a
    namespace replaces the earlier one: a search that fetches a deeper page of the
    same namespaces serves that page alone."""

    # The method that ranked each searched namespace.
    ranked: dict[str, str] = field(default_factory=dict)
    # Each namespace whose index, clusters or complete copy the scan ranked in their
    # place, with the reason.
    skipped: dict[str, str] = field(default_factory=dict)
    # Each namespace read through its clusters whose probes were clamped: the probes
    # asked for and those read.
    clamped: dict[str, tuple[int, int]] = field(default_factory=dict)
    # What each run of the vector leg read (`search.hybrid_search`).
    legs: list[search_legs.LegWork] = field(default_factory=list)

    def vector_methods(self) -> list[str]:
        return sorted(set(self.ranked.values()))

    def tier(self) -> search_legs.Tier | None:
        """`cold` when a statement of a vector leg run reached `vector_cold_read_ms`,
        `warm` when the runs' statements were measured and none did, None when no vector
        leg ran."""
        return search_legs.colder(work.tier() for work in self.legs)

    def applied(self) -> list[Applied]:
        """One entry for the clamped probes of every namespace: the most asked for and
        the fewest read."""
        if not self.clamped:
            return []
        return [
            Applied(
                field=PROBES_FIELD,
                requested=max(asked for asked, _ in self.clamped.values()),
                served=min(read for _, read in self.clamped.values()),
                setting=CLAMP_SETTING,
            )
        ]

    def vector_index_skipped(self) -> list[tuple[str, str]]:
        return sorted(self.skipped.items())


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


class Plan(NamedTuple):
    """How one vector leg ranks its namespaces."""

    # The namespaces read through their index.
    indexed: tuple[str, ...]
    # The namespaces whose index, clusters or complete copy the scan ranks in their
    # place, each with the reason.
    skipped: dict[str, str]
    # The index rows the builds counted when they vouched for the indexes read.
    rows: int = 0
    # The namespaces read through their clusters (`ivf_page`).
    ivf: tuple[str, ...] = ()
    # The namespaces read through their copy (`copy_page`), codes first, and those read
    # through it at full precision.
    copy: tuple[str, ...] = ()
    exact: tuple[str, ...] = ()

    def routed(self) -> frozenset[str]:
        """The namespaces read other than by the scan of `loom.chunks`."""
        return frozenset((*self.indexed, *self.ivf, *self.copy, *self.exact))

    def failed(self) -> Plan:
        """The plan once the read through the indexes failed: the scan ranks them."""
        return self._replace(
            indexed=(), skipped=self.skipped | dict.fromkeys(self.indexed, vi.SKIP_FAILED)
        )

    def ivf_failed(self) -> Plan:
        """The plan once the read through the clusters failed: the scan ranks them."""
        return self._replace(ivf=(), skipped=self.skipped | dict.fromkeys(self.ivf, vi.SKIP_FAILED))

    def ivf_emptied(self, namespaces: tuple[str, ...]) -> Plan:
        """The plan once the read through the clusters found the copies of `namespaces`
        no longer complete: the scan ranks them, as it ranks a copy being filled."""
        return self._replace(
            ivf=tuple(ns for ns in self.ivf if ns not in namespaces),
            skipped=self.skipped | dict.fromkeys(namespaces, vi.SKIP_BUILDING),
        )

    def copy_failed(self, *, exact: bool) -> Plan:
        """The plan once the read through the copy, codes first or at full precision
        (`exact`), failed: the scan ranks those namespaces."""
        failed = self.exact if exact else self.copy
        skipped = self.skipped | dict.fromkeys(failed, vi.SKIP_FAILED)
        if exact:
            return self._replace(exact=(), skipped=skipped)
        return self._replace(copy=(), skipped=skipped)


# The namespaces whose index this process does not read for `INDEX_SKIP_SECONDS`.
_skips: TtlCache[tuple[str, str], bool] = TtlCache(
    vi.INDEX_SKIP_SECONDS, name="knowledge.index_skips", maxsize=10_000
)


def reset_skips() -> None:
    """Tests only."""
    _skips.clear()


def _skipped(org: str, namespace: str) -> bool:
    return (org, namespace) in _skips


def _request_refusal(q: search.HybridSearchQuery) -> str:
    """Why this request reads no index, whatever its namespaces' state; '' when it may."""
    if q.brute_force:
        return vi.SKIP_REQUESTED
    # The index holds no hidden chunk (`vector_index._INDEXABLE`): a read of them scans.
    if search.filtered(q) or q.include_hidden:
        return vi.SKIP_FILTERED
    if vi.candidate_count(int(q.top_k)) > vi.CANDIDATE_CEILING:
        return vi.SKIP_PAGE_SIZE
    return ""


def _copy_refused(q: search.HybridSearchQuery, refusal: str) -> bool:
    """Whether this request reads no copy, whatever its namespaces' state, given why it
    reads no index (`refusal`): as an index read is refused, but for `shared_only`,
    which the copy applies."""
    if refusal == vi.SKIP_FILTERED and q.shared_only:
        return bool(_request_refusal(dataclasses.replace(q, shared_only=False)))
    return bool(refusal)


async def plan(q: search.HybridSearchQuery, ch: search._CHClient, *, copies: bool = True) -> Plan:
    """Which of the request's namespaces the vector leg reads through their index, their
    clusters or their copy, and why it scans the others whose method is `hnsw` or `ivf`.
    A namespace with no index, no clusters and no complete copy of the request's model
    is in none. With no state to read, no namespace has any. A caller that reads no copy
    (`copies` off) has none planned."""
    asked = await index_state.indexed_namespaces(DOCUMENT_INDEX, q.org)
    asked = asked.intersection(q.namespaces)
    values = await index_state.slot_values(DOCUMENT_INDEX, q.org)
    served = _served_ivf(q, asked, values)
    refusal = _request_refusal(q)
    copied = await _copy_ready(q, values) if copies and not _copy_refused(q, refusal) else {}
    if not asked and not served and not copied:
        return Plan((), {})
    left = _LeftToScan(set(), set()) if refusal and not copied else await _left_to_scan(q, ch)
    found = await _through_index(q, refusal, asked, served, left.for_index, values or {})
    if not copied:
        return found
    routed = found.routed() | left.for_copy
    coded, exact, failed = await _through_copy(
        q, {ns: rows for ns, rows in copied.items() if ns not in routed}
    )
    skipped = found.skipped | dict.fromkeys(failed, vi.SKIP_FAILED)
    return found._replace(copy=coded, exact=exact, skipped=skipped)


class _LeftToScan(NamedTuple):
    """The request's namespaces each kind of read leaves to the scan."""

    # A copy read's: those holding a withheld copy, which only the keyed read leaves out.
    for_copy: set[str]
    # An index or clusters read's: those, and those whose rows the label condition
    # leaves out for the caller.
    for_index: set[str]


async def _left_to_scan(q: search.HybridSearchQuery, ch: search._CHClient) -> _LeftToScan:
    """What each kind of read leaves to the scan. The term that leaves withheld
    documents out is the keyed read's alone, applied after a statement ranked: every
    read leaves the namespaces it names, a withheld copy's or a native source's withheld
    past its deletion bound, to the scan. The label condition is a term of the copy's own
    statement, applied before it ranks; a graph returns its rows before any filter, and
    the probed clusters are the query's nearest whatever the reader may see in them, so
    only an index or clusters read leaves those namespaces to the scan. The leg's WHERE
    reads the same kept answers and the same scope."""
    held = await copy_freshness.withheld(q.org, q.namespaces, ch=ch)
    label = await label_scope.scope(q.org, q.namespaces)
    withheld = set(held.namespaces)
    return _LeftToScan(withheld, withheld | {ns for ns in q.namespaces if label.leaves_out(ns)})


async def _through_index(
    q: search.HybridSearchQuery,
    refusal: str,
    asked: AbstractSet[str],
    served: list[str],
    narrowed: set[str],
    values: Mapping[tuple[str, str], str],
) -> Plan:
    """The plan of the request's indexes (`asked`, whose method is `hnsw`) and clusters
    (`served`, whose method is `ivf`), or of none for the request's `refusal`."""
    if refusal:
        return Plan((), dict.fromkeys([*sorted(asked), *served], refusal))
    clustered, skipped = _clustered(q, served, narrowed, values)
    if not asked:
        return Plan((), skipped, ivf=clustered)
    verified = await index_state.verified_states(DOCUMENT_INDEX, q.org)
    if verified is None:
        skipped |= dict.fromkeys(sorted(asked), vi.SKIP_UNVERIFIED)
        return Plan((), skipped, ivf=clustered)
    indexed: list[str] = []
    # The state read for the search says which namespaces have the method now.
    for namespace in dict.fromkeys(ns for ns in q.namespaces if verified.indexed(ns)):
        reason = verified.refusal(namespace, model=q.embedding_model, width=len(q.query_vec))
        if not reason and namespace in narrowed:
            reason = vi.SKIP_FILTERED
        if not reason and _skipped(q.org, namespace):
            reason = vi.SKIP_FAILED
        if reason:
            skipped[namespace] = reason
        else:
            indexed.append(namespace)
    # The builds recorded the estimate for their own candidate count; this read's is larger.
    estimate = sum(verified.states[ns].rescored_rows() for ns in indexed)
    if vi.rescored_by(estimate, vi.candidate_count(int(q.top_k))) >= vi.RESCORING_BOUND_ROWS:
        skipped.update(dict.fromkeys(indexed, vi.SKIP_MERGING))
        indexed = []
    rows = sum(verified.states[ns].counted_rows() for ns in indexed)
    return Plan(tuple(indexed), skipped, rows, clustered)


def _served_ivf(
    q: search.HybridSearchQuery,
    indexed: AbstractSet[str],
    values: Mapping[tuple[str, str], str] | None,
) -> list[str]:
    """The request's namespaces outside `indexed` whose `method` row says `ivf`, by the
    org's cached state `values` (`index_state.slot_values`); none when it cannot be
    read. The build takes the same rows, so every namespace read through clusters has a
    build that keeps them."""
    if values is None:
        return []
    return [
        namespace
        for namespace in dict.fromkeys(q.namespaces)
        if namespace not in indexed and values.get((namespace, vi.METHOD)) == vi.IVF
    ]


def _clustered(
    q: search.HybridSearchQuery,
    served: list[str],
    narrowed: set[str],
    values: Mapping[tuple[str, str], str],
) -> tuple[tuple[str, ...], dict[str, str]]:
    """Those of `served` read through their clusters, and why the scan ranks each other
    one, by the state `_served_ivf` read: its coded copy is not complete (`building`),
    it holds a withheld copy (`filtered`), or this process skips its clustered read
    after a failure (`failed`)."""
    clustered: list[str] = []
    skipped: dict[str, str] = {}
    for namespace in served:
        if values.get((namespace, methods.COPY_SLOT)) != vi.READY:
            skipped[namespace] = vi.SKIP_BUILDING
        elif namespace in narrowed:
            skipped[namespace] = vi.SKIP_FILTERED
        elif _skipped(q.org, namespace):
            skipped[namespace] = vi.SKIP_FAILED
        else:
            clustered.append(namespace)
    return tuple(clustered), skipped


async def _copy_ready(
    q: search.HybridSearchQuery, values: Mapping[tuple[str, str], str] | None
) -> dict[str, int]:
    """The request's namespaces whose coded copy is complete for the request's model,
    each with the `total` its `copy/documents` row records, by the org's cached state
    `values` and what its rows say of their vectors: a copy of another model holds none
    of the vectors a query of this one ranks. No namespace until every live replica runs
    `COPY_BACKFILL_MIGRATION`: an earlier build publishes an embedding rebuild's emptied
    copies as soon as it clears their rows, while a search's cached state still says
    they are complete."""
    if not values:
        return {}
    ready = [
        ns for ns in dict.fromkeys(q.namespaces) if values.get((ns, methods.COPY_SLOT)) == vi.READY
    ]
    if not ready:
        return {}
    held = await index_state.slot_vectors(DOCUMENT_INDEX, q.org) or {}
    copies = {
        ns: row.total
        for ns in ready
        if (row := held.get((ns, methods.COPY_SLOT))) and row.model == q.embedding_model
    }
    if copies and not await machines.fleet_at_cached(COPY_BACKFILL_MIGRATION):
        return {}
    return copies


async def _through_copy(
    q: search.HybridSearchQuery, copied: Mapping[str, int]
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Those of `copied` (each with its copy's `total`) read through their copy, served
    by a scan: codes first, and at full precision. Then those whose copy read this
    process skips since one failed, which the scan ranks for `failed`. A namespace with
    no `method` row reads as the class's scan does: the class default is reported, and
    no search reads it. The copies read hold no more rows together than the class's
    scan threshold, in the request's order: a read of the whole copy runs under the time
    limit of a clustered read, whose probes are cut to that many rows. The scan ranks
    the namespaces past it."""
    coded: list[str] = []
    exact: list[str] = []
    failed: list[str] = []
    room = thresholds.scan_rows("documents")
    for namespace, rows in copied.items():
        state = await methods.method_for(q.org, namespace, "documents", spec=DOCUMENT_INDEX)
        serving = methods.class_scan("documents") if state.source == "default" else state.serving
        if serving not in (CODES_FIRST, EXACT):
            continue
        if _skipped(q.org, namespace):
            failed.append(namespace)
        elif rows <= room:
            room -= rows
            (coded if serving == CODES_FIRST else exact).append(namespace)
    return tuple(coded), tuple(exact), tuple(failed)


async def default_search_skip(
    org: str, namespace: str, *, model: str, width: int, ch: search._CHClient
) -> str:
    """Why a search of the namespace that sets no field but its query is ranked by
    brute force now; '' when it reads the index. The answer is `plan`'s for the rows
    that search asks its vector leg for, so the status of an index and a search decide
    by one function."""
    # Here, not at the top: `knowledge_search` imports this module.
    from server.knowledge.app.knowledge_search import default_vector_leg_rows

    q = search.HybridSearchQuery(
        org=org,
        namespaces=(namespace,),
        embedding_model=model,
        query_vec=[0.0] * width,
        top_k=default_vector_leg_rows(org, namespace),
    )
    found = await plan(q, ch)
    if namespace in found.indexed:
        return ""
    return found.skipped.get(namespace, vi.SKIP_BUILDING)


def record_leg(work: search_legs.LegWork) -> None:
    """Keep what a run of the vector leg read in the request's report, for its tier.
    Nothing outside `reporting()`."""
    report = _report.get()
    if report is not None:
        report.legs.append(work)


def record(
    plan: Plan,
    namespaces: tuple[str, ...],
    clamped: dict[str, tuple[int, int]] | None = None,
) -> None:
    """Record how a vector leg over `namespaces` was ranked, in the request's report:
    `hnsw` for a namespace read through its index, `ivf` for one read through its
    clusters, `brute_force` for a scanned one or one read through its copy (a scan of
    the copy), the reason for each of the plan's skipped namespaces, and the probes
    asked for and read of each namespace whose clustered read was clamped (`clamped`).
    A skip that is no part of how the method works is named in `degraded`, without
    counting against a provider: one namespace's index does not mark the deployment.
    Nothing outside `reporting()`."""
    report = _report.get()
    if report is None:
        return
    for namespace in namespaces:
        if namespace in plan.indexed:
            report.ranked[namespace] = vi.HNSW
        elif namespace in plan.ivf:
            report.ranked[namespace] = vi.IVF
        else:
            report.ranked[namespace] = vi.BRUTE_FORCE
        report.skipped.pop(namespace, None)
        report.clamped.pop(namespace, None)
    report.skipped.update(plan.skipped)
    report.clamped.update(clamped or {})
    for reason in sorted(vi.NOTED_SKIPS.intersection(plan.skipped.values())):
        degradations.partial("knowledge", "vector_index_fallback", reason)


async def _whole_page(
    q: search.HybridSearchQuery,
    namespaces: tuple[str, ...],
    ch: search._CHClient,
    rows: int,
    keys_only: bool,
) -> list[search.ChunkHit] | None:
    """The two statements of `page`: the live chunks among the nearest candidates,
    nearest first; None when they are not a whole page."""
    limit = int(q.top_k)
    count = vi.candidate_count(limit)
    candidates = await repo.candidates(
        q.org,
        namespaces,
        model=q.embedding_model,
        vector=q.query_vec,
        count=count,
        candidate_list=max(vi.SEARCH_CANDIDATE_LIST, count),
        seconds=vi.SEARCH_READ_SECONDS,
        ch=ch,
    )
    if len(candidates) < min(count, rows):
        return None  # a partition was dropped since the builds counted `rows`
    nearest, more = nearest_unretired(candidates, limit + CANDIDATE_SPARE_KEYS)
    hits = await _keyed(q, namespaces, nearest, ch, keys_only=keys_only)
    # Fewer candidates than asked for are the whole of the indexes.
    if len(hits) < limit and (more or len(candidates) >= count):
        return None
    return hits


async def _keyed(
    q: search.HybridSearchQuery,
    namespaces: tuple[str, ...],
    nearest: dict[ChunkKey, float],
    ch: search._CHClient,
    *,
    keys_only: bool = False,
) -> list[search.ChunkHit]:
    """The live chunks at the `nearest` keys under the leg's scope, nearest first, each
    with its candidate's distance; with `keys_only`, each one's key and distance alone,
    under the scope of a read that counts the chunks and serves none."""
    scoped = dataclasses.replace(q, namespaces=namespaces)
    # A read that counts and serves none takes every copy, whatever its state.
    where, params = await (search.cut_where(scoped) if keys_only else search._where(scoped, ch))
    # The keyed read ranks nothing: it takes no query vector and no limit of the leg. The
    # rewrite leg's measures each chunk from the query.
    measured, bound = source_candidates.query_distance_column(q.measured_from)
    params = {name: value for name, value in params.items() if name not in ("q", "top_k")}
    params.update(bound)
    fields = "" if keys_only else source_candidates.HIT_FIELDS + measured
    hit = search.cut_hit if keys_only else search.vector_hit
    keys = list(nearest)
    batches = await asyncio.gather(
        *(
            source_candidates.chunks_at(keys[at : at + _KEYED_BATCH], fields, where, params, ch=ch)
            for at in range(0, len(keys), _KEYED_BATCH)
        )
    )
    hits = [
        hit(row, nearest[source_candidates.chunk_key(row)[:4]])
        for batch in batches
        for row in batch
    ]
    hits.sort(key=lambda h: (h.distance, h.namespace, h.source_uri, h.chunk_idx, h.doc_version))
    return hits


def keyed_reads(top_k: int) -> int:
    """The keyed reads `page` sends at once for a page of `top_k` rows: one for each
    `_KEYED_BATCH` of the candidate keys it reads."""
    return -(-(top_k + CANDIDATE_SPARE_KEYS) // _KEYED_BATCH)


async def page(
    q: search.HybridSearchQuery,
    namespaces: tuple[str, ...],
    ch: search._CHClient,
    *,
    rows: int = 0,
    keys_only: bool = False,
) -> list[search.ChunkHit] | None:
    """The request's page over `namespaces`, read through their indexes: the top-K
    live chunks by cosine distance, then by key. `rows` is what the builds counted
    when they vouched for those indexes. `keys_only` reads each chunk's key and
    distance alone, no text (`search.cut_hit`), under the scope of a read that counts the
    chunks and serves none, whatever the state of their copies (`search.cut_where`).
    None when a statement failed or passed its time limit, or the page is not whole; the
    process then skips those namespaces' indexes for `INDEX_SKIP_SECONDS`, and the caller
    scans."""
    try:
        hits = await _whole_page(q, namespaces, ch, rows, keys_only)
    except Exception as e:  # noqa: BLE001 — a failed index read is answered by the scan
        log.warning(
            "vector index read failed for org %s; its namespaces are scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        hits = None
    if hits is None:
        for ns in namespaces:
            _skips.put((q.org, ns), True)
        return None
    return hits[: int(q.top_k)]


class ClusteredPage(NamedTuple):
    """What a read through clusters answers."""

    # The page; None when the scan answers for every namespace read but `emptied`.
    hits: list[search.ChunkHit] | None
    # The probes asked for and read of each namespace whose probes were clamped.
    clamped: dict[str, tuple[int, int]]
    # The namespaces whose copy, read again, is no longer complete: the scan ranks them,
    # `building`.
    emptied: tuple[str, ...] = ()


async def _clustered_candidates(
    q: search.HybridSearchQuery, namespace: str, count: int, ch: search._CHClient
) -> tuple[list[dict[str, Any]], tuple[int, int] | None]:
    """One namespace's candidates read through its clusters, and the probes asked for
    and read when the clamp cut them."""
    cents = await ivf_routers.centroids(q.org, namespace, q.embedding_model)
    multiplier = settings.vector_ivf_codes_multiplier
    cids: list[int] | None = None
    clamped = None
    if cents is not None:
        multiplier = max(multiplier, cents.codes_multiplier)
        # A product over every centroid, up to tens of MB: off the event loop.
        cids, clamped = await asyncio.to_thread(
            ivf.probe_ids,
            q.query_vec,
            cents,
            max(settings.vector_ivf_probes, cents.probes),
            thresholds.scan_rows("documents"),
        )
    rows = await copy_repo.candidates(
        q.org,
        [namespace],
        model=q.embedding_model,
        vector=q.query_vec,
        cids=cids,
        count=count,
        multiplier=multiplier,
        seconds=vi.SEARCH_READ_SECONDS,
        ch=ch,
    )
    return rows, clamped


async def _ivf_whole_page(
    q: search.HybridSearchQuery, namespaces: tuple[str, ...], ch: search._CHClient
) -> ClusteredPage:
    """The live chunks among the nearest candidates of `namespaces`' clusters, nearest
    first; no page when it is short of rows the probed clusters still held. A namespace
    whose read came back short is left to the scan when its `copy/documents` row, read
    now, no longer says its copy is complete: an embedding rebuild's publication empties
    the copy and clears that row, while a process's cached state says `ready` until it
    reads the state again, and the rows written since are few."""
    limit = int(q.top_k)
    count = vi.candidate_count(limit)
    read = await bounded_gather(
        NAMESPACES_AT_ONCE, [_clustered_candidates(q, ns, count, ch) for ns in namespaces]
    )
    of = dict(zip(namespaces, read, strict=True))
    short = [ns for ns, (rows, _cut) in of.items() if len(rows) < count]
    complete = await vector_copy_fill.complete_copies(q.org, short, model=q.embedding_model)
    emptied = tuple(ns for ns in short if ns not in complete)
    kept = tuple(ns for ns in namespaces if ns not in emptied)
    if not kept:
        return ClusteredPage([], {}, emptied)
    clamped = {ns: cut for ns in kept if (cut := of[ns][1]) is not None}
    merged = sorted((r for ns in kept for r in of[ns][0]), key=lambda r: float(r["distance"]))
    full = len(short) < len(namespaces)  # a namespace's read came back with every candidate
    return ClusteredPage(await _keyed_page(q, kept, merged, full=full, ch=ch), clamped, emptied)


async def _keyed_page(
    q: search.HybridSearchQuery,
    namespaces: tuple[str, ...],
    rows: list[dict[str, Any]],
    *,
    full: bool,
    ch: search._CHClient,
) -> list[search.ChunkHit] | None:
    """The live chunks at the keys of the nearest copy rows (`rows`, nearest first),
    nearest first; None when the page is short and the copy still held rows past those
    read (`full`: a statement returned all it was asked for)."""
    limit = int(q.top_k)
    # A key is read twice while a build moves its row into its cluster, or a key was
    # written twice.
    nearest, more = nearest_unretired(
        ({**r, "retired": False} for r in rows), limit + CANDIDATE_SPARE_KEYS
    )
    hits = await _keyed(q, namespaces, nearest, ch)
    if len(hits) < limit and (more or full):
        return None
    return hits


async def ivf_page(
    q: search.HybridSearchQuery, namespaces: tuple[str, ...], ch: search._CHClient
) -> ClusteredPage:
    """The request's page over `namespaces`, read through their clusters: the top-K live
    chunks by cosine distance, then by key, of every namespace but those whose copy it
    found emptied. No page when a statement failed or passed its time limit, or the
    page is short; the process then skips the clustered reads of those namespaces but
    the emptied ones for `INDEX_SKIP_SECONDS`, and the caller scans them."""
    if not namespaces:
        return ClusteredPage([], {})
    try:
        page = await _ivf_whole_page(q, namespaces, ch)
    except Exception as e:  # noqa: BLE001 — a failed clustered read is answered by the scan
        log.warning(
            "ivf read failed for org %s; its namespaces are scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        page = ClusteredPage(None, {})
    if page.hits is None:
        for ns in namespaces:
            if ns not in page.emptied:
                _skips.put((q.org, ns), True)
        return ClusteredPage(None, {}, page.emptied)
    return page._replace(hits=page.hits[: int(q.top_k)])


async def _copy_whole_page(
    q: search.HybridSearchQuery, namespaces: tuple[str, ...], ch: search._CHClient, *, exact: bool
) -> list[search.ChunkHit] | None:
    """The live chunks among the nearest candidates of `namespaces`' copy, nearest
    first; None when the page is short of rows the copy still held."""
    # As many candidates as the keyed read takes: the copy's own statement leaves out
    # what is superseded, hidden or not the reader's, so the spare keys cover a key held
    # twice and what only the chunks say (an erasure's stamp before its copy delete).
    # More would only widen the shortlist ClickHouse rescores at full precision.
    count = int(q.top_k) + CANDIDATE_SPARE_KEYS
    rows = await copy_repo.candidates(
        q.org,
        namespaces,
        model=q.embedding_model,
        vector=q.query_vec,
        count=count,
        shared_only=q.shared_only,
        exact=exact,
        seconds=vi.SEARCH_READ_SECONDS,
        ch=ch,
    )
    return await _keyed_page(q, namespaces, rows, full=len(rows) >= count, ch=ch)


async def copy_page(
    q: search.HybridSearchQuery, namespaces: tuple[str, ...], ch: search._CHClient, *, exact: bool
) -> list[search.ChunkHit] | None:
    """The request's page over `namespaces`, read through their copy, codes first or at
    full precision (`exact`): the top-K live chunks by cosine distance, then by key.
    None when a statement failed or the page is short; the process then skips those
    namespaces' copy reads for `INDEX_SKIP_SECONDS`, and the caller scans."""
    try:
        hits = await _copy_whole_page(q, namespaces, ch, exact=exact)
    except Exception as e:  # noqa: BLE001 — a failed copy read is answered by the scan
        log.warning(
            "copy read failed for org %s; its namespaces are scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        hits = None
    if hits is None:
        for ns in namespaces:
            _skips.put((q.org, ns), True)
        return None
    return hits[: int(q.top_k)]

"""How a memory search's fact statement ranks one namespace's scope, by the scope's
vector method (`methods.method_for`), and what it reports of it.

`exact` and `codes_first` scopes rank by today's scan of `loom.memory_embeddings`
(`fact_sql._fact_leg_sql` with no candidates): its statements are unchanged. An `hnsw`
scope whose graph is ready and vouched for proposes keys instead: the nearest rows of
either leg (a memory's value vector and its key vector) in the scope's partition of
`loom.memory_vectors`, one per memory key (`vector_index.candidates`). The fact
statement then ranks those keys' rows of `loom.memory_embeddings` with the scan's rank
expression, order and limit, its head test (`fact_sql.head_test_sql`) and every term of
the request, so a key's live head alone is served: a key an old version's row proposed
is ranked by its head, or left out when the key has none, and a filter or a label
removal the graph cannot see still decides. The graph only picks the rows the
statement ranks, and the statement orders them as the scan does, so a namespace's page
moves with its method only where the graph's candidates leave a row out.

An `ivf` scope whose clusters serve (its build `ready`, `methods.method_from`) proposes
keys the same way, from its coded copy (`loom.memory_ivf`): the rows of either leg of the
scope in the fresh tier and in the clusters nearest the query by its serving generation
(`copy_routers.centroids`, `ivf.probe_ids`), read codes first and rescored, with the
probes the clamp cut named in the report. A copy read as one cluster reads every
cluster. A revised memory's old version keeps its copy row until the build's audit
deletes it, and the fact statement ranks the key it proposes by its live head, as it does
a graph's. Its refusals are a graph's, its shares weighed against the copy's rows of the
scope; while a process below the copies' migration is live it is scanned
(`unverified`).

A request that reads a readable shadow beside its namespace takes the same path when
the shadow's derived scope serves its clusters (`shadow_clusters`, its build `ready`
under the target's current reset): beside the keys of the namespace's graph or copy,
the shadow's copy rows of the scope propose theirs, read within the key ranges of the
label sets the reader holds there (`access_sets.shadow_ranges`), set 0 whole, each
clustered set within its fresh tier and the clusters nearest the query
(`shadow_clusters.routed`), every other set whole, nothing for a shadow with no
readable set, codes first; and the fact statement ranks every key's rows of the
namespace and the shadow under its label condition. Each side's share is weighed on
its own rows: the namespace's counts read its own heads alone, and the shadow's read
asks for the candidates of the share of the heads the reader may read there that the
request's filters keep (`_shadow_count`), which turns the request to the scan as the
namespace's does. A read of the shadow that fails is answered by the scan (`failed`).

The scan serves, and the leg is named with why, when:

- the request's mode ranks by more than the vector distance or adds a predicate of its
  own, it reads statuses or types the index does not hold, or rows of a namespace
  beside its own: a readable shadow whose derived scope does not serve its clusters,
  one the read would take whole (`access_sets.shadow_ranges`: the copy carries no label
  column, so such a read would rank rows the reader may not read and leave readable
  ones out), one whose sets the caller reads on its own rows alone
  (`LabelScope.own_only`), or while a process below
  `vector_copy.MEMORY_SHADOW_MIGRATION` is live (`filtered`);
- the graph is not built (`building`), no `ready` row vouches for it (`unverified`), or
  this process saw a read of it fail in the last 30 s (`failed`);
- the statement's rows pass half `vector_index_candidate_ceiling`, which a read whose
  candidates are half key rows cannot fill (`page_size`), or the rows its candidates
  rescore pass the bound (`merging`);
- the label removals the request does not hold keep less than
  `vector_filter_postfilter_min_share` of the scope's index rows (`permission`), or
  its filters and those removals together do (`filtered`). The base is the scope's
  value rows in the index, the rows its graph proposes from (`vector_index.scope_rows`),
  and the share is a count of the namespace's own heads the removals keep, sent beside
  the base's, then one of those every term keeps (`vector_index.kept_count`), each kept
  `FILTER_SHARE_SECONDS` and sent once at a time for the reads of one scan slot account
  (`scan_slots.current_account`). A count that fails, or a scope with no index row, gives
  no share (`filtered`, or `permission` under removals alone). A count that cannot read
  its rows in `FILTER_COUNT_SECONDS` leaves its share unknown: the graph serves with the
  larger candidate count, and a page left short falls to the scan;
- the ranked page is shorter than the statement's limit while the graph had more
  candidates to give (`permission` under removals alone, else `filtered`).

A read asks for at most the ceiling's candidates: one clamped there whose keys leave
the page short falls to the scan as above. So does a page that the clock's terms or the
heads' state left short: the index keeps a version whose end (`valid_to`, `expires_at`)
passed, and a dead version until the audit. Such a page is no fault of the graph, so
the next search reads the graph again; only a failed read is skipped for a while.

A scope whose `hnsw` is the class default, with no `method` row, is ranked by its scan
with no reason: a build begins only for a scope whose own `method` row, or with none the
namespace-wide one, says `hnsw`.
A scan is named as the statement reads it: `codes_first` while the fact statement
reads the codes first (`patch_parts.fact_codes_first`), else `exact`. A search at a past
record time runs its own statement (`past_time_search.vector_leg`), which reads no
graph or copy: `past_leg` names it as that scan, with `version_resolved` for a scope
whose graph or clusters would serve a search with no time field.

The chunk leg's stage 1 (`chunks._stage_one`) is planned apart (`chunk_candidates`): a
namespace whose `chunks` scope is `hnsw` (either memory scope's method is,
`methods.method_from`) and whose chunk graph (`loom.memory_chunk_vectors`) is ready and
vouched for, or `ivf` (neither is `hnsw` and one is `ivf`) with its chunk clusters
serving (`loom.memory_chunk_ivf`), proposes the chunk row keys nearest to the query, and
stage 1 ranks the rows of `loom.memory_chunks` with those keys under every term of its
scan, each by the distance the graph measured on its own text.
Stage 2 is unchanged. The scan serves stage 1 when the request reads a readable shadow or
names a run, a required tag, a pack's repositories or a private note, its label removals
hide rows of the namespace, the graph is not built, vouched for or readable, its limit
passes the ceiling, or the share of the graph's rows its agent, user and session bounds
keep is below `vector_filter_postfilter_min_share`. A page the graph's chunks leave
short while the graph had more to give is read again by the scan. A chunk graph whose
state, or the fleet's beat, cannot be read (`unverified`), or whose read failed in the
last 30 s (`failed`), is noted in `degraded` as
`memory.search: chunk_index_fallback (<reason>)`, for the request's own leg alone, as
the fact leg's skips are. The chunk plan names no entry of `coverage.legs[].vector`:
that list holds one entry for each namespace, which the fact leg's plan fills, and a
second of the chunk leg's would need a field of the wire model to tell the two apart.
The request's ledger row notes it as the memory class's `chunks` scope
(`request_work.note_vector_leg`), with why a graph could not serve it whatever the
scope's state (`LegPlan.would_skip`), as the fact leg is noted.

A write's conflict read (`conflicts.nearest_peer_rows`) takes its candidates the same
way (`peer_keys`): on a scope whose graph or clusters serve, the keys of the
namespace's own rows whose value vectors they find nearest, which its first stage ranks
by their live heads, under the refusals above that do not weigh a request's terms. A
copy read as one cluster proposes none: its read would rank every row of the scope's
copy, so the conflict read scans the scope as before. A read narrowed to the writer's
user or session is weighed as a filtered search is, by the share of the scope's index
rows the writer holds (`_writer_candidates`). It reports nothing.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import Any, Final, NamedTuple, Protocol

from server.core import instances, label_scope, naming, request_work, scan_slots
from server.core.background import gather_or_cancel
from server.core.ch_errors import TIMEOUT_EXCEEDED_CODE
from server.core.ch_errors import error_code as ch_error_code
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import MISS, TtlCache
from server.core.vectors.index import (
    access_sets,
    budget,
    copy_routers,
    ivf,
    methods,
    thresholds,
)
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import CHUNKS_SCOPE, Method
from server.core.vectors.patch_parts import fact_codes_first
from server.identity.domain.read_scope import ReadFilters, row_in_read_scope, scope_where
from server.knowledge.app import vector_index_read
from server.knowledge.app.vector_index_read import LegPlan
from server.memory.app import shadow_clusters
from server.memory.app.retrieval.fact_sql import candidate_params, fact_limit
from server.memory.app.retrieval.retry import _spanned
from server.memory.domain.memory_types import excluded_from_unfiltered_search
from server.memory.domain.search_sql import (
    CHUNKS,
    EMBEDDINGS,
    fact_table,
    hard_tag_filter,
    identity_bounds,
    label_of,
    names_sql,
)
from server.memory.domain.search_types import SearchQuery, _CHClient
from server.memory.domain.temporal_sql import served_status_sql
from server.memory.domain.vector_copy import MEMORY_COPY_MIGRATION, MEMORY_SHADOW_MIGRATION
from server.memory.domain.vector_index import MEMORY_CHUNK_INDEX, MEMORY_INDEX, fact_candidates
from server.memory.store import chunk_vector_index as chunk_repo
from server.memory.store import vector_copy as copy_repo
from server.memory.store import vector_index as repo
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# The modes whose fact statement orders by the vector distance and adds no predicate
# of its own: the order a graph's candidates serve.
GRAPH_MODES: Final = frozenset({"semantic", "hybrid", "rrf"})
# The methods whose index proposes the keys a statement ranks: a graph, or clusters.
INDEXED_METHODS: Final[frozenset[Method]] = frozenset({"hnsw", "ivf"})
# The terms of the fact statement's WHERE that the index's own rows meet: the scope, the
# model, a vector, no tombstone, a served status and a type an unfiltered search reads
# (`vector_index.servable`). Every other term filters the rows a graph proposes.
_HELD: Final = frozenset(
    {
        "e.org = {org:String}",
        "e.scope = {scope:String}",
        "e.embedding_model = {model:String}",
        "e.embedding_dim > 0",
        "e.tombstoned_at IS NULL",
        served_status_sql(alias="e"),
        "e.memory_type NOT IN {non_searchable:Array(String)}",
    }
)
# The clock's terms: post-filters of every read, since a row's index row stays when its
# end passes (`vector_index.servable`). They leave few rows out, so no count weighs
# them; a page they leave short falls to the scan.
_CLOCK: Final = frozenset(
    {
        "(e.expires_at IS NULL OR e.expires_at > now())",
        "(e.valid_to IS NULL OR e.valid_to > now())",
    }
)
# A parameter a term names: `{name:Type}`.
_PLACEHOLDER: Final = re.compile(r"\{(\w+):")
# What a count counts: (org, namespace, the scope as this process's caches name it,
# model).
_Counted = tuple[str, str, str, str]
# A count's key: what it counts, and the digest of its terms and the values they name.
_CountKey = tuple[str, str, str, str, str]
# A write's conflict read of an index: its rows, one per index row, and the rows it
# asked for.
_PeerRows = tuple[list[dict[str, Any]], int]
# What this process's caches name a scope's coded copy by, apart from its graph's.
IVF_SCOPE: Final = "ivf:"
# What they name the readable shadow's copy of a namespace by, and its counts by, before
# the scope they weigh.
SHADOW_SCOPE: Final = "shadows"
# The memory scope a write's conflict read ranks (`peer_keys`): the namespace's own rows,
# as its scan reads them.
PEER_SCOPE: Final = "private"


class _GraphRead(Protocol):
    """A store read of a scope's index rows nearest a vector through its graph: a
    search's, one row per memory key (`vector_index.candidates`), or a write's conflict
    read's, one per index row (`vector_index.leg_rows`)."""

    def __call__(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        scope: str,
        vector: Sequence[float],
        count: int,
        candidate_list: int,
        seconds: int,
    ) -> Awaitable[list[dict[str, Any]]]: ...


@dataclasses.dataclass(frozen=True)
class MemoryLegPlan:
    """How the fact statement ranks one namespace's scope."""

    # The path it takes and why it is not the scope's method, when it is not.
    leg: LegPlan
    # The scan the leg names while no graph serves it, as the fact statement reads it.
    scan: Method
    # The keys the graph proposed, nearest first; None for the scan.
    fact_keys: tuple[copy_repo.FactKey, ...] | None = None
    # The graph gave every candidate asked for: more keys lie past them.
    full: bool = False
    # The probes a clustered read routed and kept, when the scan threshold cut them.
    clamped: tuple[int, int] | None = None
    # The memory scope the leg reads, `private` or `shared`: every plan names it, so a
    # private read is never counted as a shared one.
    scope: str = dataclasses.field(kw_only=True)

    def fell(self) -> MemoryLegPlan:
        """The plan once the graph's page came back short: the scan, named with the
        reason the plan gave a short page, else `filtered`: the clock's terms and the
        heads' state filter what the graph proposes."""
        reason = self.leg.fallback or vi.SKIP_FILTERED
        leg = LegPlan(self.leg.namespace, self.scan, reason, would_skip=reason)
        return MemoryLegPlan(leg, self.scan, scope=self.scope)


class FactRows(NamedTuple):
    """The fact statement's rows, and the plan they were read by."""

    rows: list[dict[str, Any]]
    # The graph's, or the scan's once a short page of the graph's keys fell to it.
    plan: MemoryLegPlan


class Narrowing(NamedTuple):
    """The terms of a fact statement's WHERE that leave out rows the graph proposes."""

    # The request's filters: every term but the index's own (`_HELD`), the clock's and
    # the namespace term.
    filters: list[str]
    # The namespace term when it leaves out rows of the namespace itself, the label
    # removals the request does not hold (`LabelScope.narrows`); None when it does not.
    removals: str | None

    def terms(self) -> list[str]:
        return [*self.filters, *([self.removals] if self.removals else [])]

    def reason(self) -> str:
        """Why a read under these terms falls to the scan: `filtered` under filters,
        `permission` under the removals alone."""
        return vi.SKIP_FILTERED if self.filters else vi.SKIP_PERMISSION


class Shares(NamedTuple):
    """The shares of a scope's index rows that a request's narrowing terms keep; None for
    one whose count could not read its rows in `FILTER_COUNT_SECONDS`."""

    # Under the label removals alone; 1.0 with none.
    readable: float | None
    # Under every term; the removals' share where that alone is below the cut, which the
    # filters only lower.
    kept: float | None


class CountFailed(Exception):
    """A count failed other than by its time limit: its share is unknown and kept for no
    later search."""


# The scopes whose graph this process does not read for `INDEX_SKIP_SECONDS`, by (org,
# namespace, scope).
_skips: TtlCache[tuple[str, str, str], bool] = TtlCache(
    vi.INDEX_SKIP_SECONDS, name="memory.index_skips", maxsize=10_000
)
# A scope's value rows in the index, the base of the shares of every set of terms
# searched in it, by the scope's key; None when the count passed its time limit.
_rows: TtlCache[_CountKey, int | None] = TtlCache(
    vi.FILTER_SHARE_SECONDS, name="memory.index_scope_rows", maxsize=10_000
)
# The heads a request's removals, or its filters and removals, keep, by their key; None
# when the count passed its time limit.
_kept: TtlCache[_CountKey, int | None] = TtlCache(
    vi.FILTER_SHARE_SECONDS, name="memory.index_kept_counts", maxsize=10_000
)
# A scope's value rows in the index that a writer's user or session holds, by their key;
# None when the count passed its time limit.
_writer_rows: TtlCache[_CountKey, int | None] = TtlCache(
    vi.FILTER_SHARE_SECONDS, name="memory.index_writer_rows", maxsize=10_000
)
# The counts running, by the scan slot account their reads count on, the cache they fill
# and their key: reads of one account that miss a count while it runs wait for it rather
# than send it again. A search's count counts on its own account, so no search waits for
# another's claim or takes its refusal; reads on no account share one.
_running: SingleFlight[tuple[scan_slots.Account | None, str, _CountKey], int | None] = (
    SingleFlight()
)


def reset_caches() -> None:
    """Tests only."""
    _skips.clear()
    _rows.clear()
    _kept.clear()
    _writer_rows.clear()


async def _scan(ch: _CHClient) -> Method:
    """The scan the fact statement reads a scope by while no graph serves it: the codes
    first when `fact_codes_first` says so, else the exact scan."""
    return "codes_first" if await fact_codes_first(ch) else "exact"


def _scanned(q: SearchQuery, scan: Method, reason: str | None = None) -> MemoryLegPlan:
    return MemoryLegPlan(LegPlan(q.namespace, scan, reason), scan, scope=q.scope)


def _index_serves(state: methods.MethodState) -> tuple[bool, str | None]:
    """Whether the scope's state serves its graph or its clusters, and why not when it
    plans one: none is planned with every index switched off (`budget.switched_off`), or
    with neither the configured nor the serving method `hnsw` or `ivf` (no reason); one
    whose graph or clusters do not serve yet names why (`MethodState.graph_skip`)."""
    if budget.switched_off() or INDEXED_METHODS.isdisjoint((state.configured, state.serving)):
        return False, None
    if state.serving not in INDEXED_METHODS:
        return False, state.graph_skip()
    return True, None


def _widened(q: SearchQuery) -> bool:
    """Whether the request reads rows the index holds none of: a status or a type an
    unfiltered search does not serve."""
    excluded = set(excluded_from_unfiltered_search())
    return (
        q.include_duplicates
        or q.include_superseded
        or q.include_proposed
        or q.memory_type in excluded
        or not excluded.isdisjoint(q.memory_types)
    )


class ShadowRead(NamedTuple):
    """The readable derived shadow of a request's namespace, read through its coded copy
    beside the namespace's index: its name, the (shadow, set id) key ranges of the label
    sets the reader holds there, set 0 among them (`access_sets.shadow_ranges`), and the
    value of its target's `generation` row the read routes by
    (`shadow_clusters.serving`)."""

    shadow: str
    pairs: list[tuple[str, int]]
    generation: str


# The keys a read of a shadow proposes, nearest first, and whether it gave every
# candidate asked for.
ShadowKeys = tuple[tuple[copy_repo.FactKey, ...], bool]


def _shadow_ranges(q: SearchQuery) -> tuple[str, list[tuple[str, int]]] | str | None:
    """The readable shadow the request reads beside its namespace, with the (shadow, set
    id) key ranges of its copy a read of it takes (`access_sets.shadow_ranges`): None
    when it reads none; `filtered` when it reads rows of another namespace, the label
    sets of its shadow could not be read, it reads the caller's own rows of a set read
    on those alone (`LabelScope.own_only`), whose range a read of the readable sets does
    not take, or the read would take the shadow whole: the graph and the copies hold no
    row of a shadow beside them, and a copy row carries no label column, so a whole
    read's candidates would be the nearest rows of every label set, of which the reader
    may read few; the scan serves."""
    label = label_of(q)
    names = label_scope.read_names(label, table=EMBEDDINGS)
    if names == [q.namespace]:
        return None
    shadow = naming.shadow_of(q.namespace)
    if names != [q.namespace, shadow] or label.shadows_unread or label.own_only.get(shadow):
        return vi.SKIP_FILTERED
    pairs, whole = access_sets.shadow_ranges(label.shadows, [shadow], capped=label.capped)
    return vi.SKIP_FILTERED if whole else (shadow, pairs)


async def _request_read(
    q: SearchQuery, values: index_state.SlotValues | None
) -> ShadowRead | str | None:
    """Why no graph serves this request, whatever its scope's state; else how its
    readable shadow is read beside the namespace's index, None when it reads none. No
    index holds a shadow's rows, so a request that reads one is scanned (`filtered`)
    unless the shadow's copy may propose them (`_shadow_ranges`), every process is past
    `MEMORY_SHADOW_MIGRATION` and its derived scope serves its clusters in the org's
    state `values`. The shadow's counts, clusters and candidates are read beside the
    namespace's plan, and stopped when that plan turns to the scan (`_plan_leg`)."""
    if q.search_mode not in GRAPH_MODES or _widened(q):
        return vi.SKIP_FILTERED
    ranges = _shadow_ranges(q)
    if ranges is None or isinstance(ranges, str):
        return ranges
    shadow, pairs = ranges
    if not await instances.fleet_at_cached(MEMORY_SHADOW_MIGRATION):
        return vi.SKIP_FILTERED
    generation = shadow_clusters.serving(shadow, values)
    return vi.SKIP_FILTERED if generation is None else ShadowRead(shadow, pairs, generation)


def _shadow_skip(q: SearchQuery) -> tuple[str, str, str]:
    """The key this process skips the reads of the request's shadow by."""
    return (q.org, q.namespace, f"{IVF_SCOPE}{SHADOW_SCOPE}")


async def _shadow_keys(
    q: SearchQuery,
    read: ShadowRead,
    where: Sequence[str],
    params: Mapping[str, Any],
    ch: _CHClient,
) -> ShadowKeys | str:
    """The keys the readable shadow's copy rows of the scope propose (`ShadowRead`), as
    many as the shadow's own share asks for (`_shadow_count`), routed by the clusters its
    `generation` row names, codes first at the multiplier its check settled on, and
    whether the read gave every candidate asked for; or why the scan serves instead.
    Where the request's filters have the shadow's heads of the scope counted, a reader
    of none of them is proposed no key, with no read of the copy; with no filter the
    copy is read, and the fact statement's label condition keeps what it may rank. A
    read that fails is answered by the scan (`failed`), and the shadow is read so for
    `INDEX_SKIP_SECONDS`."""
    count = await _shadow_count(q, read.shadow, where, params, ch)
    if isinstance(count, str):
        return count
    if not count:
        return (), False
    try:
        clusters = await shadow_clusters.clusters_of(
            q.org, read.shadow, model=q.embedding_model, value=read.generation
        )
        pairs, probed = await shadow_clusters.routed(read.shadow, read.pairs, clusters, q.query_vec)
        rows = await _spanned(
            "ch.query.memory_ivf",
            copy_repo.shadow_candidates(
                q.org,
                model=q.embedding_model,
                scope=q.scope,
                vector=q.query_vec,
                pairs=pairs,
                clusters=probed,
                count=count,
                multiplier=shadow_clusters.multiplier_of(clusters),
                seconds=vi.SEARCH_READ_SECONDS,
            ),
        )
    except Exception as e:  # noqa: BLE001 — a failed read of the shadow is answered by the scan
        log.warning(
            "memory shadow clustered read failed for org %s; its scope is scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        _skips.put(_shadow_skip(q), True)
        return vi.SKIP_FAILED
    return tuple(map(copy_repo.fact_candidate_key, rows)), sum(int(r["n"]) for r in rows) >= count


def _beside(q: SearchQuery, plan: MemoryLegPlan, shadow: ShadowKeys | str) -> MemoryLegPlan:
    """`plan`, which proposes keys, with the keys of the shadow's read (`_shadow_keys`)
    after its own; the scan when the shadow's read turned to it."""
    assert plan.fact_keys is not None  # `plan_leg` joins only a plan with keys
    if isinstance(shadow, str):
        return _scanned(q, plan.scan, shadow)
    keys, full = shadow
    merged = tuple(dict.fromkeys((*plan.fact_keys, *keys)))
    return dataclasses.replace(plan, fact_keys=merged, full=plan.full or full)


async def _shadow_count(
    q: SearchQuery, shadow: str, where: Sequence[str], params: Mapping[str, Any], ch: _CHClient
) -> int | str:
    """The candidates a read of the shadow asks for: the statement's
    (`_candidate_count`), raised as a filtered read of the namespace's is
    (`_share_count`) while the request's filters keep less than all of the shadow's heads
    of the scope the reader may read (`_shadow_heads`), and none when the reader may read
    none of them; with no filter, the statement's, with no head counted. Or why the scan
    serves instead: `page_size` for a statement past half the ceiling, `filtered` when
    the filters keep less than `vector_filter_postfilter_min_share` of those heads or a
    count failed."""
    wanted = _candidate_count(fact_limit(q.top_k))
    if wanted is None:
        return vi.SKIP_PAGE_SIZE
    filters = _narrowing(q, where).filters
    if not filters:
        return wanted
    try:
        readable, kept = await _spanned(
            "ch.query.memory_vector_counts", _shadow_heads(q, shadow, filters, params, ch)
        )
    except CountFailed:
        return vi.SKIP_FILTERED
    if readable == 0:
        return 0
    share = None if readable is None else _share(kept, readable)
    asked = _share_count(share, wanted)
    return vi.SKIP_FILTERED if asked is None else asked


async def _shadow_heads(
    q: SearchQuery,
    shadow: str,
    filters: Sequence[str],
    params: Mapping[str, Any],
    ch: _CHClient,
) -> tuple[int | None, int | None]:
    """The shadow's heads of the scope that the request's label condition admits, then
    those its `filters` keep too, with the values of `params` they name: two counts of
    the shadow's heads (`vector_index.kept_count`), sent together and kept as the
    namespace's are (`_counted`), under the scope `shadows:<scope>`. The read covers set
    0 and the label sets the reader holds alone (`_shadow_ranges` scans a shadow it would
    read whole), so its rows are about those the label condition admits, and a share of
    the filters is of them, not of every head of the shadow. None for a count that passed
    its time limit. Raises `CountFailed` when one failed."""
    label = names_sql(q, {}, table=fact_table(q))
    terms = [label, *filters]
    of = (q.org, q.namespace, f"{SHADOW_SCOPE}:{q.scope}", q.embedding_model)
    readable, kept = await gather_or_cancel(
        _counted(_kept, of, [label], params, _heads(q, shadow, [label], ch)),
        _counted(_kept, of, terms, params, _heads(q, shadow, terms, ch)),
    )
    return readable, kept


def _narrowing(q: SearchQuery, where: Sequence[str]) -> Narrowing:
    """The terms of `where` that a count weighs: the request's filters, and apart from
    them the namespace term when it leaves rows of the namespace out."""
    names = names_sql(q, {}, table=fact_table(q))
    held = _HELD | _CLOCK | {names}
    removals = names if label_of(q).narrows and names in where else None
    return Narrowing([w for w in where if w not in held], removals)


def _candidate_count(limit: int) -> int | None:
    """The candidates a graph read of a statement of `limit` rows asks for at this
    deployment's settings (`vector_index.fact_candidates`). A page a clamped read leaves
    short falls to the scan (`fact_rows`)."""
    return fact_candidates(
        limit, settings.vector_hnsw_rescore_multiplier, settings.vector_index_candidate_ceiling
    )


async def plan_leg(
    q: SearchQuery, where: Sequence[str], params: Mapping[str, Any], *, ch: _CHClient
) -> MemoryLegPlan:
    """How the fact statement whose WHERE is `where`, with its `params`, ranks the
    request's scope, its readable shadow read beside it (`_beside`), with why a graph
    could not serve it whatever the scope's method (`LegPlan.would_skip`): on a scope a
    scan serves, the request's own reason (`_request_read`, a readable shadow whose
    clusters do not serve among them) or what its filters and label removals narrow; on
    one whose graph serves, only the filter that sent the read to the scan. An
    unreadable state serves the scan."""
    values = await index_state.slot_values(MEMORY_INDEX, q.org)
    state = methods.method_from(values, q.namespace, "memory", q.scope)
    request = await _request_read(q, values)
    plan = await _plan_leg(q, state, request, where, params, ch=ch)
    would = ""
    if budget.switched_off() or state.serving != "hnsw":
        narrowing = _narrowing(q, where)
        reason = request if isinstance(request, str) else ""
        would = reason or (narrowing.reason() if narrowing.terms() else "")
    return dataclasses.replace(plan, leg=vector_index_read.with_would_skip(plan.leg, would))


async def _plan_leg(
    q: SearchQuery,
    state: methods.MethodState,
    request: ShadowRead | str | None,
    where: Sequence[str],
    params: Mapping[str, Any],
    *,
    ch: _CHClient,
) -> MemoryLegPlan:
    """The plan of the scope whose state is `state` for the request, as `_request_read`
    weighed it (`request`): a shadow whose reads this process skips (`_shadow_keys`) is
    scanned (`failed`)."""
    scan = await _scan(ch)
    serves, reason = _index_serves(state)
    if not serves:
        return _scanned(q, scan, reason)
    if isinstance(request, str):
        return _scanned(q, scan, request)
    if request is None:
        return await _indexed(q, state, where, params, scan, ch)
    if _shadow_skip(q) in _skips:
        return _scanned(q, scan, vi.SKIP_FAILED)
    # The shadow's read starts once the plan first waits on a statement, so a plan that
    # scans on what the process holds sends none of it, and one that scans later stops it.
    # Its count and candidate read run beside the namespace's plan, so they add no round
    # trip.
    keys = asyncio.ensure_future(_shadow_keys(q, request, where, params, ch))
    try:
        plan = await _indexed(q, state, where, params, scan, ch)
        return plan if plan.fact_keys is None else _beside(q, plan, await keys)
    finally:
        keys.cancel()
        await asyncio.gather(keys, return_exceptions=True)


async def _indexed(
    q: SearchQuery,
    state: methods.MethodState,
    where: Sequence[str],
    params: Mapping[str, Any],
    scan: Method,
    ch: _CHClient,
) -> MemoryLegPlan:
    """The plan of a scope whose graph or clusters serve, for a request one may serve."""
    if state.serving == "ivf":
        return await _clustered(q, where, params, scan, ch)
    verified = await index_state.verified_states(MEMORY_INDEX, q.org)
    graph = _graph_state(verified, (q.namespace, q.scope), q.embedding_model, len(q.query_vec))
    if isinstance(graph, str):
        return _scanned(q, scan, graph)
    if (q.org, q.namespace, q.scope) in _skips:
        return _scanned(q, scan, vi.SKIP_FAILED)
    wanted = _candidate_count(fact_limit(q.top_k))
    if wanted is None:
        return _scanned(q, scan, vi.SKIP_PAGE_SIZE)
    narrowed = await _narrowed_count(
        q, where, params, wanted, ch, base=_graph_rows, base_scope=q.scope
    )
    if isinstance(narrowed, str):
        return _scanned(q, scan, narrowed)
    count, fallback = narrowed
    if _merging(graph, count):
        return _scanned(q, scan, vi.SKIP_MERGING)
    return await _graph(q, count, fallback, scan)


async def past_leg(org: str, namespace: str, scope: str, *, ch: _CHClient) -> MemoryLegPlan:
    """How a search at a past record time ranks the scope: by its own statement over the
    versions held then, which reads the codes first as the fact statement does. The
    scope's state is weighed as `plan_leg` weighs it before the request (`_index_serves`):
    a scope whose graph or clusters serve is named `version_resolved`, one whose graph
    or clusters do not serve yet with why, and any other with no reason."""
    state = await methods.method_for(org, namespace, "memory", scope, spec=MEMORY_INDEX)
    scan = await _scan(ch)
    serves, reason = _index_serves(state)
    reason = vi.SKIP_VERSION_RESOLVED if serves else reason
    return MemoryLegPlan(LegPlan(namespace, scan, reason), scan, scope=scope)


def _graph_state(
    verified: index_state.Verified | None, unit: tuple[str, str], model: str, width: int
) -> vi.IndexState | str:
    """The graph of the build `unit` (namespace, scope), when it may serve a read of
    `model` at `width` whatever the read's terms; else why it serves none: the state
    unread (`unverified`), no graph (`building`), or the refusal of its build
    (`Verified.refusal`)."""
    if verified is None:
        return vi.SKIP_UNVERIFIED
    if unit not in verified.states:
        return vi.SKIP_BUILDING
    return verified.refusal(*unit, model=model, width=width) or verified.states[unit]


def _merging(graph: vi.IndexState, count: int) -> bool:
    """Whether a read of `count` candidates through `graph` rescores more rows than the
    bound."""
    return vi.rescored_by(graph.rescored_rows(), count) >= vi.RESCORING_BOUND_ROWS


def _graph_read(
    read: _GraphRead,
    org: str,
    namespace: str,
    scope: str,
    model: str,
    vector: Sequence[float],
    count: int,
) -> Awaitable[list[dict[str, Any]]]:
    """`read` of `count` candidates nearest to `vector` through the scope's graph, as a
    search reads it. It takes the process's client, under the request's read
    consistency as every statement of it does."""
    return _spanned(
        "ch.query.memory_vectors",
        read(
            org,
            namespace,
            model=model,
            scope=scope,
            vector=vector,
            count=count,
            candidate_list=max(settings.vector_hnsw_ef_search, count),
            seconds=vi.SEARCH_READ_SECONDS,
        ),
    )


async def _graph(q: SearchQuery, count: int, fallback: str | None, scan: Method) -> MemoryLegPlan:
    """The plan of a scope whose graph serves: the keys its read proposes, or the scan
    named `failed` when the read fails, which this process then skips for
    `INDEX_SKIP_SECONDS`."""
    try:
        rows = await _graph_read(
            repo.candidates, q.org, q.namespace, q.scope, q.embedding_model, q.query_vec, count
        )
    except Exception as e:  # noqa: BLE001 — a failed index read is answered by the scan
        log.warning(
            "memory vector index read failed for org %s; its scope is scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        _skips.put((q.org, q.namespace, q.scope), True)
        return _scanned(q, scan, vi.SKIP_FAILED)
    full = sum(int(r["n"]) for r in rows) >= count
    leg = LegPlan(q.namespace, "hnsw", count=count, fallback=fallback)
    return MemoryLegPlan(
        leg, scan, tuple(map(copy_repo.fact_candidate_key, rows)), full, scope=q.scope
    )


async def _narrowed_count(
    q: SearchQuery,
    where: Sequence[str],
    params: Mapping[str, Any],
    count: int,
    ch: _CHClient,
    *,
    base: Callable[[SearchQuery, _CHClient], Awaitable[int]],
    base_scope: str,
) -> tuple[int, str | None] | str:
    """The candidates a read of the scope under the request's narrowing terms asks for,
    and the reason a page it leaves short falls to the scan with; or the reason the scan
    serves instead, when the terms keep less than `vector_filter_postfilter_min_share`
    of the `base` rows, which this process's count cache names `base_scope`, or a count
    failed."""
    narrowing = _narrowing(q, where)
    if not narrowing.terms():
        return count, None
    shares: Shares | None = await _spanned(
        "ch.query.memory_vector_counts",
        _kept_shares(q, narrowing, params, ch, base=base, base_scope=base_scope),
    )
    cut = settings.vector_filter_postfilter_min_share
    if shares is None:
        return narrowing.reason()
    if shares.readable is not None and shares.readable < cut:
        return vi.SKIP_PERMISSION
    if (asked := _share_count(shares.kept, count)) is None:
        return vi.SKIP_FILTERED
    return asked, None if _keeps_all(shares.kept) else narrowing.reason()


async def _probes(
    spec: vi.IndexSpec, org: str, namespace: str, scope: str, model: str, vector: Sequence[float]
) -> tuple[list[int] | None, int, tuple[int, int] | None]:
    """The clusters a clustered read of the scope reads, from its serving generation
    (`copy_routers.centroids`): the fresh tier, the emptied ids and the probes nearest
    the query `vector`, clamped to the scan threshold (`ivf.probe_ids`); None, every
    cluster, for a copy read as one cluster. With the codes multiplier the generation's
    check settled on, and the probes routed and kept when the clamp cut them."""
    cents = await copy_routers.centroids(spec, org, namespace, "memory", scope, model)
    if cents is None:
        return None, settings.vector_ivf_codes_multiplier, None
    probes = max(settings.vector_ivf_probes, cents.probes)
    cids, clamped = await asyncio.to_thread(
        ivf.probe_ids, vector, cents, probes, thresholds.scan_rows("memory")
    )
    return cids, max(settings.vector_ivf_codes_multiplier, cents.codes_multiplier), clamped


async def _clustered(
    q: SearchQuery, where: Sequence[str], params: Mapping[str, Any], scan: Method, ch: _CHClient
) -> MemoryLegPlan:
    """The plan of a scope whose clusters serve: the keys the clustered read of its coded
    copy proposes (`vector_copy.candidates`), ranked by the fact statement as a graph's
    are, under the same refusals of a read the copy cannot serve (`page_size`, the
    narrowing shares against the copy's rows), or the scan named `failed` when the read
    fails, which this process then skips for `INDEX_SKIP_SECONDS`. A process below the
    copies' migration may write memories with no copy row: while one is live the scan
    serves (`unverified`)."""
    if not await instances.fleet_at_cached(MEMORY_COPY_MIGRATION):
        return _scanned(q, scan, vi.SKIP_UNVERIFIED)
    skip_key = (q.org, q.namespace, f"{IVF_SCOPE}{q.scope}")
    if skip_key in _skips:
        return _scanned(q, scan, vi.SKIP_FAILED)
    wanted = _candidate_count(fact_limit(q.top_k))
    if wanted is None:
        return _scanned(q, scan, vi.SKIP_PAGE_SIZE)
    narrowed = await _narrowed_count(
        q, where, params, wanted, ch, base=_copy_rows, base_scope=f"{IVF_SCOPE}{q.scope}"
    )
    if isinstance(narrowed, str):
        return _scanned(q, scan, narrowed)
    count, fallback = narrowed
    try:
        cids, multiplier, clamped = await _probes(
            MEMORY_INDEX, q.org, q.namespace, q.scope, q.embedding_model, q.query_vec
        )
        rows = await _spanned(
            "ch.query.memory_ivf",
            copy_repo.candidates(
                copy_repo.FACTS,
                q.org,
                q.namespace,
                model=q.embedding_model,
                vector=q.query_vec,
                cids=cids,
                count=count,
                multiplier=multiplier,
                seconds=vi.SEARCH_READ_SECONDS,
                scope=q.scope,
            ),
        )
    except Exception as e:  # noqa: BLE001 — a failed clustered read is answered by the scan
        log.warning(
            "memory clustered read failed for org %s; its scope is scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        _skips.put(skip_key, True)
        return _scanned(q, scan, vi.SKIP_FAILED)
    full = sum(int(r["n"]) for r in rows) >= count
    leg = LegPlan(q.namespace, "ivf", count=count, fallback=fallback)
    return MemoryLegPlan(
        leg, scan, tuple(map(copy_repo.fact_candidate_key, rows)), full, clamped, scope=q.scope
    )


class PeerKeys(NamedTuple):
    """The memory keys an index proposed for a write's conflict read, nearest first by
    the distance of their value vectors, and where the keys it did not propose begin."""

    keys: tuple[copy_repo.FactKey, ...]
    # The distance from which the index holds keys of the read it did not propose: the
    # nearest such key's, or the farthest row's of a read that gave every row it asked
    # for. None when it proposed every key of the read it holds.
    beyond: float | None

    def reaches(self, distance: float) -> bool:
        """Whether a key the index did not propose may lie within `distance`."""
        return self.beyond is not None and self.beyond <= distance


async def peer_keys(
    org: str,
    namespace: str,
    method: Method,
    *,
    model: str,
    vector: Sequence[float],
    limit: int,
    read_scope: ReadFilters,
    skipped: Collection[str],
) -> PeerKeys | None:
    """The keys of the namespace's own memories (scope `private`) inside the writer's
    `read_scope` nearest to a write's `vector` that the scope's graph or clusters
    propose for its conflict read of `limit` candidates (`_peer_page`); the keys
    `skipped` names (the write's own, a move's renamed one) take no place. None when the
    read ranks the scope by its scan instead: the serving `method` is neither `hnsw`
    nor `ivf`, the indexes are switched off, `limit` passes half
    `vector_index_candidate_ceiling`, the graph or the copy refuses the read
    (`_peer_graph_rows`, `_peer_copy_rows`), or this process saw a read of the graph or
    of the copy fail in the last `INDEX_SKIP_SECONDS`. A read that fails is skipped for
    that long, as a search's is.

    The read asks for `_peer_count` rows and proposes `limit` keys at most: the keyed
    rank of their live heads reads a granule of `loom.memory_embeddings` for each key it
    names."""
    if method not in INDEXED_METHODS or budget.switched_off():
        return None
    clustered = method == "ivf"
    count = _peer_count(limit, clustered=clustered)
    skip_key = (org, namespace, f"{IVF_SCOPE}{PEER_SCOPE}" if clustered else PEER_SCOPE)
    if count is None or skip_key in _skips:
        return None
    rows_of = _peer_copy_rows if clustered else _peer_graph_rows
    try:
        found = await rows_of(org, namespace, model, vector, read_scope, count)
    except Exception as e:  # noqa: BLE001 — a failed index read is answered by the scan
        log.warning(
            "memory conflict read of the %s index failed for org %s; its scope is scanned: %s",
            method,
            log_value(org),
            error_summary(e),
        )
        _skips.put(skip_key, True)
        return None
    if found is None:
        return None
    rows, asked = found
    return _peer_page(rows, count=asked, limit=limit, read_scope=read_scope, skipped=skipped)


def _peer_count(limit: int, *, clustered: bool) -> int | None:
    """The index rows a write's conflict read of `limit` keys asks for, before a
    narrowed writer's share weighs them (`_writer_candidates`). Through a graph, the
    candidates a search of `limit` rows asks for (`_candidate_count`): half of them may
    be key rows. From the clusters, whose read leaves the key rows out and rescores its
    codes by the multiplier the clusters' check settled on, twice `limit` value rows:
    the copy keeps a replaced version's row beside its head until its dead rows pass
    half of it (`DEAD_ROWS_SHARE`). None, the scan, when `limit` passes half
    `vector_index_candidate_ceiling`."""
    count = _candidate_count(limit)
    return 2 * limit if clustered and count is not None else count


async def _peer_graph_rows(
    org: str,
    namespace: str,
    model: str,
    vector: Sequence[float],
    read_scope: ReadFilters,
    count: int,
) -> _PeerRows | None:
    """The graph's `count` index rows nearest to a write's `vector`, one per row
    (`vector_index.leg_rows`), or as many as a narrowed writer asks for
    (`_writer_candidates`), and how many it asked for. None, the scan, when the graph
    may not serve a read of the write's model and width (`_graph_state`), the writer
    holds too little of the scope, or the read would rescore more rows than the bound
    (`_merging`)."""
    verified = await index_state.verified_states(MEMORY_INDEX, org)
    graph = _graph_state(verified, (namespace, PEER_SCOPE), model, len(vector))
    if isinstance(graph, str):
        return None
    asked = await _writer_candidates(org, namespace, model, read_scope, count, clustered=False)
    if asked is None or _merging(graph, asked):
        return None
    rows = await _graph_read(repo.leg_rows, org, namespace, PEER_SCOPE, model, vector, asked)
    return rows, asked


async def _peer_copy_rows(
    org: str,
    namespace: str,
    model: str,
    vector: Sequence[float],
    read_scope: ReadFilters,
    count: int,
) -> _PeerRows | None:
    """The copy's `count` value rows nearest to a write's `vector`, of the clusters
    nearest it (`_probes`, `vector_copy.value_rows`), or as many as a narrowed writer
    asks for (`_writer_candidates`), and how many it asked for. None, the scan, while a
    process below the copies' migration is live, when the writer holds too little of
    the scope, or when the copy is read as one cluster: its read would rank every value
    row of the scope's copy, as the scan ranks the scope's rows."""
    if not await instances.fleet_at_cached(MEMORY_COPY_MIGRATION):
        return None
    cids, multiplier, _clamped = await _probes(
        MEMORY_INDEX, org, namespace, PEER_SCOPE, model, vector
    )
    if cids is None:
        return None
    asked = await _writer_candidates(org, namespace, model, read_scope, count, clustered=True)
    if asked is None:
        return None
    rows = await _spanned(
        "ch.query.memory_ivf",
        copy_repo.value_rows(
            org,
            namespace,
            model=model,
            scope=PEER_SCOPE,
            vector=vector,
            cids=cids,
            count=asked,
            multiplier=multiplier,
            seconds=vi.SEARCH_READ_SECONDS,
        ),
    )
    return rows, asked


async def _writer_candidates(
    org: str, namespace: str, model: str, read_scope: ReadFilters, count: int, *, clustered: bool
) -> int | None:
    """The candidates a conflict read of `count` candidates in the writer's `read_scope`
    asks the index for, which holds every user's rows: `count` for a namespace-wide
    writer; for one narrowed to its user or session, by the share of the scope's value
    rows in the index the writer holds (`_share_count`). None, the scan, which the sort
    key narrows to the writer's own rows, below `vector_filter_postfilter_min_share`,
    when a count failed, or when the index holds no row of the scope. Both counts read
    the index's own value rows (`scope_rows`), each kept `FILTER_SHARE_SECONDS` and sent
    once at a time for the reads of one scan slot account; the scope's total is a
    search's base count too."""
    if not read_scope.narrowed:
        return count
    params: dict[str, Any] = {}
    terms = scope_where(read_scope, params)
    of = (org, namespace, f"{IVF_SCOPE}{PEER_SCOPE}" if clustered else PEER_SCOPE, model)
    rows_of = copy_repo.scope_rows if clustered else repo.scope_rows

    def counted(cache: TtlCache[_CountKey, int | None], under: list[str]) -> Awaitable[int | None]:
        return _counted(
            cache,
            of,
            under,
            params,
            lambda bound: rows_of(
                org, namespace, model=model, scope=PEER_SCOPE, terms=under, params=bound
            ),
        )

    try:
        rows, kept = await _spanned(
            "ch.query.memory_vector_counts",
            gather_or_cancel(counted(_rows, []), counted(_writer_rows, terms)),
        )
    except CountFailed:
        return None
    if rows == 0:
        return None
    return _share_count(None if rows is None else _share(kept, rows), count)


def _peer_page(
    rows: Sequence[Mapping[str, Any]],
    *,
    count: int,
    limit: int,
    read_scope: ReadFilters,
    skipped: Collection[str],
) -> PeerKeys:
    """The first `limit` memory keys of an index read of `count` rows, nearest first, by
    the distance of their value vectors, as a scan ranks the scope: a key row ranks
    nothing, a key outside the writer's `read_scope` or `skipped` takes no place, and a
    key that older versions propose again keeps its first, nearest one. With where the
    keys the read did not propose begin (`PeerKeys.beyond`)."""
    keys: dict[copy_repo.FactKey, None] = {}
    for r in rows:
        if r["leg_name"] != "value" or r["memory_key"] in skipped:
            continue
        if not row_in_read_scope(read_scope, r["user_id"], r["session_id"]):
            continue
        key = copy_repo.fact_candidate_key(r)
        if key in keys:
            continue
        if len(keys) == limit:
            return PeerKeys(tuple(keys), float(r["distance"]))
        keys[key] = None
    full = len(rows) >= count
    return PeerKeys(tuple(keys), float(rows[-1]["distance"]) if full and rows else None)


def _bound(terms: Sequence[str], params: Mapping[str, Any]) -> dict[str, Any]:
    """The parameters `terms` name, out of `params`: the query text, the vector and the
    limits that rank a search bind others, which no count reads."""
    return {
        name: params[name]
        for term in terms
        for name in _PLACEHOLDER.findall(term)
        if name in params
    }


def _graph_rows(q: SearchQuery, ch: _CHClient) -> Awaitable[int]:
    """The scope's value rows in its graph's partition (`vector_index.scope_rows`)."""
    return repo.scope_rows(q.org, q.namespace, model=q.embedding_model, scope=q.scope, ch=ch)


def _copy_rows(q: SearchQuery, ch: _CHClient) -> Awaitable[int]:
    """The scope's value rows in its coded copy (`vector_copy.scope_rows`)."""
    return copy_repo.scope_rows(q.org, q.namespace, model=q.embedding_model, scope=q.scope, ch=ch)


async def _kept_shares(
    q: SearchQuery,
    narrowing: Narrowing,
    params: Mapping[str, Any],
    ch: _CHClient,
    *,
    base: Callable[[SearchQuery, _CHClient], Awaitable[int]],
    base_scope: str,
) -> Shares | None:
    """The shares of the scope's value rows that propose its candidates (`base`: those of
    its graph's partition, `vector_index.scope_rows`, or of its coded copy,
    `vector_copy.scope_rows`, counted under `base_scope` in this process's cache, apart
    for each) that the label removals of `narrowing`, then all of its terms, keep, with
    the values of `params` they name; None when a count failed or the base holds no row.
    The base is one count of the rows' `leg` column, shared by every set of terms
    searched in the scope. The heads the removals keep are a count of the scope's heads
    through FINAL, shared by every set of filters searched under them and sent beside
    the base; the heads every term keeps are another, which the primary key narrows to
    the request's agent, user or session, and which is not read without filters or under
    removals that already keep less than the cut (`vector_index.kept_count`). Both count
    the namespace's own heads alone, as the base holds its own rows alone, whatever
    shadow the request reads beside it (`_shadow_heads` counts that one), so their keys
    need not name the shadow. A share whose count passed its time limit is None. The
    graph proposes from the index rows, dead versions among them until the audit, so the
    share is that of its candidates the terms keep."""
    removals = narrowing.removals
    of = (q.org, q.namespace, q.scope, q.embedding_model)
    rows_of = (q.org, q.namespace, base_scope, q.embedding_model)
    rows_count = _counted(_rows, rows_of, [], params, lambda _bound: base(q, ch))
    try:
        if removals:
            # The removals' count does not need the base: sent together, they hold the
            # fact leg back by one round trip.
            rows, removed = await gather_or_cancel(
                rows_count,
                _counted(_kept, of, [removals], params, _heads(q, q.namespace, [removals], ch)),
            )
        else:
            rows, removed = await rows_count, None
        if rows is None:
            return Shares(None, None)
        if rows == 0:
            return None
        readable = _share(removed, rows) if removals else 1.0
        cut = settings.vector_filter_postfilter_min_share
        if not narrowing.filters or (readable is not None and readable < cut):
            return Shares(readable, readable)
        terms = narrowing.terms()
        kept = _share(
            await _counted(_kept, of, terms, params, _heads(q, q.namespace, terms, ch)), rows
        )
    except CountFailed:
        return None
    return Shares(readable, kept)


def _heads(
    q: SearchQuery, namespace: str, terms: list[str], ch: _CHClient
) -> Callable[[dict[str, Any]], Awaitable[int]]:
    """The count of `namespace`'s heads of the request's scope that `terms` keep, with the
    values `_counted` binds (`vector_index.kept_count`)."""
    return lambda bound: repo.kept_count(
        q.org,
        namespace,
        scope=q.scope,
        model=q.embedding_model,
        terms=terms,
        params=bound,
        ch=ch,
    )


def _share(kept: int | None, rows: int) -> float | None:
    """The share of `rows` that `kept` is; None for a count that passed its time limit."""
    return None if kept is None else kept / rows


def _keeps_all(share: float | None) -> bool:
    """Whether terms that keep `share` of the index's rows keep every row; an unknown
    share (None) is not known to."""
    return share is not None and share >= 1.0


def _share_count(share: float | None, count: int) -> int | None:
    """The candidates a read of `count` candidates asks the index for under terms that
    keep `share` of its rows, as every filtered read does: `count` when they keep every
    row, the post-filter count (`vector_filter_fetch_multiplier`) when they keep at
    least `vector_filter_postfilter_min_share` or the share is unknown (None, a count
    past its time limit). None, the scan, below that share."""
    if share is not None and share < settings.vector_filter_postfilter_min_share:
        return None
    if _keeps_all(share):
        return count
    asked, _ = vi.postfilter_count(
        count, settings.vector_filter_fetch_multiplier, settings.vector_index_candidate_ceiling
    )
    return asked


async def _counted(
    cache: TtlCache[_CountKey, int | None],
    of: _Counted,
    terms: Sequence[str],
    params: Mapping[str, Any],
    count: Callable[[dict[str, Any]], Awaitable[int]],
) -> int | None:
    """`count`'s answer for the scope `of` names under `terms`, which it takes with the
    values of `params` they name, kept in `cache` under the terms and those values, and
    sent once at a time for them and the scan slot account its reads count on. None when
    it passed its time limit, which is kept as an answer is, so a scope too large to
    count costs one count a period. Raises `CountFailed` on any other failure, which is
    kept for no later read."""
    bound = _bound(terms, params)
    # `since` and `until` are the request's own instants, the same at each request that
    # sends them: the key takes their values as they are.
    key = (*of, vi.filter_digest(terms, bound))
    held = cache.get(key, MISS)
    if held is not MISS:
        return held

    async def once() -> int | None:
        try:
            answer: int | None = await count(bound)
        except Exception as e:  # a time-out is an answer; any other failure is CountFailed
            if ch_error_code(e) != TIMEOUT_EXCEEDED_CODE:
                log.warning(
                    "memory filter count failed for org %s; its scope is scanned: %s",
                    log_value(of[0]),
                    error_summary(e),
                )
                raise CountFailed from e
            answer = None
        cache.put(key, answer)
        return answer

    return await _running.run((scan_slots.current_account(), cache.name, key), once)


async def fact_rows(
    plan: MemoryLegPlan,
    read: Callable[[str, Mapping[str, Any]], Awaitable[list[dict[str, Any]]]],
    scan_sql: str,
    keyed_sql: Callable[[], Awaitable[str]],
    *,
    limit: int,
) -> FactRows:
    """The fact statement's rows under the scope's `plan` (`plan_leg`), and the plan they
    were read by. The scan statement `scan_sql` serves, or the keyed statement
    (`keyed_sql`) with the parameters of the keys the graph proposed beside the leg's
    own, through `read`. A graph's page that is shorter than `limit` while the graph had
    more candidates to give is read again by the scan: what the candidates left out may
    hold a nearer live row."""
    keys = plan.fact_keys
    if keys is None:
        return FactRows(await read(scan_sql, {}), plan)
    rows = await read(await keyed_sql(), candidate_params(keys))
    if plan.full and len(rows) < limit:
        return FactRows(await read(scan_sql, {}), plan.fell())
    return FactRows(rows, plan)


# A chunk row a graph proposes: its key (session_id, chunk_index, content_sha256) and the
# distance of its text.
GraphChunk = tuple[str, int, str, float]


@dataclasses.dataclass(frozen=True)
class ChunkPlan:
    """How the chunk leg's stage 1 reads one namespace's chunks."""

    # The chunk rows the graph proposed, nearest first, each once; None for the scan.
    chunks: tuple[GraphChunk, ...] | None = None
    # The graph gave every candidate asked for: more chunks lie past them.
    full: bool = False


_CHUNK_SCAN: Final = ChunkPlan()
# A chunk leg's plan, and why the scan serves it where the chunk scope names a graph or
# clusters or the request keeps them from it; None where they serve.
_ChunkLeg = tuple[ChunkPlan, str | None]


def _noted_scan(q: SearchQuery, reason: str) -> _ChunkLeg:
    """The scan of a namespace whose chunk graph does not serve for a reason that is no
    part of how the method works (`vi.NOTED_SKIPS`), noted in `degraded` for the request's
    own leg, as `record` notes the fact leg's."""
    if q.reports_vector_leg:
        degradations.partial("memory.search", "chunk_index_fallback", reason)
    return _CHUNK_SCAN, reason


def _chunk_request_reason(q: SearchQuery) -> str:
    """Why no chunk graph serves this request, whatever its state; '' when one may. The
    graph's rows hold the namespace's own chunks and their identity alone: a readable
    shadow's chunks, a run, and the tests of a chunk's parent that keep few of its chunks
    (a required tag, a pack's repositories, a named private note) are not in them
    (`filtered`), and label removals hide rows no count of them weighs (`permission`). An
    excluded tag, the exclusion of private notes and the parents the read does not serve
    leave few chunks out: stage 1 applies them, and a page they leave short falls to the
    scan."""
    labels = label_of(q)
    hard = hard_tag_filter(q)
    if (
        label_scope.read_names(labels, table=CHUNKS) != [q.namespace]
        or q.run_id is not None
        or q.repo_tags
        or q.private_tag
        or (hard is not None and hard.tags)
    ):
        return vi.SKIP_FILTERED
    return vi.SKIP_PERMISSION if labels.narrows else ""


def _chunk_identity(q: SearchQuery) -> tuple[list[str], dict[str, Any]]:
    """The terms of stage 1's identity predicate (`chunks._chunk_identity_pred`) over the
    index table's own columns, and the values they name: the agent of a private,
    agent-bound read, and the read's user and session bounds."""
    params: dict[str, Any] = {}
    terms = []
    if q.scope == "private" and q.agent not in ("*", "-"):
        terms.append("agent = {agent:String}")
        params["agent"] = q.agent
    return terms + identity_bounds(q, params, alias=""), params


def _chunk_count(limit: int) -> int | None:
    """The candidates a graph read of a stage 1 of `limit` rows asks for, at most
    `vector_index_candidate_ceiling`; None when `limit` passes the ceiling."""
    ceiling = settings.vector_index_candidate_ceiling
    if limit > ceiling:
        return None
    return min(vi.candidate_count(limit, settings.vector_hnsw_rescore_multiplier), ceiling)


async def chunk_candidates(q: SearchQuery, limit: int, *, ch: _CHClient) -> ChunkPlan:
    """How the chunk leg's stage 1 of `limit` rows reads the request's namespace: the
    chunk rows its graph or its clusters propose, or the scan. The chunk index follows
    the namespace's memory scopes (`IndexSpec.follows`). An unreadable state serves the
    scan. The request's own leg is noted for its ledger row (`_note_chunk_leg`)."""
    state = await methods.method_for(
        q.org, q.namespace, "memory", CHUNKS_SCOPE, spec=MEMORY_CHUNK_INDEX
    )
    plan, reason = await _chunk_plan(q, state, limit, ch)
    if q.reports_vector_leg:
        _note_chunk_leg(q, state, plan, reason)
    return plan


def _note_chunk_leg(
    q: SearchQuery, state: methods.MethodState, plan: ChunkPlan, reason: str | None
) -> None:
    """Note the chunk leg as the memory class's `chunks` scope
    (`request_work.note_vector_leg`): the method that ranked its chunks, why the scan did
    where the scope names a graph or clusters, and why a graph could not serve it
    whatever the scope's state (`vector_index_read.with_would_skip`): on a scope no graph
    serves, the request's own reason or the identity terms a scan weighs no share of, as
    `plan_leg` names the fact leg's."""
    method = state.serving if plan.chunks is not None else methods.scan_method(CHUNKS)
    would = ""
    if budget.switched_off() or state.serving != "hnsw":
        would = _chunk_request_reason(q) or (vi.SKIP_FILTERED if _chunk_identity(q)[0] else "")
    leg = vector_index_read.with_would_skip(LegPlan(q.namespace, method, reason), would)
    request_work.note_vector_leg(
        q.namespace, "memory", CHUNKS_SCOPE, leg.method, leg.skipped, leg.would_skip
    )


async def _chunk_plan(
    q: SearchQuery, state: methods.MethodState, limit: int, ch: _CHClient
) -> _ChunkLeg:
    """`chunk_candidates`' plan under the chunk scope's `state`, with why the scan serves
    it (`_ChunkLeg`), as `plan_leg` names the fact leg's."""
    serves, reason = _index_serves(state)
    if not serves:
        return _CHUNK_SCAN, reason
    if reason := _chunk_request_reason(q):
        return _CHUNK_SCAN, reason
    if state.serving == "ivf":
        return await _chunk_clustered(q, limit, ch)
    verified = await index_state.verified_states(MEMORY_CHUNK_INDEX, q.org)
    # The chunk index's one build unit of the namespace.
    graph = _graph_state(verified, (q.namespace, ""), q.embedding_model, len(q.query_vec))
    if graph == vi.SKIP_UNVERIFIED:
        return _noted_scan(q, vi.SKIP_UNVERIFIED)
    if isinstance(graph, str):
        return _CHUNK_SCAN, graph
    if (q.org, q.namespace, CHUNKS_SCOPE) in _skips:
        return _noted_scan(q, vi.SKIP_FAILED)
    count = await _chunk_narrowed_count(
        q,
        limit,
        ch,
        rows=chunk_repo.index_rows_count,
        kept=chunk_repo.kept_count,
        scope=CHUNKS_SCOPE,
        span="ch.query.memory_chunk_vector_counts",
    )
    if isinstance(count, str):
        return _CHUNK_SCAN, count
    if _merging(graph, count):
        return _CHUNK_SCAN, vi.SKIP_MERGING
    return await _chunk_graph(q, count)


async def _chunk_narrowed_count(
    q: SearchQuery,
    limit: int,
    ch: _CHClient,
    *,
    rows: Callable[..., Awaitable[int]],
    kept: Callable[..., Awaitable[int]],
    scope: str,
    span: str,
) -> int | str:
    """The candidates a read of the namespace's chunks for a stage 1 of `limit` rows
    asks for (`_chunk_count`), raised for the postfilter when the request's identity
    terms (`_chunk_identity`) may keep less than every row (`_share_count`); or why the
    scan serves instead: `page_size` when `limit` passes the ceiling, `filtered` when the
    terms keep less than `vector_filter_postfilter_min_share` of the rows or a count
    failed. `rows` counts the namespace's rows of the graph or the copy and `kept` those
    the terms keep, as `chunk_vector_index.index_rows_count` and `kept_count` do, each
    answer kept under `scope`."""
    count = _chunk_count(limit)
    if count is None:
        return vi.SKIP_PAGE_SIZE
    terms, params = _chunk_identity(q)
    if not terms:
        return count
    try:
        share = await _spanned(
            span, _chunk_share(q, terms, params, ch, rows=rows, kept=kept, scope=scope)
        )
    except CountFailed:
        return vi.SKIP_FILTERED
    asked = _share_count(share, count)
    return vi.SKIP_FILTERED if asked is None else asked


async def _chunk_share(
    q: SearchQuery,
    terms: list[str],
    params: dict[str, Any],
    ch: _CHClient,
    *,
    rows: Callable[..., Awaitable[int]],
    kept: Callable[..., Awaitable[int]],
    scope: str,
) -> float | None:
    """The share of the namespace's chunk rows (`rows`) that the identity `terms` keep
    (`kept`), each count kept `FILTER_SHARE_SECONDS` under `scope` and sent once at a
    time as the fact leg's are. None when a count passed its time limit. Raises
    `CountFailed` when a count failed, or the namespace holds no row."""
    org, namespace, model = q.org, q.namespace, q.embedding_model
    of = (org, namespace, scope, model)

    def total(_bound: dict[str, Any]) -> Awaitable[int]:
        return rows(org, namespace, model=model, ch=ch)

    def kept_by(bound: dict[str, Any]) -> Awaitable[int]:
        return kept(org, namespace, model=model, terms=terms, params=bound, ch=ch)

    total_rows, kept_rows = await gather_or_cancel(
        _counted(_rows, of, [], params, total), _counted(_kept, of, terms, params, kept_by)
    )
    if total_rows == 0:
        raise CountFailed
    return None if total_rows is None or kept_rows is None else kept_rows / total_rows


async def _chunk_graph(q: SearchQuery, count: int) -> _ChunkLeg:
    """The plan of a namespace whose chunk graph serves: the chunk rows its read
    proposes, or the scan, noted `failed`, when the read fails, which this process then
    skips for `INDEX_SKIP_SECONDS`."""
    try:
        rows = await _spanned(
            "ch.query.memory_chunk_vectors",
            chunk_repo.candidates(
                q.org,
                q.namespace,
                model=q.embedding_model,
                vector=q.query_vec,
                count=count,
                candidate_list=max(settings.vector_hnsw_ef_search, count),
                seconds=vi.SEARCH_READ_SECONDS,
            ),
        )
    except Exception as e:  # noqa: BLE001 — a failed index read is answered by the scan
        log.warning(
            "memory chunk index read failed for org %s; its chunks are scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        _skips.put((q.org, q.namespace, CHUNKS_SCOPE), True)
        return _noted_scan(q, vi.SKIP_FAILED)
    chunks = tuple(
        (str(r["session_id"]), int(r["chunk_index"]), str(r["sha"]), float(r["distance"]))
        for r in rows
    )
    return ChunkPlan(chunks, full=sum(int(r["n"]) for r in rows) >= count), None


async def _chunk_clustered(q: SearchQuery, limit: int, ch: _CHClient) -> _ChunkLeg:
    """How stage 1 reads a namespace whose chunk clusters serve: the chunk rows the
    clustered read of its coded copy proposes (`vector_copy.candidates`), under the
    chunk graph's refusals over the copy's rows, or the scan, noted `failed`, when the
    read fails, which this process then skips for `INDEX_SKIP_SECONDS`. While a process
    below the copies' migration is live the scan serves, noted `unverified`."""
    if not await instances.fleet_at_cached(MEMORY_COPY_MIGRATION):
        return _noted_scan(q, vi.SKIP_UNVERIFIED)
    skip_key = (q.org, q.namespace, f"{IVF_SCOPE}{CHUNKS_SCOPE}")
    if skip_key in _skips:
        return _noted_scan(q, vi.SKIP_FAILED)
    count = await _chunk_narrowed_count(
        q,
        limit,
        ch,
        rows=copy_repo.chunk_rows,
        kept=copy_repo.chunk_kept,
        scope=f"{IVF_SCOPE}{CHUNKS_SCOPE}",
        span="ch.query.memory_chunk_ivf_counts",
    )
    if isinstance(count, str):
        return _CHUNK_SCAN, count
    try:
        cids, multiplier, _clamped = await _probes(
            MEMORY_CHUNK_INDEX, q.org, q.namespace, CHUNKS_SCOPE, q.embedding_model, q.query_vec
        )
        rows = await _spanned(
            "ch.query.memory_chunk_ivf",
            copy_repo.candidates(
                copy_repo.CHUNKS,
                q.org,
                q.namespace,
                model=q.embedding_model,
                vector=q.query_vec,
                cids=cids,
                count=count,
                multiplier=multiplier,
                seconds=vi.SEARCH_READ_SECONDS,
            ),
        )
    except Exception as e:  # noqa: BLE001 — a failed clustered read is answered by the scan
        log.warning(
            "memory chunk clustered read failed for org %s; its chunks are scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        _skips.put(skip_key, True)
        return _noted_scan(q, vi.SKIP_FAILED)
    chunks = tuple(
        (str(r["session_id"]), int(r["chunk_index"]), str(r["sha"]), float(r["distance"]))
        for r in rows
    )
    return ChunkPlan(chunks, full=sum(int(r["n"]) for r in rows) >= count), None


def record(plan: MemoryLegPlan) -> None:
    """Record how the fact statement of a search's own leg ranked its namespace, in the
    request's report (`vector_index_read.reporting`): a later leg over the namespace
    replaces an earlier one, and a skip that is no part of how the method works is named
    in `degraded`. The statement of a supplemental leg, of a pass merged into its parent's
    answer, or of the count of a namespace the request's audience cut, records nothing
    (`SearchQuery.reports_vector_leg`)."""
    clamped = {plan.leg.namespace: plan.clamped} if plan.clamped else None
    vector_index_read.record(
        vector_index_read.Plan((plan.leg,)),
        clamped,
        op="memory.search",
        cls="memory",
        scope=plan.scope,
    )

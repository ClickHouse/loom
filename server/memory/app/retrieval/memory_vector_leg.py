"""How a memory search's fact statement ranks one namespace's scope, by the scope's
vector method (`methods.method_for`), and what it reports of it.

`exact` and `codes_first` scopes rank by today's scan of `loom.memory_embeddings`
(`fact_sql._fact_leg_sql` with no candidates): its statements are unchanged. An `hnsw`
scope whose graph is ready and vouched for proposes keys instead: the nearest rows of
either leg (a memory's value vector and its key vector) in the scope's partition of
`loom.memory_vectors`, one per memory key (`vector_index.candidates`). The fact
statement then ranks those keys' rows of `loom.memory_embeddings FINAL` with today's
rank expression and every term of the request, so a key's live head alone is served: a
key an old version's row proposed is ranked by its head, or left out when the key has
none, and a filter or a label removal the graph cannot see still decides.

The scan serves, and the leg is named with why, when:

- the request's mode ranks by more than the vector distance or adds a predicate of its
  own, it reads statuses or types the index does not hold, or rows of a namespace
  beside its own, a readable shadow (`filtered`);
- the graph is not built (`building`), no `ready` row vouches for it (`unverified`), or
  this process saw a read of it fail in the last 30 s (`failed`);
- the statement's rows pass `vector_index_candidate_ceiling`, which no read can fill
  (`page_size`), or the rows its candidates rescore pass the bound (`merging`);
- the label removals the request does not hold keep less than
  `vector_filter_postfilter_min_share` of the scope's rows (`permission`), or its
  filters and those removals together do (`filtered`), by two counts each kept
  `FILTER_SHARE_SECONDS`: the scope's rows and those the removals keep, shared by every
  set of filters, and the rows every term keeps; a count that fails, cannot read the
  scope in `FILTER_COUNT_SECONDS` or finds no row gives no share (`filtered`, or
  `permission` under removals alone);
- the ranked page is shorter than the statement's limit while the graph had more
  candidates to give (`permission` under removals alone, else `filtered`).

A read asks for at most the ceiling's candidates: one clamped there whose keys leave
the page short falls to the scan as above. So does a page that the clock's terms or the
heads' state left short: the index keeps a version whose end (`valid_to`, `expires_at`)
passed, and a dead version until the audit. Such a page is no fault of the graph, so
the next search reads the graph again; only a failed read is skipped for a while.

A scope whose `hnsw` is the class default, with no `method` row, is ranked by its scan
with no reason: a build begins only for a namespace whose `method` row says `hnsw`.
A scan is named as the statement reads it: `codes_first` while the fact statement
reads the codes first (`patch_parts.fact_codes_first`), else `exact`. A search at a past
record time runs its own statement (`past_time_search.vector_leg`) and plans none.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Final, NamedTuple

from server.core import label_scope
from server.core.ch_errors import TIMEOUT_EXCEEDED_CODE
from server.core.ch_errors import error_code as ch_error_code
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.ttl_cache import MISS, TtlCache
from server.core.vectors.index import budget, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import Method
from server.core.vectors.patch_parts import fact_codes_first
from server.knowledge.app import vector_index_read
from server.knowledge.app.vector_index_read import LegPlan
from server.memory.app.retrieval.fact_sql import candidate_params, fact_limit
from server.memory.domain.memory_types import excluded_from_unfiltered_search
from server.memory.domain.search_sql import label_of, names_key_sql, names_sql
from server.memory.domain.search_types import SearchQuery, _CHClient
from server.memory.domain.temporal_sql import served_status_sql
from server.memory.domain.vector_index import MEMORY_INDEX
from server.memory.store import vector_index as repo
from server.settings import settings

log = logging.getLogger(__name__)

# A memory key a graph proposes: (agent, user_id, session_id, memory_key).
FactKey = tuple[str, str, str, str]
# The modes whose fact statement orders by the vector distance and adds no predicate
# of its own: the order a graph's candidates serve.
GRAPH_MODES: Final = frozenset({"semantic", "hybrid", "rrf"})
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
# A count's key: (org, namespace, scope, model, digest of its terms and the values they
# name).
_CountKey = tuple[str, str, str, str, str]


@dataclasses.dataclass(frozen=True)
class MemoryLegPlan:
    """How the fact statement ranks one namespace's scope."""

    # The path it takes and why it is not the scope's method, when it is not.
    leg: LegPlan
    # The scan the leg names while no graph serves it, as the fact statement reads it.
    scan: Method
    # The keys the graph proposed, nearest first; None for the scan.
    fact_keys: tuple[FactKey, ...] | None = None
    # The graph gave every candidate asked for: more keys lie past them.
    full: bool = False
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

    @property
    def keyed(self) -> bool:
        """Whether the rows are the keys a graph proposed, ordered by `distance`."""
        return self.plan.fact_keys is not None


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
    """The shares of a scope's rows that a request's narrowing terms keep."""

    # Under the label removals alone; 1.0 with none.
    readable: float
    # Under every term; the removals' share where that alone is below the cut, which the
    # filters only lower.
    kept: float


# The scopes whose graph this process does not read for `INDEX_SKIP_SECONDS`, by (org,
# namespace, scope).
_skips: TtlCache[tuple[str, str, str], bool] = TtlCache(
    vi.INDEX_SKIP_SECONDS, name="memory.index_skips", maxsize=10_000
)
# A scope's servable heads and those a request's label removals keep, by the removals'
# key: the base of the shares of every set of filters searched under them. None when no
# count gave them.
_heads: TtlCache[_CountKey, repo.HeadCounts | None] = TtlCache(
    vi.FILTER_SHARE_SECONDS, name="memory.index_head_counts", maxsize=10_000
)
# The heads a request's filters and removals keep, by their key; None when no count gave
# them.
_kept: TtlCache[_CountKey, int | None] = TtlCache(
    vi.FILTER_SHARE_SECONDS, name="memory.index_kept_counts", maxsize=10_000
)


def reset_caches() -> None:
    """Tests only."""
    _skips.clear()
    _heads.clear()
    _kept.clear()


async def _scan(ch: _CHClient) -> Method:
    """The scan the fact statement reads a scope by while no graph serves it: the codes
    first when `fact_codes_first` says so, else the exact scan."""
    return "codes_first" if await fact_codes_first(ch) else "exact"


def _scanned(q: SearchQuery, scan: Method, reason: str | None = None) -> MemoryLegPlan:
    return MemoryLegPlan(LegPlan(q.namespace, scan, reason), scan, scope=q.scope)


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


def _request_reason(q: SearchQuery) -> str:
    """Why no graph serves this request, whatever its scope's state; '' when one may."""
    if q.search_mode not in GRAPH_MODES or _widened(q):
        return vi.SKIP_FILTERED
    # The graph holds the namespace's own rows: a readable shadow's are in no partition.
    if label_scope.names_read(label_of(q)) != [q.namespace]:
        return vi.SKIP_FILTERED
    return ""


def _narrowing(q: SearchQuery, where: Sequence[str]) -> Narrowing:
    """The terms of `where` that a count weighs: the request's filters, and apart from
    them the namespace term when it leaves rows of the namespace out."""
    names = names_sql(q, {})
    held = _HELD | _CLOCK | {names}
    removals = names if label_of(q).narrows and names in where else None
    return Narrowing([w for w in where if w not in held], removals)


def _candidate_count(limit: int, key_axis: bool) -> int | None:
    """The candidates a graph read of a statement of `limit` rows asks for, at most
    `vector_index_candidate_ceiling`; None when the statement's rows pass the ceiling,
    where a full read could not fill it. A key's value row and key row can both be among
    them, so the read asks for two per row of the statement at least, whatever
    `vector_hnsw_rescore_multiplier` says: a full read names `limit` keys or more. On the
    key axis the statement orders its candidates by the nearer of a key's two distances,
    which the graph's fold of a key's rows gives too. Off it the statement orders by the
    value distance alone and a key row ranks nothing: the read asks for twice as many.
    A read clamped to the ceiling names fewer keys than that may: a page it leaves short
    falls to the scan (`fact_rows`)."""
    ceiling = settings.vector_index_candidate_ceiling
    if limit > ceiling:
        return None
    count = max(vi.candidate_count(limit), 2 * limit)
    return min(count if key_axis else 2 * count, ceiling)


async def plan_leg(
    q: SearchQuery,
    where: Sequence[str],
    params: Mapping[str, Any],
    *,
    key_axis: bool,
    ch: _CHClient,
) -> MemoryLegPlan:
    """How the fact statement whose WHERE is `where`, with its `params`, on the key axis
    or off it, ranks the request's scope, with why a graph could not serve it whatever
    the scope's method (`LegPlan.would_skip`): on a scope a scan serves, the request's
    own reason or what its filters and label removals narrow; on one whose graph serves,
    only the filter that sent the read to the scan. An unreadable state serves the scan."""
    state = await methods.method_for(q.org, q.namespace, "memory", q.scope, spec=MEMORY_INDEX)
    plan = await _plan_leg(q, state, where, params, key_axis=key_axis, ch=ch)
    would = ""
    if budget.switched_off() or state.serving != "hnsw":
        narrowing = _narrowing(q, where)
        would = _request_reason(q) or (narrowing.reason() if narrowing.terms() else "")
    return dataclasses.replace(plan, leg=vector_index_read.with_would_skip(plan.leg, would))


async def _plan_leg(
    q: SearchQuery,
    state: methods.MethodState,
    where: Sequence[str],
    params: Mapping[str, Any],
    *,
    key_axis: bool,
    ch: _CHClient,
) -> MemoryLegPlan:
    scan = await _scan(ch)
    if budget.switched_off() or "hnsw" not in (state.configured, state.serving):
        return _scanned(q, scan)
    if state.serving != "hnsw":
        return _scanned(q, scan, None if state.source == "default" else vi.SKIP_BUILDING)
    if reason := _request_reason(q):
        return _scanned(q, scan, reason)
    verified = await index_state.verified_states(MEMORY_INDEX, q.org)
    if verified is None or q.namespace not in verified.states:
        return _scanned(q, scan, vi.SKIP_UNVERIFIED if verified is None else vi.SKIP_BUILDING)
    if why := verified.refusal(q.namespace, model=q.embedding_model, width=len(q.query_vec)):
        return _scanned(q, scan, why)
    if (q.org, q.namespace, q.scope) in _skips:
        return _scanned(q, scan, vi.SKIP_FAILED)
    count = _candidate_count(fact_limit(q), key_axis)
    if count is None:
        return _scanned(q, scan, vi.SKIP_PAGE_SIZE)
    narrowing = _narrowing(q, where)
    fallback = None
    if narrowing.terms():
        shares = await _kept_shares(q, narrowing, params, ch)
        cut = settings.vector_filter_postfilter_min_share
        if shares is None:
            return _scanned(q, scan, narrowing.reason())
        if shares.readable < cut:
            return _scanned(q, scan, vi.SKIP_PERMISSION)
        if shares.kept < cut:
            return _scanned(q, scan, vi.SKIP_FILTERED)
        if shares.kept < 1.0:
            count, fallback = vi.postfilter_count(count), narrowing.reason()
    if vi.rescored_by(verified.states[q.namespace].rescored_rows(), count) >= (
        vi.RESCORING_BOUND_ROWS
    ):
        return _scanned(q, scan, vi.SKIP_MERGING)
    return await _graph(q, count, fallback, scan)


async def _graph(q: SearchQuery, count: int, fallback: str | None, scan: Method) -> MemoryLegPlan:
    """The plan of a scope whose graph serves: the keys its read proposes, or the scan
    named `failed` when the read fails, which this process then skips for
    `INDEX_SKIP_SECONDS`. The read has `vector_index_read_timeout_ms`, as a document
    graph read does, and takes the process's client, under the request's read
    consistency as every statement of it does."""
    try:
        rows = await repo.candidates(
            q.org,
            q.namespace,
            model=q.embedding_model,
            scope=q.scope,
            vector=q.query_vec,
            count=count,
            candidate_list=max(settings.vector_hnsw_ef_search, count),
            seconds=settings.vector_index_read_timeout_ms / 1000,
        )
    except Exception as e:  # noqa: BLE001 — a failed index read is answered by the scan
        log.warning(
            "memory vector index read failed for org %s; its scope is scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        _skips.put((q.org, q.namespace, q.scope), True)
        return _scanned(q, scan, vi.SKIP_FAILED)
    keys = tuple(
        (str(r["agent"]), str(r["user_id"]), str(r["session_id"]), str(r["memory_key"]))
        for r in rows
    )
    full = sum(int(r["n"]) for r in rows) >= count
    leg = LegPlan(q.namespace, "hnsw", count=count, fallback=fallback)
    return MemoryLegPlan(leg, scan, keys, full, scope=q.scope)


def _bound(terms: Sequence[str], params: Mapping[str, Any]) -> dict[str, Any]:
    """The parameters `terms` name, out of `params`: the query text, the vector and the
    limits that rank a search bind others, which no count reads."""
    return {
        name: params[name]
        for term in terms
        for name in _PLACEHOLDER.findall(term)
        if name in params
    }


async def _kept_shares(
    q: SearchQuery, narrowing: Narrowing, params: Mapping[str, Any], ch: _CHClient
) -> Shares | None:
    """The shares of the scope's servable heads that the label removals of `narrowing`,
    then all of its terms, keep, with the values of `params` they name; None when they
    are unknown: a count failed, could not read the scope in `FILTER_COUNT_SECONDS`, or
    found no row. The scope's heads and those the removals keep are one count
    (`vector_index.head_counts`), shared by every set of filters searched under those
    removals; the heads every term keeps are another (`vector_index.kept_count`), which
    the primary key narrows to the request's agent, user or session, and which is not
    read without filters or under removals that already keep less than the cut."""
    removals = narrowing.removals
    heads = await _counted(
        _heads,
        q,
        [removals] if removals else [],
        params,
        lambda names, bound: repo.head_counts(
            q.org,
            scope=q.scope,
            model=q.embedding_model,
            names=names,
            removals=removals,
            params=bound,
            ch=ch,
        ),
    )
    if heads is None or not heads.n:
        return None
    readable = heads.readable / heads.n
    if not narrowing.filters or readable < settings.vector_filter_postfilter_min_share:
        return Shares(readable, readable)
    terms = narrowing.terms()
    kept = await _counted(
        _kept,
        q,
        terms,
        params,
        lambda names, bound: repo.kept_count(
            q.org,
            scope=q.scope,
            model=q.embedding_model,
            names=names,
            terms=terms,
            params=bound,
            ch=ch,
        ),
    )
    return None if kept is None else Shares(readable, kept / heads.n)


async def _counted[T](
    cache: TtlCache[_CountKey, T | None],
    q: SearchQuery,
    terms: Sequence[str],
    params: Mapping[str, Any],
    count: Callable[[str, dict[str, Any]], Awaitable[T]],
) -> T | None:
    """`count`'s answer for the scope under `terms`, which it takes with the namespace
    term and the values of `params` they name, kept in `cache` under the terms and those
    values; None when it failed. A count that passed its limit is kept unknown as an
    answer is, so a scope too large to count costs one count a period."""
    bound = _bound(terms, params)
    # `since` and `until` are the request's own instants, the same at each request that
    # sends them: the key takes their values as they are.
    key = (q.org, q.namespace, q.scope, q.embedding_model, vi.filter_digest(terms, bound))
    held = cache.get(key, MISS)
    if held is not MISS:
        return held
    answer: T | None = None
    try:
        answer = await count(names_key_sql(q, bound), bound)
    except Exception as e:  # noqa: BLE001 — an unread count is answered by the scan, which is always right
        if ch_error_code(e) != TIMEOUT_EXCEEDED_CODE:
            log.warning(
                "memory filter count failed for org %s; its scope is scanned: %s",
                log_value(q.org),
                error_summary(e),
            )
            return None
    cache.put(key, answer)
    return answer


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


def record(plan: MemoryLegPlan) -> None:
    """Record how the fact statement of a search's own leg ranked its namespace, in the
    request's report (`vector_index_read.reporting`): a later leg over the namespace
    replaces an earlier one, and a skip that is no part of how the method works is named
    in `degraded`. The statement of a supplemental leg, or of a pass merged into its
    parent's answer, records nothing (`SearchQuery.reports_vector_leg`)."""
    vector_index_read.record(
        vector_index_read.Plan((plan.leg,)), op="memory.search", cls="memory", scope=plan.scope
    )

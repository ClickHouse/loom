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
- the candidates it needs pass `vector_index_candidate_ceiling` (`page_size`), or the
  rows they rescore pass the bound (`merging`);
- the label removals the request does not hold keep less than
  `vector_filter_postfilter_min_share` of the scope's rows (`permission`), or its
  filters and those removals together do (`filtered`), by one count that stops at
  `FILTER_COUNT_SECONDS` and is kept `FILTER_SHARE_SECONDS`;
- the ranked page is shorter than the statement's limit while the graph had more
  candidates to give (`filtered` under filters, `permission` under removals alone,
  else `failed`).

A scope whose `hnsw` is the class default, with no `method` row, is ranked by its scan
with no reason: a build begins only for a namespace whose `method` row says `hnsw`.
A scan is named as the statement reads it: `codes_first` while the fact statement
reads the codes first (`patch_parts.fact_codes_first`), else `exact`. A search at a past
record time runs its own statement (`past_time_search.vector_leg`) and plans none.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Final, NamedTuple

from server.core import label_scope
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.ttl_cache import TtlCache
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

    def fell(self) -> MemoryLegPlan:
        """The plan once the graph's page came back short: the scan, named with the
        reason the plan gave a short page."""
        reason = self.leg.fallback or vi.SKIP_FAILED
        return MemoryLegPlan(LegPlan(self.leg.namespace, self.scan, reason), self.scan)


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
    # Under every term.
    kept: float


# The scopes whose graph this process does not read for `INDEX_SKIP_SECONDS`, by (org,
# namespace, scope).
_skips: TtlCache[tuple[str, str, str], bool] = TtlCache(
    vi.INDEX_SKIP_SECONDS, name="memory.index_skips", maxsize=10_000
)
# The shares of a scope's rows a request's label removals and its filters keep, by
# (org, namespace, scope, model, digest of the terms and the values they name).
_shares: TtlCache[tuple[str, str, str, str, str], Shares] = TtlCache(
    vi.FILTER_SHARE_SECONDS, name="memory.index_filter_shares", maxsize=10_000
)


def reset_skips() -> None:
    """Tests only."""
    _skips.clear()
    _shares.clear()


async def _scan(ch: _CHClient) -> Method:
    """The scan the fact statement reads a scope by while no graph serves it: the codes
    first when `fact_codes_first` says so, else the exact scan."""
    return "codes_first" if await fact_codes_first(ch) else "exact"


def _scanned(q: SearchQuery, scan: Method, reason: str | None = None) -> MemoryLegPlan:
    return MemoryLegPlan(LegPlan(q.namespace, scan, reason), scan)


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
    """The candidates a graph read of a statement of `limit` rows asks for; None past
    the ceiling. A key's value row and key row can both be among them, so the read asks
    for two per row of the statement at least, whatever `vector_hnsw_rescore_multiplier`
    says: a full read names `limit` keys or more. On the key axis the statement orders
    its candidates by the nearer of a key's two distances, which the graph's fold of a
    key's rows gives too. Off it the statement orders by the value distance alone and a
    key row ranks nothing: the read asks for twice as many, up to the ceiling."""
    count = max(vi.candidate_count(limit), 2 * limit)
    ceiling = settings.vector_index_candidate_ceiling
    if count > ceiling:
        return None
    return count if key_axis else min(2 * count, ceiling)


async def plan_leg(
    q: SearchQuery,
    where: Sequence[str],
    params: Mapping[str, Any],
    *,
    key_axis: bool,
    ch: _CHClient,
) -> MemoryLegPlan:
    """How the fact statement whose WHERE is `where`, with its `params`, on the key axis
    or off it, ranks the request's scope. An unreadable state serves the scan."""
    state = await methods.method_for(q.org, q.namespace, "memory", q.scope, spec=MEMORY_INDEX)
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
            return _scanned(q, scan, vi.SKIP_PERMISSION if narrowing.removals else vi.SKIP_FILTERED)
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
    `INDEX_SKIP_SECONDS`. The read takes the process's client, under the request's
    read consistency as every statement of it does."""
    try:
        rows = await repo.candidates(
            q.org,
            q.namespace,
            model=q.embedding_model,
            scope=q.scope,
            vector=q.query_vec,
            count=count,
            candidate_list=max(settings.vector_hnsw_ef_search, count),
            seconds=vi.SEARCH_READ_SECONDS,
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
    return MemoryLegPlan(leg, scan, keys, full)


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
    """The shares of the scope's rows the index holds that the label removals of
    `narrowing`, then all of its terms, keep, with the values of `params` they name, as
    far as one count got in `FILTER_COUNT_SECONDS`; None when it failed. A count stopped
    at its limit gives the shares of the rows it read."""
    terms = narrowing.terms()
    bound = _bound(terms, params)
    # `since` and `until` are the request's own instants, the same at each request that
    # sends them: the key takes their values as they are.
    text = json.dumps([terms, sorted(bound.items())], default=str)
    digest = hashlib.sha256(text.encode()).hexdigest()
    key = (q.org, q.namespace, q.scope, q.embedding_model, digest)
    shares = _shares.get(key)
    if shares is not None:
        return shares
    bound.update(
        org=q.org,
        scope=q.scope,
        model=q.embedding_model,
        non_searchable=excluded_from_unfiltered_search(),
    )
    held = sorted(_HELD - {"e.org = {org:String}", "e.scope = {scope:String}"})
    readable = f"countIf({narrowing.removals})" if narrowing.removals else "count()"
    sql = (
        f"SELECT {readable} AS readable, countIf({' AND '.join(terms)}) AS kept, count() AS n "
        "FROM loom.memory_embeddings AS e FINAL "
        f"PREWHERE e.org = {{org:String}} AND {names_key_sql(q, bound)} "
        "AND e.scope = {scope:String} "
        f"WHERE {' AND '.join(held)} "
        # Stopped at its time, the count is of the rows it read. The text index's direct
        # read stays off, as on the fact statement, for the same FINAL read.
        f"SETTINGS max_execution_time = {vi.FILTER_COUNT_SECONDS}, "
        "timeout_overflow_mode = 'break', query_plan_direct_read_from_text_index = 0"
    )
    try:
        rows = await ch.query_all(sql, bound)
    except Exception as e:  # noqa: BLE001 — an unread count is answered by the scan, which is always right
        log.warning(
            "memory filter count failed for org %s; its scope is scanned: %s",
            log_value(q.org),
            error_summary(e),
        )
        return None
    row = rows[0] if rows else {}
    n = int(row.get("n") or 0)
    shares = Shares(*(int(row[name]) / n if n else 0.0 for name in Shares._fields))
    _shares.put(key, shares)
    return shares


async def fact_rows(
    plan: Callable[[], Awaitable[MemoryLegPlan]],
    read: Callable[[str, Mapping[str, Any]], Awaitable[list[dict[str, Any]]]],
    scan_sql: str,
    keyed_sql: Callable[[], Awaitable[str]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """The fact statement's rows under the scope's `plan` (`plan_leg`), planned inside
    the fact leg's read so the search's other legs run beside the plan's count and graph
    read, with the plan recorded in the request's report. The scan statement `scan_sql`
    serves, or the keyed statement (`keyed_sql`) with the parameters of the keys the
    graph proposed beside the leg's own, through `read`. A graph's page that is shorter
    than `limit` while the graph had more candidates to give is read again by the scan:
    what the candidates left out may hold a nearer live row."""
    planned = await plan()
    keys = planned.fact_keys
    if keys is None:
        rows = await read(scan_sql, {})
    else:
        rows = await read(await keyed_sql(), candidate_params(keys))
        if planned.full and len(rows) < limit:
            planned = planned.fell()
            rows = await read(scan_sql, {})
    record(planned)
    return rows


def record(plan: MemoryLegPlan) -> None:
    """Record how a fact statement ranked its namespace, in the request's report
    (`vector_index_read.reporting`): a later leg over the namespace replaces an earlier
    one, and a skip that is no part of how the method works is named in `degraded`."""
    vector_index_read.record(vector_index_read.Plan((plan.leg,)), op="memory.search")

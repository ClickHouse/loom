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

- the request reads a past record time (`version_resolved`);
- its mode ranks by more than the vector distance or adds a predicate of its own, it
  reads statuses or types the index does not hold, or rows of a namespace beside its
  own, a readable shadow (`filtered`);
- the graph is not built (`building`), no `ready` row vouches for it (`unverified`), or
  this process saw a read of it fail in the last 30 s (`failed`);
- the candidates it needs pass `vector_index_candidate_ceiling` (`page_size`), or the
  rows they rescore pass the bound (`merging`);
- the request's filters, the label removals it does not hold among them, keep less
  than `vector_filter_postfilter_min_share` of the scope's rows, by a count that stops
  at a quarter second and is kept a minute (`filtered`);
- the ranked page is shorter than the statement's limit while the graph had more
  candidates to give (`filtered` under filters, else `failed`).

A scope whose `hnsw` is the class default, with no `method` row, is ranked by its scan
with no reason: a build begins only for a namespace whose `method` row says `hnsw`.
"""

from __future__ import annotations

import contextvars
import dataclasses
import hashlib
import json
import logging
import math
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any, Final

from server.core import label_scope
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.ttl_cache import TtlCache
from server.core.vectors.index import budget, methods
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.classes import Method
from server.knowledge.app.vector_index_read import LegPlan, Report
from server.memory.app.retrieval.fact_sql import fact_limit
from server.memory.domain.memory_types import excluded_from_unfiltered_search
from server.memory.domain.search_sql import label_of, names_key_sql, names_sql
from server.memory.domain.search_types import SearchQuery, _CHClient
from server.memory.domain.temporal_sql import served_status_sql
from server.memory.domain.vector_index import MEMORY_INDEX
from server.memory.store import vector_index as repo
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# A memory key a graph proposes: (agent, user_id, session_id, memory_key).
FactKey = tuple[str, str, str, str]
# The modes whose fact statement orders by the bare value distance and adds no
# predicate of its own: the order a graph's candidates serve.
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
# How long a filter count of a scope plans the searches that send the same terms.
# not a setting: a stale count costs a filtered read its fallback, never a row.
_SHARE_SECONDS: Final = 60.0
# The time a filter count may take, in ClickHouse; past it the count stops where it is.
# not a setting: a planning budget, which a stopped count only makes rougher.
SHARE_COUNT_SECONDS: Final = 0.25

# The scopes whose graph this process does not read for `INDEX_SKIP_SECONDS`, by (org,
# namespace, scope).
_skips: TtlCache[tuple[str, str, str], bool] = TtlCache(
    vi.INDEX_SKIP_SECONDS, name="memory.index_skips", maxsize=10_000
)
# The share of a scope's rows a request's filters keep, by (org, namespace, scope,
# model, digest of the terms and their values).
_shares: TtlCache[tuple[str, str, str, str, str], float] = TtlCache(
    _SHARE_SECONDS, name="memory.index_filter_shares", maxsize=10_000
)


def reset_skips() -> None:
    """Tests only."""
    _skips.clear()
    _shares.clear()


@dataclasses.dataclass(frozen=True)
class MemoryLegPlan:
    """How the fact statement ranks one namespace's scope."""

    # The path it takes and why it is not the scope's method, when it is not.
    leg: LegPlan
    # The scan the leg names while no graph serves it: `exact` for a scope that serves
    # `exact`, else the class's scan. The statement reads the codes first by
    # `patch_parts.fact_codes_first`, as every scan of the fact leg does.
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


def _scan(state: methods.MethodState) -> Method:
    """The scan the scope reads while no graph serves it: `exact` when it serves `exact`,
    else the class's scan."""
    return "exact" if state.serving == "exact" else methods.class_scan("memory")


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
    if q.as_of_set is not None:
        return vi.SKIP_VERSION_RESOLVED
    if q.search_mode not in GRAPH_MODES or _widened(q):
        return vi.SKIP_FILTERED
    # The graph holds the namespace's own rows: a readable shadow's are in no partition.
    if label_scope.names_read(label_of(q)) != [q.namespace]:
        return vi.SKIP_FILTERED
    return ""


def _filters(q: SearchQuery, where: Sequence[str]) -> list[str]:
    """The terms of `where` that leave out rows the graph proposes and a count weighs:
    all but the index's own (`_HELD`), the clock's, and the namespace term unless it
    leaves rows of the namespace out (`LabelScope.narrows`: label removals the request
    does not hold)."""
    held = _HELD | _CLOCK
    if not label_of(q).narrows:
        held |= {names_sql(q, {})}
    return [w for w in where if w not in held]


def _candidate_count(limit: int) -> int | None:
    """The candidates a graph read of a statement of `limit` rows asks for; None past
    the ceiling. A key's value row and key row may both be among them, so they name at
    least half as many keys, which is still past `limit`."""
    count = vi.candidate_count(limit)
    return None if count > settings.vector_index_candidate_ceiling else count


def _postfilter_count(base: int) -> int:
    """The candidates of a graph read under filters: `vector_filter_fetch_multiplier`
    times `base`, at most the ceiling."""
    want = math.ceil(base * settings.vector_filter_fetch_multiplier)
    return min(want, settings.vector_index_candidate_ceiling)


async def plan_leg(
    q: SearchQuery, where: Sequence[str], params: dict[str, Any], *, ch: _CHClient
) -> MemoryLegPlan:
    """How the fact statement whose WHERE is `where`, with its `params`, ranks the
    request's scope. An unreadable state serves the scan."""
    state = await methods.method_for(q.org, q.namespace, "memory", q.scope, spec=MEMORY_INDEX)
    scan = _scan(state)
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
    count = _candidate_count(fact_limit(q))
    if count is None:
        return _scanned(q, scan, vi.SKIP_PAGE_SIZE)
    filters = _filters(q, where)
    fallback = None
    if filters:
        share = await _kept_share(q, filters, params, ch)
        if share is None or share < settings.vector_filter_postfilter_min_share:
            return _scanned(q, scan, vi.SKIP_FILTERED)
        if share < 1.0:
            count, fallback = _postfilter_count(count), vi.SKIP_FILTERED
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


async def _kept_share(
    q: SearchQuery, filters: list[str], params: dict[str, Any], ch: _CHClient
) -> float | None:
    """The share of the scope's rows the index holds that `filters`, with their
    `params`, keep, as far as the count got in `SHARE_COUNT_SECONDS`; None when it
    failed. A count stopped at its limit gives the share of the rows it read."""
    # The query vector and the limits rank and bound nothing the count reads.
    bound = {k: v for k, v in params.items() if k not in ("q", "top_k", "internal_limit")}
    text = json.dumps([filters, sorted(bound.items())], default=str)
    digest = hashlib.sha256(text.encode()).hexdigest()
    key = (q.org, q.namespace, q.scope, q.embedding_model, digest)
    share = _shares.get(key)
    if share is not None:
        return share
    bound["non_searchable"] = excluded_from_unfiltered_search()
    held = sorted(_HELD - {"e.org = {org:String}", "e.scope = {scope:String}"})
    sql = (
        f"SELECT countIf({' AND '.join(filters)}) AS kept, count() AS n "
        "FROM loom.memory_embeddings AS e FINAL "
        f"PREWHERE e.org = {{org:String}} AND {names_key_sql(q, bound)} "
        "AND e.scope = {scope:String} "
        f"WHERE {' AND '.join(held)} "
        # Stopped at its time, the count is of the rows it read. The text index's direct
        # read stays off, as on the fact statement, for the same FINAL read.
        f"SETTINGS max_execution_time = {SHARE_COUNT_SECONDS}, "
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
    n = int(rows[0]["n"]) if rows else 0
    share = int(rows[0]["kept"]) / n if n else 0.0
    _shares.put(key, share)
    return share


async def fact_rows(
    plan: MemoryLegPlan,
    read: Callable[[str], Awaitable[list[dict[str, Any]]]],
    sql: str,
    scan_sql: Callable[[], Awaitable[str]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """The rows of the fact statement `sql` under `plan`, through `read`, with the
    plan recorded in the request's report. A graph's page that is shorter than `limit`
    while the graph had more candidates to give is read again by the scan
    (`scan_sql`): what the candidates left out may hold a nearer live row."""
    rows = await read(sql)
    if plan.fact_keys is not None and plan.full and len(rows) < limit:
        plan = plan.fell()
        rows = await read(await scan_sql())
    record(plan)
    return rows


_report: contextvars.ContextVar[Report | None] = contextvars.ContextVar(
    "loom_memory_vector_report", default=None
)


@contextmanager
def reporting() -> Iterator[Report]:
    """Record how every memory vector leg run inside the block ranked its namespace, in
    the report it yields. Outside such a block a leg records nothing."""
    report = Report()
    token = _report.set(report)
    try:
        yield report
    finally:
        _report.reset(token)


def record(plan: MemoryLegPlan) -> None:
    """Record how a fact statement ranked its namespace, in the request's report: a
    later leg over the namespace replaces an earlier one. A skip that is no part of how
    the method works is named in `degraded`. Nothing outside `reporting()`."""
    report = _report.get()
    if report is None:
        return
    leg = plan.leg
    report.ranked[leg.namespace] = leg.method
    if leg.skipped:
        report.skipped[leg.namespace] = leg.skipped
    else:
        report.skipped.pop(leg.namespace, None)
    if leg.skipped in vi.NOTED_SKIPS:
        degradations.partial("memory.search", "vector_index_fallback", leg.skipped)

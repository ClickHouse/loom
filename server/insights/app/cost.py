"""Cost plane handlers (`cost.summary`, `cost.budget_status`) — read the
agent_cost_rollup_daily (refreshed once a minute) plus the live tail
of the agent_events rows past each month's mark, so a readout is exact at
any instant.

Wire models are imported lazily inside the handlers to keep the
operations→handlers layering acyclic.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import math
import weakref
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from server.core import pg, request_work
from server.core.background import gather_or_cancel, gather_pair_or_cancel
from server.core.ch import (
    CHClient,
    decision_reads,
    gather_uncounted,
    get_client,
    uncounted_in_request,
)
from server.core.naming import named
from server.core.repo_base import _CHClient
from server.core.slots import LoopSemaphores, loop_semaphore, org_shared_slot
from server.insights.api.models_cost import (
    GROUP_BY_VALUES,
    TOP_OPS,
    TURN_DIMS,
    BudgetStatusInput,
    BudgetStatusOutput,
    CostAgentSummaryInput,
    CostAgentSummaryOutput,
    CostAgentSummaryRow,
    CostRecordTurnsInput,
    CostRecordTurnsOutput,
    CostSummaryInput,
    CostSummaryOutput,
    CostSummaryRow,
)
from server.insights.domain import usage_measures as measures_domain
from server.insights.store import cost as cost_store
from server.insights.store import usage_measures
from server.observability.budget_shape import note_budget_shape
from server.observability.budgets import request_time_left_s
from server.settings import settings

if TYPE_CHECKING:
    from clickhouse_connect.driver.external import ExternalData

    from server.auth.context import OrgScopeFilter

log = logging.getLogger(__name__)

# The events-only dimensions (memory_key, user_id, model, traffic_class,
# instance_label, build_commit, bot, source, idp_group, removal), the cache columns and
# `response_tokens` exist only on the direct scan; a roll-up row reads them as None / 0.
_SCAN_DIMS = (
    "memory_key",
    "user_id",
    "model",
    "traffic_class",
    "instance_label",
    "build_commit",
    "bot",
    "source",
    "idp_group",
    "removal",
)
# Ordinary clock skew; a turn dated further ahead counts in turns_dated_ahead.
_AHEAD_SLACK = timedelta(seconds=5)
# The group read slots, one registry per value of cost_group_reads_max_concurrent, so a
# changed value applies to the summaries that start after it.
_GROUP_READS: defaultdict[int, LoopSemaphores] = defaultdict(weakref.WeakKeyDictionary)
_GROUP_READS_BY_ORG: dict[str, int] = {}  # org -> slots held; a key is deleted at 0
_GROUP_READS_ORG_BUSY = (
    "too many cost.summary reads by idp_group at once for this organization; retry shortly"
)


def _org_admin(org: str) -> bool:
    """Only an org admin of `org` on a token its principal uses itself (`authz.org_reach`),
    as every org-wide view asks, sees its private spend detail."""
    from server.auth import authz
    from server.auth.context import current_auth

    auth = current_auth()
    return auth is not None and authz.org_reach(auth, org)


def _marked_costs_allowed(input: CostSummaryInput) -> bool:
    """Whether marked spend is included: for an org admin of the org, or in complete
    namespace-day totals."""
    if _org_admin(input.org):
        return True
    dims = set(input.group_by)
    return (
        bool(dims)
        and dims <= {"namespace", "day"}
        and (bool(input.namespace) or "namespace" in dims)
        and (input.from_date == input.to_date or "day" in dims)
        and all(
            value is None
            for value in (
                input.agent,
                input.operation,
                named(input.user_id),
                input.traffic_class,
                input.instance_label,
            )
        )
    )


async def _source_cut(
    input: CostSummaryInput,
    where: str,
    params: dict[str, Any],
    ch: CHClient,
    *,
    include_marked: bool,
    scope: OrgScopeFilter | None,
) -> cost_store.SourceCut | None:
    """The rows of a source's work on its items (`mining.ITEM_WORK_OPERATIONS`: a decision
    mining run, a re-derivation's call, a source worker's call that proves a turn) the
    summary reads: those of the sources whose counts are shown, and of the namespaces'
    uploads (`source_names.spend_kept`), and the re-derivation rows booked to such a source
    or uploads wherever they are registered (`source_names.rederive_kept`), since a
    re-derivation books in the decision's namespace a source of its documents' namespace.
    Every other row of those operations goes only where marked spend goes: a per-item
    source's copies are each read by the people its item's list admits, so what work on them
    spent, and how long it took, goes to an org admin of the org, and into complete
    namespace-day totals, as marked spend does (`_marked_costs_allowed`); any other summary
    leaves the rows out of its rows and its totals alike. Their compute goes to an org admin
    alone, as a marked call's does, so complete totals that measure compute take the cut for
    their compute. None for an org admin, for an operation filter that holds no such row,
    and for complete totals that do not measure compute.

    The worker marks such a run's row and a source worker's call of such a turn is marked
    (`source_names.spend_marked`), which the roll-up then folds as marked spend; the cut is
    for the rows booked before they were, which the roll-up folded as any other. The roll-up
    holds no source, so the cut leaves every row of those operations out of it and reads the
    rows it keeps from the events (`cost_store.source_cut`): such a summary counts them only
    while the ledger keeps its rows.

    Whether the cut applies follows the request alone. Which statements it sends follows the
    window as well. A summary of one namespace, or of the namespaces its scope lists, reads
    the registry of those namespaces; an org-wide summary whose scope lists none first reads
    which namespaces the window's rows of those operations are in
    (`cost_store.namespaces_worked`), which reads no row's source, and past that read's
    bound keeps none of those rows and reads no re-derivation source. Within the bound, a
    summary that may hold a re-derivation row reads the sources the window's re-derivation
    rows book to (`cost_store.sources_rederived`), then the registry rows of those sources
    when there are any. The registry statement for its namespaces alone is sent whatever the
    window holds: one, for no namespace and past the bound too. A summary the roll-up
    answers keeps its shape (`_rollup_summary_sql`), and its store parts are held back
    whatever the cut leaves out, so neither the answer's fields nor `Server-Timing` tells
    whether a per-item source was worked on. The label judgement
    (`cost_store.served_labels`) holds them back before the summary's first read
    (`event_reads.judging`); the cut holds them itself as well, so it does not depend on
    running after that judgement. These reads are decision statements, since their answer
    decides which rows the caller reads; the registry reads count in no figure, and while
    the registry cannot be read such a summary fails, whatever its window holds."""
    from server.knowledge.app.source_names import rederive_kept, spend_kept
    from server.knowledge.domain.mining import ITEM_WORK_OPERATIONS
    from server.memory.domain.decision_rederive import OPERATION as REDERIVE

    if _org_admin(input.org):
        return None
    if input.operation is not None and input.operation not in ITEM_WORK_OPERATIONS:
        return None
    if include_marked and "compute" not in input.measures:
        return None
    request_work.withhold_store_parts()  # held by the label judgement too; see above
    namespaces: Sequence[str] | None
    if input.namespace:
        namespaces = [input.namespace]
    elif scope is not None and scope.names is not None:
        namespaces = list(scope.names)
    else:
        namespaces = None
    # The ids the window's re-derivation rows book to, None past their bound.
    booked: list[str] | None = []
    with decision_reads():
        if namespaces is None:
            namespaces = await cost_store.namespaces_worked(
                where, params, operations=ITEM_WORK_OPERATIONS, ch=ch
            )
        # Past the namespaces' bound the cut keeps no row of the operations.
        if namespaces is not None and input.operation in (None, REDERIVE):
            booked = await cost_store.sources_rederived(where, params, operation=REDERIVE, ch=ch)
        with uncounted_in_request():
            # One registry statement, for no namespace too, so that the summary fails while
            # the registry cannot be read, whatever its window holds.
            held = await spend_kept(input.org, namespaces or [])
            # Those of the ids the cut keeps; no id sends no statement.
            rederived = None if booked is None else await rederive_kept(input.org, booked)
    kept = None if namespaces is None else held
    return cost_store.source_cut(
        ITEM_WORK_OPERATIONS, kept, rederive_op=REDERIVE, rederived=rederived
    )


def _summary_row(
    r: dict[str, Any], *, scan: bool, names: Mapping[str, str], **fields: Any
) -> CostSummaryRow:
    """The row of `r`, with `fields` (a turn row's own) set beside its columns."""
    # A marked-only total has no ordinary latency samples.
    lat_q = [float(q) if math.isfinite(float(q)) else 0.0 for q in (r["lat_q"] or [])]
    dims: dict[str, Any] = {d: r.get(d) for d in _SCAN_DIMS} if scan else {}
    # A source row's name, '' for a source `names` does not name (`_source_names`).
    source = r.get("source")
    return CostSummaryRow(
        namespace=r.get("namespace"),
        agent=r.get("agent"),
        day=r.get("day"),
        operation=r.get("operation"),
        **dims,
        source_name=None if source is None else names.get(source, ""),
        ops=int(r["ops"]),
        errors=int(r["errors"]),
        tokens=int(r["tokens"]),
        embed_tokens=int(r["embed_tokens"]),
        cost_usd=float(r["cost_usd"]),
        latency_p50_ms=float(lat_q[0]) if lat_q else 0.0,
        latency_p95_ms=float(lat_q[1]) if lat_q else 0.0,
        latency_p99_ms=float(lat_q[2]) if lat_q else 0.0,
        cache_hits=int(r.get("cache_hits") or 0) if scan else 0,
        cache_saved_usd=float(r.get("cache_saved_usd") or 0.0) if scan else 0.0,
        cache_read_tokens=int(r.get("cache_read_tokens") or 0) if scan else 0,
        cache_write_tokens=int(r.get("cache_write_tokens") or 0) if scan else 0,
        response_tokens=int(r.get("response_tokens") or 0) if scan else None,
        unpriced_ops=int(r["unpriced_ops"]),
        storage_bytes=r.get("storage_bytes"),
        index_memory_bytes=r.get("index_memory_bytes"),
        compute_cpu_s=r.get("compute_cpu_s"),
        estimated_cost_usd=r.get("estimated_cost_usd"),
        **fields,
    )


def _turn_row(r: dict[str, Any], *, dim: str) -> CostSummaryRow:
    """A `turn_rows` row: the summary's columns and the turn's own. The undeclared group
    ('') is many turns, so it has no time to first evidence."""
    key = str(r["turn_key"])
    ops, counts = r["op_counts"]
    top = sorted(zip(ops, counts, strict=True), key=lambda p: (-int(p[1]), p[0]))[:TOP_OPS]
    start_ms = int(r["start_ms"])
    evidence = key != "" and int(r["evidence_calls"]) > 0
    return _summary_row(
        r,
        scan=True,
        names={},
        **{dim: key},
        started_at=datetime.fromtimestamp(start_ms / 1000, UTC),
        calls=int(r["calls"]),
        calls_empty=int(r["calls_empty"]),
        loom_ms=round(float(r["loom_ms"])),
        provider_wait_ms=round(float(r["provider_wait_ms"])),
        # minIf answers 0 when no read returned items: `evidence_calls` says whether one did.
        first_evidence_ms=int(r["evidence_ms"]) - start_ms if evidence else None,
        # Validated into OpCount with the row, in one pass.
        top_ops=[{"op": str(op), "n": int(n)} for op, n in top],
    )


async def _turn_summary(
    input: CostSummaryInput, dim: str, where: str, params: dict[str, Any], ch: CHClient
) -> CostSummaryOutput:
    """The summary by turn, run or session: one events scan, no roll-up, so the response
    cache's totals come from its rows."""
    note_budget_shape("turns")
    raw = await cost_store.turn_rows(
        where,
        params,
        dim=dim,
        include_cache=input.include_cache,
        include_marked=_marked_costs_allowed(input),
        ch=ch,
    )
    rows = [_turn_row(r, dim=dim) for r in raw]
    return CostSummaryOutput(
        rows=rows,
        total_ops=sum(r.ops for r in rows),
        total_errors=sum(r.errors for r in rows),
        total_unpriced_ops=sum(r.unpriced_ops for r in rows),
        total_cost_usd=sum(r.cost_usd for r in rows),
        cache_hits=sum(r.cache_hits for r in rows),
        cache_saved_usd=round(sum(r.cache_saved_usd for r in rows), 6),
        group_by_values=list(GROUP_BY_VALUES),
    )


async def _index_memory(
    org: str, namespace: str | None, scope: OrgScopeFilter | None
) -> dict[str, int]:
    """Each namespace's loaded vector index bytes, the document and memory planes' read
    side by side and summed; an org-wide read keeps the namespaces `scope` admits."""
    from server.auth.context import admitted
    from server.core.vectors.index.build import graph_bytes_by_namespace
    from server.knowledge.app.vector_index_build import DOCUMENTS
    from server.memory.app.vector_index_build import MEMORY

    names = [namespace] if namespace else None
    planes = await gather_or_cancel(
        *(graph_bytes_by_namespace(plane, org, names) for plane in (DOCUMENTS, MEMORY))
    )
    held: dict[str, int] = {}
    for graphs in planes:
        for ns, n in graphs.items():
            held[ns] = held.get(ns, 0) + n
    if scope is not None and held:
        kept = set(await admitted(scope, list(held)))
        held = {ns: n for ns, n in held.items() if ns in kept}
    return held


async def _not_read() -> None:
    """A measure the summary was not asked for."""


async def _compute(
    input: CostSummaryInput,
    raw_rows: list[dict[str, Any]],
    *,
    dims: Sequence[str],
    where: str,
    params: dict[str, Any],
    groups: ExternalData | None,
    ch: _CHClient,
) -> tuple[tuple[list[dict[str, Any]], float], date | None]:
    """Compute's rows and total for the tuples of `raw_rows`, and the first day it counts,
    the first the query log holds on every replica (`usage_measures.compute_from`), for
    every caller alike. The two reads run side by side. For a caller who is not an org
    admin of the org the statement leaves the marked and held rows out, so what it answers
    decides which calls the caller reads the compute of: it runs as a decision statement
    (`ch.decision_reads`)."""
    org_admin = _org_admin(input.org)

    async def rows() -> tuple[list[dict[str, Any]], float]:
        with nullcontext() if org_admin else decision_reads():
            return await usage_measures.compute_rows(
                where,
                params,
                dims=dims,
                of_rows=raw_rows,
                org_admin=org_admin,
                groups=groups,
                ch=ch,
            )

    logged_read = usage_measures.compute_from(input.from_date, input.to_date, ch=ch)
    return await gather_pair_or_cancel(rows(), logged_read)


async def _measures_and_names(
    input: CostSummaryInput,
    raw_rows: list[dict[str, Any]],
    *,
    dims: Sequence[str],
    where: str,
    params: dict[str, Any],
    scope_where: str,
    scope_params: dict[str, Any],
    scope: OrgScopeFilter | None,
    groups: ExternalData | None,
    ch: _CHClient,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, str]]:
    """`raw_rows` with the measures `input` asks for, the output's measure totals and the
    rows' source names, read side by side as private work, since each reads past the scope.
    Compute counts marked calls and calls that held their store parts back for an org admin
    of the org alone, the namespace-day totals that fold marked spend in for other callers
    included: a marked call's work goes to no other reader, and what a held call's
    statements read depends on rows its caller may not be admitted to, so a viewer could
    difference such a total around one call (`_compute`)."""
    if not input.measures:
        with uncounted_in_request():
            return raw_rows, {}, await _source_names(input, dims, raw_rows, scope)
    named = functools.partial(_source_names, input, dims, raw_rows, scope)
    wanted = set(input.measures)
    computed = "compute" in wanted
    if computed:
        # What the compute statement reads (every org's statements in the query log) counts
        # in no figure: the measure reads run as private work (`gather_uncounted`), and the
        # summary holds its store parts back for every caller, as a held request whose row
        # says so.
        request_work.withhold_store_parts()
    reads: tuple[Callable[[], Awaitable[Any]], ...] = (
        functools.partial(
            usage_measures.storage_by_namespace, input.org, scope_where, scope_params, ch=ch
        )
        if "storage" in wanted
        else _not_read,
        functools.partial(_index_memory, input.org, input.namespace, scope)
        if "index_memory" in wanted
        else _not_read,
        functools.partial(
            _compute, input, raw_rows, dims=dims, where=where, params=params, groups=groups, ch=ch
        )
        if computed
        else _not_read,
        named,
    )
    storage_by_ns, index_by_ns, compute, names = await gather_uncounted(*reads)
    (compute_rows, compute_total), compute_from = (
        compute if compute is not None else ((None, None), None)
    )
    prices = measures_domain.prices_from(settings)
    days = max(0, (input.to_date - input.from_date).days + 1)
    rows = measures_domain.merge_measures(
        raw_rows,
        dims,
        storage=storage_by_ns,
        index=index_by_ns,
        compute=compute_rows,
        limit=cost_store.SUMMARY_LIMIT,
    )
    for r in rows:
        r["estimated_cost_usd"] = measures_domain.estimated_cost(
            storage_bytes=r.get("storage_bytes"),
            index_bytes=r.get("index_memory_bytes"),
            cpu_s=r.get("compute_cpu_s"),
            days=days,
            prices=prices,
        )
    storage = None if storage_by_ns is None else sum(storage_by_ns.values())
    index = None if index_by_ns is None else sum(index_by_ns.values())
    total_cost = measures_domain.estimated_cost(
        storage_bytes=storage,
        index_bytes=index,
        cpu_s=compute_total,
        days=days,
        prices=prices,
    )
    totals = {
        "total_storage_bytes": storage,
        "total_index_memory_bytes": index,
        "total_compute_cpu_s": compute_total,
        "total_estimated_cost_usd": total_cost,
        # The totals hold every measure read, so a priced one on any row is priced there.
        "estimated": total_cost is not None,
        "compute_from": compute_from,
    }
    return rows, totals, names


async def _source_names(
    input: CostSummaryInput,
    dims: Sequence[str],
    raw_rows: list[dict[str, Any]],
    scope: OrgScopeFilter | None,
) -> dict[str, str]:
    """The names of the sources `raw_rows` book to, grouped by source; {} otherwise."""
    if "source" not in dims:
        return {}
    from server.knowledge.app.source_names import names_of

    return await names_of(
        input.org,
        [str(r.get("source") or "") for r in raw_rows],
        namespace=input.namespace,
        scope=scope,
    )


async def _cache_totals(
    input: CostSummaryInput, where: str, params: dict[str, Any], ch: CHClient
) -> tuple[int, float]:
    """The response cache's totals beside the roll-up, which has no `args`: none when the
    filter leaves memory.ask out."""
    if input.include_cache and input.operation in (None, "memory.ask"):
        return await cost_store.ask_cache_totals(where, params, ch=ch)
    return 0, 0.0


async def _summary_reads(
    input: CostSummaryInput,
    where: str,
    params: dict[str, Any],
    *,
    dims: Sequence[str],
    scan: bool,
    include_marked: bool,
    groups: ExternalData | None,
    cut: cost_store.SourceCut | None,
    ch: CHClient,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, int, float]:
    """The summary's rows; grouped by identity-provider group, the ungrouped row its totals
    come from (None otherwise); and the response cache's totals beside a roll-up (0 on a
    scan, whose rows carry them). Each read leaves out the rows `cut` leaves out; the
    cache's totals read memory.ask rows alone."""
    # The unpriced count derives from each op's model, which for a marked op goes to an org
    # admin of the org alone: other callers' counts leave marked ops out.
    unpriced_marked = _org_admin(input.org)
    summary = functools.partial(
        cost_store.summary_rows,
        where,
        params,
        dims=dims,
        scan=scan,
        include_cache=input.include_cache,
        include_marked=include_marked,
        unpriced_marked=unpriced_marked,
        groups=groups,
        cut=cut,
        ch=ch,
    )
    if "idp_group" in dims:
        # A call counts in each of its caller's groups, so the rows overlap: the totals
        # come from one ungrouped read of the same scope, run beside them. The grouped read
        # joins every membership of the org, so it is private work; the totals read the
        # same ledger rows alone and stay counted.
        (raw_rows,), ungrouped = await gather_or_cancel(
            gather_uncounted(summary),
            cost_store.summary_rows(
                where,
                params,
                dims=[],
                scan=True,
                include_cache=input.include_cache,
                include_marked=include_marked,
                unpriced_marked=unpriced_marked,
                groups=None,
                cut=cut,
                ch=ch,
            ),
        )
        return raw_rows, ungrouped[0] if ungrouped else {}, 0, 0.0
    if scan:
        return await summary(), None, 0, 0.0
    # The roll-up keeps no cache columns: their statement runs beside it.
    raw_rows, (hits, saved) = await asyncio.gather(
        summary(), _cache_totals(input, where, params, ch)
    )
    return raw_rows, None, hits, saved


@asynccontextmanager
async def _group_table(org: str, dims: Sequence[str]) -> AsyncIterator[ExternalData | None]:
    """The membership table the summary's reads send (`cost_store.scan_table`), read as the
    request's private work, since it holds every group of the org, and kept in a group read
    slot until those reads are done, so the slots bound both the pooled connections and the
    tables a process holds. ClickHouse-only takes no slot."""
    if "idp_group" not in dims or not pg.enabled():
        yield None
        return
    async with _group_read_slot(org):
        with uncounted_in_request():
            table = await cost_store.scan_table(org, dims)
        yield table


def _group_read_slot(org: str) -> AbstractAsyncContextManager[None]:
    """A slot of `cost_group_reads_max_concurrent`. An org may hold half of them (at least
    one), 429 RATE_LIMITED past that; a summary that finds them all busy waits while its op
    budget lasts, then answers 503 OVERLOADED."""
    size = settings.cost_group_reads_max_concurrent
    return org_shared_slot(
        _GROUP_READS_BY_ORG,
        org,
        max(1, size // 2),
        loop_semaphore(_GROUP_READS[size], size),
        "cost.summary idp_group slot",
        org_message=_GROUP_READS_ORG_BUSY,
        org_reason="group_reads_org_busy",
        busy_reason="group_reads_busy",
        wait_s=request_time_left_s("cost.summary"),
    )


async def handle_cost_summary(input: CostSummaryInput) -> CostSummaryOutput:
    ch = get_client()
    user_id = named(input.user_id)

    dim_cols = list(input.group_by)
    # The events-only dimensions are not carried by the MV, nor are the user, class and
    # instance filters: any of them reads loom.agent_events directly (slower but exact).
    needs_events_scan = (
        any(d in _SCAN_DIMS for d in dim_cols)
        or user_id is not None
        or input.traffic_class is not None
        or input.instance_label is not None
    )
    scope: OrgScopeFilter | None = None
    if input.namespace:
        scope_where, scope_params = cost_store.namespace_scope(input.namespace)
    else:
        # Org-wide query: scope to the caller's namespaces unless it reads the org whole
        # (`context.reads_every_namespace`: an org admin's own token, or an org admin's flat
        # `*` claim in its org) or auth is off; platform_admin reads no org whole. Without
        # this, a regular user lands on the Usage tab and sees the entire org's LLM spend.
        from server.auth.context import resolve_org_scope

        scope = await resolve_org_scope(input.org)
        if not scope.accessible:
            return CostSummaryOutput(
                rows=[],
                total_ops=0,
                total_errors=0,
                total_cost_usd=0.0,
                group_by_values=list(GROUP_BY_VALUES),
            )
        scope_where, scope_params = scope.where, dict(scope.params)
    where, params = cost_store.summary_where(
        input.org,
        input.from_date,
        input.to_date,
        scope_where=scope_where,
        scope_params=scope_params,
        filters={
            "agent": input.agent,
            "operation": input.operation,
            "user_id": user_id,
            "traffic_class": input.traffic_class,
            "instance_label": input.instance_label,
        },
    )
    # A ledger row filed through a row the caller may not read counts only for a caller
    # that row is served to (`cost_store.served_labels`), whichever read the summary takes,
    # the cut's reads of the namespaces worked and the sources re-derived included. The
    # judgement holds the store figures back (`event_reads.judging`): every read tests each
    # row of its window for labels.
    params.update(await cost_store.served_labels(input.org, where, params, ch=ch))
    include_marked = _marked_costs_allowed(input)
    cut = await _source_cut(input, where, params, ch, include_marked=include_marked, scope=scope)
    if cut is not None:
        params = {**params, **cut.params}
    # Complete totals count the rows the cut leaves out; their compute does not count them.
    rows_cut = None if include_marked else cut
    compute_where = where if cut is None else where + cut.term
    turn_dim = next((d for d in dim_cols if d in TURN_DIMS), None)
    if turn_dim is not None:
        turn_where = where if rows_cut is None else where + rows_cut.term
        return await _turn_summary(input, turn_dim, turn_where, params, ch)
    if input.measures:
        # In the request's own task, since a sibling read's context ends with it, and before
        # the group read slot's wait, which the shape's budget bounds.
        note_budget_shape("measures")
    # Read once for the request: the summary's scan and the compute read both send it.
    async with _group_table(input.org, dim_cols) as groups:
        raw_rows, whole, cache_hits_total, cache_saved_total = await _summary_reads(
            input,
            where,
            params,
            dims=dim_cols,
            scan=needs_events_scan,
            include_marked=include_marked,
            groups=groups,
            cut=rows_cut,
            ch=ch,
        )
        raw_rows, measure_totals, names = await _measures_and_names(
            input,
            raw_rows,
            dims=dim_cols,
            where=compute_where,
            params=params,
            scope_where=scope_where,
            scope_params=scope_params,
            scope=scope,
            groups=groups,
            ch=ch,
        )

    # By model, an op of two models counts in both rows' `ops`: the totals count each op
    # once, under its costliest model.
    by_model = "model" in dim_cols
    rows: list[CostSummaryRow] = []
    total_ops = 0
    total_errors = 0
    total_unpriced = 0
    total_cost = 0.0
    for r in raw_rows:
        row = _summary_row(r, scan=needs_events_scan, names=names)
        rows.append(row)
        total_ops += int(r["primary_ops"]) if by_model else row.ops
        total_errors += int(r["primary_errors"]) if by_model else row.errors
        total_unpriced += int(r["primary_unpriced_ops"]) if by_model else row.unpriced_ops
        total_cost += row.cost_usd
        if needs_events_scan:
            cache_hits_total += row.cache_hits
            cache_saved_total += row.cache_saved_usd
    if whole is not None:
        total_ops = int(whole.get("ops") or 0)
        total_errors = int(whole.get("errors") or 0)
        total_unpriced = int(whole.get("unpriced_ops") or 0)
        total_cost = float(whole.get("cost_usd") or 0.0)
        cache_hits_total = int(whole.get("cache_hits") or 0)
        cache_saved_total = float(whole.get("cache_saved_usd") or 0.0)

    return CostSummaryOutput(
        rows=rows,
        total_ops=total_ops,
        total_errors=total_errors,
        total_unpriced_ops=total_unpriced,
        total_cost_usd=total_cost,
        cache_hits=cache_hits_total,
        cache_saved_usd=round(cache_saved_total, 6),
        group_by_values=list(GROUP_BY_VALUES),
        **measure_totals,
    )


async def handle_budget_status(input: BudgetStatusInput) -> BudgetStatusOutput:
    """Compute current 24h spend + effective cap.

    namespace given → per-namespace cap evaluation (the Usage view's budget bar
    and the sidebar's over-cap badge; the worker guards read `budget_snapshot`
    directly, not this op).
    namespace omitted → org-wide rollup (admin visibility into "what's
    this tenant spending across all namespaces").
    """
    ch = get_client()

    from server.core.errors import ValidationError
    from server.observability.budget import budget_snapshot, named_user

    user_id = named_user(input.user_id)
    if user_id and not input.namespace:
        raise ValidationError("namespace is required for a user budget")
    # The unpriced counts derive from each op's model, which for a marked op goes to an org
    # admin of the org alone: other callers' counts leave marked ops out.
    admin = _org_admin(input.org)
    if input.namespace:
        snapshot, unpriced = await asyncio.gather(
            budget_snapshot(input.org, input.namespace, user_id=user_id, for_status=True),
            cost_store.namespace_unpriced_ops_24h(
                input.org, input.namespace, user_id, include_marked=admin, ch=ch
            ),
        )
        cap = snapshot.user_cap if user_id else snapshot.cap
        spent = snapshot.user_spent if user_id else snapshot.spent
        source = snapshot.user_cap_source if user_id else snapshot.cap_source
        disclose_spend = not user_id or admin
        return BudgetStatusOutput(
            namespace=input.namespace,
            user_id=user_id or None,
            namespace_over_cap=(snapshot.cap > 0 and snapshot.spent >= snapshot.cap)
            if user_id
            else None,
            spent_24h_usd=round(spent, 6) if disclose_spend else None,
            cap_usd=round(cap, 4),
            cap_source=source,
            over_cap=(cap > 0 and spent >= cap),
            pct_of_cap=(round(min(1.0, spent / cap), 4) if cap > 0 and disclose_spend else None),
            # `partial` qualifies `over_cap`, which is answered either way.
            partial=unpriced > 0,
            unpriced_ops=unpriced if disclose_spend else None,
        )

    # Org-wide rollup, scoped as cost.summary is (`resolve_org_scope`): a caller that reads
    # the org whole (`context.reads_every_namespace`) sees every namespace it may read, any
    # other caller only its accessible namespaces.
    from server.auth.context import resolve_org_scope

    org_scope = await resolve_org_scope(input.org)
    if not org_scope.accessible:
        return BudgetStatusOutput(
            namespace="",
            spent_24h_usd=0.0,
            cap_usd=0.0,
            cap_source="org",
            over_cap=False,
            pct_of_cap=None,
            namespaces_with_spend=0,
        )
    scope_params = dict(org_scope.params)
    # The count runs beside the spend read: folded into its scan, a filter on either
    # column costs more than both statements together.
    (spent, ns_count), unpriced = await asyncio.gather(
        cost_store.org_spend_24h(input.org, org_scope.where, scope_params, ch=ch),
        cost_store.org_unpriced_ops_24h(
            input.org, org_scope.where, scope_params, include_marked=admin, ch=ch
        ),
    )
    return BudgetStatusOutput(
        namespace="",
        spent_24h_usd=round(spent, 6),
        cap_usd=0.0,
        cap_source="org",
        over_cap=False,
        pct_of_cap=None,
        namespaces_with_spend=ns_count,
        partial=unpriced > 0,
        unpriced_ops=unpriced,
    )


def _parse_turn_at(text: str) -> datetime | None:
    """A turn's ISO-8601 time in UTC, or None when it has none, does not parse,
    or its offset takes it before year 1 or after 9999."""
    try:
        parsed = datetime.fromisoformat(text)
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)
    except (ValueError, OverflowError):
        return None


async def handle_cost_record_turns(input: CostRecordTurnsInput) -> CostRecordTurnsOutput:
    """Price each turn from the shared table and write the ledger rows.
    Best-effort write: a CH failure records nothing rather than raising —
    the hook that calls this has already finished the user's turn."""
    from server.observability.cost_accumulator import is_priced, turn_cost_usd

    rows: list[list[Any]] = []
    unpriced: list[str] = []
    priced_n = 0
    total = 0.0
    now = datetime.now(UTC)
    ahead = reasoning_dropped = 0
    parsed = [_parse_turn_at(t.turn_at) for t in input.turns]
    # A turn sent without a time keeps the one it is recorded with, so a
    # replay lands in the same run.
    undated = [t.message_id for t, at in zip(input.turns, parsed, strict=True) if at is None]
    recorded: dict[str, datetime] = {}
    if undated:
        try:
            recorded = await cost_store.recorded_turn_times(
                input.org, input.namespace, input.session_id, undated, ch=get_client()
            )
        except Exception:  # a failed lookup dates the turns now; the turn still records
            log.warning(
                "cost.record_turns: turn time lookup failed; undated turns dated now", exc_info=True
            )
    for t, turn_at in zip(input.turns, parsed, strict=True):
        cost = turn_cost_usd(
            t.model,
            input_tokens=t.input_tokens,
            output_tokens=t.output_tokens,
            cache_read_tokens=t.cache_read_tokens,
            cache_creation_5m_tokens=t.cache_creation_5m_tokens,
            cache_creation_1h_tokens=t.cache_creation_1h_tokens,
        )
        priced = is_priced(t.model)
        if priced:
            priced_n += 1
            total += cost
        elif t.model not in unpriced:
            unpriced.append(t.model)
        if turn_at is None:
            turn_at = recorded.get(t.message_id, now)
        elif turn_at > now + _AHEAD_SLACK:
            # Kept as sent, so a replay lands in the same run; a client clock
            # running ahead is reported instead.
            ahead += 1
        # Reasoning is a share of the output: a larger count is dropped, never the turn.
        reasoning = t.reasoning_tokens
        if reasoning > t.output_tokens:
            reasoning = 0
            reasoning_dropped += 1
        rows.append(
            [
                input.org,
                input.namespace,
                input.agent or "-",
                input.user_id or "-",
                input.session_id,
                t.message_id,
                input.consumer,
                t.model,
                t.input_tokens,
                t.cache_read_tokens,
                t.cache_creation_5m_tokens,
                t.cache_creation_1h_tokens,
                t.output_tokens,
                round(cost if priced else 0.0, 6),
                priced,
                turn_at,  # aware UTC: the driver reads a naive one as local
                t.prompt_id,
                reasoning,
                input.plugin_version,
                input.recall_mode,
                input.recall_arm,
            ]
        )
    try:
        await cost_store.insert_turn_usage(rows, ch=get_client())
    except Exception:  # noqa: BLE001 — a spend ledger must never fail the turn
        return CostRecordTurnsOutput(recorded=0, priced=0, unpriced_models=unpriced, cost_usd=0.0)
    return CostRecordTurnsOutput(
        recorded=len(rows),
        priced=priced_n,
        unpriced_models=unpriced,
        cost_usd=round(total, 6),
        turns_dated_ahead=ahead,
        reasoning_dropped=reasoning_dropped,
    )


async def handle_cost_agent_summary(input: CostAgentSummaryInput) -> CostAgentSummaryOutput:
    """Rollup of loom.agent_turn_usage (FINAL — the ledger is a
    ReplacingMergeTree keyed on session + message). Same org scoping as
    cost.summary: an org-wide call sees only the caller's namespaces unless
    it reads the org whole (`context.reads_every_namespace`)."""

    dims = list(input.group_by)
    scope_where = ""
    scope_params: dict[str, Any] = {}
    if not input.namespace:
        from server.auth.context import resolve_org_scope

        scope = await resolve_org_scope(input.org)
        if not scope.accessible:
            return CostAgentSummaryOutput(
                rows=[], total_turns=0, total_sessions=0, total_cost_usd=0.0, unpriced_turns=0
            )
        scope_where, scope_params = scope.where, dict(scope.params)
    raw = await cost_store.agent_summary_rows(
        input.org,
        input.from_date,
        input.to_date,
        dims=dims,
        namespace=input.namespace,
        scope_where=scope_where,
        scope_params=scope_params,
        agent=input.agent,
        consumer=input.consumer,
        ch=get_client(),
    )
    rows: list[CostAgentSummaryRow] = []
    total_turns = unpriced = sessions_seen = 0
    total_cost = 0.0
    for r in raw:
        row = CostAgentSummaryRow(
            namespace=r.get("namespace") if "namespace" in dims else None,
            agent=r.get("agent") if "agent" in dims else None,
            day=r.get("day") if "day" in dims else None,
            model=r.get("model") if "model" in dims else None,
            consumer=r.get("consumer") if "consumer" in dims else None,
            session_id=r.get("session_id") if "session_id" in dims else None,
            prompt_id=r.get("turn_prompt") if "prompt_id" in dims else None,
            turns=int(r.get("turns") or 0),
            sessions=int(r.get("sessions") or 0),
            input_tokens=int(r.get("input_tokens") or 0),
            cache_read_tokens=int(r.get("cache_read_tokens") or 0),
            cache_write_tokens=int(r.get("cache_write_tokens") or 0),
            output_tokens=int(r.get("output_tokens") or 0),
            reasoning_tokens=int(r.get("reasoning_tokens") or 0),
            cost_usd=round(float(r.get("cost_usd") or 0.0), 6),
            unpriced_turns=int(r.get("unpriced_turns") or 0),
        )
        rows.append(row)
        total_turns += row.turns
        total_cost += row.cost_usd
        unpriced += row.unpriced_turns
        if "session_id" in dims:
            sessions_seen += row.sessions
        else:
            sessions_seen = max(sessions_seen, row.sessions)
    return CostAgentSummaryOutput(
        rows=rows,
        total_turns=total_turns,
        total_sessions=sessions_seen,
        total_cost_usd=round(total_cost, 6),
        unpriced_turns=unpriced,
    )

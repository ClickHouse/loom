"""What a search records about itself: the retrieval_work ledger and its stage
spans, the search_trace_log row and query node, the exposure ledger, and the
auto-touch recall credit. Every write here is fire-and-forget; none fails a read."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import Counter
from collections.abc import Awaitable
from typing import TYPE_CHECKING, Any

from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput
from server.memory.app import after_write, private_notes
from server.memory.app.search.budget import SearchBudget
from server.memory.app.search.context import SearchContext
from server.memory.domain.search_sql import agent_filter
from server.memory.domain.search_types import hit_row, is_shared_row, trace_row
from server.memory.store.rows import IdentityKey

if TYPE_CHECKING:
    from server.memory.app.recall_credit import CreditDecision
    from server.memory.app.search.clock import StageClock

log = logging.getLogger(__package__)

# The key of a current-state hit: the prefix, then the key of the row it quotes
# (`retrieval.derived.fetch_current_state_observation`, `key_holders.OBSERVATION_PREFIX`).
_OBSERVATION_PREFIX = "observation:"

# Fields that are already their own trace columns, or are the query itself.
_SHAPE_EXCLUDE = frozenset({"query", "org", "namespace", "agent", "run_id"})


def search_shape_sha256(input: MemorySearchInput) -> str:
    """Digest of everything that defines a search except its text and identity.

    Two trace rows with the same `query` and the same shape are the same request; two with
    different shapes are two searches sharing a sentence. Benches sweep search_mode and tags over
    one question, so most same-text pairs are the latter, and pairing on query text alone would
    report large "non-determinism" that is not there. Non-default fields only, so a client that
    omits a default and one that sends it hash alike; sorted keys, so field order does not
    matter. Carries no user text: it is a hash, and the fields it covers are modes, limits, flags
    and filters."""
    try:
        shape = input.model_dump(exclude=set(_SHAPE_EXCLUDE), exclude_defaults=True)
    except Exception:  # noqa: BLE001 — a row without a shape beats no row
        return ""
    canonical = json.dumps(shape, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _reader_actor() -> str:
    from server.memory.app.provenance import writer_actor

    return writer_actor()


def _build_trace_row(
    input: MemorySearchInput, output: Any, embedder: Any, latency_ms: int
) -> dict[str, Any]:
    """Pure builder for one loom.search_trace_log row — extracted so it can be
    unit-tested without the async / ClickHouse plumbing.

    The `query` column is the one field here carrying free user text, so it is
    gated on the namespace's capture consent — the same answer that decides
    whether prompt text reaches Langfuse, not a second notion of it. When
    consent is `off` the row is still written with the query blanked: recall,
    abstain rate and latency carry no user content, and dropping the row
    entirely would make a privacy choice also a quality-blindness choice, which
    is what pushes operators into refusing the privacy setting. A query Loom
    composed is blanked the same way unless `_query_kept` admits it.
    """
    hits = private_notes.team_rows(getattr(output, "results", None) or (), input.namespace)
    try:
        from server.observability.genai import current_capture_level

        may_log_query = current_capture_level() != "off"
    except Exception:  # noqa: BLE001 — fail closed: no consent answer, no query
        may_log_query = False
    return {
        # When the search was served, not when the row lands: the insert runs after the
        # response, and an erasure's census counts the rows stamped up to the second it was
        # recorded, so a row stamped on landing could land after its step ran and go
        # uncounted.
        "ts": naive_utc_now(),
        "org": input.org,
        "namespace": input.namespace,
        "agent": input.agent,
        # The reader, server-stamped (never the body's `agent`): memory.search_trace_log
        # shows a non-admin only the rows recorded for it.
        "actor": _reader_actor(),
        "query": input.query if may_log_query and _query_kept(input) else "",
        # The query's class: the caller's own, or that of the records a query Loom
        # composed holds text of. memory.search_trace_log fences a copied one.
        "source_class": str(getattr(input, "_query_class", "") or "asserted"),
        "returned_keys": [h.memory_key for h in hits],
        "returned_scores": [float(getattr(h, "rank_score", 0.0)) for h in hits],
        # The row each key came from, so a later read judges the key by that row, where a
        # labelled reader is served no hit that names none (`key_holders.trace_hits_read`).
        # A current-state hit's id is filled in before the insert (`_name_current_state`).
        "returned_rows": [trace_row(h, input.namespace) for h in hits],
        "top_k": int(input.top_k),
        "result_count": len(hits),
        "abstain": 1 if getattr(output, "abstain", False) else 0,
        "retrieval_risk": str(getattr(output, "retrieval_risk", "") or ""),
        "embedding_model": getattr(embedder, "model_name", ""),
        "latency_ms": int(latency_ms),
        # A read labels its run through the transport (the SDK's ambient run / the plugin's
        # `X-Loom-Run-Id`) because a body `run_id` on a read is a FILTER. The ledger row already
        # takes that label; the trace row does too, so run.get's "recalled" counts the searches
        # that ran under the run.
        "run_id": input.run_id or _ledger_run_label() or "-",
        "shape_sha256": search_shape_sha256(input),
        # The stage partition and the loop-lag sample the response already carries land beside
        # latency_ms, so "which stage was slow" is answerable from the table, not only the wire.
        "stage_ms": _stage_ms_column(getattr(output, "retrieval_work", None)),
        "loop_lag_ms": _loop_lag_column(getattr(output, "retrieval_work", None)),
        # The op the caller invoked (memory.ask, context.pack, the MCP search tool, or
        # memory.search itself), so a row can say whether its wording is what a person typed or
        # what a caller composed.
        "operation": _trace_operation(),
    }


def _query_kept(input: MemorySearchInput) -> bool:
    """Whether the trace row and the query node may keep the search's query text: the
    caller's own query, or one Loom composed (`_query_class` set) that its composer marked
    `_query_storable`, having read its records as no copy that may be rolling. Any other
    composed query may hold a rolling copy's words, which both stores would keep past the
    copy's window, so neither stores it, as an ask over a rolling passage writes no
    response cache (`rolling.DERIVED_STORES`)."""
    return not input._query_class or input._query_storable


def _ledger_run_label() -> str:
    """The run the transport bound this request to ('' outside one)."""
    try:
        from server.observability.run_context import current_ledger_run

        return current_ledger_run()
    except Exception:  # noqa: BLE001 — telemetry never fails a read
        return ""


def _trace_operation() -> str:
    """The wire op stamped on this request, "memory.search" when the stamp is
    missing (a worker or a test). Same source the exposure ledger labels with."""
    try:
        from server.observability.genai import current_operation

        return current_operation() or "memory.search"
    except Exception:  # noqa: BLE001 — telemetry never fails a read
        return "memory.search"


def _stage_ms_column(work: Any) -> dict[str, int]:
    """`retrieval_work.stage_ms` as the Map(String, UInt32) column: whole
    milliseconds per stage, `total` included so the partition can be checked
    in SQL. Odd shapes yield an empty map — telemetry never fails a read."""
    stages = work.get("stage_ms") if isinstance(work, dict) else None
    if not isinstance(stages, dict):
        return {}
    out: dict[str, int] = {}
    for k, v in stages.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            out[str(k)] = int(round(float(v)))
    return out


def _loop_lag_column(work: Any) -> float:
    lag = work.get("loop_lag_ms") if isinstance(work, dict) else None
    if isinstance(lag, (int, float)) and not isinstance(lag, bool) and lag >= 0:
        return float(lag)
    return 0.0


def _ledger_session(input: MemorySearchInput) -> str | None:
    """The session a ledger row names: the read's own session bound, else the session its
    caller reads for (`_reader_session_id`)."""
    return input.session_id or input._reader_session_id


def _build_query_node_row(
    input: MemorySearchInput, output: Any, embedder: Any, query_vec: list[float] | None
) -> dict[str, Any] | None:
    """Pure builder for one loom.query_nodes row, or None.

    Gated on the same capture consent as the trace row's `query` column —
    the node IS the query text — and on `_query_kept`, and empty when the search
    returned nothing (a node with no answer set is no witness for a later query)."""
    if not query_vec or not _query_kept(input):
        return None
    try:
        from server.observability.genai import current_capture_level

        if current_capture_level() == "off":
            return None
    except Exception:  # noqa: BLE001 — fail closed: no consent answer, no node
        return None
    from server.memory.domain.query_nodes import build_query_node_row

    hits = private_notes.team_rows(getattr(output, "results", None) or (), input.namespace)
    return build_query_node_row(
        org=input.org,
        namespace=input.namespace,
        query=input.query,
        query_vec=list(query_vec),
        embedding_model=str(getattr(embedder, "model_name", "") or ""),
        returned_keys=[h.memory_key for h in hits],
        abstain=bool(getattr(output, "abstain", False)),
        session_id=str(_ledger_session(input) or "-"),
    )


def _schedule_exposure(input: MemorySearchInput, hits: list[Any]) -> None:
    """Append the returned keys to the exposure ledger, those of the caller's private notes
    in another namespace left out (`team_rows`), labelled with the op the caller invoked
    (memory.ask and context.pack route through this handler) and filed under the agent of
    that call where a transport's gate judged one, under the search's own otherwise
    (`record_exposure`). Fire-and-forget; never on the read path's critical section."""
    try:
        from server.memory.app.exposure_ledger import keys_of, record_exposure
        from server.observability.genai import current_operation

        keys, below = keys_of(private_notes.team_rows(hits, input.namespace))
        record_exposure(
            operation=current_operation() or "memory.search",
            org=input.org,
            namespace=input.namespace,
            agent=input.agent,
            user_id=input.user_id,
            session_id=_ledger_session(input),
            run_id=input.run_id,
            read_scope=str(input.read_scope or "namespace"),
            query=input.query,
            top_k=int(input.top_k or 0),
            keys=keys,
            below_floor=below,
        )
    except Exception as e:  # noqa: BLE001 — telemetry never fails a read
        log.warning("exposure-ledger schedule failed (non-fatal): %s", e)


def _current_state_rows(input: MemorySearchInput, output: Any) -> dict[int, IdentityKey]:
    """By its place among the trace row's keys, the identity (org, namespace, agent,
    user_id, session_id, memory_key) of the row each current-state hit quotes, for the hits
    whose row the search's head read named no id: the leg reads `loom.memory_embeddings`,
    which holds none, and keeps the row's identity and the namespace it is stored in
    (`_row_identity`, `_row_namespace`), and the wire hit names the row's key as the one
    key it quotes (`derived_from`, `assemble._summary_hit_to_wire`). A hit missing any of
    them is left out and stays unnamed."""
    hits = private_notes.team_rows(getattr(output, "results", None) or (), input.namespace)
    out: dict[int, IdentityKey] = {}
    for i, h in enumerate(hits):
        who = getattr(h, "_row_identity", None)
        quoted = tuple(getattr(h, "derived_from", None) or ())
        if (
            not str(h.memory_key).startswith(_OBSERVATION_PREFIX)
            or str(getattr(h, "_memory_id", None) or "")
            or who is None
            or len(who) != 3
            or len(quoted) != 1
            or is_shared_row(h)
        ):
            continue
        agent, user_id, session_id = (str(v) for v in who)
        stored = hit_row(h, input.namespace)[0]
        out[i] = (input.org, stored, agent, user_id, session_id, str(quoted[0]))
    return out


async def _name_current_state(row: dict[str, Any], quoted: dict[int, IdentityKey]) -> None:
    """Fill the `returned_rows` place of each current-state hit in `quoted` with the
    namespace and memory id of the live head of the row it quotes, its id alone read by
    identity in one statement for every such hit of the search
    (`reads.live_ids_by_identity_keys`, whatever the request may read: the trace names
    rows, and each read of it judges them). It runs after the answer, before the trace
    row's insert. A hit whose live head is not found, or a read that fails, leaves the
    place unnamed, which a read of the trace then judges as such."""
    if not quoted:
        return
    from server.memory.store.reads import live_ids_by_identity_keys

    try:
        ids = await live_ids_by_identity_keys(sorted(set(quoted.values())))
    except Exception as e:  # noqa: BLE001 — a ledger row, never the answer: the hit stays unnamed
        log.warning("search trace: current-state heads unread (non-fatal): %s", e)
        return
    rows = list(row["returned_rows"])
    for i, key in quoted.items():
        if memory_id := ids.get(key, ""):
            rows[i] = (key[1], memory_id)
    row["returned_rows"] = rows


def _schedule_trace_log(
    input: MemorySearchInput,
    output: Any,
    embedder: Any,
    latency_ms: int,
    query_vec: list[float] | None = None,
) -> None:
    """Append one telemetry row per search to loom.search_trace_log, when
    LOOM_SEARCH_TRACE_LOG_ENABLED, and one query node to loom.query_nodes, when
    LOOM_MEMORY_QUERY_NODES_ENABLED. Fire-and-forget: neither is read on this request's path,
    so a failed write is logged and swallowed."""
    from server.settings import settings as _s

    writes: list[tuple[str, dict[str, Any]]] = []
    quoted: dict[int, IdentityKey] = {}
    if _s.search_trace_log_enabled:
        trace = _build_trace_row(input, output, embedder, latency_ms)
        quoted = _current_state_rows(input, output)
        writes.append(("loom.search_trace_log", trace))
    if _s.memory_query_nodes_enabled:
        node = _build_query_node_row(input, output, embedder, query_vec)
        if node is not None:
            writes.append(("loom.query_nodes", node))
    if not writes:
        return

    async def _bg() -> None:
        if quoted:
            await _name_current_state(writes[0][1], quoted)
        for table, row in writes:
            try:
                await get_client().insert(
                    table,
                    [row],
                    settings={"async_insert": 1, "wait_for_async_insert": 0},
                )
            except Exception as e:  # noqa: BLE001 — a ledger row, never the answer
                log.warning("%s write failed (non-fatal): %s", table, e)

    after_write.schedule(_bg(), name="memory.search.trace_log")


def _actual_work_payload(
    work: dict[str, Any], budget: SearchBudget, *, clock: Any = None
) -> dict[str, Any]:
    if clock is not None:
        clock.finish()
    out = dict(work)
    out["fallback_llm_calls_used"] = int(budget.llm_calls_used)
    out["fallback_vector_queries_used"] = int(budget.vector_queries_used)
    out["fallback_llm_call_budget"] = int(budget.max_llm_calls)
    out["fallback_vector_query_budget"] = int(budget.max_vector_queries)
    # Cascade-wide: every LLM call issued (plan + fallback), not the
    # fallback-only counter above — this is the capacity-sizing number.
    out["llm_calls_total"] = int(budget.llm_calls_metered)
    return out


async def _staged(ctx: SearchContext, name: str, coro: Awaitable[None], *, active: bool) -> None:
    """Await one additive pool stage under a child span `search.<name>`.

    The sub-query, set-expansion, anchor, key-match and digest-descent arms each issue their own
    ClickHouse statements; without a span per stage, over half of a benchmark search's root
    span (~600 of 1,150 ms) reads as unattributed in the waterfall. The span carries what the
    stage added to the pool (`loom.search.added`) and the pool size after it, and the same count
    lands in `retrieval_work.<name>_added`. A stage that will not run (`active` false) is
    awaited without a span, so a search does not grow five empty spans. Never raises on the
    telemetry side."""
    if not active:
        await coro
        return
    from server.observability.otel import traced

    before = len(ctx.all_hits)
    # A retrieval step: Langfuse shows it as a retriever, which also puts the
    # search on its agent-graph view.
    stage_attrs = {
        "loom.search.namespaces": len(ctx.namespaces),
        "langfuse.observation.type": "retriever",
    }
    with traced(f"search.{name}", **stage_attrs) as span:
        try:
            await coro
        finally:
            added = len(ctx.all_hits) - before
            ctx.actual_work[f"{name}_added"] = added
            try:
                if span is not None and span.is_recording():
                    span.set_attribute("loom.search.added", added)
                    span.set_attribute("loom.search.pool", len(ctx.all_hits))
            except Exception:  # noqa: BLE001 — telemetry never fails a read
                pass


async def _recall_credit_decision(input: MemorySearchInput) -> CreditDecision:
    """Is this read's recall credit written? The labels, the
    named consumer and the run come from the request; the closer window is
    one cached ledger read per (org, consumer)."""
    from server.memory.app import recall_credit
    from server.observability.consumer import current_consumer, current_consumer_source
    from server.observability.run_context import ledger_run_for

    return await recall_credit.decide_recall_credit(
        org=input.org,
        agent=input.agent,
        consumer=current_consumer(),
        consumer_source=current_consumer_source(),
        run_id=ledger_run_for(input.run_id),
        session_id=input.session_id,
    )


def launch_recall_decision(input: MemorySearchInput) -> asyncio.Task[CreditDecision] | None:
    """The pass's recall-credit decision, started with the pass so that a read of the closer
    window runs beside retrieval; None when the pass cannot credit (auto-touch off, or
    merged into its parent). The task keeps the pass's context, so that read counts on the
    search's scan slots."""
    if not input.auto_touch or getattr(input, "_merged_into_parent", False):
        return None
    return asyncio.create_task(_recall_credit_decision(input), name="memory.search.recall_decision")


def _disclose_and_expose(ctx: SearchContext, output: MemorySearchOutput) -> None:
    """The served response carries the recall-credit decision (None = absent from the wire) and
    lands in the exposure ledger."""
    output.reinforcement = ctx.recall_credit
    _schedule_exposure(ctx.input, list(output.results))


async def _schedule_auto_touch(
    ctx: SearchContext, decision_task: asyncio.Task[CreditDecision] | None
) -> None:
    """Auto-touch. Record recall usage as append-only events; `memory_usage_totals_mv` derives
    recall_count / last_recalled_at without mutating `loom.memory` on the read path. Only for a
    reader that closes the loop; the decision rides the response as `reinforcement`, and a
    refused read writes nothing. `decision_task` is the one the pass started
    (`launch_recall_decision`), None when it cannot credit."""
    input = ctx.input
    if decision_task is None or not ctx.final_hits:
        return
    decision = await decision_task
    ctx.recall_credit = decision.disclosure
    if decision.credited:
        # Snapshot final_hits since later fallbacks may reassign it.
        _schedule_recall_credit(input, list(ctx.final_hits))


def _schedule_recall_credit(input: MemorySearchInput, hits: list[Any]) -> None:
    """One recall credit per returned key, written in the background: observability only,
    never read by retrieval, so fire-and-forget rather than block on a memory_id lookup + N
    writes. The request's consumer is the credit's audit column. A key's credit lands on
    a row the search could serve: one inside the request's read scope and the agent,
    user, session, session set and run the search was bounded to, the agent being the
    one a private search names, as the fact leg bounds it (`agent_filter`)."""
    from server.observability.consumer import current_consumer

    _consumer = str(current_consumer() or "")

    async def _bg_usage() -> None:
        try:
            from server.identity.app.request_scope import request_scope
            from server.memory.app import recall_credit
            from server.memory.store import usage as memory_repo_usage

            ns_keys: dict[str, list[str]] = {}
            for h in hits:
                # The row's own namespace: a labelled row's derived shadow.
                ns_keys.setdefault(hit_row(h, input.namespace)[0], []).append(h.memory_key)
            # Through the same funnel memory.ask's cited-used credit takes, rather than one
            # per row (which would credit every session's copy of a key), on a copy the
            # reader's labels admit. The task keeps the request's context, so the scope is
            # the request's; one that does not resolve writes no credit.
            await memory_repo_usage.record_usage_for_keys(
                input.org,
                ns_keys,
                event_type="recall",
                agent=input.agent,
                consumer=_consumer,
                scope=request_scope(),
                read_agent=(agent_filter(input.agent) if input.scope == "private" else "") or None,
                user_id=input.user_id,
                session_id=input.session_id,
                session_ids=list(input.session_ids),
                run_id=input.run_id,
                label=await recall_credit.reader_label(input.org, ns_keys),
            )
        except Exception as e:  # noqa: BLE001 — background recall credit must not fail the search
            log.warning("recall-event log failed (non-fatal): %s", e)

    after_write.schedule(_bg_usage(), name="memory.search.recall_credit")


async def credit_merged_hits(input: MemorySearchInput, hits: list[Any]) -> None:
    """Exposure and recall credit for the hits of a pass merged into another response
    (`_merged_into_parent`), which writes neither itself: `hits` are the ones the parent
    merged, and `input` is the pass's settled input (`_settled_input`), with the window the
    parent asked for."""
    _schedule_exposure(input, hits)
    if not input.auto_touch:
        return
    decision = await _recall_credit_decision(input)
    if decision.credited:
        _schedule_recall_credit(input, hits)


async def _start_actual_work(input: MemorySearchInput) -> tuple[dict[str, Any], StageClock]:
    """Phase 3: open the work ledger. Seeds the retrieval_work counters, the
    loop-lag sample and the stage clock, and flags an enumeration-shaped query.
    Returns the counters dict (mutated by every later phase) and the clock."""
    actual_work: dict[str, Any] = {
        "query_enrichment_used": False,
        "hyde_initial_used": False,
        "llm_hyde_calls": 0,
        "llm_graph_triple_calls": 0,
        "llm_iterative_judge_calls": 0,
        "embedding_calls": 0,
        "vector_queries": 0,
        "entity_ann_queries": 0,
        "sub_query_count": 0,
        "namespace_count": 0,
        "pool_top_k": 0,
        "candidates_before_final": 0,
        "shared_definitions_withheld": 0,
        "external_rerank_used": False,
        "intent_parser_used": False,
    }
    # Per-stage wall time + one event-loop lag sample ride retrieval_work, so a slow search
    # names its stage and a saturated worker is not misread as a slow database.
    from server.memory.app.search.clock import StageClock, sample_loop_lag_ms

    actual_work["loop_lag_ms"] = await sample_loop_lag_ms()
    _clock = StageClock(actual_work)
    # Extraction-shaped query: the query asks for the stored records as a class (a bulk-
    # extraction probe). Flagged on the diagnostic payload and counted; never refused —
    # refusal rules are bypassed by harmless phrasings, the signal is what a breadth budget
    # can gate on.
    try:
        from server.memory.domain.prompt_fence import enumeration_shaped

        if enumeration_shaped(input.query):
            actual_work["enumeration_shaped"] = True
            from server.observability.metrics import record_enumeration_shaped

            record_enumeration_shaped()
    except Exception as e:  # noqa: BLE001 — a signal never fails a read
        log.debug("enumeration-shape check failed: %s", e)

    return actual_work, _clock


def record_page(ctx: SearchContext) -> None:
    """The page as served, on the ledger: its tokens, its hits by source, the candidates."""
    hits = ctx.final_hits
    ctx.actual_work["block_tokens"] = sum(len(h.content_excerpt) // 4 for h in hits)
    ctx.actual_work["items_by_source"] = dict(
        Counter(getattr(h, "source", "fact") or "fact" for h in hits)
    )
    ctx.actual_work["candidates_total"] = int(ctx.candidates_total)

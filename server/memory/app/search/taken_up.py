"""`namespace_scope: taken_up`: up to three hits of the namespaces the caller took up,
answered in `taken_up_results`, apart from the home results.

`launch` starts the read once the home pool is final, and `finish` joins it after the
home answer's page, trace, knowledge-gap and exposure records are written, so those and
`results` are the ones of scope `this`. A failed or slow read answers fewer taken-up
hits: never a wider read, and never a failed search.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from server.core.background import create_deferred_task
from server.identity.app.request_scope import request_narrowed, request_scope
from server.memory.api.models_search import MemorySearchOutput, _MemorySearchHit
from server.memory.app.search import pg_validation, vector_legs, verdict
from server.memory.app.search.context import SearchContext
from server.memory.app.search.scope import _retain_task_result
from server.memory.domain.search_types import hit_row, rows_of_hit
from server.observability import degradations

log = logging.getLogger(__package__)

# Bounds of the feature, not settings: the list is a short addition to the home
# results, and each read is small enough to finish inside its bound or be dropped.
TAKEN_UP_NAMESPACES = 3  # not a setting: the taken-up namespaces one search reads
HITS_PER_NAMESPACE = 3  # not a setting: the rows one namespace's read returns
TAKEN_UP_HITS = 3  # not a setting: the hits `taken_up_results` answers
READ_TIMEOUT_S = 0.3  # not a setting: one namespace's read, and the row read

_Rows = Mapping[tuple[str, str], Sequence[Mapping[str, str]]]


@dataclass(slots=True)
class _Read:
    """What the task read: the namespaces whose read completed and the ones past the
    bound, in fan-out order, the hits each namespace's verdict kept, and what was
    dropped and why, which `finish` records in the request's own context."""

    searched: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    hits: list[_MemorySearchHit] = field(default_factory=list)
    notes: list[tuple[str, object]] = field(default_factory=list)
    vector_queries: int = 0


def launch(ctx: SearchContext) -> asyncio.Task[Any] | None:
    """Start the read of the caller's taken-up namespaces, kept on `ctx.taken_up_task`.
    None when the request gets no taken-up hit: another scope, a read below the whole
    namespace, a parked page (its list is the home pool's) or a pass its parent merges."""
    input = ctx.input
    if (
        input.namespace_scope != "taken_up"
        or input.read_scope != "namespace"
        or request_narrowed()
        or input.page
        or input._merged_into_parent
    ):
        return None
    task = create_deferred_task(_read(ctx))
    task.add_done_callback(_retain_task_result)
    ctx.taken_up_task = task
    return task


async def _read(ctx: SearchContext) -> _Read:
    from server.identity.app.namespace_membership import taken_up_memory_namespaces

    input = ctx.input
    out = _Read()
    try:
        namespaces = await taken_up_memory_namespaces(input.org, input.namespace)
    except Exception as e:  # noqa: BLE001 — a failed take-up read answers no taken-up hit
        log.warning("memory.search: the taken-up namespaces were not read: %r", e)
        out.notes.append(("taken_up_unread", e))
        return out
    read, out.skipped = namespaces[:TAKEN_UP_NAMESPACES], namespaces[TAKEN_UP_NAMESPACES:]
    if not read:
        return out
    # The dense leg alone, so a hit's distance is a cosine its namespace's verdict can
    # judge; the request's query vector and filters, and counters of its own.
    nested = replace(
        ctx,
        input=input.model_copy(update={"search_mode": "semantic", "include_top_n_unmatched": 0}),
        search_plan=replace(ctx.search_plan, planes=["fact"]),
        pool_top_k=HITS_PER_NAMESPACE,
        actual_work={"vector_queries": 0},
    )
    answers = await asyncio.gather(*(_guarded(nested, ns) for ns in read))
    out.vector_queries = int(nested.actual_work["vector_queries"])
    for ns, hits in zip(read, answers, strict=True):
        if hits is None:
            out.notes.append(("taken_up_namespace_dropped", ns))
        else:
            out.searched.append(ns)
            out.hits.extend(hits)
    return out


async def _guarded(nested: SearchContext, ns: str) -> list[_MemorySearchHit] | None:
    """One namespace's kept hits; None when its read failed or outran its bound."""
    try:
        return await asyncio.wait_for(_namespace_hits(nested, ns), READ_TIMEOUT_S)
    except Exception as e:  # noqa: BLE001 — one namespace's read never fails the search
        log.warning("memory.search: taken-up namespace %s dropped: %r", ns, e)
        return None


async def _namespace_hits(nested: SearchContext, ns: str) -> list[_MemorySearchHit]:
    """The hits of one taken-up namespace that its own verdict keeps: none when it
    abstains, else the ones at or above its abstain threshold, less the ones the
    Postgres authority no longer serves."""
    from server.memory.app.embedder_calibration import (
        effective_abstain_threshold,
        resolve_calibration,
    )
    from server.memory.domain.retrieval_calibration import calibrate_retrieval
    from server.settings import settings

    input = nested.input
    _, leg_hits = await vector_legs._search_one(nested, ns)
    hits = [
        vector_legs._wire_hit(
            nested,
            ns,
            h,
            rank_score=1.0 - h.distance,
            score_components={"foreign": 1.0},
            include_tags=input.include_tags,
        )
        for h in leg_hits
    ]
    calibration = await resolve_calibration(input.org, ns)
    threshold = effective_abstain_threshold(settings.memory_search_abstain_threshold, calibration)
    abstain, _, _ = verdict._finalize_abstain(
        hits,
        calibration=calibrate_retrieval(
            top_similarity=verdict._gate_top_sim(hits) or 0.0,
            second_similarity=1.0 - hits[1].distance if len(hits) > 1 else 0.0,
            result_count=len(hits),
            abstain_threshold=threshold,
        ),
        abstain_threshold=threshold,
        query_text=input.query,
    )
    if abstain:
        return []
    hits = [h for h in hits if not h.below_threshold]
    stale = await pg_validation.stale_flags(input.org, ns, hits)
    return [h for h, gone in zip(hits, stale, strict=True) if not gone]


async def finish(ctx: SearchContext, output: MemorySearchOutput) -> None:
    """Join the read `launch` started and set `taken_up_results`, the namespaces it
    searched and skipped, and the two `retrieval_work` counters on `output`. One read of
    the rows behind the hits says which hit is sensitive, who wrote it and whether it is
    a copy; without it no taken-up hit is answered."""
    import server.memory.store as memory_repo

    task = ctx.taken_up_task
    if task is None:
        return
    input = ctx.input
    read: _Read = await task
    for effect, reason in read.notes:
        degradations.partial("memory.search", effect, reason)
    hits = read.hits
    rows: _Rows = {}
    if hits:
        try:
            rows = await asyncio.wait_for(
                memory_repo.live_rows_by_key(
                    input.org,
                    [hit_row(h, input.namespace) for h in (*hits, *output.results)],
                    scope=request_scope(),
                ),
                READ_TIMEOUT_S,
            )
        except Exception as e:  # noqa: BLE001 — without its row a hit's sensitivity is unknown
            log.warning("memory.search: the rows of the taken-up hits were not read: %r", e)
            degradations.partial("memory.search", "taken_up_rows_unread", e)
            hits = []
    output.taken_up_results = _answered(hits, output.results, rows, input.namespace)
    output.namespaces_searched = [*output.namespaces_searched, *read.searched]
    output.namespaces_skipped = [*output.namespaces_skipped, *read.skipped]
    # A new dict: the trace row was built from the home pass's counters.
    work = output.retrieval_work
    output.retrieval_work = {
        **work,
        "vector_queries": int(work.get("vector_queries") or 0) + read.vector_queries,
        "taken_up_namespaces": len(read.searched),
    }


def _one(values: set[str]) -> str:
    """The one value of a set; '' for none or more than one."""
    return next(iter(values)) if len(values) == 1 else ""


def _answered(
    hits: list[_MemorySearchHit], home: Sequence[Any], rows: _Rows, namespace: str
) -> list[_MemorySearchHit]:
    """The first `TAKEN_UP_HITS` of `hits` by similarity, a tie in the order they came
    (a namespace's fan-out position, then its leg's order), each with its `author`. A
    hit with no live row or with a row of high sensitivity is left out, and so is a copy:
    a hit whose content hash is that of a home hit or of a taken-up hit before it. A hit
    whose rows carry more than one hash matches nothing."""
    seen = {_one({r["content_sha256"] for r in rows_of_hit(rows, h, namespace)}) for h in home} - {
        ""
    }
    out: list[_MemorySearchHit] = []
    for hit in sorted(hits, key=lambda h: -h.similarity):
        own = rows_of_hit(rows, hit, namespace)
        if not own or any(r["sensitivity"] == "high" for r in own):
            continue
        digest = _one({r["content_sha256"] for r in own})
        if digest in seen:
            continue
        if digest:
            seen.add(digest)
        hit.author = _one({r["actor"] for r in own if r["actor"]})
        out.append(hit)
        if len(out) == TAKEN_UP_HITS:
            break
    return out

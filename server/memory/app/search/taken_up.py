"""`namespace_scope: taken_up`: up to three hits of the namespaces the caller took up,
answered in `taken_up_results`, apart from the home results.

`launch_take_up_read` asks which namespaces the caller took up, beside the pass's other
scope reads, and `launch_key_axis_warm_up` probes the key axis of each beside the home
search. `launch` reads those namespaces once the home pool is final, and `finish`
joins it after the home answer's page, trace, knowledge-gap and exposure records are
written, so those and `results` are the ones of scope `this`. A failed or slow read
answers fewer taken-up hits: never a wider read, and never a failed search.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from server.core.background import create_deferred_task
from server.identity.app.request_scope import request_narrowed
from server.memory.api.models_search import (
    MemorySearchInput,
    MemorySearchOutput,
    _MemorySearchHit,
)
from server.memory.app.search import pg_validation, vector_legs, verdict
from server.memory.app.search.context import SearchContext
from server.memory.app.search.guidance import _memory_evidence
from server.memory.app.search.scope import _retain_task_result
from server.memory.store.reads import guidance_heads
from server.memory.store.rows import IdentityKey
from server.observability import degradations

log = logging.getLogger(__package__)

# Bounds of the feature, not settings: the list is a short addition to the home
# results, and each read is small enough to finish inside its bound or be dropped.
TAKEN_UP_NAMESPACES = 3  # not a setting: the taken-up namespaces one search reads
HITS_PER_NAMESPACE = 3  # not a setting: the rows one namespace's read returns
TAKEN_UP_HITS = 3  # not a setting: the hits `taken_up_results` answers
READ_TIMEOUT_S = 0.3  # not a setting: one namespace's read, and the row read

# Accepted rows only: the caller's widening flags stay with the home read.
_ACCEPTED_ONLY = {
    "include_proposed": False,
    "include_superseded": False,
    "include_duplicates": False,
}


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


def launch_take_up_read(input: MemorySearchInput) -> asyncio.Task[list[str]] | None:
    """Start the read of which memory namespaces the caller took up, for the settled
    `input`. None when the request gets no taken-up hit: another scope, a read below the
    whole namespace, a promoted-scope read, whose rows have no head `_writers` reads, or a
    pass its parent merges."""
    from server.identity.app.namespace_membership import taken_up_memory_namespaces

    if (
        input.namespace_scope != "taken_up"
        or input.read_scope != "namespace"
        or input.scope == "shared"
        or request_narrowed()
        or input._merged_into_parent
    ):
        return None
    task = create_deferred_task(taken_up_memory_namespaces(input.org, input.namespace))
    task.add_done_callback(_retain_task_result)
    return task


def launch_key_axis_warm_up(
    input: MemorySearchInput, namespaces: asyncio.Task[list[str]] | None
) -> asyncio.Task[None] | None:
    """Start the key-axis decision of the namespaces `namespaces` names once it has
    answered, beside the home search. A namespace's read waits for it inside its bound
    and then finds the process's cached answer, instead of spending the bound on a probe
    of its own. None when the request gets no taken-up hit."""
    if namespaces is None:
        return None
    task = create_deferred_task(_warm_key_axis(input, namespaces))
    task.add_done_callback(_retain_task_result)
    return task


async def _warm_key_axis(input: MemorySearchInput, namespaces: asyncio.Task[list[str]]) -> None:
    from server.core.ch import get_client
    from server.memory.app.retrieval.key_axis import key_axis_for

    read = (await namespaces)[:TAKEN_UP_NAMESPACES]  # a failed take-up read is `_read`'s to note
    # Notes of its own: the namespace's read meets a failed probe itself and names it.
    with degradations.scoped():
        await asyncio.gather(
            *(key_axis_for(input.org, ns, input.key_axis, ch=get_client()) for ns in read)
        )


def launch(
    ctx: SearchContext,
    namespaces: asyncio.Task[list[str]] | None,
    key_axis_warm_up: asyncio.Task[None] | None,
) -> asyncio.Task[Any] | None:
    """Start the read of the caller's taken-up namespaces, which `namespaces` names, kept
    on `ctx.taken_up_task`. None when the request gets no taken-up hit."""
    if namespaces is None:
        return None
    task = create_deferred_task(_read(ctx, namespaces, key_axis_warm_up))
    task.add_done_callback(_retain_task_result)
    ctx.taken_up_task = task
    return task


async def _read(
    ctx: SearchContext,
    taken_up_namespaces: asyncio.Task[list[str]],
    key_axis_warm_up: asyncio.Task[None] | None,
) -> _Read:
    input = ctx.input
    out = _Read()
    try:
        namespaces = await taken_up_namespaces
    except Exception as e:  # noqa: BLE001 — a failed take-up read answers no taken-up hit
        log.warning("memory.search: the taken-up namespaces were not read: %r", e)
        out.notes.append(("taken_up_unread", e))
        return out
    read, out.skipped = namespaces[:TAKEN_UP_NAMESPACES], namespaces[TAKEN_UP_NAMESPACES:]
    if not read:
        return out
    # The dense leg alone, so a hit's distance is a cosine its namespace's verdict can
    # judge, and no reinforcement weight: the rows are ranked by that cosine, so the leg
    # is one statement. The request's query vector and filters, and counters of its own.
    nested = replace(
        ctx,
        input=input.model_copy(
            update={
                "search_mode": "semantic",
                "include_top_n_unmatched": 0,
                "reinforcement_weight": 0.0,
                **_ACCEPTED_ONLY,
            }
        ),
        search_plan=replace(ctx.search_plan, planes=["fact"]),
        pool_top_k=HITS_PER_NAMESPACE,
        actual_work={"vector_queries": 0},
    )
    answers = await asyncio.gather(*(_guarded(nested, ns, key_axis_warm_up) for ns in read))
    out.vector_queries = int(nested.actual_work["vector_queries"])
    for ns, hits in zip(read, answers, strict=True):
        if hits is None:
            out.notes.append(("taken_up_namespace_dropped", ns))
        else:
            out.searched.append(ns)
            out.hits.extend(hits)
    return out


async def _guarded(
    nested: SearchContext, ns: str, key_axis_warm_up: asyncio.Task[None] | None
) -> list[_MemorySearchHit] | None:
    """One namespace's kept hits; None when its read failed or outran its bound."""
    try:
        return await asyncio.wait_for(_namespace_hits(nested, ns, key_axis_warm_up), READ_TIMEOUT_S)
    except Exception as e:  # noqa: BLE001 — one namespace's read never fails the search
        log.warning("memory.search: taken-up namespace %s dropped: %r", ns, e)
        return None


async def _namespace_hits(
    nested: SearchContext, ns: str, key_axis_warm_up: asyncio.Task[None] | None
) -> list[_MemorySearchHit]:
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
    # A probe still in flight is waited for, not sent again; its outcome is the leg's to
    # read from the cache, and a failed one is the leg's to meet.
    if key_axis_warm_up is not None:
        await asyncio.wait([key_axis_warm_up])
    # The calibration is read while the dense read runs: neither needs the other's answer.
    (_, leg_hits), calibration = await asyncio.gather(
        vector_legs._search_one(nested, ns), resolve_calibration(input.org, ns)
    )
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
    the current rows of the hits says which hit is still served and who wrote it; without
    it no taken-up hit is answered."""
    task = ctx.taken_up_task
    if task is None:
        return
    input = ctx.input
    read: _Read = await task
    for effect, reason in read.notes:
        degradations.partial("memory.search", effect, reason)
    # By similarity, a tie in the order the hits came: a namespace's fan-out position,
    # then its leg's order.
    hits = sorted(read.hits, key=lambda h: -h.similarity)
    writers: dict[int, str] = {}
    if hits:
        try:
            writers = await asyncio.wait_for(_writers(input, hits), READ_TIMEOUT_S)
        except Exception as e:  # noqa: BLE001 — without its row a hit's sensitivity is unknown
            log.warning("memory.search: the rows of the taken-up hits were not read: %r", e)
            degradations.partial("memory.search", "taken_up_rows_unread", e)
    output.taken_up_results = _answered(hits, output.results, writers)
    output.namespaces_searched = [*output.namespaces_searched, *read.searched]
    output.namespaces_skipped = [*output.namespaces_skipped, *read.skipped]
    # A new dict: the trace row was built from the home pass's counters.
    work = output.retrieval_work
    output.retrieval_work = {
        **work,
        "vector_queries": int(work.get("vector_queries") or 0) + read.vector_queries,
        "taken_up_namespaces": len(read.searched),
    }


async def _writers(input: MemorySearchInput, hits: list[_MemorySearchHit]) -> dict[int, str]:
    """The recorded writer of each hit, by its position, whose current row is accepted and
    holds the body the hit read. A hit is left out when its leg read no row identity, when
    its row is gone, expired, redacted, graded high or of a status a search does not
    serve, and when the row holds another body, or is another revision of a hit whose
    vector row carries no hash."""
    keys: dict[int, IdentityKey] = {
        i: (input.org, *pg_validation.doc_key(h, input.namespace))
        for i, h in enumerate(hits)
        if h._row_identity is not None
    }
    heads = await guidance_heads(sorted(set(keys.values())))
    accepted = input.model_copy(update=_ACCEPTED_ONLY)
    _, served = _memory_evidence(accepted, hits, keys, heads, parked=False)
    return {i: str(row.get("actor") or "") for i, row in served.items()}


def _answered(
    hits: list[_MemorySearchHit], home: Sequence[Any], writers: dict[int, str]
) -> list[_MemorySearchHit]:
    """The first `TAKEN_UP_HITS` of `hits`, in their order, each with its `author`. A hit
    `writers` does not name is left out, and so is a copy: a hit whose content hash is
    that of a home hit or of a taken-up hit before it. A hit whose vector row holds no
    hash matches nothing."""
    seen = {h._row_content_sha256 for h in home} - {""}
    out: list[_MemorySearchHit] = []
    for i, hit in enumerate(hits):
        digest = hit._row_content_sha256
        if i not in writers or digest in seen:
            continue
        if digest:
            seen.add(digest)
        hit.author = writers[i]
        out.append(hit)
        if len(out) == TAKEN_UP_HITS:
            break
    return out

"""Assembling the served block from the fused pool: the side legs fold in, the
pool is trimmed, and the context-block assembler cuts the window."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from server.core import request_work
from server.memory.api.models_search import _MemorySearchHit
from server.memory.app.instruction_hide import count_stated, drop_stated
from server.memory.app.search import date_window, private, type_check
from server.memory.app.search.anchor_pool import _enforce_agent_scope
from server.memory.app.search.context import SearchContext
from server.memory.app.search.digest_descent import (
    _run_digest_descent,
    digest_descent_enabled,
)
from server.memory.app.search.evidence import keep_one_hint
from server.memory.app.search.pg_validation import count_dropped
from server.memory.app.search.promoted import cap_promoted, promote_successors
from server.memory.app.search.replaced import bring_replaced, place_replaced
from server.memory.app.search.review_filter import enforce_reviewed_only
from server.memory.app.search.scoring import rows_per_key
from server.memory.app.search.telemetry import _staged, record_page
from server.memory.app.search.tiers import _apply_min_body_chars
from server.memory.app.search.vector_legs import _plane_fields, _stamp_row_fields
from server.memory.app.search_tag_filter import enforce_hard_tag_filter as _enforce_hard_tag_filter
from server.memory.app.search_tag_filter import stamp_row_tags
from server.memory.app.served_duplicates import hide_pool_duplicates
from server.memory.app.served_superseded import annotate_pool_superseded
from server.memory.domain.search_types import RowKey, hit_row_key, names_row
from server.observability import degradations

log = logging.getLogger(__package__)


def _drop_excluded_keys(ctx: SearchContext) -> None:
    """Keys the caller already holds leave the pool after every
    leg has folded in and before the window is cut, so the window is still
    `top_k` long — filled from the next-best candidates."""
    excl = {k for k in (getattr(ctx.input, "exclude_keys", None) or []) if k}
    if not excl:
        return
    before = len(ctx.all_hits)
    ctx.all_hits = [h for h in ctx.all_hits if str(getattr(h, "memory_key", "") or "") not in excl]
    ctx.actual_work["excluded_keys_dropped"] = (
        int(ctx.actual_work.get("excluded_keys_dropped", 0)) + before - len(ctx.all_hits)
    )


def collapse_rows(hits: list[_MemorySearchHit], namespace: str) -> list[_MemorySearchHit]:
    """One hit per stored row, the higher-ranked at the earlier position: a sub-query or
    set-expansion leg folds its own set chunk onto a row the main pool holds by its head,
    and the two excerpts differ."""
    out: list[_MemorySearchHit] = []
    slot: dict[RowKey, int] = {}
    for h in hits:
        if not names_row(h):
            out.append(h)
            continue
        key = hit_row_key(h, namespace)
        if key not in slot:
            slot[key] = len(out)
            out.append(h)
        else:
            kept = out[slot[key]]
            winner, other = (h, kept) if h.rank_score > kept.rank_score else (kept, h)
            # one row has one set of tags: an empty one is filled from the row's other hit
            if not winner._row_tags and other._row_tags is not None:
                stamp_row_tags(winner, other._row_tags)
            out[slot[key]] = winner
    return out


async def _drop_excluded_and_duplicates(ctx: SearchContext) -> None:
    """The pool trims that run after every leg folded in and before the window is cut:
    the caller's `exclude_keys`, one hit per row (`collapse_rows`), the quality filter when
    asked, the `duplicate` rows and their canonicals, the memories an instruction file of
    the request's repository already carries (`drop_stated`, after the exchange, so a
    seated canonical is judged too), then the hard tag belt — after the exchange, because
    the canonical a duplicate is exchanged for entered the pool through no leg's WHERE and
    is the row the belt exists to judge — then the date check under `since` or `until`, the
    type check under `entity_type`, the agent-scope drop, the review check under
    `reviewed_only`, the code-removed note, and then, under the quality filter, the hint
    cap (`keep_one_hint`), so no earlier drop takes the hint it kept. On the whole fused
    pool, so a dropped row leaves no hole in top_k and a parked page's tail is as clean as
    the first page. When asked, the facts the found ones replaced join the pool first and
    take their places once their successors are named (`replaced`). Otherwise only the
    facts left after filtering can answer for a name. Any additional successors pass
    through the same filters."""
    brought = await bring_replaced(ctx)
    await _trim_pool(ctx, brought)
    quality = getattr(ctx.input, "quality_filter", False)
    if quality:
        ctx.all_hits = keep_one_hint(ctx.all_hits, ctx.actual_work)
    added = await promote_successors(ctx)
    if added:
        # Share the work counters, but do not read the original rows a second time.
        extra = replace(ctx, all_hits=added)
        await _trim_pool(extra, [], prior=ctx.all_hits)
        ctx.stale_dropped = extra.stale_dropped
        ctx.all_hits = collapse_rows(ctx.all_hits + extra.all_hits, ctx.input.namespace)
        if quality:
            ctx.all_hits = keep_one_hint(ctx.all_hits, ctx.actual_work)
        cap_promoted(ctx, added)


async def _trim_pool(
    ctx: SearchContext,
    brought: list[_MemorySearchHit],
    *,
    prior: Sequence[_MemorySearchHit] = (),
) -> None:
    _drop_excluded_keys(ctx)
    pooled = len(ctx.all_hits)
    ctx.all_hits = collapse_rows(ctx.all_hits, ctx.input.namespace)
    if collapsed := pooled - len(ctx.all_hits):
        ctx.actual_work["rows_collapsed"] = collapsed
    if getattr(ctx.input, "quality_filter", False):
        from server.memory.domain.fact_quality import drop_junk_and_restatements

        ctx.all_hits, dropped = drop_junk_and_restatements(
            ctx.all_hits, settled_only=ctx.input._serve_line is not None, prior=prior
        )
        if dropped:
            counts = ctx.actual_work.setdefault("quality_dropped", {})
            for reason, count in dropped.items():
                counts[reason] = counts.get(reason, 0) + count
    await hide_pool_duplicates(ctx)
    # Summaries, predecessors and duplicate replacements entered after ranking.
    ctx.all_hits = _apply_min_body_chars(ctx.all_hits, ctx.input)
    stated = await drop_stated(
        ctx.input.org, ctx.input.namespace, ctx.all_hits, op="memory.search", surface="search"
    )
    count_stated(ctx.actual_work, stated)
    await annotate_pool_superseded(ctx)  # name the successor when asked
    place_replaced(ctx, brought)
    ctx.all_hits = await _enforce_hard_tag_filter(
        ctx.all_hits, ctx.input, ctx.actual_work, list(ctx.namespaces)
    )
    if date_window.asked(ctx.input):
        # On the whole pool, so the window is cut from rows dated inside it.
        ctx.all_hits = await date_window.enforce_date_window(
            ctx.all_hits, ctx.input, ctx.actual_work
        )
    if type_check.asked(ctx.input):
        # On the whole pool, so the window is cut from rows naming an entity of the type.
        ctx.all_hits = await type_check.enforce_entity_type(ctx, ctx.all_hits)
    # No anchor row another agent wrote either.
    ctx.all_hits = _enforce_agent_scope(ctx.all_hits, ctx.input, ctx.actual_work)
    if getattr(ctx.input, "reviewed_only", False):
        # On the whole pool, so the window is cut from rows another person reviewed.
        ctx.all_hits = await enforce_reviewed_only(ctx.all_hits, ctx.input, ctx.actual_work)
    # Nor a memory about code that is gone, or stale under `retire_stale`: the window and
    # the verdict see what is served.
    from server.memory.app.code_link_reads import annotate_hits

    pooled = len(ctx.all_hits)
    withheld = await annotate_hits(ctx.input, ctx.all_hits)
    ctx.stale_dropped += count_dropped(withheld, ctx.input.namespace, ctx.stale_versions)
    if removed := pooled - len(ctx.all_hits) - len(withheld):
        ctx.actual_work["code_removed_dropped"] = (
            ctx.actual_work.get("code_removed_dropped", 0) + removed
        )


def _ledger_key_axis(ctx: Any, input: Any, settings_obj: Any) -> None:
    """The chunk rows the bounded lift moved, and which way the key axis went, in the reply's
    `retrieval_work`: the decisions the search's legs noted for the namespaces it searched
    (`request_work.note_key_axis`), `off` when any of them ranked without the axis and `on`
    when every one ranked with it, in every mode. Only a search no leg of which noted one
    names the request's `key_axis` or a fixed mode, and under auto nothing. The share that
    decided them is never named: it counts rows of the namespace its caller may not be
    served."""
    # How many chunk rows the assembler's bounded lift moved
    # (`chunk_parent_lift` in score_components); absent when none.
    _bounded = sum(1 for h in ctx.all_hits if "chunk_parent_lift" in (h.score_components or {}))
    if _bounded:
        ctx.actual_work["chunk_lift_bounded"] = int(_bounded)
    taken = request_work.key_axis_taken()
    searched = [taken[ns] for ns in ctx.namespaces if ns in taken]
    if searched:
        ctx.actual_work["key_axis"] = "on" if all(searched) else "off"
    elif (ka_req := getattr(input, "key_axis", None)) is not None:
        ctx.actual_work["key_axis"] = "on" if ka_req else "off"
    elif (ka_mode := settings_obj.memory_search_key_axis) != "auto":
        ctx.actual_work["key_axis"] = ka_mode


def _summary_hit_to_wire(ns: str, h: Any) -> _MemorySearchHit:
    """The wire hit for a session digest, entity summary or observation hit, which names
    the class its text is served with (`source_class`) and the memories it quotes
    (`derived_from`: the keys a digest compressed, the key of the row an observation
    repeats, none for an entity summary), and keeps whether that text repeats an
    `external` row nobody attested, which probation reads (`_stamp_row_fields`)."""
    return _stamp_row_fields(
        h,
        _MemorySearchHit(
            memory_key=h.memory_key,
            memory_type=getattr(h, "memory_type", "semantic") or "semantic",
            content_excerpt=h.content_excerpt,
            distance=float(getattr(h, "distance", 1.0)),
            similarity=1.0 - float(getattr(h, "distance", 1.0)),
            rank_score=float(getattr(h, "rank_score", 0.0) or 0.0),
            source_class=str(getattr(h, "source_class", "") or ""),
            temporal_anchor=getattr(h, "temporal_anchor", "") or "",
            temporal_confidence=float(getattr(h, "temporal_confidence", 0.0) or 0.0),
            valid_at=getattr(h, "valid_at", "") or "",
            **_plane_fields(h),
            status=str(getattr(h, "status", "") or ""),
            version=int(getattr(h, "version", 0) or 0),
            namespace=ns,
            derived_from=list(getattr(h, "derived_from", None) or []),
            score_components=dict(getattr(h, "score_components", {}) or {}),
        ),
    )


async def _assemble_final_hits(
    ctx: SearchContext,
    summary_task: asyncio.Task[Any],
    observation_task: asyncio.Task[Any] | None,
    entity_summary_task: asyncio.Task[Any] | None = None,
) -> None:
    """Additive context-block assembler: the fact pool keeps its baseline
    relevance order sliced to top_k, session summaries fold in as additive
    candidates (normalised into the pool's score band, never dropping a
    fact), and observations/derived/computed are PINNED on top. Only
    exact-duplicate excerpts collapse here."""
    from server.memory.domain.context_block import (
        DEFAULT_BLOCK_TOKEN_BUDGET,
        assemble_context_block,
    )

    input = ctx.input

    try:
        for ns, sh in await summary_task:
            ctx.all_hits.append(_summary_hit_to_wire(ns, sh))
    except Exception as e:  # noqa: BLE001 — the pool answers without the session summaries
        degradations.partial("memory.search", "session_summaries_dropped", e)
        log.warning("session-summary leg failed (non-fatal): %s", e)
    # Fold the PRE-BUILT entity summaries in as additive dense rows (source="entity_summary";
    # calibrated into the pool band by the assembler, never displacing a fact). Default OFF →
    # task is None → no-op.
    if entity_summary_task is not None:
        try:
            for ns, eh in await entity_summary_task:
                ctx.all_hits.append(_summary_hit_to_wire(ns, eh))
        except Exception as e:  # noqa: BLE001 — the pool answers without the entity summaries
            degradations.partial("memory.search", "entity_summaries_dropped", e)
            log.warning("entity-summary leg failed (non-fatal): %s", e)
    if observation_task is not None:
        try:
            for ns, oh in await observation_task:
                ctx.all_hits.append(_summary_hit_to_wire(ns, oh))
        except Exception as e:  # noqa: BLE001 — the pool answers without the observations
            degradations.partial("memory.search", "observations_dropped", e)
            log.warning("observation leg failed (non-fatal): %s", e)
    # Digest-anchored expansion: the sessions behind the top-m digests contribute their own
    # top-k facts as candidates. The assembly so far is charged to `assemble` first, so the
    # descent's statements name their own stage; the orchestrator's closing mark adds the rest
    # of the assembly to `assemble` again.
    ctx.clock.mark("assemble")
    await _staged(
        ctx,
        "digest_descent",
        _run_digest_descent(ctx),
        active=bool(digest_descent_enabled(input) and getattr(input, "recipe", "") != "fast"),
    )
    ctx.clock.mark("digest_descent")

    max_block_tokens = DEFAULT_BLOCK_TOKEN_BUDGET
    if getattr(input, "_context_pack_block_tokens", 0):
        # context.pack threads its per-section budget down so pack's existing
        # token_budget governs the curated block there.
        max_block_tokens = int(input._context_pack_block_tokens)

    from server.settings import settings as _asm_settings

    per_key_cap = rows_per_key(ctx.query_shape)
    # Per-speaker quota (retrieve per conversation participant), per request; 0 = off.
    per_speaker_quota = int(getattr(input, "per_speaker_quota", None) or 0)
    # Per-session cap, per request; aggregational shapes want every row and take no cap.
    per_session_cap = _diversify_session_cap(input, ctx.query_shape)
    # Digest cap, per request; 0 keeps every digest the band admits.
    summary_cap = int(getattr(input, "summary_cap", None) or 0)
    await _drop_excluded_and_duplicates(ctx)
    final_hits = assemble_context_block(
        ctx.all_hits,
        top_k=int(getattr(ctx.input, "top_k", 0) or 0),
        max_block_tokens=max_block_tokens,
        per_key_cap=per_key_cap,
        per_speaker_quota=per_speaker_quota,
        per_session_cap=per_session_cap,
        summary_cap=summary_cap,
        bound_component_lifts=ctx.input.search_mode != "rrf",  # bounded lifts; not under rrf
        summary_chars=_summary_chars(input, int(_asm_settings.memory_search_excerpt_chars)),
        settled_only=input._serve_line is not None,
    )
    if "successors_promoted" in ctx.actual_work:
        ctx.actual_work["successors_promoted"] = sum(
            1 for h in final_hits if h.matched_via_superseded
        )
    # Fact rows first: verbatim chunks hold at most the request's share of the block; surplus
    # chunks give their slots to the best stored fact rows the window did not reach. 0 = off.
    chunk_cap_share = float(getattr(input, "chunk_cap_share", None) or 0.0)
    if chunk_cap_share > 0:
        from server.memory.domain.context_block import cap_chunk_share as _cap_chunks

        final_hits, _replaced = _cap_chunks(
            final_hits, ctx.all_hits, top_k=int(input.top_k), max_share=chunk_cap_share
        )
        ctx.actual_work["chunk_cap_replaced"] = int(_replaced)
    # Provenance backfill: a chunk or summary hit's key encodes the session it came from; put
    # it on the wire so a caller or a bench can score source recall on every hit, not only
    # facts.
    from server.memory.domain.context_block import session_of_hit as _session_of

    # A rejected name can bring any of the ranked tail onto the page.
    for h in ctx.all_hits:
        if not getattr(h, "session_id", ""):
            _sid = _session_of(h)
            if _sid:
                try:
                    h.session_id = _sid
                except Exception:  # noqa: BLE001 — frozen or foreign hit types stay as they are
                    pass
    if per_session_cap > 0:
        ctx.actual_work["diversify_session_cap"] = int(per_session_cap)
    # The key axis and the chunk lift in `retrieval_work`.
    try:
        _ledger_key_axis(ctx, input, _asm_settings)
    except Exception:  # noqa: BLE001 — diagnostics only
        pass
    ctx.actual_work["summary_cap"] = summary_cap
    ctx.final_hits = final_hits
    # What the block did not show. Distinct pool keys are the "of 124"; the ranked remainder
    # is what a `next_page` handle serves.
    from server.memory.app.search_pages import split_tail as _split_tail

    ctx.candidates_total, ctx.page_tail = _split_tail(ctx.all_hits, final_hits)
    ctx.candidate_notes = private.notes_among(ctx.all_hits, input.namespace)
    record_page(ctx)


def _summary_chars(input: Any, limit: int) -> int:
    """Charge the excerpt length for short summaries, or 0 for the stored length.

    A context pack also serves short summaries, even when it defers the cut until
    it has selected a query snippet from the full text.
    """
    bodies = getattr(input, "bodies", "full") or "full"
    pack = getattr(input, "_context_pack_block_tokens", 0) > 0
    short = pack or getattr(input, "short_summaries", False)
    return limit if short and bodies in ("full", "excerpt") else 0


def _diversify_session_cap(input: Any, query_shape: str) -> int:
    """Per-session cap for the block, 0 = off. On only when the request's
    `diversify` is "session"; the cap is the request's, else max(2, top_k // 3).
    Aggregational and temporal-difference shapes take no cap: they want every
    row."""
    mode = str(getattr(input, "diversify", "") or "")
    if mode != "session" or query_shape in ("aggregational", "temporal_diff"):
        return 0
    cap = getattr(input, "diversify_session_cap", None) or 0
    if int(cap) <= 0:
        cap = max(2, int(getattr(input, "top_k", 10) or 10) // 3)
    return int(cap)

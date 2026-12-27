"""loom_search's memory leg under a code scope: the home search, plus the
decision memories recorded in the scoped repository's trunk code namespace.

The repository namespace arrives already gated (`repo_namespace_in_scope`,
server/code/app/repo_scope.py); `handle_memory_search` does not authorize.
The decision search is one extra in-process pass, LLM-free and marked as
merged into the home search, and its hits join the home hits by similarity.
`search_sections` renders the reader block from the final section.
"""

from __future__ import annotations

import asyncio
import logging
import math
from typing import Any, Literal

from server.core.errors import ValidationError, VectorInputTooLargeError
from server.core.shielded import to_its_end
from server.memory.api.models_search import (
    MemorySearchInput,
    MemorySearchOutput,
    TypeCheck,
    _MemorySearchHit,
)
from server.memory.app.search import type_check
from server.memory.app.search.scoring import key_item, one_per_key, per_key_fetch
from server.memory.domain import code_change
from server.memory.domain.cut_mark import SEARCH_QUERY_LARGER_BUDGET_NEXT
from server.observability import degradations
from server.settings import settings

log = logging.getLogger("loom.loom_search")

# The refusals of an `entity_type` the repository's vocabulary names no accepted type by.
_TYPE_UNKNOWN = ("entity_type_unknown", "entity_type_pending")


async def search_repo_decisions(
    mem_input: MemorySearchInput, repo_namespace: str, checked: TypeCheck | None = None
) -> tuple[MemorySearchOutput, MemorySearchInput] | Literal["dropped"] | None:
    """The decision memories in `repo_namespace` that match `mem_input`'s
    query, with the input the search settled on; None when there is nothing to
    add, the search abstains or the repository's vocabulary names no accepted type by
    `entity_type`, `dropped` on ordinary backend failures. Typed input
    refusals propagate. The token read scope is pinned as for the base search.
    Under `entity_type`, `checked` gains how the pass applied it, whatever it answers:
    the repository in `skipped` when its vocabulary names no accepted type by it, else
    the pass's own `type_check`."""
    from server.memory.app.search import handle_memory_search

    # The base search already reads its own namespace.
    if repo_namespace == mem_input.namespace or not mem_input.query.strip():
        return None
    # Off where the base search is sent `auto_touch: false` (the assistant toolset);
    # elsewhere the repository namespace's own retrieval defaults decide.
    usage: dict[str, Any] = {} if mem_input.auto_touch else {"auto_touch": False}
    decision_input = MemorySearchInput(
        org=mem_input.org,
        namespace=repo_namespace,
        namespace_scope="this",
        agent="*",
        memory_type="decision",
        # The fact legs only: session digests do not filter on memory_type.
        legs=["memory"],
        query=mem_input.query,
        # One row per item (`key_item`): ask for enough rows that `top_k` items survive the
        # trim.
        top_k=per_key_fetch(mem_input.top_k),
        # Kept whole here: the merge elides them as the home search elides its own.
        explain=True,
        tags=mem_input.tags,
        tags_every=mem_input.tags_every,
        exclude_tags=mem_input.exclude_tags,
        # The scoped repository's decisions pass the same tag filter, review check, date
        # window, type check and excluded keys as the home rows, and replaced ones are
        # served alike.
        reviewed_only=mem_input.reviewed_only,
        entity_type=mem_input.entity_type,
        include_superseded=mem_input.include_superseded,
        since=mem_input.since,
        until=mem_input.until,
        exclude_keys=list(mem_input.exclude_keys),
        **usage,
        # Pinned to the stored clip, so a `unit` request spends no body budget on this
        # leg; an excerpt would serve a decision as stored too. bodies="none" still serves
        # keys only.
        bodies="none" if mem_input.bodies == "none" else "full",
        # Only rows that clear the floor: padding the section is the home search's job.
        floor_mode="drop",
        # The junk classifier targets captured session rows; a decision is authored,
        # and two decisions under different keys are two decisions however alike.
        quality_filter=False,
        # Hits are placed by similarity: one embedding, no model call. Pinned
        # here so the namespace's retrieval defaults and rerank config cannot
        # turn them back on.
        retrieval_budget="fast",
        search_mode="semantic",
        hyde=False,
        rerank="none",
    )
    # The parent serves these hits: this pass writes no trace, exposure,
    # recall credit or page of its own (`credit_merged_hits` runs after the merge).
    decision_input._merged_into_parent = True
    # Its decisions join the parent's hits, and serve their quotes and people where the
    # parent's do.
    decision_input._serve_quotes = mem_input._serve_quotes
    decision_input._hit_people = mem_input._hit_people
    # What they replaced is served as the parent's facts serve it, in as many places.
    decision_input._follow_replaced = mem_input._follow_replaced
    decision_input._kept_hits = mem_input.top_k
    # Marked for the same reasons as the parent's, which moves them after the merge.
    decision_input._ranks_settled = mem_input._ranks_settled
    try:
        out = await asyncio.wait_for(
            handle_memory_search(decision_input), timeout=settings.memory_repo_decisions_timeout_s
        )
    except VectorInputTooLargeError:
        raise
    except Exception as e:  # noqa: BLE001 — an additive leg never fails the caller
        if isinstance(e, ValidationError) and e.extra.get("reason") in _TYPE_UNKNOWN:
            if checked is not None:
                checked.skipped.append(repo_namespace)
            return None  # a type the repository does not hold finds nothing there
        degradations.partial("loom_search", "repo_decisions_dropped", e)
        log.info(
            "repo decisions search on %s/%s did not answer: %s", mem_input.org, repo_namespace, e
        )
        return "dropped"
    if checked is not None and out.type_check is not None:
        type_check.add(checked, out.type_check)
    # Only decision rows: no computed row, digest or entity summary from this pass.
    decisions = [h for h in out.results if h.memory_type == "decision" and h.source == "fact"]
    # The floor served a replaced decision under it last: back behind the one that replaced
    # it, or the cut takes it first.
    decisions.sort(key=lambda h: h.rank_score, reverse=True)
    decisions = one_per_key(decisions, repo_namespace, mem_input.top_k)
    settled = out._settled_input
    if out.abstain or not decisions or settled is None:
        if out._looked.failed:  # its vector leg failed open: not an answer of no decision
            degradations.partial("loom_search", "repo_decisions_dropped", "vector_leg_empty")
            return "dropped"
        return None
    for h in decisions:
        if not h.namespace:
            h.namespace = repo_namespace
        # Another namespace's row, as the fan-out marks one.
        h.score_components["foreign"] = 1.0
    out.results = decisions
    return out, settled


def merge_memory_hits(
    base: list[_MemorySearchHit], extra: list[_MemorySearchHit], home_ns: str
) -> tuple[list[_MemorySearchHit], list[_MemorySearchHit]]:
    """One memory list and the `extra` hits added to it. `base` keeps its own order
    (rank order, not always falling similarity); each `extra` hit goes after the
    last base hit whose similarity is at least its own (the rank scores of two
    searches do not compare). A base row its search ranked down for stale code
    (moved, or left in place with nothing to pass) holds no slot: an `extra` hit
    lands after it only when a row below it that its search did not rank down is at
    least as similar, and its `code_changed_places` counts only its own search's
    rows. An `extra` hit whose `key_item` the base or an earlier extra hit holds is left
    out: a replaced decision and the current one of its key are two items. Nothing is
    cut: the extra hits are bounded by the caller's `top_k` (`search_repo_decisions`
    keeps one per item), and a base hit pushed out would be served on no page."""
    seen = {key_item(h, home_ns) for h in base}
    slot_sims = [_slot_similarity(b) for b in base]
    # slots[i]: the extra hits that go after the first i base hits
    slots: list[list[_MemorySearchHit]] = [[] for _ in range(len(base) + 1)]
    added: list[_MemorySearchHit] = []
    for h in sorted(extra, key=lambda x: x.similarity, reverse=True):
        key = key_item(h, home_ns)
        if key in seen:
            continue
        seen.add(key)
        after = max((i + 1 for i, s in enumerate(slot_sims) if s >= h.similarity), default=0)
        slots[after].append(h)
        added.append(h)
    out = list(slots[0])
    for i, b in enumerate(base):
        out.append(b)
        out.extend(slots[i + 1])
    return out, added


def _slot_similarity(b: _MemorySearchHit) -> float:
    """The similarity a base row holds its slot at: a governed definition stays above every
    extra hit, and a row moved for stale code holds none."""
    if b.governed:
        return math.inf
    if code_change.moved_for_stale_code(b):
        return -math.inf
    return b.similarity


async def memory_with_repo_decisions(
    mem_input: MemorySearchInput, *, repo_namespace: str
) -> MemorySearchOutput:
    """`loom_search`'s memory leg: the memory search, and — when the code
    scope names a repository the caller may read (`repo_namespace`) — its
    decisions, merged into the one section. Base failures and typed input
    refusals from either read propagate. A shared row the body budget cut names
    search.query with a larger budget (`_larger_budget_next`): the leg is what
    every page of loom_search runs. Under `entity_type` the section's `type_check` holds
    the repository pass's too, whether or not a decision joins."""
    from server.memory.app.search import handle_memory_search
    from server.memory.app.search.guidance import flag_replaced
    from server.memory.app.search.request import apply_explain_default
    from server.memory.app.search.telemetry import credit_merged_hits

    mem_input._larger_budget_next = SEARCH_QUERY_LARGER_BUDGET_NEXT
    if not repo_namespace:
        return await handle_memory_search(mem_input)
    checked = TypeCheck() if type_check.asked(mem_input) else None
    extra = asyncio.create_task(search_repo_decisions(mem_input, repo_namespace, checked))

    async def stopped() -> None:
        await asyncio.gather(extra, return_exceptions=True)

    try:
        base = await handle_memory_search(mem_input)
    except BaseException:
        extra.cancel()
        try:
            await to_its_end(stopped(), name="memory.search.repo.cleanup")
        except asyncio.CancelledError:
            pass  # Preserve the base read's first failure after its sibling stops.
        raise
    found = await extra
    if checked is not None and base.type_check is not None:
        type_check.add(base.type_check, checked)
    if not isinstance(found, tuple):
        base._looked.repo_dropped = found == "dropped"
        return base
    decisions, settled = found
    hits, added = merge_memory_hits(base.results, decisions.results, mem_input.namespace)
    if not added:
        return base
    home = base._settled_input or mem_input
    # the decisions whose code or upstream changed, or that are set aside, undecided or of
    # elsewhere (marked by their own pass), move down among the merged rows, as the base's
    # did; the two searches' scores do not compare, so each keeps its own
    places = settings.memory_search_code_changed_places
    hits = code_change.rank_down(hits, places, rescore=False)
    # The base search marked its own rows; the decisions pass leaves its rows to this merge.
    await flag_replaced(home, added)
    # Credited and elided as the base search credits and elides its own: for the hits
    # it hands on, before the section's floors and answer-first rules, in its window
    # (the settled top_k, not the decision pass's over-fetch).
    await credit_merged_hits(settled.model_copy(update={"top_k": home.top_k}), added)
    apply_explain_default(added, home)
    update: dict[str, Any] = {
        "results": hits,
        "code_note": code_change.compared(h.code_state for h in hits),
        "candidates_total": base.candidates_total + len(added),
        "namespaces_searched": list(dict.fromkeys([*base.namespaces_searched, repo_namespace])),
    }
    if base.abstain:
        # The decisions answer where the home search could not: the section
        # carries the decision search's own calibration.
        update.update(
            abstain=False,
            abstain_reason="",
            abstain_code="",
            retrieval_confidence=decisions.retrieval_confidence,
            retrieval_risk=decisions.retrieval_risk,
            route_agreement=decisions.route_agreement,
            calibration_explanation=decisions.calibration_explanation,
        )
    return base.model_copy(update=update)

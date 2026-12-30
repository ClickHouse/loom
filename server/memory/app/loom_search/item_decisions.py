"""loom_search's memory leg: the home namespace's per-item decisions, those mined from its
per-item sources into its mirror, folded into the memory section for a caller the list of
the item each governs from admits (`decision_mirror.Admission`), before the section is
served.

The pass runs beside the home search, and only for a request that may be served a mirrored
copy at all (`source_access.serves_copies`). It runs the repository decision search's
in-process pass over the mirror (`search_repo_decisions`), which writes no trace, exposure
or credit of its own, and takes its decisions whatever that search's own verdict, which
weighs decisions the caller may not read. It admits them before the section's `top_k`,
widening the mirror's ranking while too few are admitted (`decision_mirror.first_admitted`),
and serves each under the home namespace's name with `access: per_item`. Each is credited
no recall and recorded in no exposure row, whose counts the namespace's admins read, and is
noted as read from the item it governs from, so what its reader writes from it reaches only
the people that item's list admits.
The mirror is never named: a hit cites its governing item under the address the namespace
serves the copy at, keeps its outcome quote, and its check flags with it, only when said in
that item, then read through the namespace's per-item check, and names no `memory.get`
call, which reads no mirror. Its hits join the home hits by similarity, as the
repository's do, and answer a section whose home search abstained on a calibration of
their own, never of the mirror's ranking, which holds decisions the caller may not read. A
page continues the home search alone, so it serves none.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Sequence
from typing import Any

from server.core.background import read_beside
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput, _MemorySearchHit
from server.memory.app import decision_mirror
from server.memory.app.loom_search.repo_decisions import merge_memory_hits, search_repo_decisions
from server.memory.app.search.evidence import decorate_hits
from server.memory.domain.retrieval_calibration import calibrate_retrieval
from server.observability import degradations


async def with_item_decisions(
    mem_input: MemorySearchInput, base: Awaitable[MemorySearchOutput]
) -> MemorySearchOutput:
    """`base`, the memory section of `mem_input`'s home namespace, with the per-item
    decisions of that namespace the caller is admitted to merged in by similarity, read
    beside it (`admitted_hits`), and answering it when it abstained (`_answered_by`); the
    section itself when none joins. Those merged are recorded in no exposure row and
    credited no recall. A failure of `base` stops the per-item pass and propagates."""
    from server.memory.app.search.request import apply_explain_default

    found, admitted = await read_beside(
        base, admitted_hits(mem_input), name="memory.search.item_decisions.cleanup"
    )
    merged, added = merge_memory_hits(found.results, admitted, mem_input.namespace)
    if not added:
        return found
    apply_explain_default(added, found._settled_input or mem_input)
    update: dict[str, Any] = {
        "results": merged,
        "candidates_total": found.candidates_total + len(added),
    }
    if found.abstain:
        update |= _answered_by(added)
    return found.model_copy(update=update)


def _answered_by(hits: Sequence[_MemorySearchHit]) -> dict[str, Any]:
    """What lets the admitted `hits` answer a section whose home search abstained: no
    abstention and their calibration alone, never the mirror's ranking's, which holds
    decisions the caller may not read; nothing when they abstain too."""
    sims = sorted((h.similarity for h in hits), reverse=True)
    second = sims[1] if len(sims) > 1 else 0.0
    c = calibrate_retrieval(
        top_similarity=sims[0], second_similarity=second, result_count=len(sims)
    )
    if c.risk == "abstain":
        return {}
    return {
        "abstain": False,
        "abstain_reason": "",
        "abstain_code": "",
        "retrieval_confidence": c.confidence,
        "retrieval_risk": c.risk,
        "route_agreement": c.route_agreement,
        "calibration_explanation": c.explanation,
    }


async def admitted_hits(mem_input: MemorySearchInput) -> list[_MemorySearchHit]:
    """The per-item decisions of `mem_input`'s home namespace the caller is admitted to, at
    most its `top_k`, best first, each served as a reader of the namespace reads it
    (`_as_collection`). None, with no read, for an empty query or a request served no
    mirrored copy, and with at most one read for a namespace with no live mirror they are
    read from; none when any read of the pass fails (noted `item_decisions_dropped`)."""
    if not mem_input.query.strip():
        return []
    try:
        return await _admitted(mem_input)
    except Exception as e:  # noqa: BLE001 — an additive leg never fails the caller: none is served
        degradations.partial("loom_search", decision_mirror.DROPPED, e)
        return []


async def _admitted(mem_input: MemorySearchInput) -> list[_MemorySearchHit]:
    """`admitted_hits` for a non-empty query: none, with no read, for a request served no
    mirrored copy, and with at most one read for a namespace with no live mirror, whose
    lookup is kept for seconds (`decision_mirror.item_admission`); else the home
    namespace's live mirror read, then its decisions ranked and admitted, each noted as
    read from the item it governs from (`decision_mirror.Admission.note_served`), as a
    search notes each copy it ranks for its page."""
    collection = mem_input.namespace
    admission = await decision_mirror.item_admission(mem_input.org, collection)
    if admission is None:
        return []
    mirror = admission.mirror
    settled: MemorySearchInput | None = None

    async def rank(pool: int) -> list[_MemorySearchHit]:
        nonlocal settled
        wide = mem_input.model_copy(update={"top_k": pool})
        found = await search_repo_decisions(
            wide, mirror, dropped=decision_mirror.DROPPED, abstains=False
        )
        if not isinstance(found, tuple):
            return []
        ranked, settled = found
        # The empty pass already reports a failed vector search. Report the same
        # failure when a supplemental lookup found a hit, before checking access.
        if ranked._looked.failed:
            degradations.partial("loom_search", decision_mirror.DROPPED, "vector_leg_empty")
        return ranked.results

    hits = await decision_mirror.first_admitted(admission, rank, mem_input.top_k)
    for h in hits:
        _as_collection(h, collection, mirror, admission.item(h.memory_key))
    if hits and settled is not None:
        decorate_hits(hits, input=settled)  # its explanation, under the namespace's name
    admission.note_served(h.memory_key for h in hits)
    return hits


def _as_collection(h: _MemorySearchHit, collection: str, mirror: str, item: str) -> None:
    """`h`, a decision of `mirror` governed by `item`, as a reader of `collection` is
    served it: named by the collection with `access: per_item`, its own score; citing a
    section of `item` under the address the collection serves its copy at, and nothing
    else (`served_citation`); its outcome quote and check flags only when the quote is
    known to be said in `item`, read then in the collection, through its per-item check;
    no `memory.get` call, which reads no mirror; and its explanation left for the caller
    to write again."""
    h.namespace, h.access = collection, decision_mirror.PER_ITEM
    h.score_components.pop("foreign", None)  # its collection's own decision
    h.source_resource_id = decision_mirror.served_citation(
        h.source_resource_id, mirror, collection, item
    )
    h.next, h.explanation = "", ""
    quoted = h._quote
    if quoted is not None and decision_mirror.said_in_item(quoted.quote_source, mirror, item):
        served = (collection, decision_mirror.served_address(item))
        h._quote = dataclasses.replace(quoted, quote_source=served)
        return
    # Said in another item, or where no quote was read: its quote goes, and so do the
    # check flags, which carry that statement's words and its recording's times.
    h._quote = None
    decision_mirror.withhold_words(h)


__all__ = ["admitted_hits", "with_item_decisions"]

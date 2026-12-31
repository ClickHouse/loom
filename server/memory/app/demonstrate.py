"""memory.demonstrate handler."""

from __future__ import annotations

from typing import Any

from server.core import request_work
from server.memory.api.models_demonstrate import (
    DemonstrationRow,
    MemoryDemonstrateInput,
    MemoryDemonstrateOutput,
)
from server.memory.api.models_search import MemorySearchInput
from server.memory.domain.provenance import copied_of, hits_copied_class


async def handle_memory_demonstrate(input: MemoryDemonstrateInput) -> MemoryDemonstrateOutput:
    """Nearest memories tagged as examples → labels from their tags → a
    similarity-weighted vote and a few-shot block. One search (semantic, tag-filtered,
    twice `k` examples so unlabelled ones do not starve the vote, one hit per example)
    under `include_tags`, so each hit carries its own row's tags, read in the namespace
    it came from (`all_mine` spans several). A `page` serves the examples a reply budget
    cut from an earlier answer, with no search (`_demonstrations_page`)."""
    from server.memory.app.search import handle_memory_search
    from server.memory.app.search.scoring import one_per_key, per_key_fetch
    from server.memory.domain import demonstrations as svc

    if input.page:
        return await _demonstrations_page(input)
    want = min(200, input.k * 2)
    search = await handle_memory_search(_example_search(input, per_key_fetch(want)))
    # one vote per example, however many sessions it was written in
    hits = one_per_key(list(search.results or []), input.namespace, want)
    for h in hits:
        request_work.note_served(str(getattr(h, "namespace", "") or input.namespace))
    if not hits:
        return MemoryDemonstrateOutput(
            query=input.query,
            demonstrations=[],
            abstain=True,
            abstain_reason="no_examples",
            examined=0,
            labelled=0,
        )
    demos, used = _labelled(input, hits, input.k)
    v = svc.vote(demos)
    abstain = not demos or v.margin < input.min_margin
    reason = "no_labelled_examples" if not demos else ("low_margin" if abstain else "")
    out = MemoryDemonstrateOutput(
        query=input.query,
        demonstrations=_rows(demos),
        votes=v.votes,
        predicted_label=v.predicted,
        margin=v.margin,
        abstain=abstain,
        abstain_reason=reason,
        few_shot_block=svc.few_shot_block(demos, max_chars=input.max_block_chars),
        examined=len(hits),
        labelled=len(demos),
        source_class=_copied(demos),
    )
    out._hits = used
    return out


def _example_search(input: MemoryDemonstrateInput, top_k: int) -> MemorySearchInput:
    """The search for the examples nearest the query: semantic, of the example tag, with
    each hit's tags and its whole text (the over-fetch must not drop the examples to
    excerpts)."""
    return MemorySearchInput(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        query=input.query,
        top_k=top_k,
        bodies="full",
        tags=[input.example_tag],
        search_mode="semantic",
        namespace_scope=input.namespace_scope,
        auto_touch=False,
        include_tags=True,
    )


def _labelled(
    input: MemoryDemonstrateInput, hits: list[Any], limit: int
) -> tuple[list[Any], list[Any]]:
    """The first `limit` of `hits` that carry a label, as demonstrations, and their hits."""
    from server.memory.domain import demonstrations as svc

    demos: list[svc.Demonstration] = []
    used: list[Any] = []
    for h in hits:
        label = svc.label_of(list(getattr(h, "tags", None) or []), input.label_prefix)
        if not label:
            continue
        demos.append(
            svc.Demonstration(
                memory_key=str(h.memory_key),
                text=str(getattr(h, "content_excerpt", "") or ""),
                label=label,
                similarity=float(getattr(h, "similarity", 0.0) or 0.0),
                # a chunk or digest hit's '' is Loom's own text, a row's names no class
                source_class=hits_copied_class([h]),
            )
        )
        used.append(h)
        if len(demos) >= limit:
            break
    return demos, used


def _rows(demos: list[Any]) -> list[DemonstrationRow]:
    return [
        DemonstrationRow(
            memory_key=d.memory_key,
            text=d.text,
            label=d.label,
            similarity=d.similarity,
            source_class=d.source_class,
        )
        for d in demos
    ]


def _copied(demos: list[Any]) -> str:
    """The answer's class: the strictest class of a copied example (`copied_of`), since the
    vote and the predicted label are drawn from every example; '' when none is. An
    example's '' is Loom's own text, so only the copied classes are passed."""
    return copied_of(*(d.source_class for d in demos if d.source_class))


async def _demonstrations_page(input: MemoryDemonstrateInput) -> MemoryDemonstrateOutput:
    """The examples of the page `input.page` names, which a reply budget's cut parked:
    each parked hit the caller reads now (`search_pages.read_op_page`) that still carries
    a label, in parked order, with no search, and their few-shot block. The vote is the
    first answer's, so a page names none. An unknown or expired page answers no
    examples, abstaining with `page_expired`."""
    from server.memory.app import search_pages
    from server.memory.domain import demonstrations as svc

    page = await search_pages.read_op_page(
        "memory.demonstrate",
        input.org,
        input.namespace,
        input.page,
        _example_search(input, input.k),
    )
    if page is None:
        return MemoryDemonstrateOutput(
            query=input.query,
            demonstrations=[],
            abstain=True,
            abstain_reason=search_pages.PAGE_EXPIRED,
        )
    demos, used = _labelled(input, page.hits, len(page.hits))
    out = MemoryDemonstrateOutput(
        query=input.query,
        demonstrations=_rows(demos),
        few_shot_block=svc.few_shot_block(demos, max_chars=input.max_block_chars),
        examined=len(page.hits),
        labelled=len(demos),
        source_class=_copied(demos),
    )
    out._hits = used
    out._page_notes = page.notes
    return out

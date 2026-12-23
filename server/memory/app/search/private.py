"""The caller's own private notes about the namespace a search addresses: up to three, in
`private_results`, apart from the team's.

`launch_reach` asks whether the caller has any, beside the pass's other scope reads, for a
search whose op serves them (`_private_notes`). `launch` reads their namespace beside the
team's legs, as `taken_up` reads the namespaces the caller took up, and `finish` joins the
read once the team's answer, its page and its trace, knowledge-gap and exposure records are
written: none of those counts or names a private note. A failed or slow read answers none
and says so in `degraded`, which only its caller reads."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable

from server.core import cut_deadline
from server.core.background import create_deferred_task
from server.core.ch import NoRoom, pool_has_room
from server.memory.api.models_search import (
    MemorySearchInput,
    MemorySearchOutput,
    _MemorySearchHit,
)
from server.memory.app import private_notes
from server.memory.app.search import taken_up
from server.memory.app.search.context import SearchContext
from server.memory.app.search.scope import _retain_task_result
from server.memory.app.serve_line import current_serve_line, mark_hits
from server.memory.domain.fact_scope import private_to
from server.observability import degradations

log = logging.getLogger(__package__)

_Reach = private_notes.PrivateReach | None


def launch_reach(input: MemorySearchInput) -> asyncio.Task[_Reach] | None:
    """Start the read of where the caller's private notes about the settled `input`'s
    namespace are. None for a search that answers none."""
    if not input._private_notes or not taken_up.answers_beside(input):
        return None
    task = create_deferred_task(private_notes.held(input.org, input.namespace))
    task.add_done_callback(_retain_task_result)
    return task


def launch(
    ctx: SearchContext, reach: asyncio.Task[_Reach] | None
) -> asyncio.Task[taken_up.NamespaceHits] | None:
    """Start the read of the notes `reach` finds, beside the team's legs; `ctx.private`
    keeps it for `finish`."""
    if reach is None:
        return None
    task = ctx.private = create_deferred_task(_read(ctx, reach))
    task.add_done_callback(_retain_task_result)
    return task


async def _read(ctx: SearchContext, reach: asyncio.Task[_Reach]) -> taken_up.NamespaceHits:
    # What this read notes stays out of the team's pool, whose notes its pages keep.
    with degradations.scoped():
        to = await reach
        if to is None:
            return taken_up.NamespaceHits()
        if not pool_has_room(taken_up.NAMESPACE_READ_SLOTS):
            raise NoRoom("no free ClickHouse pool slots")
        # A note is the person's own, whichever of their agents saved it.
        nested = taken_up.nested_context(ctx, private_tag=private_notes.tag(to.team), agent="*")
        return await taken_up.namespace_hits(nested, to.home)


def counted(hits: Iterable[_MemorySearchHit], namespace: str) -> tuple[str, ...]:
    """The namespace of each private note among the ranked `hits` of a search addressed to
    `namespace` that is in another one (`MemorySearchOutput._counted_notes`). No head was read
    for a hit past the page: the tags its leg read say whether it is a note."""
    return tuple(
        h.namespace
        for h in hits
        if h.namespace not in ("", namespace) and (h.private or private_to(h._row_tags or ()))
    )


async def finish(ctx: SearchContext, output: MemorySearchOutput) -> None:
    """Join the read `launch` started and set `private_results`, less what `output` already
    lists, and the read's own verdict, waiting `taken_up.BUDGET_S` at most, and half of what
    is left before the caller cuts the search: past that cut it serves no hit at all."""
    if ctx.private is None:
        return
    try:
        async with asyncio.timeout(max(0.0, min(taken_up.BUDGET_S, cut_deadline.left_s() / 2))):
            found = await ctx.private
            hits = await _served(ctx.input, found.hits, output) if found.hits else []
    except Exception as e:  # noqa: BLE001 — a person's notes never fail a search of the team
        log.warning("memory.search: the caller's private notes were not read: %s", type(e).__name__)
        degradations.partial("memory.search", "private_notes_unread", e)
        return
    output.private_results = hits
    output._private_verdict = (not hits, found.confidence)


async def _served(
    input: MemorySearchInput, hits: list[_MemorySearchHit], output: MemorySearchOutput
) -> list[_MemorySearchHit]:
    rows = await taken_up.current_rows(input, hits)
    kept = taken_up.answered(hits, output.results, rows, input._serve_line, input._repo_tags)
    mark_hits(input.org, kept, await current_serve_line(input.org, input.namespace))
    return kept

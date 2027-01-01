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
from collections.abc import Iterable, Sequence
from dataclasses import replace
from itertools import islice

from server.core import cut_deadline
from server.core.background import create_deferred_task
from server.core.ch import NoRoom, pool_has_room
from server.memory.api.models_search import (
    MemorySearchInput,
    MemorySearchOutput,
    _MemorySearchHit,
)
from server.memory.app import private_notes
from server.memory.app.search import taken_up, type_check
from server.memory.app.search.context import SearchContext
from server.memory.app.search.guidance import flag_replaced
from server.memory.app.search.scope import _retain_task_result
from server.memory.app.serve_line import current_serve_line, mark_hits
from server.memory.domain.fact_scope import private_to
from server.memory.domain.search_types import RowKey, hit_row_key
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
        # The section reports its own legs: the answer's coverage describes the team's read.
        nested = replace(nested, reports_vector_legs=False)
        nested, checked = await type_check.widen(nested, [to.home])
        if checked.skipped:
            return taken_up.NamespaceHits(untyped=to.home)
        found = await taken_up.namespace_hits(nested, to.home)
        ranked_only = to.home if checked.ranked_only else ""
        return replace(found, ranked_only=ranked_only, types=nested.type_scope)


def notes_among(hits: Iterable[_MemorySearchHit], namespace: str) -> set[RowKey]:
    """The rows of the private notes among the ranked `hits` of a search addressed to
    `namespace` that are in another one. A hit is marked (`private`) once its head is read:
    until then the tags its leg read say whether it is a note."""
    return {
        hit_row_key(h)
        for h in hits
        if h.namespace not in ("", namespace) and (h.private or private_to(h._row_tags or ()))
    }


def counted(ctx: SearchContext, page: Sequence[_MemorySearchHit]) -> tuple[str, ...]:
    """The namespace of each private note `candidates_total` counts, which is the pool's
    count or the length of a longer `page` (`MemorySearchOutput._counted_notes`): the pool's
    notes, and as many of those only the retry found as the page has rows past that count."""
    later = notes_among(page, ctx.input.namespace) - ctx.candidate_notes
    past = max(0, len(page) - ctx.candidates_total)
    return tuple(key.namespace for key in (*ctx.candidate_notes, *islice(later, past)))


async def finish(ctx: SearchContext, output: MemorySearchOutput) -> None:
    """Join the read `launch` started and set `private_results`, less what `output` already
    lists, and the read's own verdict, waiting `taken_up.BUDGET_S` at most, and half of what
    is left before the caller cuts the search: past that cut it serves no hit at all. The
    notes' marks keep to that cut too (`names_replaced.marks`). A home the search's
    `entity_type` names no accepted type in, or checked on its ranked hits alone, is noted
    for `name_home`."""
    if ctx.private is None:
        return
    try:
        async with asyncio.timeout(max(0.0, min(taken_up.BUDGET_S, cut_deadline.left_s() / 2))):
            found = await ctx.private
            hits = await _served(ctx.input, found, output) if found.hits else []
    except Exception as e:  # noqa: BLE001 — a person's notes never fail a search of the team
        log.warning("memory.search: the caller's private notes were not read: %s", type(e).__name__)
        degradations.partial("memory.search", "private_notes_unread", e)
        output._looked.notes = "failed"
        return
    output._looked.notes = "untyped" if found.untyped else "read"
    output._looked.home = found.untyped or found.ranked_only
    await flag_replaced(ctx.input, hits)
    output.private_results = hits
    output._private_verdict = (not hits, found.confidence)


def name_home(output: MemorySearchOutput) -> None:
    """Name in `type_check` the caller's home whose notes `finish` found the search's
    `entity_type` left unread (`skipped`) or checked on their ranked hits alone
    (`ranked_only`), to the caller alone: the team's ledger row leaves it out
    (`_without_notes`). Run once the reads beside the search are joined: a home a read the
    team's row counts named too (the `all_mine` fan-out, a taken-up namespace) is named
    once, and the team's row keeps it."""
    checked, home = output.type_check, output._looked.home
    if not home or checked is None:
        return
    named = checked.skipped if output._looked.notes == "untyped" else checked.ranked_only
    if home in named:
        output._looked.home = ""
    else:
        named.append(home)


async def _served(
    input: MemorySearchInput, found: taken_up.NamespaceHits, output: MemorySearchOutput
) -> list[_MemorySearchHit]:
    # The type check counts a note's type rows whichever of the person's agents saved it,
    # as the read found it: within the bounds of the notes' type scope (`_read`).
    hits = found.hits
    rows, _withheld = await taken_up.fresh_rows(input, hits, found.types, output.type_check)
    kept = taken_up.answered(hits, output.results, rows, input._serve_line, input._repo_tags)
    mark_hits(input.org, kept, await current_serve_line(input.org, input.namespace))
    return kept

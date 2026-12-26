"""memory.search and search.query rank what is settled and holds here above what does not.

An undecided memory, one that applies only to another session, branch or person's line, and
one tagged only with other repositories than the caller's move a few places down, as a
refuted one does (`code_change.rank_down`): they stay findable and labelled. The op says for
which of these reasons (`MemorySearchInput._ranks_settled`); a pack, memory.ask and every
other in-process search say none, and their order does not change.

A small window can hold only such rows while the row that should rise stands just past it.
So the step takes the next rows of the ranked tail in beside them (`rising`), puts them back
when the heads show no such row (`put_back`), and after the move cuts the window back to its
length (`cut_back`): what it cuts leads the next page.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from itertools import takewhile
from typing import TYPE_CHECKING

from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.embedder_calibration import effective_abstain_threshold
from server.memory.app.search import pg_validation
from server.memory.app.search.assemble import _diversify_session_cap
from server.memory.app.search.evidence import _decorate_hits
from server.memory.app.search.knobs import _noise_floor
from server.memory.app.search.telemetry import record_page
from server.memory.app.search.tiers import _apply_min_body_chars
from server.memory.app.search_tag_filter import stored_row, tagged_row_hit
from server.memory.app.serve_line import current_serve_line, on_line
from server.memory.domain import code_change, fact_scope, record_kinds
from server.memory.domain.context_block import cap_rows_per_session, next_rows
from server.memory.domain.memory_stage import may_be_undecided
from server.memory.domain.request_repo import current_request_repos, parse_request_lineage
from server.memory.domain.search_types import is_replaced, is_shared_row
from server.observability import invocation
from server.settings import settings

if TYPE_CHECKING:
    from server.memory.app.search.context import SearchContext
    from server.memory.app.search.scope import _SearchRun


@dataclass(frozen=True, slots=True)
class Caller:
    """Where the caller of a search works, and for which reasons it ranks a memory lower."""

    reasons: frozenset[fact_scope.RankReason]
    line: fact_scope.ServeLine
    repo_tags: tuple[str, ...]  # () = the request names no repository

    def lowers(self, hit: _MemorySearchHit, *, undecided: bool) -> bool:
        """Whether `hit` ranks below the others. Tags no read gave, and a shared copy, which
        has none, say nothing of where it applies."""
        stored = stored_row(hit)
        tags = (stored[0] if stored else None) or ()
        return (
            ("stage" in self.reasons and undecided)
            or ("scope" in self.reasons and on_line(hit, self.line) is False)
            or (
                "repository" in self.reasons
                and not fact_scope.same_repository(tags, self.repo_tags)
            )
        )


async def caller_of(input: MemorySearchInput) -> Caller | None:
    """The caller of `input`, None for a search that ranks no memory lower. A request that
    names no lineage works in the session it names, else in the conversation its client
    declared: an MCP connection sends no lineage, and its own session's memories would
    move. The connection sends one repository, a hook every one its checkout answers to."""
    if not input._ranks_settled:
        return None
    line = await current_serve_line(input.org, input.namespace)
    if not line.lineage:
        session = parse_request_lineage(input.session_id)
        conversation = parse_request_lineage(invocation.declared("conversation_id"))
        line = replace(line, lineage=session or conversation)
    own = (fact_scope.REPO_PREFIX + line.repo,) if line.repo else ()
    return Caller(input._ranks_settled, line, current_request_repos() or own)


def mark(hits: Sequence[_MemorySearchHit], caller: Caller | None) -> None:
    """Mark each of the served `hits` that `caller` ranks lower, after its head is read: a
    pin or a person's attestation there decides a memory its tags call undecided."""
    for h in hits:
        h._elsewhere_ranked_down = caller is not None and caller.lowers(
            h, undecided=h.stage == "undecided"
        )


async def rising(
    ctx: SearchContext, run: _SearchRun, window: list[_MemorySearchHit], caller: Caller | None
) -> list[_MemorySearchHit]:
    """The rows a marked row of `window` may move below that stand just past it: the next
    memory rows of the ranked tail that no mark moves, as many as the move counts, [] when
    the tags the legs read lower no row of the window. Each clears the similarity floor and
    the abstain threshold, repeats no row of the window and is one the authority serves. A
    replaced row does not rise: it does not hold."""
    places = settings.memory_search_code_changed_places
    if caller is None or not places:
        return []

    def lowered(hit: _MemorySearchHit) -> bool:
        return caller.lowers(hit, undecided=not is_shared_row(hit) and may_be_undecided(hit))

    if not any(lowered(h) and not code_change.holds_place(h) for h in window):
        return []
    input = ctx.input
    least = max(
        _noise_floor(input, run.ns_calibration),
        effective_abstain_threshold(settings.memory_search_abstain_threshold, run.ns_calibration),
    )
    ranked = [
        h
        for h in _apply_min_body_chars(ctx.page_tail, input)
        if tagged_row_hit(h)
        and 1.0 - h.distance >= least
        and not lowered(h)
        and not is_replaced(h)
        and not code_change.marked_down(h)
        and not record_kinds.state_value(h.memory_type, h._row_tags or ())
    ]
    held = {id(h) for h in window}
    capped = cap_rows_per_session(
        [*window, *ranked], _diversify_session_cap(input, ctx.query_shape)
    )
    rows = next_rows([h for h in capped if id(h) not in held], window, places, input.namespace)
    stale = await pg_validation.stale_flags(input.org, input.namespace, rows)
    rows = [h for h, gone in zip(rows, stale, strict=True) if not gone]
    _decorate_hits(rows, input=input)
    return rows


def beside(window: list[_MemorySearchHit], rows: list[_MemorySearchHit]) -> list[_MemorySearchHit]:
    """`window` with `rows` after its last row that is no filler: a move stops at filler."""
    filler = sum(1 for _ in takewhile(code_change.below_the_floor, reversed(window)))
    end = len(window) - filler
    return [*window[:end], *rows, *window[end:]]


def put_back(
    hits: list[_MemorySearchHit], rows: list[_MemorySearchHit]
) -> tuple[list[_MemorySearchHit], list[_MemorySearchHit]]:
    """`hits` and the `rows` of them that `rising` took. Where `mark` lowered no other hit,
    since `rising` read only its tags, `hits` without those rows, and none: kept, they would
    push a row that moves for another reason off the page."""
    taken = {id(h) for h in rows}
    own = [h for h in hits if id(h) not in taken]
    if any(h._elsewhere_ranked_down and not code_change.holds_place(h) for h in own):
        return hits, rows
    return own, []


def cut_back(
    ctx: SearchContext, hits: list[_MemorySearchHit], size: int, rows: list[_MemorySearchHit]
) -> tuple[list[_MemorySearchHit], list[_MemorySearchHit]]:
    """`hits`, which hold the `rows` that `rising` took, as the `size` served and the rest.
    The rest leads the parked tail, and the block that recall credit reads follows."""
    served, cut = hits[:size], hits[size:]
    out, taken = {id(h) for h in cut}, {id(h) for h in rows}
    ctx.page_tail = [*cut, *(h for h in ctx.page_tail if id(h) not in taken)]
    ctx.final_hits = [
        *(h for h in ctx.final_hits if id(h) not in out),
        *(h for h in served if id(h) in taken),
    ]
    record_page(ctx)
    return served, cut

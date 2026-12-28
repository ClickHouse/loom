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
from server.memory.app.search.evidence import _decorate_hits, mark_below_floor
from server.memory.app.search.knobs import _noise_floor, can_promote, fill_places, tag_demoted
from server.memory.app.search.scoring import rows_per_key
from server.memory.app.search.telemetry import record_page
from server.memory.app.search.tiers import _apply_min_body_chars
from server.memory.app.search.verdict import _flag_below_threshold
from server.memory.app.search_tag_filter import stored_row, tagged_row_hit
from server.memory.app.serve_line import current_serve_line, on_line
from server.memory.domain import code_change, fact_scope, record_kinds
from server.memory.domain.context_block import next_rows, repeats_of_named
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


def _next(
    ctx: SearchContext,
    window: list[_MemorySearchHit],
    ranked: list[_MemorySearchHit],
    places: int,
) -> list[_MemorySearchHit]:
    return next_rows(
        ranked,
        window,
        places,
        ctx.input.namespace,
        session_cap=_diversify_session_cap(ctx.input, ctx.query_shape),
        per_key_cap=rows_per_key(ctx.query_shape),
        settled_only=ctx.input._serve_line is not None,
    )


async def rising(
    ctx: SearchContext,
    run: _SearchRun,
    window: list[_MemorySearchHit],
    caller: Caller | None,
    *,
    vacancies: int = 0,
) -> list[_MemorySearchHit]:
    """The rows a marked row of `window` may move below that stand just past it: the next
    memory rows of the ranked tail that no mark moves, up to the movement limit.
    When a named row was rejected, consider the remaining candidates
    for its empty seat independently of the movement limit."""
    places = settings.memory_search_code_changed_places if caller is not None else 0

    def lowered(hit: _MemorySearchHit) -> bool:
        return caller is not None and caller.lowers(
            hit, undecided=not is_shared_row(hit) and may_be_undecided(hit)
        )

    movable = [h for h in window if not code_change.holds_place(h)]
    named = [h for h in movable if h.score_components.get("named_match")]
    # The named window has already had its head read. A confirmed match
    # needs no further reads unless a mark can change the answer.
    can_move = any(lowered(h) for h in movable) or bool(named and ctx.input.demote_tags)
    weak_name = any(code_change.marked_down(h) for h in named)
    if not vacancies and not weak_name and not (places and can_move):
        return []
    input = ctx.input
    threshold = effective_abstain_threshold(
        settings.memory_search_abstain_threshold, run.ns_calibration
    )
    least = _noise_floor(input, run.ns_calibration)
    # A direct read can fill an empty place with a warned result, just as
    # the original ranking would. Passing another row still takes a strong hit.
    if not vacancies or input._answer_candidate is not None:
        least = max(least, threshold)

    def eligible(hit: _MemorySearchHit) -> bool:
        named = bool(hit.score_components.get("named_match"))
        filler = vacancies and input._answer_candidate is None and code_change.below_the_floor(hit)
        return bool(named or filler or 1.0 - hit.distance >= least) and can_promote(
            input, hit, by_name=named, abstain=threshold, filling=bool(vacancies)
        )

    ranked = [
        h
        for h in _apply_min_body_chars(ctx.page_tail, input)
        if (vacancies or tagged_row_hit(h))
        and eligible(h)
        and not is_replaced(h)
        and (
            vacancies
            or (
                not lowered(h)
                and not code_change.marked_down(h)
                and not record_kinds.state_value(h.memory_type, h._row_tags or ())
            )
        )
    ]
    if vacancies or named:
        # A rejected row cannot count against the movement limit.
        # Check the rest of the ranked pool once, then count surviving rows.
        rows = ranked
    else:
        rows = _next(ctx, window, ranked, places)
    stale = await pg_validation.stale_flags(input.org, input.namespace, rows)
    if any(stale):
        removed = {id(h) for h, gone in zip(rows, stale, strict=True) if gone}
        ctx.page_tail = [h for h in ctx.page_tail if id(h) not in removed]
        rows = [h for h in rows if id(h) not in removed]
    # The verdict marked only the original window.
    _flag_below_threshold(rows, threshold)
    _decorate_hits(rows, input=input)
    return rows


def demote_names(
    input: MemorySearchInput, hits: list[_MemorySearchHit]
) -> tuple[list[_MemorySearchHit], set[int]]:
    """A tag added after ranking removes a name's lift, but the row
    can still fill a place after the rows without that tag."""
    demoted = []
    dropped = set()
    for hit in hits:
        scores = hit.score_components
        if not scores.get("named_match") or not tag_demoted(input, hit):
            continue
        if hit._named_floor == "drop":
            # Keep the mark on the rejected row so its place can be refilled.
            dropped.add(id(hit))
            continue
        if hit._named_floor:
            mark_below_floor([hit], hit._named_floor)
            hit._named_floor = ""
        del scores["named_match"]
        hit._named_basis = ""
        if lift := scores.pop("identifier_lift", 0.0):
            hit.rank_score -= lift
            scores["rank_score"] = hit.rank_score
            hit.explanation = ""
        demoted.append(hit)
    _decorate_hits(demoted, input=input)
    if dropped:
        hits = [h for h in hits if id(h) not in dropped]
    return hits, {id(h) for h in demoted}


def beside(window: list[_MemorySearchHit], rows: list[_MemorySearchHit]) -> list[_MemorySearchHit]:
    """Strong replacements can pass filler. New filler follows the original ones."""
    filler = sum(1 for _ in takewhile(code_change.below_the_floor, reversed(window)))
    if not filler:
        return [*window, *rows]
    strong = [h for h in rows if not code_change.below_the_floor(h)]
    weak = [h for h in rows if code_change.below_the_floor(h)]
    return [*window[:-filler], *strong, *window[-filler:], *weak]


def restore_name_order(ctx: SearchContext, hits: list[_MemorySearchHit]) -> None:
    """Reinsert names that lost their lift among equally demoted rows.
    Preserve the order of all other rows and the places held by each tier."""
    if not ctx.demoted_names:
        return

    def tier(h: _MemorySearchHit) -> tuple[bool, bool]:
        return code_change.below_the_floor(h), code_change.marked_down(h)

    for group in {tier(h) for h in hits if id(h) in ctx.demoted_names}:
        positions = [
            i for i, h in enumerate(hits) if tag_demoted(ctx.input, h) and tier(h) == group
        ]
        # Both lists are consumed from the end. Reverse before the stable sort
        # so that another refill cannot swap two equally ranked names.
        names = [hits[i] for i in reversed(positions) if id(hits[i]) in ctx.demoted_names]
        names.sort(key=lambda h: h.rank_score)
        others = [hits[i] for i in reversed(positions) if id(hits[i]) not in ctx.demoted_names]
        for i in positions:
            if names and (not others or names[-1].rank_score > others[-1].rank_score):
                hits[i] = names.pop()
            else:
                hits[i] = others.pop()


def _fill(
    ctx: SearchContext,
    own: list[_MemorySearchHit],
    eligible: list[_MemorySearchHit],
    count: int,
) -> list[_MemorySearchHit]:
    """Use the same order and limits to confirm a name and to fill a place."""
    restore_name_order(ctx, eligible)
    eligible.sort(
        key=lambda h: (
            code_change.below_the_floor(h),
            tag_demoted(ctx.input, h),
            code_change.marked_down(h),
        )
    )
    if not count:
        return []
    return fill_places(
        ctx.input,
        own,
        eligible,
        count,
        session_cap=_diversify_session_cap(ctx.input, ctx.query_shape),
        per_key_cap=rows_per_key(ctx.query_shape),
    )


def put_back(
    ctx: SearchContext,
    hits: list[_MemorySearchHit],
    rows: list[_MemorySearchHit],
    *,
    vacancies: int = 0,
) -> tuple[list[_MemorySearchHit], list[_MemorySearchHit]]:
    """`hits` and the `rows` of them that `rising` took. Where `mark` lowered no other hit,
    since `rising` read only its tags, `hits` without those rows, and none: kept, they would
    push a row that moves for another reason off the page."""
    input = ctx.input
    taken = {id(h) for h in rows}
    own = [h for h in hits if id(h) not in taken]
    named = sum(bool(h.score_components.get("named_match")) for h in own)
    admitted: set[int] = set()
    if vacancies or named:
        eligible = [h for h in hits if id(h) in taken]
        fill = _fill(ctx, own, eligible, vacancies)
        places = max(named, settings.memory_search_code_changed_places)
        # Only a vacancy admits a transcript or digest. A move past a
        # marked memory still takes another memory.
        admitted = {id(h) for h in fill}
        movable = [
            h
            for h in eligible
            if tagged_row_hit(h)
            and not tag_demoted(input, h)
            and not code_change.below_the_floor(h)
        ]
        rows = fill + _next(ctx, [*own, *fill], movable, places)
        hits = beside(own, rows)
        taken = {id(h) for h in rows}
    move = bool(input._ranks_settled and settings.memory_search_code_changed_places)
    if input.demote_tags:
        # The head read can add a tag after ranking. Leave a demoted
        # candidate on the tail, and let clean rows pass a demoted answer.
        deferred = {id(h) for h in rows if id(h) not in admitted and tag_demoted(input, h)}
        if deferred:
            rows = [h for h in rows if id(h) not in deferred]
            hits = [h for h in hits if id(h) not in deferred]
        if move and any(tag_demoted(input, h) for h in own):
            return hits, rows
    if move and any(
        (
            h._elsewhere_ranked_down
            or (h.score_components.get("named_match") and code_change.marked_down(h))
        )
        and not code_change.holds_place(h)
        for h in own
    ):
        return hits, rows
    # A rejected head makes room. A stale name can also lose its
    # exemption from the answer's floor, even if it moves zero places.
    check = input._answer_candidate
    weak = {
        id(h)
        for h in own
        if check
        and h.score_components.get("named_match")
        and code_change.marked_down(h)
        and (h.below_threshold or not check(h, 0.0, False))
    }
    slots = vacancies + len(weak)
    if not slots:
        return own, []
    fill = [h for h in hits if id(h) in taken and not code_change.marked_down(h)][:slots]
    if len(fill) < vacancies:
        fill = rows[:vacancies]
    if len(fill) <= vacancies:
        return beside(own, fill), fill
    # Keep weak evidence on the tail, with its original relevance warning.
    strong = [h for h in own if id(h) not in weak]
    return beside(strong, fill) + [h for h in own if id(h) in weak], fill


def check_names(
    ctx: SearchContext,
    run: _SearchRun,
    window: list[_MemorySearchHit],
    rows: list[_MemorySearchHit],
    hits: list[_MemorySearchHit],
) -> tuple[list[_MemorySearchHit], int]:
    """Only a name match that still answers can suppress repeated evidence.
    Remove rejected heads and repeats from recall credit. Their places go
    to other eligible results already checked beside the window."""
    if not ctx.actual_work.get("identifier_pinned"):
        return hits, 0
    named = [h for h in (*window, *rows) if h.score_components.get("named_match")]
    # Postgres can replace the last name before this check. Test each surviving
    # substitute against the same floor as a row drawn from the tail.
    replacements = [h for h in hits if id(h) in ctx.named_replacements]
    if not named and not rows and not replacements:
        return hits, 0

    threshold = effective_abstain_threshold(
        settings.memory_search_abstain_threshold, run.ns_calibration
    )

    # A dispute can change the status without changing the text. Recheck
    # the promotion before it can take the last place from a better answer.
    kept = {
        id(h)
        for h in hits
        if not h.score_components.get("named_match")
        or h.status == "active"
        or can_promote(ctx.input, h, by_name=True, abstain=threshold)
    }
    confirmed = {
        id(h)
        for h in named
        if id(h) in kept
        and not h._code_settled
        and not code_change.marked_down(h)
        and can_promote(ctx.input, h, by_name=True, abstain=threshold)
        and (ctx.input._serve_line is None or not may_be_undecided(h))
    }
    gone = {id(h) for h in (*window, *rows) if id(h) not in kept}
    gone.update(
        id(h)
        for h in (*rows, *replacements)
        if not can_promote(
            ctx.input,
            h,
            by_name=bool(h.score_components.get("named_match")),
            abstain=threshold,
            filling=True,
        )
    )
    # A name outside the limits cannot suppress a different key with the
    # same excerpt. Keep the alternatives until the candidate can take a place.
    if confirmed and rows:
        own = [h for h in window if id(h) not in gone]
        eligible = [h for h in rows if id(h) not in gone]
        admitted = _fill(ctx, own, eligible, len(eligible))
        confirmed.intersection_update(id(h) for h in (*own, *admitted))
    if confirmed:
        gone.update(
            repeats_of_named(
                [*window, *ctx.page_tail], confirmed, quality_filter=ctx.input.quality_filter
            )
        )
    if not gone:
        return hits, 0
    ctx.page_tail = [h for h in ctx.page_tail if id(h) not in gone]
    slots = sum(id(h) in gone for h in window)
    if slots:
        ctx.final_hits = [h for h in ctx.final_hits if id(h) not in gone]
        record_page(ctx)
    return [h for h in hits if id(h) not in gone], slots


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

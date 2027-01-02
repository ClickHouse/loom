"""The memory.search response: shaping the served hits, the output model, its
side channels (page handle, pending extraction, trace log, scratchpad), and
serving a parked page."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, cast

from server.core import request_work
from server.core.background import gather_or_cancel
from server.core.ch import get_client
from server.core.errors import ValidationError
from server.embedding import get_embedder
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import READ_SCOPE_KEY, stored_read_scope
from server.memory.api.models_identity import IdentityEntry
from server.memory.api.models_search import (
    MemorySearchInput,
    MemorySearchOutput,
    TypeCheck,
    _MemorySearchHit,
)
from server.memory.app.memory_readers import search_reader_denied
from server.memory.app.read_receipts import hit_item
from server.memory.app.search import (
    date_window,
    pg_validation,
    private,
    review_filter,
    settled_first,
    taken_up,
    term_leg,
    type_check,
)
from server.memory.app.search.context import SearchContext, entities_for
from server.memory.app.search.evidence import decorate_hits
from server.memory.app.search.guidance import (
    attach_search_guidance,
    flag_replaced,
    hit_in_read_scope,
    label_withheld,
)
from server.memory.app.search.knobs import (
    _floor_mode,
    _ground_relative_excerpts_enabled,
    can_promote,
    tag_demoted,
)
from server.memory.app.search.payload import (
    _apply_bodies,
    _apply_snippets,
    _expand_source_bodies,
    _expand_unit_bodies,
    _fill_hit_tags,
    _fill_optional_hit_fields,
    _resolve_dates,
)
from server.memory.app.search.promoted import recheck_promoted
from server.memory.app.search.request import apply_explain_default
from server.memory.app.search.scope import _SearchRun
from server.memory.app.search.scoring import _score_explanation
from server.memory.app.search.shared_definitions import withheld_definition_flags
from server.memory.app.search.telemetry import (
    _actual_work_payload,
    _disclose_and_expose,
    _schedule_trace_log,
)
from server.memory.app.search.tiers import (
    _apply_min_body_chars,
    _prepend_anchor,
    _prepend_recent,
)
from server.memory.app.search.verdict import split_flagged
from server.memory.app.search_pages import history_row, parked_notes
from server.memory.app.search_tag_filter import tagged_row_hit
from server.memory.app.serve_line import drop_off_line_search_hits, drop_unsettled
from server.memory.app.served_superseded import after_successors, replaced_facts, supports_history
from server.memory.app.upstream import RowRef, notes_for_rows, upstream_flag
from server.memory.domain import code_change, record_kinds
from server.memory.domain.context_block import keeps_served_place
from server.memory.domain.cut_mark import marked
from server.memory.domain.memory_kinds import kind_tags, of_kind, serve_kinds_first
from server.memory.domain.search_sql import hard_tag_filter
from server.memory.domain.search_types import (
    Looked,
    PageFilters,
    ParkedLabelRow,
    hit_row_key,
    is_shared_row,
    stored_namespace,
)
from server.memory.store.entities import RowEntities, row_entities
from server.observability import degradations as _degradations
from server.settings import settings

if TYPE_CHECKING:
    from server.memory.domain.retrieval_calibration import RetrievalCalibration

log = logging.getLogger(__package__)


def parked_tag_filter(input: MemorySearchInput) -> list[Any] | None:
    """The request's hard tag filter as a parked page stores it, `[tags, match, exclude]`,
    in one spelling per set of rows kept: each list sorted without repeats, and every one
    of a single tag read as any one; None without one."""
    tag_filter = hard_tag_filter(input)
    if tag_filter is None:
        return None
    tags = sorted(set(tag_filter.tags))
    match = tag_filter.match if len(tags) > 1 else "exact_any"
    return [tags, match, sorted(set(tag_filter.exclude))]


def _tag_filter_changed(asked: list[Any] | None, payload: dict[str, Any]) -> bool:
    """Whether a page call's hard tag filter (`parked_tag_filter`) differs from the one
    its parked tail was kept by. A call with none reads the page as parked."""
    if asked is None:
        return False
    if "tag_filter" in payload:
        return bool(asked != payload["tag_filter"])
    # Parked by N-1, which stores no filter and applied a hard `tags` as any one of them
    # (rolling upgrades, rule 523). N cannot tell which tags kept that tail, so it serves
    # any plain `tags`, as N-1 does, and refuses only what N-1 never applied.
    _tags, match, exclude = asked
    return bool(exclude) or match == "exact_all"


def _embedder_name() -> str:
    try:
        return str(getattr(get_embedder(), "model_name", "") or "")
    except Exception:  # noqa: BLE001 — only the model label goes blank
        return ""


def parked_rows_output(
    hits: list[_MemorySearchHit], checked: TypeCheck | None
) -> MemorySearchOutput:
    """The memory section of a page that serves the parked rows `hits`
    (`serve_parked_rows`), with the `type_check` parked beside them (`parked_type_check`,
    None for a page parked without one)."""
    return MemorySearchOutput(results=hits, embedding_model=_embedder_name(), type_check=checked)


async def parked_type_check(org: str, namespace: str, stored: object) -> TypeCheck | None:
    """The `type_check` a page of the rows a reply budget cut from another op's typed
    memory search answers: `stored`, the check of that search's own pass parked beside
    them, naming only the namespaces the reader still reads, as a `memory.search` page
    names them (`type_check.parked`); None for a page parked without one."""
    if not isinstance(stored, dict):
        return None
    readable = await _readable_namespaces(org, namespace, {"type_check": stored})
    return type_check.parked(stored, readable)


def page_expired_output() -> MemorySearchOutput:
    """The answer to a `page` that is unknown, not yet flushed or expired: empty,
    abstaining with `page_expired`, so the caller runs the search again."""
    from server.memory.app.search_pages import PAGE_EXPIRED_REASON

    return MemorySearchOutput(
        results=[],
        embedding_model=_embedder_name(),
        abstain=True,
        abstain_code="page_expired",
        abstain_reason=PAGE_EXPIRED_REASON,
    )


def _history_answers(
    input: MemorySearchInput, rows: Sequence[_MemorySearchHit], needed: set[tuple[str, str]]
) -> set[int]:
    check = input._answer_candidate
    if check is None:
        return set()
    answers: set[int] = set()
    for hit in rows:
        if not hit.superseded_by and (hit.namespace, hit.memory_key) not in needed:
            continue
        if supports_history(hit, check, explain=input.explain):
            answers.add(id(hit))
    return answers


def _defer_history(ctx: SearchContext, hits: list[_MemorySearchHit]) -> list[_MemorySearchHit]:
    """The answer can have a higher floor than the memory search. A
    predecessor that needs a later answer belongs on a later page too."""
    input = ctx.input
    if not (
        input.include_superseded and input.paging and ctx.page_tail and input._answer_candidate
    ):
        return hits
    # A warning can lead a later page even when an earlier page had
    # strong results. Only a decision linked to a stronger answer loses
    # its warning. The final page records which answers were actually shown.
    rows = (*hits, *ctx.page_tail)
    strong = [
        h
        for h in rows
        if not h.below_threshold or supports_history(h, input._answer_candidate, explain=False)
    ]
    supported = {id(h) for h in (*strong, *replaced_facts(rows, strong))}
    for hit in rows:
        if id(hit) not in supported:
            hit._kept_warning = True
    needed = {(h.namespace, h.superseded_by) for h in hits if h.superseded_by}
    if not needed:
        return hits
    answers = _history_answers(input, hits, needed)
    kept = [h for h in hits if id(h) in answers]
    kept.extend(replaced_facts(hits, kept))
    staying = {id(h) for h in kept}
    pending = [h for h in hits if h.superseded_by and id(h) not in staying]
    if not pending:
        return hits
    deferred = replaced_facts(pending, [], ctx.page_tail)
    if not deferred:
        return hits
    ctx.page_tail[:0] = deferred
    moved = {id(h) for h in deferred}
    return [h for h in hits if id(h) not in moved]


def _history_tail(
    input: MemorySearchInput, first_page: list[_MemorySearchHit], tail: list[_MemorySearchHit]
) -> tuple[list[_MemorySearchHit], dict[str, list[int]]]:
    """Keep a requested history behind its qualifying answers on later pages.
    The parked scope rows already hold their keys and identities.
    """
    if not input.include_superseded or input._answer_candidate is None:
        return tail, {}
    if not any(h.superseded_by for h in tail):
        return tail, {}
    # A first-page decision can itself point to the answer that qualified it.
    rows = (*first_page, *tail)
    needed = {(h.namespace, h.superseded_by) for h in rows if h.superseded_by}
    answers = _history_answers(input, rows, needed)
    previous = [h for h in first_page if id(h) in answers]
    previous.extend(replaced_facts(first_page, previous))
    ordered = after_successors(tail, [h for h in tail if id(h) in answers], previous)
    positions = [
        i
        for i, hit in enumerate((*first_page, *ordered))
        if id(hit) in answers and (hit.namespace, hit.memory_key) in needed
    ]
    return ordered, {"answer_positions": positions}


def _earlier_successors(
    payload: dict[str, Any],
    offset: int,
    readable: set[str],
    denied: set[int],
) -> tuple[dict[str, Any], ...]:
    """A readable answer on an earlier page can explain a low-scoring predecessor.
    Recheck scope and labels before counting it. Keep no earlier text.
    """
    positions = set(payload.get("answer_positions") or ())
    if not positions:
        return ()
    first = payload.get("first_page_scope") or []
    tail = payload.get("hits") or []
    answers, links = [], []
    for index, row in enumerate([*first, *tail[:offset]]):
        if index in denied or (index not in positions and not row.get("superseded_by")):
            continue
        identity = row.get("row_identity")
        if (
            row["namespace"] not in readable
            or not identity
            or not hit_in_read_scope(identity, allow_unidentified=False)
        ):
            continue
        fact = {
            "namespace": row["namespace"],
            "memory_key": row["memory_key"],
            "user_id": identity[1],
            "history_row": history_row(row),
        }
        if index in positions:
            answers.append(fact)
        else:
            links.append({**fact, "superseded_by": row["superseded_by"]})
    return tuple(answers + replaced_facts(links, answers))


async def _page_successors(
    input: MemorySearchInput,
    payload: dict[str, Any],
    offset: int,
    readable: set[str],
    denied: set[int],
) -> tuple[dict[str, Any], ...]:
    """Recheck answers and links from every earlier page. A writer can edit
    a decision after the reader sees it, including on the first page.
    """
    positions = set(payload.get("answer_positions") or ())
    if not positions:
        return ()
    first = payload.get("first_page_scope") or []
    # The first page retained revision metadata only. These rows qualify
    # history, so their text is neither stored nor returned again.
    rows = [dict(row, content_excerpt="") for row in first]
    rows.extend((payload.get("hits") or [])[:offset])
    earlier = [
        i
        for i, row in enumerate(rows)
        if i not in denied and (i in positions or row.get("superseded_by"))
    ]
    if earlier:
        checked: list[int] = []
        hits, _, _ = await _parked_slice(
            input.model_copy(update={"top_k": len(earlier)}),
            {**payload, "hits": [rows[i] for i in earlier]},
            0,
            readable,
            served_at=checked,
            checking_history=True,
        )
        positions_by_hit = {id(hit): earlier[i] for i, hit in zip(checked, hits, strict=True)}
        if not input._include_scoped:
            await drop_off_line_search_hits(input.org, input.namespace, hits, False)
        denied = denied | (set(earlier) - {positions_by_hit[id(hit)] for hit in hits})
        # A parked position records what answered then. For example, a
        # weak exact-key match loses that exception if it becomes disputed.
        if check := input._answer_candidate:
            answers = {
                positions_by_hit[id(hit)]
                for hit in hits
                if supports_history(hit, check, explain=input.explain)
            }
            payload = {**payload, "answer_positions": positions & answers}
    return _earlier_successors(payload, offset, readable, denied)


def _source_filters(input: MemorySearchInput) -> dict[str, Any]:
    """The first search's limits on the evidence that can supply a passage."""
    return {
        "user_id": input.user_id,
        "session_id": input.session_id,
        "session_ids": sorted(set(input.session_ids)),
        "run_id": input.run_id,
    }


def _page_source_input(input: MemorySearchInput, payload: dict[str, Any]) -> MemorySearchInput:
    """Keep the evidence within both the original search and the caller's current scope."""
    if input.bodies != "source" or payload.get("reply_cut"):
        return input
    saved = payload.get("source_filter")
    if saved is None:
        # A page written by N-1 cannot identify the source run.
        # Serve the checked memory or definition within the same budget.
        return input.model_copy(update={"bodies": "unit"})
    filters = _source_filters(input)
    for field, asked in filters.items():
        prior = saved.get(field)
        if prior and asked and asked != prior:
            raise ValidationError(f"{field} cannot change when reading sources on a later page")
        if prior:
            filters[field] = prior
    return input.model_copy(update=filters)


def _parked_total(
    rows: Sequence[dict[str, Any]],
    denied: set[int],
    readable: set[str],
    same_scope: bool,
    stored: int,
) -> tuple[set[int], int]:
    """The indexes of `rows` its reader cannot read, `denied` among them, and the page's
    `candidates_total`: `stored`, or, with any such row, the readable rows not marked `apart`."""
    hidden = denied | {
        i
        for i, row in enumerate(rows)
        if row.get("namespace", "") not in readable
        or not hit_in_read_scope(
            row.get("row_identity"),
            allow_unidentified=same_scope and row.get("source") not in (None, "fact", "anchor"),
        )
    }
    if not hidden:
        return hidden, stored
    return hidden, _count_parked_rows(rows, hidden)


def _count_parked_rows(rows: Sequence[dict[str, Any]], hidden: set[int]) -> int:
    return sum(i not in hidden and not row.get("apart") for i, row in enumerate(rows))


async def _serve_parked_page(input: MemorySearchInput) -> MemorySearchOutput:
    """`page=<handle>` serves the next slice of a ranked tail an
    earlier call parked. No retrieval runs; the list is read by (org,
    namespace, blob_key) from loom.context_blobs, sliced at the handle's
    offset, and the response carries the handle for the slice after. An
    unknown or expired handle answers an empty page with `abstain_code=
    "page_expired"` — the caller re-runs the search, it does not retry."""
    from server.memory.app import search_pages as _pages

    found = input._parked or await _pages.read_parked(
        get_client(), input.org, input.namespace, input.page
    )
    if found is None:
        return page_expired_output()
    blob_key, offset, payload = found
    if input.reviewed_only and not payload.get("reviewed_only"):
        # The parked tail was ranked from unreviewed rows too: it cannot be filtered now.
        raise ValidationError(
            "reviewed_only cannot be combined with page: this page was searched without it"
        )
    if payload.get("reviewed_only") and not input.reviewed_only:
        # A page can change the body it asks for. The first page's review
        # filter also limits what can replace the text a person reviewed.
        input = input.model_copy(update={"reviewed_only": True})
        review_filter.refuse_combinations(input)
    if date_window.asked(input) and date_window.parked_window(input) != payload.get("date_window"):
        # The parked tail holds the rows dated inside the first page's window alone.
        raise ValidationError(
            "since and until cannot change between pages: send the first page's or none"
        )
    type_check.refuse_another_type(input.entity_type, payload.get("entity_type"))
    if _tag_filter_changed(parked_tag_filter(input), payload):
        # The parked tail holds the rows the first page's hard tag filter kept alone.
        raise ValidationError(
            "tags, tags_every and exclude_tags cannot change between pages: "
            "send the first page's or none"
        )
    readable = await _readable_namespaces(input.org, input.namespace, payload)
    _degradations.restore(_readable_notes(payload, readable))
    # Count authorized first-page hits as well as the tail when access changed, and the rows
    # `omit_below_threshold` left out, of which the page keeps the scope alone.
    first_page = payload.get("first_page_scope") or []
    parked_rows = first_page + (payload.get("hits") or []) + (payload.get("omitted_scope") or [])
    same_scope = _same_parked_scope(payload)
    # A row the reader's label condition leaves out is withheld, not stale: neither count
    # tells the reader how many rows it cannot read.
    denied, tail_denied = await _label_withheld_rows(
        input, first_page, parked_rows[len(first_page) :], readable, same_scope
    )
    served_at: list[int] = []
    hits, nxt, stale_dropped = await _parked_slice(
        input, payload, offset, readable, label_denied=tail_denied, served_at=served_at
    )
    # Rows the authority no longer serves stay in it, counted per page in `stale_dropped`;
    # a shared definition withheld since the first page stays in it too, counted nowhere.
    hidden, parked_total = _parked_total(
        parked_rows, denied, readable, same_scope, int(payload.get("candidates_total") or 0)
    )
    if input.snippet_chars is not None:
        input = input.model_copy(update={"query": payload.get("query") or input.query})
    # Read with the flagged rows: a page that omits them all has not exhausted the list.
    verdict = _page_verdict(hits, nxt, offset)
    left_out, dropped = await _omit_flagged_page(input, payload, hits, served_at)
    omitted_rows = payload.get("omitted_scope") or []
    prior_omissions = [
        (i, row)
        for i, row in enumerate(omitted_rows, len(parked_rows) - len(omitted_rows))
        if i not in hidden
    ]
    # Earlier omissions contribute only to the candidate total. The current slice's
    # reader check supplies its own withheld count.
    reader_denied = await search_reader_denied(input, [row for _, row in prior_omissions])
    unreadable = len(left_out) - (dropped or 0)
    total = parked_total
    if reader_denied or unreadable:
        reader_hidden = {prior_omissions[i][0] for i in reader_denied}
        total = _count_parked_rows(parked_rows, hidden | reader_hidden) - unreadable
    unit_counts = await _shape_page_hits(
        hits, _page_source_input(input, payload), ranked=not payload.get("reply_cut")
    )
    checked = type_check.parked(payload.get("type_check"), readable)
    out = MemorySearchOutput(
        results=hits,
        embedding_model=_embedder_name(),
        candidates_total=total,
        stale_dropped=stale_dropped,
        degraded=_degradations.current(),
        namespaces_searched=[
            ns for ns in payload.get("namespaces_searched") or [input.namespace] if ns in readable
        ],
        namespaces_skipped=[ns for ns in payload.get("namespaces_skipped") or [] if ns in readable],
        page_offset=int(offset),
        next_page=_pages.make_handle(blob_key, nxt) if nxt >= 0 else "",
        bodies_returned=unit_counts[0],
        bodies_elided=unit_counts[1],
        tokens_returned=unit_counts[2],
        abstain=verdict.abstain,
        abstain_code=verdict.abstain_code,
        abstain_reason=verdict.abstain_reason,
        retrieval_risk=verdict.retrieval_risk,
        score_explanation=verdict.score_explanation,
        type_check=checked,
        below_threshold_dropped=dropped,
    )
    # Kept apart from `type_check`, as a first page keeps it (`_build_search_output`).
    out._pass_type_check = None if checked is None else checked.model_copy(deep=True)
    # The page's own filters, which the call that reads it need not send again.
    out._page_filters = PageFilters.from_payload(payload)
    # A reply cut keeps the reader-list checks for its own reader. Older omissions count
    # in the stored total only (`apart`), when they passed the namespace and label checks.
    out._parked_candidates_total = parked_total
    out._omit_choice = dropped is not None
    out._omitted_rows = (*({**row, "apart": True} for _, row in prior_omissions), *left_out)
    out._page_query = str(payload.get("query") or "")
    omitted = frozenset(payload.get("history_omitted") or ())
    if any(h.superseded_by for h in hits):
        out._page_successors = await _page_successors(
            input, payload, offset, readable, denied | omitted
        )
    if nxt >= 0 and (positions := set(payload.get("answer_positions") or ())):
        # The offset advances past skipped rows as well as the rows returned.
        start = len(first_page)
        models = dict(zip(served_at, hits, strict=True))
        out._page_positions = {
            i: models.get(i - start)
            for i in range(start + offset, start + nxt)
            if i in positions or parked_rows[i].get("superseded_by")
        }
        out._history_base = payload.get("history_base", blob_key)
        out._history_omitted = omitted
        out._history_warned = set(payload.get("history_warned") or ())
    out._reply_cut = bool(payload.get("reply_cut"))
    # A note of a namespace the caller no longer reads is among the withheld rows.
    out._counted_notes = tuple(ns for ns in payload.get("counted_notes") or () if ns in readable)
    # The namespaces the first call's vector search ended before, which this page's memory
    # leg names again: names of `namespaces_searched`, so `readable` judged each.
    stopped = tuple(ns for ns in payload.get("tier_stopped") or () if ns in readable)
    out._looked = Looked(unreached=stopped, token_tiers=True)
    return out


async def _omit_flagged_page(
    input: MemorySearchInput,
    payload: dict[str, Any],
    hits: list[_MemorySearchHit],
    served_at: list[int],
) -> tuple[tuple[_MemorySearchHit, ...], int | None]:
    """Under `omit_below_threshold`, take the rows flagged `below_threshold` out of a parked
    page's `hits` and their places out of `served_at`; return their scope and the readable
    count, or an empty tuple and None when omission is off. A call without a choice follows
    the first call, since this read can flag a row anew (`recheck_promoted`). A page stored
    without that choice uses the deployment default for the op."""
    omit = input.omit_below_threshold
    if omit is None or input._omit_defaulted:
        omit = payload.get("omit_below_threshold", omit)
    if not omit:
        return (), None
    kept, omitted, dropped = await split_flagged(input, hits)
    served_at[:] = [at for at, hit in zip(served_at, hits, strict=True) if not hit.below_threshold]
    hits[:] = kept
    return omitted, dropped


async def serve_parked_rows(
    input: MemorySearchInput,
    rows: Sequence[dict[str, Any]],
    *,
    read_scope: Any,
    history: bool = False,
) -> tuple[list[tuple[int, _MemorySearchHit]], int]:
    """The parked rows `rows` (each as `search_pages.parked_row` stores a hit) that a
    `memory.search` page serves now, each with its index in `rows`, in their order and
    shaped as that page shapes its rows; and how many it does not serve: a row of a
    namespace the caller no longer reads, one outside the caller's read scope, and one the
    store no longer serves at its parked version. `read_scope` is the scope the rows were
    parked under: a row with no identity to check other than a fact or anchor row (an
    entity summary, say) passes only a caller who reads under the same scope, and a fact
    or anchor row with no identity never passes. No retrieval runs."""
    if not rows:
        return [], 0
    payload = {
        "query": input.query,
        "hits": list(rows),
        "reviewed_only": input.reviewed_only,
        "tag_filter": parked_tag_filter(input),
        "demote_tags": list(input.demote_tags),
        READ_SCOPE_KEY: read_scope,
    }
    readable = await _readable_namespaces(input.org, input.namespace, payload)
    every = input.model_copy(update={"top_k": len(rows)})
    served_at: list[int] = []
    denied: set[int] = set()
    if history:
        _, denied = await _label_withheld_rows(
            input, [], rows, readable, _same_parked_scope(payload)
        )
    hits, _, _ = await _parked_slice(
        every,
        payload,
        0,
        readable,
        served_at=served_at,
        label_denied=denied,
        checking_history=history,
    )
    if not history:
        await _shape_page_hits(hits, input)
    return list(zip(served_at, hits, strict=True)), len(rows) - len(hits)


async def _recheck_named_hits(hits: list[_MemorySearchHit], input: MemorySearchInput) -> None:
    """A stale name cannot support a weaker hit on a later page, even
    if the original answer itself fits in an earlier reply."""
    named = [h for h in hits if h.score_components.get("named_match")]
    if named:
        mark_not_current(named, await settled_first.caller_of(input))
        for hit in named:
            if code_change.marked_down(hit):
                hit._code_settled = True


def _expandable_hits(
    hits: list[_MemorySearchHit], input: MemorySearchInput
) -> list[_MemorySearchHit]:
    """A page need not repeat the original request for IDs alone. An empty
    excerpt below the floor must stay empty even if the page asks for text."""
    ids_only = _floor_mode(input) == "ids_only"
    return [
        hit
        for hit in hits
        if not hit.score_components.get("below_floor") or (not ids_only and hit.content_excerpt)
    ]


async def _shape_page_hits(
    hits: list[_MemorySearchHit], input: MemorySearchInput, *, ranked: bool = False
) -> tuple[int, int, int]:
    """Apply the page's body budget to its checked rows. A ranked page has clips.
    A shortened reply already has the bodies the first read chose, except for
    definitions which the term read refreshes on each page."""
    # A parked page was serialised without tags unless the first call asked; fill on this
    # call's own switch.
    await _fill_hit_tags(hits, input)
    allowed = _expandable_hits(hits, input)
    if ranked and input.bodies in ("unit", "source"):
        # A key on its own cannot identify the writer of a stored body.
        expandable = [
            h for h in allowed if h.governed or is_shared_row(h) or h._row_identity is not None
        ]
        unit_counts = await _expand_unit_bodies(expandable, input, checked_page=True)
        await _expand_source_bodies(expandable, input)
    else:
        unit_counts = await _expand_unit_bodies([h for h in allowed if h.governed], input)
    # A fact or anchor row parked without its tags (by the previous build) cannot be told
    # from a decision or a constraint, so only `none` reaches it.
    shaped = [h for h in hits if _shaped_on_a_page(h, input)]
    await _apply_snippets(shaped, input, dates_resolved=not ranked)
    _apply_bodies(shaped, input)
    apply_explain_default(hits, input)
    return unit_counts


def _shaped_on_a_page(hit: _MemorySearchHit, input: MemorySearchInput) -> bool:
    """Whether a parked page applies `bodies` to `hit`: every row under `none`; else a
    governed definition, a row parked with its tags, and a row from a table no leg reads
    tags from (a chunk, a digest, a record)."""
    return (
        input.bodies == "none"
        or hit.governed
        or hit._row_tags is not None
        or not tagged_row_hit(hit)
    )


class _PageVerdict(NamedTuple):
    retrieval_risk: Literal["low", "high", "abstain"]
    score_explanation: str
    abstain: bool = False
    abstain_code: Literal["", "no_match"] = ""
    abstain_reason: str = ""


def _page_verdict(hits: list[_MemorySearchHit], nxt: int, offset: int) -> _PageVerdict:
    """A page whose every row is no longer served is not the end while more follow."""
    served = f"parked page served at offset {offset}; no retrieval ran"
    if hits:
        return _PageVerdict(retrieval_risk="low", score_explanation=served)
    if nxt >= 0:
        return _PageVerdict(
            retrieval_risk="high",
            score_explanation=f"{served}; no row of it is served now, pass next_page for the rest",
        )
    return _PageVerdict(
        retrieval_risk="abstain",
        score_explanation=served,
        abstain=True,
        abstain_code="no_match",
        abstain_reason="the parked list is exhausted",
    )


# Fixed, not tuned: a short page's second window checks four rows per missing hit, so
# one parked page is checked in at most two bounded windows; a page of a reply budget's
# parked list refills by it too (`parked.serve_page`).
REFILL_PER_MISSING_HIT = 4


async def _parked_shared_flags(
    org: str, namespace: str, hits: list[_MemorySearchHit]
) -> list[bool]:
    # Governed hits require the stronger bounded refresh, including source labels.
    ordinary = [(i, hit) for i, hit in enumerate(hits) if not hit.governed]
    checked = await withheld_definition_flags(org, namespace, [hit for _, hit in ordinary])
    flags = {i: flag for (i, _), flag in zip(ordinary, checked, strict=True)}
    return [flags.get(i, False) for i in range(len(hits))]


async def _label_withheld_rows(
    input: MemorySearchInput,
    first_page: Sequence[dict[str, Any]],
    tail: Sequence[dict[str, Any]],
    readable: set[str],
    same_scope: bool,
) -> tuple[set[int], set[int]]:
    """Which rows of a parked page's first page and tail the reading caller's label
    condition leaves out (`guidance.label_withheld`), among those of a namespace it still
    reads and inside its read scope, and the indexes in `tail` of the tail's. Each row is
    tested as stored (`search_pages.label_row`), with no hit built: the page tests every
    row it holds. A first-page row kept without its key (`search_pages.first_page_row`)
    is not tested."""
    from server.memory.app import search_pages as _pages

    tested: list[tuple[bool, int, ParkedLabelRow]] = []
    for in_tail, rows in ((False, first_page), (True, tail)):
        for i, row in enumerate(rows):
            if row.get("namespace", "") not in readable:
                continue
            hit = _pages.label_row(row)
            if hit is not None and hit_in_read_scope(
                hit._row_identity,
                allow_unidentified=same_scope and hit.source not in ("fact", "anchor"),
            ):
                tested.append((in_tail, i, hit))
    denied = [tested[k] for k in await label_withheld(input, [hit for _, _, hit in tested])]
    indexes = {len(first_page) + i if in_tail else i for in_tail, i, _ in denied}
    return indexes, {i for in_tail, i, _ in denied if in_tail}


def _same_parked_scope(payload: dict[str, Any]) -> bool:
    # Identity-less results cannot be re-scoped row by row. Only a page created
    # under these same predicates can supply one to a narrowed caller.
    return payload.get(READ_SCOPE_KEY) == stored_read_scope(request_scope())


async def _parked_slice(
    input: MemorySearchInput,
    payload: dict[str, Any],
    offset: int,
    readable: set[str],
    *,
    served_at: list[int] | None = None,
    label_denied: Collection[int] = (),
    checking_history: bool = False,
) -> tuple[list[_MemorySearchHit], int, int]:
    """Up to `top_k` readable, still-served hits from `offset`; the next offset (-1 at the
    end) and how many were stale. Checked in two windows at most: `top_k` readable rows,
    then, when the page is still short, `REFILL_PER_MISSING_HIT` for each hit missing.
    On every page the current checks can withhold inaccessible content. `served_at`, when
    given, gets the index of each served hit's row. The rows at `label_denied` (the
    reader's label condition leaves them out, `_label_withheld_rows`) are skipped as an
    unreadable namespace's are, and counted as neither served nor stale, as is a row whose
    key's head that condition leaves out (`pg_validation.Verdict.HIDDEN`)."""
    from server.memory.app import search_pages as _pages

    # Recheck the match against the search that earned it, even on a bare continuation.
    current_filter: dict[str, Any] = {
        "query": str(payload.get("query") or ""),
        "demote_tags": list(payload.get("demote_tags") or ()),
    }
    if stored := payload.get("tag_filter"):
        tags, match, exclude = stored
        current_filter.update(
            tags=tags, tags_every=match == "exact_all", tags_soft=False, exclude_tags=exclude
        )
    input = input.model_copy(update=current_filter)
    rows = list(payload.get("hits") or [])
    top_k = int(input.top_k)
    # The page's own key decides, whatever this call sends: a filtered search stays filtered.
    reviewed_only = bool(payload.get("reviewed_only"))
    hits: list[_MemorySearchHit] = []
    dropped = 0
    j = offset
    same_scope = _same_parked_scope(payload)
    for refill in (False, True):
        if len(hits) == top_k or j >= len(rows):
            break
        size = REFILL_PER_MISSING_HIT * (top_k - len(hits)) if refill else top_k
        window: list[tuple[int, _MemorySearchHit]] = []
        while j < len(rows) and len(window) < size:
            open_row = rows[j].get("namespace", "") in readable and j not in label_denied
            hit = _pages.unparked(rows[j]) if open_row else None
            if hit is not None and hit_in_read_scope(
                hit._row_identity,
                allow_unidentified=same_scope and hit.source not in ("fact", "anchor"),
            ):
                window.append((j, hit))
            j += 1
        window_hits = [h for _, h in window]
        await recheck_promoted(input, window_hits)  # before a check reads their similarity
        # A source relabelled or gone since page one withholds its definition here too.
        stale, definitions_withheld, refreshed, _ = await asyncio.gather(
            pg_validation.stale_flags(input.org, input.namespace, window_hits),
            _parked_shared_flags(input.org, input.namespace, window_hits),
            term_leg.refresh_parked(
                input.org,
                input.namespace,
                input.query,
                window_hits,
                whole=input.bodies in ("unit", "source"),
                reviewed_only=reviewed_only,
            ),
            _review_window(input, window_hits, reviewed_only),
        )
        if reviewed_only:
            # A row whose review is gone since the page before is dropped as a stale one.
            stale = [
                gone
                or (pg_validation.Verdict.SERVED if hit._reviewed else pg_validation.Verdict.STALE)
                for hit, gone in zip(window_hits, stale, strict=True)
            ]
        servable = [
            h
            for h, stale_hit, withheld_hit in zip(
                refreshed, stale, definitions_withheld, strict=True
            )
            if h is not None and not stale_hit and not withheld_hit
        ]
        # A parked page reads the upstream notes and guidance of the rows it can serve, as
        # they are now.
        current = await _guided(
            input,
            servable,
            parked=True,
            same_parked_scope=same_scope,
            reviewed_only=reviewed_only,
        )
        current, _ = settled_first.demote_names(input, current)
        current_ids = {id(h) for h in current}
        for (at, _), is_stale, is_withheld, hit in zip(
            window, stale, definitions_withheld, refreshed, strict=True
        ):
            if len(hits) == top_k:
                j = at  # the first row of the next page
                break
            if is_stale == pg_validation.Verdict.HIDDEN:
                continue  # a row of a key whose head the caller's scope leaves out
            if is_stale or (not is_withheld and hit is not None and id(hit) not in current_ids):
                dropped += 1
            elif not is_withheld and hit is not None:
                hits.append(hit)
                if served_at is not None:
                    served_at.append(at)
    if not checking_history:
        await flag_replaced(input, hits)
        _note_row_labels(input.namespace, hits)
    await _recheck_named_hits(hits, input)
    return hits, (j if j < len(rows) else -1), dropped


def _note_row_labels(namespace: str, hits: Sequence[_MemorySearchHit]) -> None:
    """Note for the run's record each served hit the receipt names no row of (a record,
    an observation, a chunk with no parent memory), with the label columns its leg read:
    its leg notes it at fetch, and a parked page runs no leg. A fact or anchor hit, and a
    chunk of a parent memory, goes to the record as its receipt item
    (`read_receipts.hit_item`)."""
    for hit in hits:
        label = hit._row_label
        if label is not None and hit_item(hit, namespace) is None:
            request_work.note_served_row(
                stored_namespace(hit) or hit.namespace,
                label_set_id=label[0],
                reach_removed=label[1],
            )


async def _review_window(
    input: MemorySearchInput, hits: list[_MemorySearchHit], reviewed_only: bool
) -> None:
    """Under `reviewed_only`, stamp the rows of a parked window that pass the review
    check now. A governed definition is judged by its source (`term_leg.refresh_parked`)."""
    if reviewed_only:
        await review_filter.enforce_reviewed_only([h for h in hits if not h.governed], input, {})


def _readable_notes(payload: dict[str, Any], readable: Collection[str]) -> list[str]:
    """The notes a page parked (`parked_notes`) less one that names a namespace outside
    `readable`, those the reader still reads, as `type_check` leaves one out."""
    return [
        note
        for note in parked_notes(payload)
        if not (ns := taken_up.dropped_namespace(note)) or ns in readable
    ]


async def _readable_namespaces(org: str, namespace: str, payload: dict[str, Any]) -> set[str]:
    """The namespaces of a parked page the caller may still read: the
    addressed one, and the others while they are in the caller's fan-out now.
    A page that names no other namespace skips the fan-out read."""
    from server.auth.fanout import resolve_fanout

    # Hits of the addressed namespace that carry no `namespace` (tier and
    # anchor rows) count as the addressed one.
    authorized = {"", namespace}
    rows = [*(payload.get("hits") or []), *(payload.get("omitted_scope") or [])]
    named = {str(h.get("namespace", "")) for h in rows}
    checked = payload.get("type_check") or {}
    named |= {
        *(payload.get("namespaces_searched") or []),
        *(payload.get("namespaces_skipped") or []),
        *checked.get("ranked_only", ()),
        *checked.get("skipped", ()),
        *(taken_up.dropped_namespace(note) for note in parked_notes(payload)),
    }
    if named <= authorized:
        return authorized
    try:
        mine = (await resolve_fanout(org)).namespaces
    except Exception as e:  # noqa: BLE001 — unresolved, the page narrows to the addressed namespace
        _degradations.partial("memory.search", "page_narrowed", e)
        log.warning("parked page: fan-out unresolved for %s/%s: %s", org, namespace, e)
        return authorized
    return (named & set(mine)) | authorized


async def flag_upstream(
    input: MemorySearchInput, hits: list[_MemorySearchHit], *, move: bool
) -> None:
    """Set each served row's upstream state (`upstream.notes_for_rows`), which its use
    guidance reads, and on a row a memory it rests on changed, `upstream_changed` and its
    newest change. With `move` such a row nobody holds is marked to move down as a row
    whose code changed is (`code_change.rank_down`). Rows of other namespaces are checked
    in their own namespace. A read for another time carries no note."""
    if input.as_of is not None or input.known_as_of is not None:
        return
    refs = {
        id(h): RowRef(*pg_validation.doc_key(h, input.namespace))
        for h in hits
        if h.source in ("fact", "anchor") and h._row_identity is not None and not is_shared_row(h)
    }
    if not refs:
        return
    found = await notes_for_rows(input.org, list(refs.values()), scope=request_scope())
    for h in hits:
        notes = found.get(refs[id(h)]) if id(h) in refs else None
        if notes is None:
            continue
        h._upstream_flag = notes.state
        flag = upstream_flag(notes)
        h.upstream_changed = True if flag else None
        h.upstream_change = flag
        unheld = flag is not None and not notes.held
        h._upstream_ranked_down = move and unheld
        if not move and unheld and h.score_components.get("named_match"):
            h._code_settled = True


async def _guided(
    input: MemorySearchInput,
    hits: list[_MemorySearchHit],
    *,
    parked: bool = False,
    same_parked_scope: bool = False,
    reviewed_only: bool = False,
    replacing_name: bool = False,
) -> list[_MemorySearchHit]:
    """`attach_search_guidance` over `hits`, with `flag_upstream` running beside the
    guidance's reads until the guidance awaits it before its per-row loop. The read is
    cancelled when the guidance fails or the pass is cancelled. A parked page's flagged rows
    keep their place (`move=False`)."""
    upstream = asyncio.create_task(flag_upstream(input, hits, move=not parked))
    try:
        return await attach_search_guidance(
            input,
            hits,
            parked=parked,
            same_parked_scope=same_parked_scope,
            reviewed_only=reviewed_only,
            replacing_name=replacing_name,
            upstream=upstream,
        )
    finally:
        upstream.cancel()
        await asyncio.gather(upstream, return_exceptions=True)


def mark_not_current(hits: list[_MemorySearchHit], caller: settled_first.Caller | None) -> None:
    """Mark each refuted or set-aside row, and each that `caller` ranks lower
    (`settled_first.mark`), to move below current rows of equal relevance, as a row whose
    code changed moves (`code_change.rank_down`, under the same setting): it stays findable.
    Read after the head read, which says the kind and the stage (`attach_stage`)."""
    for h in hits:
        h._kind_ranked_down = bool(record_kinds.pursuit(h.kind_state))
    settled_first.mark(hits, caller)


def move_stale(hits: list[Any], input: Any) -> list[Any]:
    """`hits` with each marked one (`code_change.rank_down`) moved down, its explanation
    rewritten with the score it is served with."""

    def can_rise(h: _MemorySearchHit) -> bool:
        return can_promote(input, h, by_name=bool(h.score_components.get("named_match")))

    # A row can gain a noise tag after the fact leg ordered it. Passing
    # that row on the way to a clean result would lift it in the process.
    if getattr(input, "demote_tags", None):
        hits = sorted(hits, key=lambda h: (code_change.below_the_floor(h), tag_demoted(input, h)))
    out = code_change.rank_down(hits, settings.memory_search_code_changed_places, can_rise=can_rise)
    moved = [h for h in out if code_change.moved_places(h)]
    for h in moved:
        # only fact rows are marked, and their explanation is `decorate_hits`' own:
        # cleared here, it is written again with the score the row is served with
        h.explanation = ""
    decorate_hits(moved, input=input)
    return out


def _kinds_first(
    hits: list[_MemorySearchHit], input: Any, work: dict[str, Any]
) -> list[_MemorySearchHit]:
    """`hits` with the rows of the request's `kinds_first` ahead of the others. Last of
    the steps that order rows: the window, the floors, the verdict and the stale-code move
    all read rank order. `work["kinds_first_served"]` counts the rows of those kinds."""
    tags = kind_tags(getattr(input, "kinds_first", None) or ())
    if not tags:
        return hits
    work["kinds_first_served"] = sum(of_kind(h, tags) for h in hits)
    return serve_kinds_first(hits, tags, keeps_served_place)


async def _current_hits(
    ctx: SearchContext,
    hits: list[_MemorySearchHit],
    caller: settled_first.Caller | None,
    *,
    replacing_name: bool = False,
) -> list[_MemorySearchHit]:
    input = ctx.input
    checked = await _guided(input, hits, replacing_name=replacing_name)
    checked, demoted = settled_first.demote_names(input, checked)
    if demoted:
        ctx.demoted_names.update(demoted)
        ctx.named_replacements.update(demoted)
    mark_not_current(checked, caller)
    return checked


async def _serving_window(
    ctx: SearchContext, final_hits: list[_MemorySearchHit]
) -> list[_MemorySearchHit]:
    """Apply the requested tiers and body length before checking current versions."""
    input = ctx.input
    decorate_hits(final_hits, input=input)
    recent, stale_recent = await _prepend_recent(
        final_hits, input, ctx.stale_versions, work=ctx.actual_work
    )
    anchored, stale_anchor = await _prepend_anchor(
        recent, input, ctx.stale_versions, work=ctx.actual_work
    )
    ctx.stale_dropped += stale_recent + stale_anchor
    return _apply_min_body_chars(anchored, input)


def _defer_demoted_replacements(
    ctx: SearchContext, hits: list[_MemorySearchHit]
) -> tuple[list[_MemorySearchHit], list[_MemorySearchHit]]:
    """A substitute can acquire a demotion after ranking. Reconsider it
    alongside the remaining candidates under the same limits."""
    if not ctx.named_replacements:
        return hits, []
    deferred = [h for h in hits if id(h) in ctx.named_replacements and tag_demoted(ctx.input, h)]
    if not deferred:
        return hits, []
    held = {id(h) for h in deferred}
    return [h for h in hits if id(h) not in held], deferred


def _return_candidates(
    ctx: SearchContext,
    hits: list[_MemorySearchHit],
    rows: list[_MemorySearchHit],
    deferred: list[_MemorySearchHit],
) -> tuple[list[_MemorySearchHit], list[_MemorySearchHit]]:
    """Return demoted substitutes to the pool of rows eligible to fill a vacancy."""
    if not deferred:
        return hits, rows
    held = {id(h) for h in deferred}
    ctx.final_hits = [h for h in ctx.final_hits if id(h) not in held]
    ctx.page_tail[:0] = deferred
    return [*deferred, *hits], [*deferred, *rows]


def _order_served_page(
    ctx: SearchContext,
    hits: list[_MemorySearchHit],
    capacity: int,
    rows: list[_MemorySearchHit],
) -> tuple[list[_MemorySearchHit], list[_MemorySearchHit]]:
    """Keep demoted names in the same order on both sides of the page boundary."""
    input = ctx.input
    cut: list[_MemorySearchHit] = []
    settled_first.restore_name_order(ctx, hits)
    hits = move_stale(hits, input)
    if rows:
        hits, cut = settled_first.cut_back(ctx, hits, capacity, rows)
    if input.demote_tags:
        settled_first.restore_name_order(ctx, ctx.page_tail)
        ctx.page_tail.sort(key=lambda h: tag_demoted(input, h))
    return hits, cut


async def _select_served_hits(
    ctx: SearchContext, run: _SearchRun, final_hits: list[_MemorySearchHit]
) -> tuple[list[_MemorySearchHit], bool, list[_MemorySearchHit]]:
    """Select and authorize the served rows while their retrieval excerpts are intact. Also
    whether a check left out a row of the window, and the rows that settled ones took the
    place of (`settled_first`)."""
    input = ctx.input
    window = await _serving_window(ctx, final_hits)
    # After the verdict, which read relevance, and the tiers and body floor, which cut
    # rows: a memory whose code or upstream changed is served lower, never left out. Every
    # pass reads its rows' upstream notes, which their guidance below reads, and marks
    # them as it marks a row whose code changed. A pass another search merges leaves the
    # move, marks and all, to that search, whatever it reads the query as. Under
    # chronological intent the search does not move such a row: it spends the mark, so no
    # merge moves it either (rows merged in from another search are its own to move). A
    # refuted or set-aside row, and one that is unsettled or applies elsewhere, is marked
    # and moved the same way.
    merged = input._merged_into_parent
    caller = await settled_first.caller_of(input)
    # A key match can be rejected on the head read. Count only the
    # surviving rows against the session cap when filling its place.
    replacements = ctx.named_replacements
    named = (
        bool(replacements)
        or ctx.actual_work.get("identifier_pinned")
        and any(h.score_components.get("named_match") for h in window)
    )
    rows = (
        []
        if merged or ctx.chronological_intent or named
        else await settled_first.rising(ctx, run, window, caller)
    )
    hits = await _current_hits(
        ctx, settled_first.beside(window, rows), caller, replacing_name=ctx.name_rejected
    )
    kept = {id(h) for h in hits}
    dropped = any(id(h) not in kept for h in window)
    cut: list[_MemorySearchHit] = []
    if not merged:
        hits, vacancies = settled_first.check_names(ctx, run, window, rows, hits)
        capacity = len(window)
        if replacements:
            # A live substitute can still fail the floor or head check.
            # The floor ran before this window was built.
            free = max(0, int(input.top_k) - len(hits) - vacancies)
            vacancies += min(len(replacements - kept), free)
            capacity = max(capacity, len(hits) + vacancies)
        dropped = dropped or vacancies > 0
        if ctx.chronological_intent:
            code_change.spend_marks(hits)
        else:
            hits, deferred = _defer_demoted_replacements(ctx, hits)
            vacancies += len(deferred)
            if named:
                rows = await settled_first.rising(ctx, run, hits, caller, vacancies=vacancies)
                if rows:
                    checked = await _current_hits(ctx, rows, caller, replacing_name=True)
                    hits, more = settled_first.check_names(
                        ctx, run, hits, rows, settled_first.beside(hits, checked)
                    )
                    vacancies += more
                    dropped = dropped or more > 0
            hits, rows = _return_candidates(ctx, hits, rows, deferred)
            hits, rows = settled_first.put_back(ctx, hits, rows, vacancies=vacancies)
            hits, cut = _order_served_page(ctx, hits, capacity, rows)
        # last: a row whose place either branch settled keeps it (`holds_place`)
        ctx.reader_order = list(hits)
        hits = _kinds_first(hits, input, ctx.actual_work)

    if input._serve_line is not None:
        # Before the verdict is settled and the taken-up copies are told: neither may rest
        # on an idea a pack does not print.
        served = len(hits)
        drop_unsettled(hits, input._repo_tags, surface="context_pack")
        dropped = dropped or len(hits) < served
    if input.recent_first or input.anchor_first:
        # A later page would serve the ranked copy of a tier's row again. Dropped last: the
        # session cap in `rising` counts the row by that copy, since a tier's hit names no session.
        shown = {hit_row_key(h, input.namespace) for h in hits}
        ctx.page_tail = [h for h in ctx.page_tail if hit_row_key(h, input.namespace) not in shown]
    await flag_replaced(input, hits)
    page = _defer_history(ctx, hits)
    return page, dropped or len(page) < len(hits), cut


async def _shape_final_hits(
    ctx: SearchContext, final_hits: list[_MemorySearchHit]
) -> tuple[tuple[int, int, int], list[str]]:
    """Expand and project the bodies after all verdict inputs have been read."""
    input = ctx.input
    namespaces = ctx.namespaces
    actual_work = ctx.actual_work
    _clock = ctx.clock
    expandable = _expandable_hits(final_hits, input)
    _unit_bodies = await _expand_unit_bodies(
        expandable, input, prefer_entities=list(ctx.effective_entity_filter)
    )
    _source_bodies = await _expand_source_bodies(
        expandable, input, prefer_entities=list(ctx.effective_entity_filter)
    )
    if _source_bodies != (0, 0):
        ctx.actual_work["source_bodies"] = _source_bodies[0]
        ctx.actual_work["source_bodies_over_budget"] = _source_bodies[1]
    grounded = await _apply_snippets(final_hits, input)
    if summaries_short := _apply_bodies(final_hits, input):
        actual_work["summaries_short"] = summaries_short
    _clock.mark("bodies")
    if grounded is None:
        grounded = _resolve_dates(final_hits, input)
    if _ground_relative_excerpts_enabled(input):
        actual_work["relative_excerpts_grounded"] = grounded

    # Say which namespaces were in scope (they already lead with the addressed one), and mark
    # every hit that came from a namespace other than the addressed one.
    _namespaces_searched = list(namespaces or [input.namespace])
    for _h in final_hits:
        _hns = str(getattr(_h, "namespace", "") or "")
        if _hns and _hns != input.namespace:
            _sc = dict(getattr(_h, "score_components", None) or {})
            _sc["foreign"] = 1.0
            _h.score_components = _sc

    actual_work.update(await _fill_optional_hit_fields(final_hits, input, _namespaces_searched))
    await _fill_entity_via(ctx, final_hits)
    return _unit_bodies, _namespaces_searched


async def _fill_entity_via(ctx: SearchContext, hits: list[_MemorySearchHit]) -> None:
    """Each served hit's `entity_via`, against its own namespace's identity, when some
    namespace widened an asked name. A hit's `entities` the legs did not select are
    point-read once, within the request's read scope, from the row the hit serves
    (`_row_identity`) in the namespace it is stored in (`stored_namespace`: a labelled
    row's shadow, while the hit names the target), or from its key's one row there when
    the hit does not name its writer; a failed read leaves `entity_via` unset."""
    asked = ctx.effective_entity_filter
    widened = {
        ns for ns, identity in ctx.identity_by_ns.items() if any(map(identity.widened, asked))
    }
    hits = [h for h in hits if (h.namespace or ctx.input.namespace) in widened]
    missing = [h for h in hits if h._row_entities is None and not h.entities]
    held: RowEntities = {}
    if missing:
        try:
            held = await row_entities(
                get_client(),
                org=ctx.input.org,
                namespaces=sorted(widened),
                keys=[h.memory_key for h in missing],
                scope=request_scope(),
            )
        except Exception as e:  # noqa: BLE001 — `entity_via` explains a hit, never fails it
            _degradations.partial("memory.search", "entity_via_unread", e)
            return
    for h in hits:
        ns = h.namespace or ctx.input.namespace
        writers = held.get((stored_namespace(h) or ns, h.memory_key), {})
        if h._row_entities is not None:
            entities = list(h._row_entities)
        elif h.entities:
            entities = h.entities
        elif h._row_identity is not None:
            entities = writers.get(h._row_identity, [])
        else:
            entities = next(iter(writers.values())) if len(writers) == 1 else []
        identity = ctx.identity_by_ns[ns]
        h.entity_via = next(
            (via for raw in asked if (via := identity.via(raw, entities)) is not None), None
        )


def _identity_block(ctx: SearchContext, hits: Sequence[_MemorySearchHit]) -> list[IdentityEntry]:
    """The `identity` entries of every searched namespace, each listing the names the
    namespace's legs bound; under a narrowed read scope each names only the stored names
    the served hits matched through (`entity_via`)."""
    several = len(ctx.identity_by_ns) > 1
    scope = request_scope()
    return [
        entry
        for ns, identity in ctx.identity_by_ns.items()
        for entry in identity.block(
            scope=scope,
            matched={
                h.entity_via
                for h in hits
                if h.entity_via and (h.namespace or ctx.input.namespace) == ns
            },
            bound=entities_for(ctx, ns),
            namespace=ns if several else None,
        )
    ]


def _build_search_output(
    ctx: SearchContext,
    run: _SearchRun,
    final_hits: list[_MemorySearchHit],
    _namespaces_searched: list[str],
    _unit_bodies: tuple[int, int, int],
    derived_aggregate: dict[str, Any] | None,
    calibration: RetrievalCalibration,
    abstain_verdict: tuple[bool, str, str],
) -> MemorySearchOutput:
    """Phase 23: the main-path response — hits, verdict, plan, budget and
    work counters, plus the reader block when asked for."""
    from server.memory.app.retrieval import chunk_share as _chunk_share

    input = ctx.input
    embedder = ctx.embedder
    search_budget = ctx.search_budget
    search_plan = ctx.search_plan
    actual_work = ctx.actual_work
    _clock = ctx.clock
    abstain, abstain_code, abstain_reason = abstain_verdict
    _output = MemorySearchOutput(
        top_k_ceiling=run.top_k_ceiling,
        stale_dropped=ctx.stale_dropped,
        namespaces_searched=_namespaces_searched,
        namespaces_skipped=run.namespaces_skipped,
        results=final_hits,
        below_threshold_dropped=ctx.below_threshold_dropped,
        chunk_share=_chunk_share(final_hits, int(getattr(input, "top_k", 0) or len(final_hits))),
        bodies_returned=_unit_bodies[0],
        bodies_elided=_unit_bodies[1],
        tokens_returned=_unit_bodies[2],
        degraded=_degradations.current(),
        identity=_identity_block(ctx, final_hits) or None,
        embedding_model=embedder.model_name,
        graph_seeds=run.graph_seeds,
        graph_neighbors_added=run.graph_neighbors,
        triples_extracted_from_query=len(ctx.query_triples),
        triples_matched=run.triples_matched,
        derived_aggregate=derived_aggregate,
        abstain=abstain,
        abstain_reason=abstain_reason,
        abstain_code=cast(
            Literal[
                "",
                "no_match",
                "below_threshold",
                "low_calibrated_confidence",
                "entity_absent",
                "page_expired",
            ],
            abstain_code,
        ),
        recipe=getattr(input, "recipe", "") or "",
        score_explanation=_explained(ctx),
        retrieval_confidence=calibration.confidence,
        retrieval_risk=cast(
            Literal["low", "medium", "high", "abstain"],
            calibration.risk,
        ),
        route_agreement=calibration.route_agreement,
        calibration_explanation=calibration.explanation,
        fallback_rounds_used=search_budget.rounds_used,
        fallback_budget_exhausted=search_budget.exhausted,
        fallback_elapsed_ms=search_budget.elapsed_ms(),
        retrieval_plan=search_plan.explain(),
        retrieval_cost_estimate=run.retrieval_cost_estimate,
        retrieval_work=_actual_work_payload(actual_work, search_budget, clock=_clock),
        term_leg=ctx.term_leg_status,
        type_check=None if ctx.type_scope is None else ctx.type_scope.answer(),
    )
    if ctx.type_scope is not None:
        # A copy of its own, which the reads beside the pass do not add to.
        _output._pass_type_check = ctx.type_scope.answer()
    if getattr(input, "render", "") == "reader":
        # in memory.ask's order, not `kinds_first`'s
        _output._reader_rows = tuple(ctx.reader_order or final_hits)
        _render_reader_block(_output, input)
    _output.set_expansion_phrases = len(ctx.set_expansion_phrases)
    return _output


def _explained(ctx: SearchContext) -> str:
    """The answer's `score_explanation`: the request's scoring, its plan and, under
    `entity_type`, how the type was applied (`TypeScope.explain`)."""
    said = f"{_score_explanation(ctx.input)}; plan={ctx.search_plan.explain()}"
    return said if ctx.type_scope is None else f"{said}; {ctx.type_scope.explain()}"


def _render_reader_block(out: MemorySearchOutput, input: MemorySearchInput) -> None:
    """Set the reader block of `out`'s rows for the search `input` settled, and how to read
    it; a row served short ends with the call that reads the rest."""
    from server.memory.app.ask.reader_render import (
        READER_EXCERPT_CHARS,
        reader_block,
        reader_instructions,
    )

    rows = [marked(h, READER_EXCERPT_CHARS) for h in out._reader_rows]
    out.reader_block, fenced = reader_block(rows, input.query, namespace=input.namespace)
    out.reader_instructions = reader_instructions(fenced=fenced)


def render_reader_block_again(out: MemorySearchOutput) -> None:
    """`out.reader_block`, when the search rendered one, rendered again from its rows as
    their labels read now: a label set after the search is in the block too."""
    if out.reader_block and out._settled_input is not None:
        _render_reader_block(out, out._settled_input)


async def finish_beside(ctx: SearchContext, output: MemorySearchOutput) -> None:
    """Join the reads of other namespaces the pass made beside its own, whose hits `output`
    answers apart from its results: the taken-up ones and the caller's private notes."""
    await gather_or_cancel(taken_up.finish(ctx, output), private.finish(ctx, output))
    if ctx.input.snippet_chars is not None and ctx.input.bodies in ("full", "excerpt"):
        # The side reads have spent their deadline. Score only what they returned.
        hits = [*output.taken_up_results, *output.private_results]
        await _apply_snippets(hits, ctx.input, read_clipped=False)
        _apply_bodies(hits, ctx.input)
    private.name_home(output)


async def _finish_search_output(
    ctx: SearchContext, _output: MemorySearchOutput, final_hits: list[_MemorySearchHit]
) -> None:
    """Phase 24: the response's side channels — candidate count and optional
    page handle, pending-extraction count, trace log, disclosure/exposure,
    the run hint and the scratchpad."""
    input = ctx.input
    embedder = ctx.embedder
    search_budget = ctx.search_budget
    # The handle costs one small insert and is made only when asked for and when there is
    # a tail to serve.
    # A row a retry added is outside the pool's count, and `omit_below_threshold` may have
    # taken it off the page: count the page as it was before.
    page = ctx.unomitted_page or final_hits
    parked_total = max(int(ctx.candidates_total), len(page))
    unreadable = len(ctx.omitted_page) - (ctx.below_threshold_dropped or 0)
    _output.candidates_total = parked_total - unreadable
    _output._parked_candidates_total = parked_total
    _output._counted_notes = private.counted(ctx, page)
    # What a caller re-renders the reader block with, or credits a merged pass with.
    _output._settled_input = input
    # What the reads beside this pass add to (`finish_beside`), for `searched`.
    _output._looked = ctx.looked
    _output._omit_choice = bool(input.omit_below_threshold)
    # The rows left out of the answer, which a later page or a reply cut's page counts.
    _output._omitted_rows = ctx.omitted_page
    if getattr(input, "_merged_into_parent", False):
        # Only this pass's hits reach the caller, through the parent that merges them: the
        # page, the trace log, the exposure record and the hints are the parent's.
        return
    # A consistency retry can replace its parent with readable hits, including ones
    # omitted for relevance. Otherwise the parent records the search and its possible gap.
    if input._pass_depth and not (_output.results or _output.below_threshold_dropped):
        return
    if getattr(input, "paging", False) and ctx.page_tail:
        try:
            from server.memory.app import search_pages as _pages

            # A head read that fails here changes nothing on this page: the tail is parked
            # without the head each hit was served on, so its pages name the note.
            with _degradations.scoped():
                read = await attach_search_guidance(
                    input, [*ctx.page_tail, *ctx.omitted_tail], snapshot_only=True
                )
                tail_degraded = _degradations.current()
            # A left-out row passes the same head read; the page keeps its scope alone.
            left_out = [h for h in read if input.omit_below_threshold and h.below_threshold]
            tail = [h for h in read if not (input.omit_below_threshold and h.below_threshold)]
            if tail:
                tail, history = _history_tail(input, _output.results, tail)
                _content = _pages.encode_page(
                    query=input.query,
                    top_k=int(input.top_k),
                    candidates_total=parked_total,
                    tail=tail,
                    first_page=_output.results,
                    namespaces_searched=_output.namespaces_searched,
                    namespaces_skipped=_output.namespaces_skipped,
                    degraded=[*ctx.pool_degraded, *tail_degraded],
                    reviewed_only=input.reviewed_only,
                    date_window=date_window.parked_window(input),
                    tag_filter=parked_tag_filter(input),
                    entity_type=input.entity_type,
                    type_check=_output._pass_type_check,
                    demote_tags=input.demote_tags,
                    counted_notes=_output._counted_notes,
                    tier_stopped=ctx.looked.tier_stopped,
                    omit_below_threshold=bool(input.omit_below_threshold),
                    omitted=[*_output._omitted_rows, *left_out],
                    extra={**history, "source_filter": _source_filters(input)},
                )
                _blob_key = await _pages.store_page(
                    get_client(), **_pages.page_owner(input), content=_content
                )
                _output.next_page = _pages.make_handle(_blob_key, 0)
                if positions := set(history.get("answer_positions") or ()):
                    _output._history_base = _blob_key
                    _output._page_positions = {
                        i: h
                        for i, h in enumerate(_output.results)
                        if i in positions or h.superseded_by
                    }
            _output.retrieval_work["page_tail_rows"] = len(tail)
        except Exception as e:  # noqa: BLE001 — a page handle is a courtesy, never a failure
            _degradations.partial("memory.search", "next_page_dropped", e)
            log.warning("memory.search page handle not stored (fail-open): %s", e)
    try:
        from server.memory.app.pending_disclosure import pending_extraction as _pending

        _output.pending_extraction = await _pending(
            org=input.org,
            namespace=input.namespace,
            agent=getattr(input, "agent", "*"),
            user_id=getattr(input, "user_id", None),
        )
    except Exception as exc:  # noqa: BLE001 — a disclosure count: 0, named in degraded
        _degradations.partial("memory", "pending_count_unread", exc)
        _output.pending_extraction = 0
    _schedule_trace_log(
        input, _output, embedder, search_budget.elapsed_ms(), query_vec=ctx.query_vec
    )
    _record_gap_miss(input, _output)
    _disclose_and_expose(ctx, _output)
    await finish_beside(ctx, _output)
    if _output.results:
        from server.memory.api.models_common import run_next_hint

        _output.next = run_next_hint(input.run_id)
    await _attach_scratchpad(input, _output)


# The fields that narrow a memory.search to part of the namespace.
_HARD_FILTERS = (
    "user_id",
    "exclude_keys",
    "min_similarity",
    "min_body_chars",
    "category",
    "session_id",
    "session_ids",
    "run_id",
    "agent",
    "memory_type",
    "tags",
    "exclude_tags",
    "scope",
    "legs",
    "reviewed_only",
    "since",
    "until",
    "entity_type",
)


def _record_gap_miss(input: MemorySearchInput, output: MemorySearchOutput) -> None:
    """A search that abstained or answered at high retrieval risk is a knowledge-gap
    miss, when the caller invoked memory.search itself and it read the namespace-wide rows
    with no hard filter, under a whole-namespace token. A degraded answer, or one with
    writes still waiting for extraction, is not one."""
    from server.knowledge.app.gaps import filtered, reads_whole_namespace, record_miss
    from server.knowledge.domain.gaps import memory_missed, unsettled
    from server.settings import settings

    if not settings.knowledge_gaps_enabled:
        return
    if not memory_missed(output.abstain, output.retrieval_risk) or output.namespaces_skipped:
        return
    # A governed definition answers the query, and a leg that did not report complete or
    # empty (off included) may have held one.
    if output.term_leg not in ("complete", "empty") or any(h.governed for h in output.results):
        return
    if unsettled(
        degraded=output.degraded,
        pending_extraction=output.pending_extraction,
        stale_dropped=output.stale_dropped,
    ):
        return

    # A namespace's retrieval defaults are not the caller narrowing the search, and soft
    # tags or a soft category (a `role` becomes a soft tag) only boost rows.
    skip = set(input._namespace_defaults_applied)
    if input.tags_soft:
        skip.add("tags")
    if input.category_soft:
        skip.add("category")
    if filtered(input, [f for f in _HARD_FILTERS if f not in skip]) or not reads_whole_namespace():
        return
    record_miss(
        op="memory.search",
        org=input.org,
        namespace=input.namespace,
        query=input.query,
    )


async def _attach_scratchpad(input: Any, output: Any) -> None:
    """The identity's working-memory blocks ride the response when the call named a session or
    a run. Fail-open: a read error leaves the field empty, never the search failed."""
    if not (getattr(input, "session_id", None) or getattr(input, "run_id", None)):
        return
    try:
        from server.memory.app import scratchpad as _sp
        from server.settings import settings as _s

        blocks = await _sp.load(
            input.org,
            input.namespace,
            getattr(input, "agent", ""),
            getattr(input, "user_id", None),
            getattr(input, "session_id", None),
            getattr(input, "run_id", None),
            max_chars=int(_s.memory_scratchpad_max_chars),
        )
    except Exception as e:  # noqa: BLE001 — a missing note must not fail a search
        _degradations.partial("memory.search", "scratchpad_unread", e)
        log.debug("scratchpad load skipped: %s", e)
        return
    if blocks is None:
        return
    output.scratchpad = blocks.rendered
    output.scratchpad_blocks = blocks.block_count

"""memory.search page handles — the rest of the ranked pool, parked once and
served by handle.

A search fuses a pool of `pool_top_k` candidates and cuts it to `top_k`.
Without a handle the caller sees the top of a list and cannot tell whether it
is the whole list (most searches return exactly `top_k` rows). A reader that
can page past the retriever's first cut is no longer capped by it.

Re-running the ANN legs with an offset would not give a second page: ANN
results are not stable across calls and a search is paid again. Instead the
ranked tail past `top_k` is serialized once into `loom.context_blobs` (the
store `context.offload` already uses: ZSTD, TTL, namespace-scoped) and the
response carries `candidates_total` and a `next_page` handle. A later
`memory.search(page=<handle>)` reads the parked list, serves the next slice
and hands back the handle for the slice after that. Pages are stable, cost
one keyed read once the insert has flushed, and stay inside the read scope the first call resolved.

Handle format: `page/<sha256 prefix>@<offset>`. The blob's JSON is
`{"v": 2, "query": ..., "top_k": ..., "candidates_total": ...,
"namespaces_searched": [...], "namespaces_skipped": [...], "hits": [...]}`
where `hits` is the tail in rank order, each a `_MemorySearchHit` dump, and
the namespace lists are the first call's, so every page says what it covers.
A hit is stored without its `unlinked` label, which is not a link state: the
page that serves it labels it again (`unparked`, and `attach_search_guidance`
after its own code read). A later page carries no `code_changed_since` or
`code_moved` for a fact hit. It shows a link state only when its own code read
found one, and otherwise the hit's guidance reads the code state `unknown` or
`not_applicable`.

A reply budget's cut of a `memory.search` answer parks the hits it dropped as a page of
the same version (`memory_search_parker`, `park_cut_hits`): the cut's `cut.next` reads it
as any page is read, with no retrieval, and each later cut of a page parks its own
dropped hits again. Such a page says so (`reply_cut`): the call that answered recorded
every hit of its answer as served, so a page of them records none again.

A search whose vector search of the question ended at a tier parks the namespaces it ended
before (`tier_stopped`), which the memory leg of every page names as the first call's did.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import nullcontext
from datetime import timedelta
from typing import TYPE_CHECKING, Any, NamedTuple, TypedDict

from server.core.ch import get_client, sequential_reads
from server.core.ch_writes import unawaited_insert_settings
from server.core.datetimes import naive_utc_now
from server.core.read_envelope import NextCall
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import READ_SCOPE_KEY, stored_read_scope
from server.memory.api.models_trust import PEOPLE_SERVED
from server.memory.domain.code_change import UNLINKED
from server.memory.domain.search_types import (
    PageFilters,
    ParkedLabelRow,
    RankedHistory,
    RowKey,
    RowLabel,
    SupersededMatch,
    hit_row_key,
    is_shared_row,
)
from server.memory.store.sql import read_your_writes_enabled
from server.observability import degradations
from server.settings import settings

if TYPE_CHECKING:
    from pydantic import BaseModel

    from server.auth.jwt import AuthInfo
    from server.memory.api.models_search import (
        MemorySearchInput,
        MemorySearchOutput,
        TypeCheck,
        _MemorySearchHit,
    )

PAGE_PREFIX = "page/"
_PAGE_DIGITS = 20
# The `memory.search` ranked tail. A search a reply budget cut parks its dropped hits as
# another version (`loom_search.parked`); a reader of one version answers another as an
# unknown handle.
PAGE_VERSION = 2
PAGE_VERSION_REFS = 3
# A parked page as `read_page` reads it: (blob key, offset, page).
ParkedPage = tuple[str, int, dict[str, Any]]
# Why a page answers empty with `abstain_code` `page_expired`, and the reason of the
# `<op>: page_expired` note an op's empty page writes in `degraded` (`note_page_expired`).
PAGE_EXPIRED_REASON = (
    "page handle is unknown, not yet flushed, or has expired; run the search again"
)
# What an op's page notes in `degraded` for the parked hits it does not serve
# (`read_op_page`), and what an op's page that is unknown, not yet stored or expired notes
# or abstains with.
CHANGED_SINCE_PAGE = "changed_since_page"
PAGE_EXPIRED = "page_expired"


def split_tail(pool: list[Any], final: list[Any]) -> tuple[int, list[Any]]:
    """(distinct candidates in the pool, the ranked tail not served).

    The pool may hold the same row more than once (several legs found it);
    the count is by distinct row so "20 of 124" means 124 memories. The tail
    is every pool row absent from the served block, best rank first."""
    served = {hit_row_key(h) for h in final}
    seen: set[RowKey] = set()
    distinct: list[Any] = []
    for h in sorted(pool, key=lambda x: float(getattr(x, "rank_score", 0.0) or 0.0), reverse=True):
        k = hit_row_key(h)
        if k in seen:
            continue
        seen.add(k)
        distinct.append(h)
    tail = [h for h in distinct if hit_row_key(h) not in served]
    return len(seen | served), tail


# The hit fields a page derives on every read and never parks: the audience label is the
# reading request's (`hit_labels.label_memory_hits`, from the ops that serve the page), and
# a decision's people are its active record's, read with the class they are served under.
_DERIVED = frozenset(
    {
        *PEOPLE_SERVED,
        "audience_label",
        "use_guidance",
        "said_by",
        "stage",
        "fact_scope",
        "fact_branch",
        "fact_scope_label",
        "fact_scope_ended",
        "private",
        "private_to",
        "names_replaced",
        "names_replaced_more",
        "upstream_changed",
        "upstream_change",
    }
)


def parked_row(hit: Any) -> dict[str, Any]:
    """A hit as a page stores it, with what a later page's checks read, off the wire: the
    row's identity, which tells a shared definition, and the namespace it is in where that
    is not the hit's, its tags, which shape its body and kind, the label columns of a row
    with no head of its own, the row's version, and the identity of a passage. A check of
    the row's digest cannot attest that passage. `code_state` holds a link state or none: a
    build that serves the page may not know another value. What a later page derives again
    (the use guidance, `said_by`, `stage`, the scope, whether it is a private note, what it
    names of a replaced decision, a decision's people and the audience label) is not
    stored, and neither is the class a hit was served under with the people of a copied
    decision record."""
    if not hasattr(hit, "model_dump"):
        return {key: value for key, value in dict(hit).items() if key not in _DERIVED}
    out: dict[str, Any] = hit.model_dump(exclude=set(_DERIVED))
    if getattr(hit, "_served_class", ""):
        # Served under the class of a copied decision record, with its people: the page
        # stores the row's class, which its head check reads.
        out["source_class"] = hit.source_class
    # A reply cut can park results after their explanations were hidden.
    # A continuation still needs the basis for the match and its warning.
    if "score_components" not in out:
        scores = getattr(hit, "score_components", {}) or {}
        if marks := {
            k: scores[k] for k in ("named_match", "identifier_lift", "below_floor") if k in scores
        }:
            out["score_components"] = marks
    if getattr(hit, "_kept_warning", False):
        out["kept_warning"] = True
    if basis := getattr(hit, "_named_basis", ""):
        out["named_basis"] = basis
    if floor := getattr(hit, "_named_floor", ""):
        out["named_floor"] = floor
    if out["code_state"] == UNLINKED:
        out["code_state"] = ""
    if getattr(hit, "_row_identity", None) is not None:
        out["row_identity"] = list(hit._row_identity)
    # Where a later page's head read finds the row: kept when it is not the hit's
    # namespace, as for a labelled row stored in its target's derived shadow.
    if (stored := getattr(hit, "_row_namespace", "")) and stored != out.get("namespace"):
        out["row_namespace"] = stored
    if getattr(hit, "_row_tags", None) is not None:
        out["row_tags"] = list(hit._row_tags)
    # What a later page tests the reading caller's label condition against, for a row
    # with no head of its own (`guidance._label_denied`).
    if (label := getattr(hit, "_row_label", None)) is not None:
        out["row_label"] = [label[0], list(label[1]), list(label[2])]
    if getattr(hit, "_row_chunk", None) is not None:
        out["row_chunk"] = list(hit._row_chunk)
    if getattr(hit, "_row_version", 0):
        out["row_version"] = int(hit._row_version)
    # The head read may have timed out, so the digest the search row served stands in: a
    # continuation tells a body replaced at the same revision from the one served. Under
    # the Postgres authority it is the hash `pg_validation.doc_sha256` sends for the first
    # page, so a later page's head read drops the document of a commit the authority lost.
    served = hit._guidance_content_sha256
    # A folded chunk with a known parent keeps the hash of the whole
    # value, even when the optional head read returned no row. A passage
    # can also have raised a shared fact's score without changing its hash.
    if not served and (
        (not hit._chunk_typed and (hit._row_chunk is None or is_shared_row(hit)))
        or (hit._chunk_typed and hit._row_fact is not None)
    ):
        served = hit._row_content_sha256
    if served:
        out["guidance_content_sha256"] = served
    if getattr(hit, "_chunk_typed", False):
        out["chunk_typed"] = True
    if fact := getattr(hit, "_row_fact", None):
        out["row_fact"] = list(fact)
    if match := getattr(hit, "_superseded_match", None):
        out["superseded_match"] = [list(match.row), match.similarity, match.weak]
    return out


def unparked(row: dict[str, Any]) -> _MemorySearchHit | None:
    """A parked row back as a hit, with what `parked_row` kept off the wire and labelled
    `unlinked` as a search labels one (`code_link_reads.unlinked`), and without a
    decision's people; None for a row this build cannot read."""
    from server.memory.api.models_search import _MemorySearchHit
    from server.memory.app.code_link_reads import unlinked

    r = dict(row)
    r.pop("use_guidance", None)
    # A page parked by a build that stores a decision's people holds them as its first
    # page read them. Every page reads the record again, and one whose read fails serves
    # none, never those under the row's class.
    for name in PEOPLE_SERVED:
        r.pop(name, None)
    identity, chunk = r.pop("row_identity", None), r.pop("row_chunk", None)
    stored = str(r.pop("row_namespace", "") or "")
    row_tags = r.pop("row_tags", None)
    label = r.pop("row_label", None)
    row_version = int(r.pop("row_version", 0) or 0)
    chunk_typed = bool(r.pop("chunk_typed", False))
    fact = r.pop("row_fact", None)
    match = r.pop("superseded_match", None)
    digest = str(r.pop("guidance_content_sha256", "") or "")
    warned = r.pop("kept_warning", False) is True
    basis = str(r.pop("named_basis", "") or "")
    floor = str(r.pop("named_floor", "") or "")
    try:
        hit = _MemorySearchHit.model_validate(r)
    except Exception as exc:  # noqa: BLE001 — a row this build cannot read is skipped
        degradations.partial("memory.search", "parked_row_dropped", exc)
        return None
    if identity is not None:
        hit._row_identity = tuple(identity)
    hit._row_namespace = stored
    if chunk is not None:
        hit._row_chunk = tuple(chunk)
    if row_tags is not None:
        hit._row_tags = tuple(str(t) for t in row_tags)
    if label is not None:
        hit._row_label = _row_label(label)
    hit._row_version = row_version
    hit._chunk_typed = chunk_typed
    if fact is not None:
        match fact:
            case [str(kind), str(status), str(source), bool(verified)]:
                hit._row_fact = kind, status, source, verified
            case _:
                return None
    if match is not None:
        row_key, similarity, weak = match
        hit._superseded_match = SupersededMatch(RowKey(*row_key), similarity, weak)
    hit._guidance_content_sha256 = digest
    hit._kept_warning = warned
    hit._named_basis = basis
    hit._named_floor = floor
    if unlinked(hit):
        hit.code_state = UNLINKED
    return hit


def history_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the write time of an earlier answer to check if its branch has since merged."""
    out: dict[str, Any] = {}
    for key in (
        "namespace",
        "memory_key",
        "row_identity",
        "row_namespace",
        "row_label",
        "source",
        "memory_type",
        "below_threshold",
        "kept_warning",
        "distance",
        "similarity",
        "created_at",
        "version",
        "status",
        "source_class",
        "verified",
        "governed",
        "row_version",
        "row_chunk",
        "chunk_typed",
        "row_fact",
        "row_tags",
        "guidance_content_sha256",
        "named_basis",
        "named_floor",
        "superseded_by",
    ):
        if key in row:
            out[key] = row[key]
    if row.get("score_components", {}).get("named_match"):
        out["score_components"] = {"named_match": 1.0}
    return out


def first_page_row(hit: Any, *, history: bool = False) -> dict[str, Any]:
    """What a page keeps of a hit of the first page, without its text, so a later page
    counts the rows its caller reads: the namespace, identity and source the namespace and
    read scope checks take, and the key, the namespace the row is in where that is not
    the hit's and the label columns of a row with no head of its own, which the label test
    takes (`guidance.label_withheld`)."""
    out: dict[str, Any] = {
        "namespace": hit.namespace,
        "row_identity": hit._row_identity,
        "source": hit.source,
        "memory_key": hit.memory_key,
    }
    if history:
        out.update(history_row(parked_row(hit)))
    if (stored := getattr(hit, "_row_namespace", "")) and stored != hit.namespace:
        out["row_namespace"] = stored
    if (label := getattr(hit, "_row_label", None)) is not None:
        out["row_label"] = [label[0], list(label[1]), list(label[2])]
    return out


def label_row(row: Mapping[str, Any]) -> ParkedLabelRow | None:
    """A row as `parked_row` or `first_page_row` stores it, as a later page's label test
    reads it (`guidance.label_withheld`); None for a row kept without its key. Read off the
    dict: a page tests every row it stores, and builds a hit only for the rows it serves."""
    if not (key := row.get("memory_key")):
        return None
    identity, label = row.get("row_identity"), row.get("row_label")
    return ParkedLabelRow(
        namespace=str(row.get("namespace") or ""),
        memory_key=str(key),
        source=str(row.get("source") or "fact"),  # a hit's default
        _row_identity=None if identity is None else tuple(map(str, identity)),
        _row_namespace=str(row.get("row_namespace") or ""),
        _row_label=None if label is None else _row_label(label),
    )


def _omitted_scope_row(hit: Any) -> dict[str, Any]:
    """Store a flagged hit's scope with the fields the next reader's list check needs."""
    if isinstance(hit, dict):
        return hit
    row = first_page_row(hit)
    for field in ("parent_memory_key", "agent", "user_id"):
        if value := getattr(hit, field, ""):
            row[field] = value
    return row


def _row_label(stored: Sequence[Any]) -> RowLabel:
    return int(stored[0]), tuple(map(str, stored[1])), tuple(map(str, stored[2]))


def encode_page(
    *,
    query: str,
    top_k: int,
    candidates_total: int,
    tail: list[Any],
    namespaces_searched: list[str],
    namespaces_skipped: list[str],
    first_page: Sequence[Any] = (),
    degraded: Sequence[str] = (),
    reviewed_only: bool = False,
    date_window: list[str | None] | None = None,
    tag_filter: list[Any] | None = None,
    entity_type: str | None = None,
    type_check: TypeCheck | None = None,
    demote_tags: Sequence[str] = (),
    reply_cut: bool = False,
    counted_notes: Sequence[str] = (),
    op: str = "",
    extra: Mapping[str, Any] | None = None,
    tier_stopped: Sequence[str] = (),
    omit_below_threshold: bool | None = None,
    omitted: Sequence[Any] = (),
) -> str:
    """`degraded`: the notes of the ranking and of the read that recorded the tail's
    heads, which each page names. `reviewed_only`: the search kept reviewed rows only, so
    every page of it checks its rows again; the key is written only then. `date_window`:
    the `since` and `until` the tail was kept inside (`parked_window`), written only when
    the search named one. `tag_filter`: the hard tag filter the tail was kept by, as
    `[tags, match, exclude]`, null without one; the key is on every page, so a page
    without it was parked by a build that stored no filter. `entity_type`: the type the
    tail was kept by, as the search spelled it, written only when it named one.
    `type_check`: how that type applied where the tail's rows were searched, which each
    page answers again; written only with a type. `reply_cut`: the tail is the hits a
    reply budget cut from an answer whose call recorded them as served
    (`served_reads.search_keys`); the key is written only then.
    `counted_notes`: the private notes `candidates_total` counts
    (`MemorySearchOutput._counted_notes`), written only when there are any. `op`: the op
    other than `memory.search` whose answer the hits were cut from, which alone serves the
    page (`read_op_page`); written only then.
    `extra`: what that op keeps beside the hits, each under its own key.
    `tier_stopped`: the namespaces the vector search of the question ended before at a tier
    (`Looked.tier_stopped`), written only when there are any. `omit_below_threshold`:
    whether the answer left the flagged hits out, which a page whose call says nothing
    does too; absent from an op's own page and from one parked before it was stored.
    `omitted`: the rows it left out, kept as first-page rows are, without their text, so a
    later page counts the ones its caller reads; a row a page already keeps that way is kept
    as it is. Written only when there are any."""
    hits = [parked_row(h) for h in tail]
    page: dict[str, Any] = {
        "v": PAGE_VERSION,
        "query": query,
        "top_k": int(top_k),
        "candidates_total": int(candidates_total),
        "namespaces_searched": namespaces_searched,
        "namespaces_skipped": namespaces_skipped,
        "hits": hits,
        READ_SCOPE_KEY: stored_read_scope(request_scope()),
    }
    # Scope metadata lets later pages count the original hits without keeping their text; the
    # key is always present, so a page without it was parked before it existed.
    answers = set((extra or {}).get("answer_positions") or ())
    page["first_page_scope"] = [
        first_page_row(hit, history=bool(answers) and (i in answers or bool(hit.superseded_by)))
        for i, hit in enumerate(first_page)
    ]
    if degraded:
        page["degraded"] = list(degraded)
    if reviewed_only:
        page["reviewed_only"] = True
    if date_window is not None:
        page["date_window"] = date_window
    page["tag_filter"] = tag_filter
    if entity_type is not None:
        page["entity_type"] = entity_type
    if type_check is not None:
        page["type_check"] = type_check.model_dump(mode="json")
    if demote_tags:
        page["demote_tags"] = list(demote_tags)
    if reply_cut:
        page["reply_cut"] = True
    if omit_below_threshold is not None:
        page["omit_below_threshold"] = omit_below_threshold
    if omitted:
        page["omitted_scope"] = [_omitted_scope_row(row) for row in omitted]
    if counted_notes:
        page["counted_notes"] = list(counted_notes)
    if op:
        page["op"] = op
    if tier_stopped:
        page["tier_stopped"] = list(tier_stopped)
    for key, value in (extra or {}).items():
        page.setdefault(key, value)
    return json.dumps(
        page,
        ensure_ascii=False,
        separators=(",", ":"),
    )


async def park_cut_hits(
    *,
    dropped: Sequence[Any],
    first_page: Sequence[Any],
    input: MemorySearchInput,
    query: str,
    candidates_total: int,
    namespaces_searched: list[str],
    namespaces_skipped: list[str],
    filters: PageFilters,
    degraded: Sequence[str],
    counted_notes: Sequence[str],
    type_check: TypeCheck | None,
    tier_stopped: Sequence[str],
    omit_below_threshold: bool | None,
    omitted: Sequence[Any] = (),
) -> NextCall:
    """Park the hits a reply budget's cut dropped from a `memory.search` answer to `input`,
    after the `first_page` it kept, as a page of their own under the input's identity, with
    every key a searched tail's page holds; the call that reads it. A page that cannot be
    stored raises: the fit cuts the reply with no `next`, saying so in `degraded`
    (`reply_budget.CUT_NEXT_DROPPED`). The call is `input` as sent, a null included as
    `read_envelope.offset_next` keeps one, with the page's handle, so the page serves every
    parked hit (`top_k`) shaped as the first answer was (`bodies`). Each parked row keeps
    what a page's checks read: its identity, version and chunk (`parked_row`). The page
    says it holds a cut's hits (`reply_cut`), which the answer's call recorded as served."""
    content = encode_page(
        query=query,
        top_k=int(input.top_k),
        candidates_total=candidates_total,
        tail=list(dropped),
        first_page=first_page,
        namespaces_searched=namespaces_searched,
        namespaces_skipped=namespaces_skipped,
        degraded=degraded,
        reviewed_only=filters.reviewed_only,
        date_window=filters.date_window,
        tag_filter=filters.tag_filter,
        entity_type=filters.entity_type,
        type_check=type_check,
        demote_tags=filters.demote_tags,
        reply_cut=True,
        counted_notes=counted_notes,
        tier_stopped=tier_stopped,
        omit_below_threshold=omit_below_threshold,
        omitted=omitted,
    )
    key = await store_page(
        get_client(),
        **page_owner(input),
        content=content,
        summary="memory.search reply budget cut",
    )
    sent = input.model_dump(mode="json", exclude_unset=True)
    arguments = {k: v for k, v in sent.items() if k != "page"}
    return NextCall(op="memory.search", arguments={**arguments, "page": make_handle(key, 0)})


def memory_search_parker(
    result: Any, auth: AuthInfo | None, input: BaseModel
) -> Callable[[list[Any], int], Awaitable[NextCall | None]]:
    """The transport's parker factory for `memory.search` (`reply_budget.PARKERS`), over the
    handler's answer, the caller and the input the handler ran on. Its parker parks the hits
    a cut drops, read from the answer's models by position (`park_cut_hits`), under the
    filters the answer's rows were kept by: a page's own (`_page_filters`), which its call
    need not send again, else the search's, with the type check of the pass that ranked
    them (`_pass_type_check`), as a page of the ranked tail holds it. It names no page with
    nothing dropped (the answer names the rest of its list in `next_page`), for an answer
    at another time, whose rows a page read today cannot serve, and for items that are not
    the answer cut."""

    async def park(dropped: list[Any], kept: int) -> NextCall | None:
        # The search modules import this one for their pages.
        from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput
        from server.memory.app.search import date_window, output

        if not dropped or not isinstance(result, MemorySearchOutput):
            return None
        if not isinstance(input, MemorySearchInput) or input.as_of or input.known_as_of:
            return None
        if kept + len(dropped) != len(result.results):
            return None
        filters = result._page_filters or PageFilters(
            input.reviewed_only,
            date_window.parked_window(input),
            output.parked_tag_filter(input),
            input.entity_type,
            tuple(input.demote_tags),
        )
        total = result._parked_candidates_total
        return await park_cut_hits(
            dropped=result.results[kept:],
            first_page=result.results[:kept],
            input=input,
            query=result._page_query if result._page_filters is not None else input.query,
            candidates_total=result.candidates_total if total is None else total,
            namespaces_searched=result.namespaces_searched,
            namespaces_skipped=result.namespaces_skipped,
            filters=filters,
            degraded=degradations.current(),
            counted_notes=result._counted_notes,
            type_check=result._pass_type_check,
            tier_stopped=result._looked.tier_stopped,
            omit_below_threshold=result._omit_choice,
            omitted=result._omitted_rows,
        )

    return park


# What an op that answers from a memory search keeps beside the hits a cut parks, read
# from the answer and the items it kept: (answer, kept) -> the page's extra keys.
ExtraOf = Callable[[Any, int], Mapping[str, Any]]
# (dropped items as sent, items kept) -> the call that reads the dropped ones
HitParker = Callable[[list[Any], int], Awaitable[NextCall | None]]


def hit_list_parker(
    op: str, items: str, query_field: str, extra_of: ExtraOf | None = None
) -> Callable[[Any, AuthInfo | None, BaseModel], HitParker]:
    """The transport's parker factory (`reply_budget.PARKERS`) for `op`, an op that builds
    each item of its answer's list `items` from a memory search hit, which the answer keeps
    in its private `_hits`, one per item and in the same order. Its parker parks the hits
    of the items a cut drops as a page of this version (`park_op_hits`), under the query
    `query_field` of the call's input names, with what `extra_of` reads from the answer
    beside them, and for an answer that is itself a page, the notes its page carried
    (the answer's `_page_notes`). It names no page with nothing dropped, or for items that
    are not the answer cut."""

    def factory(result: Any, auth: AuthInfo | None, input: BaseModel) -> HitParker:
        async def park(dropped: list[Any], kept: int) -> NextCall | None:
            listed = getattr(result, items, None)
            hits = list(getattr(result, "_hits", None) or [])
            if not dropped or listed is None or len(hits) != len(listed):
                return None
            if kept + len(dropped) != len(listed):
                return None
            return await park_op_hits(
                op=op,
                input=input,
                query=str(getattr(input, query_field, "") or ""),
                dropped=hits[kept:],
                first_page=hits[:kept],
                extra=extra_of(result, kept) if extra_of is not None else None,
                degraded=getattr(result, "_page_notes", None),
            )

        return park

    return factory


async def park_op_hits(
    *,
    op: str,
    input: BaseModel,
    query: str,
    dropped: Sequence[Any],
    first_page: Sequence[Any],
    extra: Mapping[str, Any] | None = None,
    degraded: Sequence[str] | None = None,
) -> NextCall:
    """Park the hits a reply budget's cut dropped from `op`'s answer to `input`, after the
    `first_page` it kept, as a page of this version under the input's identity, marked as
    `op`'s (`read_op_page`) and as a cut's (`reply_cut`), whose call recorded them as
    served; the call that reads it: `input` as sent, with the page's handle in its `page`.
    The page carries `degraded`, the notes of the answer the hits were ranked in: the
    request's own for a first answer (None), the ones its page carried for a page. A page
    that cannot be stored raises: the fit cuts the reply with no `next`, saying so in
    `degraded` (`reply_budget.CUT_NEXT_DROPPED`)."""
    named = sorted({str(getattr(hit, "namespace", "") or "") for hit in dropped} - {""})
    content = encode_page(
        query=query,
        top_k=len(dropped),
        candidates_total=len(first_page) + len(dropped),
        tail=list(dropped),
        first_page=first_page,
        namespaces_searched=named,
        namespaces_skipped=[],
        degraded=list(degraded) if degraded is not None else degradations.current(),
        reply_cut=True,
        op=op,
        extra=extra,
    )
    key = await store_page(
        get_client(), **page_owner(input), content=content, summary=f"{op} reply budget cut"
    )
    sent = input.model_dump(mode="json", exclude_unset=True)
    arguments = {k: v for k, v in sent.items() if k != "page"}
    return NextCall(op=op, arguments={**arguments, "page": make_handle(key, 0)})


class OpPage(NamedTuple):
    """The hits of a page an op's cut parked (`park_op_hits`) that the caller reads now,
    in parked order and shaped as a `memory.search` page shapes its rows, the page as
    stored (the op's extra keys among it), and the notes it carried from the answer its
    hits were ranked in, which a cut of the page parks again."""

    hits: list[_MemorySearchHit]
    page: dict[str, Any]
    notes: list[str]


async def read_op_page(
    op: str, org: str, namespace: str, handle: str, search: MemorySearchInput
) -> OpPage | None:
    """The page `handle` names, parked by a cut of `op`'s answer, served as `search` (the
    memory search the op ran, its query and filters) serves a parked page's rows: no
    retrieval runs, and each row passes the checks a `memory.search` page makes now
    (`output.serve_parked_rows`): a row of a namespace the caller no longer reads, outside
    the caller's read scope, or written again since it was parked is not served, and
    `degraded` counts them (`<op>: changed_since_page`). None when the handle is unknown,
    not yet flushed or expired, or names no page of `op`'s: the op answers no items and
    says so (`note_page_expired`)."""
    from server.memory.app.search.output import serve_parked_rows

    found = await read_page(get_client(), org, namespace, handle, version=PAGE_VERSION, op=op)
    if found is None:
        return None
    _, offset, payload = found
    if payload.get("op") != op or not payload.get("reply_cut"):
        return None
    notes = parked_notes(payload)
    degradations.restore(notes)
    rows = list(payload.get("hits") or [])[offset:]
    served, withheld = await serve_parked_rows(search, rows, read_scope=payload.get(READ_SCOPE_KEY))
    if withheld:
        said = f"{withheld} parked item{'s' if withheld > 1 else ''} not served"
        degradations.partial(
            op, CHANGED_SINCE_PAGE, f"{said}: written again since the cut, or no longer readable"
        )
    return OpPage([hit for _, hit in served], payload, notes)


def note_page_expired(op: str) -> None:
    """Say in `degraded` that `op`'s page answers no items because the page is unknown,
    not yet stored or expired (`<op>: page_expired`), so the caller runs the call again
    without it rather than reading an empty page as the end of the list."""
    degradations.partial(op, PAGE_EXPIRED, PAGE_EXPIRED_REASON)


def parked_notes(payload: Mapping[str, Any]) -> list[str]:
    """The `degraded` notes a page parked (`encode_page`): the ranking's, and the note of
    a failed head read for its hits."""
    stored = payload.get("degraded")
    return [str(note) for note in stored] if isinstance(stored, list) else []


def page_blob_key(content: str) -> str:
    return PAGE_PREFIX + hashlib.sha256(content.encode("utf-8")).hexdigest()[:_PAGE_DIGITS]


def make_handle(blob_key: str, offset: int) -> str:
    return f"{blob_key}@{int(offset)}"


def parse_handle(handle: str) -> tuple[str, int] | None:
    """`page/<sha>@<offset>` → (blob_key, offset); None for anything else."""
    h = (handle or "").strip()
    if not h.startswith(PAGE_PREFIX) or "@" not in h:
        return None
    key, _, off = h.rpartition("@")
    # `str.isdigit` passes digits `int` refuses.
    if not (off.isascii() and off.isdigit()) or len(key) <= len(PAGE_PREFIX):
        return None
    return key, int(off)


# An agent can follow a handle before the insert buffer flushes. The
# wait for a missing page covers the maximum batch window of one second.
_PAGE_RETRY_DELAYS = (0.05, 0.15, 0.3, 0.55, 0.4)


class PageOwner(TypedDict):
    org: str
    namespace: str
    agent: str
    user_id: str
    session_id: str
    run_id: str


def page_owner(input: BaseModel) -> PageOwner:
    """The org, namespace and identity a page parked for the call `input` is kept under
    (`store_page`), which the erasure of its namespace or its user covers: the call's own,
    '-' (an agent '*') for one it does not name."""

    def named(field: str, absent: str = "-") -> str:
        return str(getattr(input, field, "") or absent)

    return PageOwner(
        org=str(getattr(input, "org", "")),
        namespace=str(getattr(input, "namespace", "")),
        agent=named("agent", "*"),
        user_id=named("user_id"),
        session_id=named("session_id"),
        run_id=named("run_id"),
    )


async def store_page(
    ch: Any,
    *,
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
    run_id: str,
    content: str,
    ttl_s: int | None = None,
    summary: str = "memory.search ranked tail",
) -> str:
    """Park the encoded page, kept `ttl_s` seconds (`search_page_ttl_s` by default) and
    described by `summary`; returns the blob key. Content-addressed, so an identical page
    (a repeated search) is one row under the ReplacingMergeTree.

    The insert is fire-and-forget (`async_insert=1`,
    `wait_for_async_insert=0`). The key is computed here, not by the write,
    so the handle is valid the moment this returns; the row lands within
    the async-insert flush window. A committed park would hold the search
    response for 2.1–6.6 s on ClickHouse Cloud. The async-insert buffer is
    ClickHouse's, not this replica's, so a Loom restart loses no page; a page
    lost with a ClickHouse node answers `page_expired` and the caller re-runs
    the search."""
    if ttl_s is None:
        ttl_s = settings.search_page_ttl_s
    key = page_blob_key(content)
    now = naive_utc_now()
    await ch.insert(
        "loom.context_blobs",
        [
            {
                "org": org,
                "namespace": namespace,
                "agent": agent or "*",
                "user_id": user_id or "-",
                "session_id": session_id or "-",
                "run_id": run_id or "-",
                "blob_key": key,
                "content": content,
                "content_bytes": len(content.encode("utf-8")),
                "content_type": "application/json",
                "summary": summary,
                "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                "created_at": now,
                "expires_at": now + timedelta(seconds=int(ttl_s)),
                "tombstoned_at": None,
            }
        ],
        settings=unawaited_insert_settings(),
    )
    return key


async def keep_visible_history(
    input: BaseModel,
    namespace: str,
    output: MemorySearchOutput,
    section: dict[str, Any],
    shown: Sequence[_MemorySearchHit],
) -> RankedHistory | None:
    """A result removed by the final answer cannot qualify a later predecessor.
    Keep the positions removed and those shown as independent warnings.
    The original page still owns all the content, access checks and expiry.
    """
    if not output._page_positions or not section.get("cut"):
        return None
    kept = {id(h) for h in shown}
    positions = {id(h): i for i, h in output._page_positions.items() if id(h) in kept}
    omitted = output._page_positions.keys() - set(positions.values())
    warned = frozenset(output._history_warned - omitted)
    history = RankedHistory(
        output._history_base, output._history_omitted | omitted, positions, warned
    )
    if omitted or warned.intersection(positions.values()):
        await record_history(input, namespace, section, history.base, history.omitted, warned)
    return history if positions and section.get("cut") else None


async def record_history(
    input: BaseModel,
    namespace: str,
    section: dict[str, Any],
    base: str,
    omitted: frozenset[int],
    warned: frozenset[int],
) -> None:
    """Refer to the original ranking and record how this answer changed what the reader saw."""
    args = section["cut"]["next"]["arguments"]
    parsed = parse_handle(args.get("page", ""))
    if parsed is None:
        return
    content = json.dumps(
        {
            "v": PAGE_VERSION,
            "history_base": base,
            "history_omitted": sorted(omitted),
            **({"history_warned": sorted(warned)} if warned else {}),
        }
    )
    owner = page_owner(input)
    owner["namespace"] = namespace
    try:
        key = await store_page(get_client(), **owner, content=content)
    except Exception as e:  # noqa: BLE001 — a missing continuation must not lose this answer
        degradations.partial("search.query", "next_page_dropped", e)
        section.pop("cut")
        return
    args["page"] = make_handle(key, parsed[1])


async def read_parked(ch: Any, org: str, namespace: str, handle: str) -> ParkedPage | None:
    """The `memory.search` page `handle` names (`read_page` at `PAGE_VERSION`); None for
    a page another op's cut parked (`park_op_hits`), which that op alone serves."""
    found = await read_page(ch, org, namespace, handle, version=PAGE_VERSION, op="memory.search")
    return None if found is None or found[2].get("op") else found


async def read_page(
    ch: Any,
    org: str,
    namespace: str,
    handle: str,
    *,
    version: int | None,
    op: str,
    reply_namespace: str | None = None,
) -> ParkedPage | None:
    """The parked page `handle` names, read through `ch` for `op`, of `version` (None: of
    any version, for a reader that dispatches on it); None when the handle is unknown, not yet
    flushed or expired, of another version, or names a `memory.search` page no search
    serves: one parked before the first page's scope was kept, which cannot prove its
    writer scope or its first-page rows, or a `replay` page, which holds today's rows
    filtered by a date.

    The handle was minted milliseconds ago by an insert that may not have reached this
    replica yet: the page is read with sequential consistency, as the evidence readers
    do, or page three of a quick walk can read "expired"."""
    parsed = parse_handle(handle)
    if parsed is None:
        return None
    blob_key, offset = parsed
    with sequential_reads() if read_your_writes_enabled() else nullcontext():
        payload = await load_page(
            ch,
            org=org,
            namespace=namespace,
            blob_key=blob_key,
            version=version,
            op=op,
            reply_namespace=reply_namespace,
        )
        if payload and "history_base" in payload:
            # Follow one reference in the same namespace. Never refresh the
            # ranking or extend its lifetime when the reader skips a result.
            kind = payload["v"]
            ranked = kind == PAGE_VERSION
            if ranked:
                if payload.get("op"):
                    return None
            elif (
                kind != PAGE_VERSION_REFS
                or payload.get("op") != "search.query"
                or op != "search.query"
            ):
                return None
            base = payload["history_base"]
            omitted = payload.get("history_omitted")
            warned = payload.get("history_warned", [])
            if not (
                isinstance(base, str)
                and base.startswith(PAGE_PREFIX)
                and len(base) == len(PAGE_PREFIX) + _PAGE_DIGITS
                and all(c in "0123456789abcdef" for c in base[len(PAGE_PREFIX) :])
                and isinstance(omitted, list)
                and isinstance(warned, list)
                and (omitted or warned)
                and all(type(i) is int and i >= 0 for i in omitted + warned)
                and not set(omitted).intersection(warned)
            ):
                return None
            original = await load_page(
                ch,
                org=org,
                namespace=namespace if ranked else (reply_namespace or namespace),
                blob_key=base,
                version=kind,
                op=op,
            )
            if not original or "history_base" in original:
                return None
            if ranked:
                if original.get("op") or not original.get("answer_positions"):
                    return None
                prior = len(original.get("first_page_scope") or []) + offset
            else:
                # Either kind of decision history can record a skip on a shortened reply.
                if original.get("op") != op or (
                    "history" not in original and "ranked_tail" not in original
                ):
                    return None
                prior = min(offset, len(original.get("refs") or []))
            if max(omitted + warned) >= prior:
                return None
            payload = {**original, "history_base": base, "history_omitted": omitted}
            if warned and not ranked:
                refs = original["refs"]
                for i in warned:
                    ref = refs[i]
                    if not isinstance(ref, dict) or ref.get("section") != "memory":
                        return None
                    row = ref.get("row")
                    if (
                        not isinstance(row, dict)
                        or not row.get("superseded_by")
                        or not row.get("below_threshold")
                    ):
                        return None
                payload["history_warned"] = warned
            elif warned:
                first = original.get("first_page_scope") or []
                rows = [*first, *(original.get("hits") or [])]
                for i in warned:
                    if (
                        i >= len(rows)
                        or not isinstance(rows[i], dict)
                        or not rows[i].get("superseded_by")
                        or not rows[i].get("below_threshold")
                    ):
                        return None
                    rows[i] = {**rows[i], "kept_warning": True}
                payload.update(
                    history_warned=warned,
                    first_page_scope=rows[: len(first)],
                    hits=rows[len(first) :],
                    answer_positions=sorted(set(original["answer_positions"]) | set(warned)),
                )
    if payload is None:
        return None
    if payload.get("v") == PAGE_VERSION and (
        "first_page_scope" not in payload or payload.get("replay")
    ):
        return None
    return blob_key, offset, payload


async def load_page(
    ch: Any,
    *,
    org: str,
    namespace: str,
    blob_key: str,
    version: int | None,
    op: str,
    reply_namespace: str | None = None,
) -> dict[str, Any] | None:
    """The page stored under `blob_key`, of `version` (None: of any version); None when
    there is none live, or it is unreadable (a degradation of `op`) or of another
    version. A named search can read a reply from its original namespace and a
    ranked page from its memory namespace. Each kind stays at its own address."""
    params = {"org": org, "ns": namespace, "key": blob_key}
    scope = "namespace = {ns:String}"
    if reply_namespace is not None:
        scope = "namespace IN ({ns:String}, {reply_ns:String})"
        params["reply_ns"] = reply_namespace
    sql = f"""
        SELECT namespace, content
        FROM loom.context_blobs FINAL
        WHERE org = {{org:String}} AND {scope} AND blob_key = {{key:String}}
          AND tombstoned_at IS NULL AND expires_at > now()
        LIMIT 1
    """
    row = await ch.query_one(sql, params=params)
    if (
        not row
        and blob_key.startswith(PAGE_PREFIX)
        and len(blob_key) == len(PAGE_PREFIX) + _PAGE_DIGITS
    ):
        for delay in _PAGE_RETRY_DELAYS:
            await asyncio.sleep(delay)
            row = await ch.query_one(sql, params=params)
            if row:
                break
    if not row:
        return None
    try:
        payload = json.loads(str(row.get("content") or ""))
    except Exception as e:  # noqa: BLE001 — an unreadable page blob is a miss
        degradations.partial(op, "page_unread", e)
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("v"), int):
        return None
    if version is not None and payload["v"] != version:
        return None
    if reply_namespace is not None:
        expected = namespace if payload["v"] == PAGE_VERSION else reply_namespace
        if row.get("namespace") != expected:
            return None
    return payload

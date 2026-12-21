"""Parked reference lists: the hits a reply budget cut from a relevance search
(`search.query`, `knowledge.search`), kept by reference and served on a later page.

A cut reply's continuation names a page, `page/<sha>@<offset>`, of one parked list: a
version 3 blob in `loom.context_blobs` under the request's org, namespace and identity
(`search_pages.store_page`), bound to the digest of who asked (`principal_of`). A
knowledge, conversation or tracker ref holds the hit's address alone; a memory ref holds
the row a `memory.search` page parks (`search_pages.parked_row`), since a chunk hit and a
hit with no row identity have no key to read again.

A page runs no retrieval. Each ref is read again by its key through its own plane's app,
under the caller's current access and the scope the fresh search would read with: a
document chunk at its parked version (`parked_reads.serve_parked_chunks`), a memory row
under `memory.search`'s own page checks (`output.serve_parked_rows`), a conversation turn
by its ref and a tracker record by its number. A ref that fails is counted
`withheld.changed_since_page`; the others are served in parked order. Under a reply budget
a page reads its refs in two bounded windows (`serve_page`), and names the refs after
them as the rest of its list. A handle that is unknown, expired, of another version or
another op, or parked for another principal gets one expired answer, so none tells
whether a page exists.

A dumped knowledge hit has lost a mirrored copy's stored address, and a tracker record
the org it was read in. Each render of a document hit or a tracker record notes its
address in the request's ref book (`note`), which the transport binds before the handler
runs (`ref_book`) when the call has a budget, and which a page's own reads leave alone;
the parker reads the book, never a hit's text. A record of a duplicate check is noted
with the check's reading of it, which a page cannot compute again, and a page serves it
under the check's verdict, or `related` when none of the records on the page is a
duplicate (`served_verdict`).
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Callable, Hashable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, TypedDict

from pydantic import BaseModel

from server.auth.context import current_auth, principal_of
from server.core.ch import current_query_tag, get_client, query_tag
from server.core.read_envelope import (
    Coverage,
    LegCoverage,
    NextCall,
    coverage_add_leg,
    coverage_withhold,
    current_budget,
    finish_coverage,
)
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import READ_SCOPE_KEY, stored_read_scope
from server.knowledge.api.models_conversations import _ConversationHit
from server.knowledge.api.models_knowledge import KnowledgeSearchInput, KnowledgeSearchOutput
from server.knowledge.app.conversations import read_turns_around
from server.knowledge.app.session_search import excerpt_needles
from server.knowledge.domain.session_refs import parse_ref
from server.memory.api.models_loom_search import SearchInput, SearchOutput
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import search_pages
from server.memory.app.loom_search.fanout import conversation_words, memory_section
from server.memory.app.loom_search.plan import knowledge_input
from server.memory.app.loom_search.tracker_leg import search_record
from server.memory.app.search.output import (
    REFILL_PER_MISSING_HIT,
    parked_rows_output,
    serve_parked_rows,
)
from server.observability import degradations, metrics
from server.observability.capture_consent import narrow_to
from server.settings import settings
from server.tracker.api.models import TrackerItemInput
from server.tracker.app.dupcheck_fanout import readable_of
from server.tracker.app.dupcheck_links import PR_TITLE_CHARS
from server.tracker.app.handlers import tracker_records

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo

PAGE_VERSION_REFS: Final = 3
# Ends the query tag of each statement a page runs (`_page_tag`).
PAGE_TAG: Final = "search.page"
# The sections whose hits a cut parks, in the order a `search.query` reply serves them.
# Live hits are never parked.
PARKABLE: Final = ("memory", "knowledge", "conversations", "tracker")
# The call arguments a parked list leaves out: the page itself, and the budget, which each
# page call sends again.
_NOT_CONTINUED: Final = frozenset({"page", "reply_chars"})
# The fields of a tracker record that address it in its org.
_TRACKER_KEYS: Final = ("namespace", "kind", "number")
# What a duplicate check read in a record beside the record itself, which a page cannot
# compute again: parked with the record's ref. A linked fix is parked without its title,
# which the page reads again.
_READING: Final = (
    "relation",
    "confidence",
    "why",
    "links",
    "fixed_in",
    "fixed_in_source",
    "backported_to",
)
# The time fields of an answer at another time, whose rows a page, read today, cannot
# serve.
_AT_ANOTHER_TIME: Final = ("as_of", "known_as_of")
# A narrowed document hit's span, parked as offsets in the chunk it narrows.
_SPAN_FIELDS: Final = ("span_start", "span_end", "span_similarity")


class ParkedRef(TypedDict, total=False):
    section: str  # one of PARKABLE
    ns: str  # the namespace the caller read the hit in
    uri: str  # knowledge: the source_uri served
    stored: list[str]  # knowledge: [namespace, source_uri] of a mirrored copy's row
    chunk: int
    doc_version: int
    revision: int  # knowledge: the revision the chunk was written at
    row: dict[str, Any]  # memory: the hit as `search_pages.parked_row` stores it
    span_at: list[float]  # knowledge: a narrowed hit's `_SPAN_FIELDS`
    item: str  # conversations: the turn's ref; tracker: the record's number
    msg: str  # conversations: the turn's msg_id ('' for evidence)
    kind: str  # tracker: issue or pr
    org: str  # tracker: the org the record was read in
    verdict: str  # tracker: the verdict of the duplicate check that served the record
    reading: dict[str, Any]  # tracker: that check's reading of the record (`_READING`)
    rank: int  # 1-based place in the first answer
    matched_by: list[str]


@dataclass
class RefBook:
    """The internal address of each hit a request rendered, by section and key."""

    notes: dict[tuple[str, Hashable], ParkedRef] = field(default_factory=dict)


# The book of the request in flight; None outside a call the transport parks for.
_BOOK: ContextVar[RefBook | None] = ContextVar("loom_parked_ref_book", default=None)


@contextmanager
def ref_book() -> Iterator[RefBook]:
    """Bind a fresh ref book for the block. The transport binds one around a call whose
    op parks: a section runs as a child task with a copy of the context, so it notes into
    this one shared book and never binds its own."""
    book = RefBook()
    token = _BOOK.set(book)
    try:
        yield book
    finally:
        _BOOK.reset(token)


@contextmanager
def _unnoted() -> Iterator[None]:
    """No book for the block: a page's reads note nothing, since a cut of the page
    continues in the list it was read from (`park`)."""
    token = _BOOK.set(None)
    try:
        yield
    finally:
        _BOOK.reset(token)


def noting() -> bool:
    """Whether the request has a book to note into: a renderer builds no ref without one."""
    return _BOOK.get() is not None


def note(section: str, key: Hashable, ref: ParkedRef) -> None:
    """Record `ref`, the internal address of the hit `key` of `section`, in the bound book;
    nothing without one."""
    book = _BOOK.get()
    if book is not None:
        book.notes[(section, key)] = ref


def section_ref(section: str, hit: Any) -> Hashable | None:
    """The key a served hit of `section` is noted under: a document hit's `ref`, a tracker
    record's namespace, kind and number; None for a hit of any other section, which needs
    no note."""
    if section == "tracker":
        return _record_key(hit)
    if section != "knowledge":
        return None
    ref = _field(hit, "ref")
    return ref if isinstance(ref, str) and ref else None


def _record_key(record: Mapping[str, Any]) -> tuple[str, str, str] | None:
    """A tracker record's namespace ("" for a record that names none), kind and number;
    None for one with no number."""
    namespace, kind, number = (record.get(k) for k in _TRACKER_KEYS)
    return (str(namespace or ""), str(kind or ""), str(number)) if number else None


def note_records(org: str, section: Mapping[str, Any], namespace: str = "") -> None:
    """Note each record of a tracker section read in `org`: its number and kind in its
    tracker namespace, or in `namespace` when it names none (a duplicate check of one
    tracker answers that tracker's records), under that org. A record of a duplicate
    check's verdict is noted with the verdict and the check's reading of it. Nothing with
    no book bound."""
    if not noting():
        return
    verdict = "" if section.get("mode") == "search" else str(section.get("verdict") or "")
    for record in section.get("results") or []:
        key = _record_key(record)
        if key is None or not (key[0] or namespace):
            continue
        ref = ParkedRef(
            section="tracker", org=org, ns=key[0] or namespace, item=key[2], kind=key[1]
        )
        if verdict:
            ref["verdict"], ref["reading"] = verdict, _reading(record)
        note("tracker", key, ref)


def _reading(record: Mapping[str, Any]) -> dict[str, Any]:
    """The duplicate check's reading of `record` (`_READING`), its linked fixes without
    their titles."""
    reading = {k: record[k] for k in _READING if k in record}
    if "links" in reading:
        reading["links"] = [
            {k: v for k, v in link.items() if k != "title"} for link in reading["links"]
        ]
    return reading


def chunk_ref(
    namespace: str,
    source_uri: str,
    chunk: int,
    doc_version: int,
    revision: int,
    stored_at: tuple[str, str] | None,
    matched_by: Sequence[str],
) -> ParkedRef:
    """The ref of a document hit served in `namespace` at `source_uri`: its chunk key, and
    for a mirrored copy the row that stores it (`stored_at`)."""
    ref = ParkedRef(
        section="knowledge",
        ns=namespace,
        uri=source_uri,
        chunk=int(chunk),
        doc_version=int(doc_version),
        revision=int(revision),
        matched_by=list(matched_by),
    )
    if stored_at is not None:
        ref["stored"] = list(stored_at)
    return ref


# ------------------------------------------------------------------------------ parking


def _served_items(op: str, result: Any) -> list[tuple[str, Any]]:
    """The items of `result` as the reply serves them, each with its section: a memory hit
    as its search model, any other as the handler answered it. No items of an answer that
    is no output model, such as a stored answer replayed, which parks nothing."""
    if op == "knowledge.search":
        if not isinstance(result, KnowledgeSearchOutput):
            return []
        return [("knowledge", hit) for hit in result.results]
    if not isinstance(result, SearchOutput):
        return []
    rows = (result.memory or {}).get("results") or []
    models = list(result._memory_hits)
    out: list[tuple[str, Any]] = [
        ("memory", models[i] if i < len(models) else None) for i in range(len(rows))
    ]
    for section in PARKABLE[1:]:
        value = getattr(result, section, None) or {}
        out += [(section, hit) for hit in value.get("results") or []]
    return out


def _ref_of(section: str, hit: Any, input: BaseModel, book: RefBook | None) -> ParkedRef | None:
    """The ref a dropped hit parks as; None for one that cannot be read again by key."""
    if hit is None:
        return None
    if section == "memory":
        return ParkedRef(section="memory", row=search_pages.parked_row(hit))
    if section == "conversations":
        if not hit.get("ref"):
            return None
        return ParkedRef(
            section=section,
            ns=str(hit.get("namespace") or getattr(input, "namespace", "")),
            item=str(hit["ref"]),
            msg=str(hit.get("msg_id") or ""),
            matched_by=[str(hit.get("match") or "")],
        )
    key = section_ref(section, hit)
    noted = book.notes.get((section, key)) if book is not None and key is not None else None
    if noted is None:
        return None
    ref = ParkedRef(**noted)
    if section == "knowledge" and (span := _span(hit)):
        ref["span_at"] = span
    return ref


def _span(hit: Any) -> list[float]:
    """A narrowed document hit's span as offsets in its chunk and its similarity, which a
    page cuts from the chunk again; empty for a hit not narrowed."""
    span = [float(_field(hit, name) or 0) for name in _SPAN_FIELDS]
    return span if span[1] > span[0] else []


def _field(hit: Any, name: str) -> Any:
    """The field `name` of a served hit, a dumped one or its model."""
    return hit.get(name) if isinstance(hit, Mapping) else getattr(hit, name, None)


def _continued(input: BaseModel) -> dict[str, Any]:
    """The arguments of the call a page continues, as sent: those its pages read with."""
    sent = input.model_dump(mode="json", exclude_unset=True)
    return {k: v for k, v in sent.items() if k not in _NOT_CONTINUED}


def _next(op: str, input: BaseModel, handle: str) -> NextCall:
    """The call that reads the page `handle`: the handle, the budget, and what any build
    validates the call by. The list holds the first call's other arguments."""
    arguments = {
        "page": handle,
        "org": getattr(input, "org", None),
        "namespace": getattr(input, "namespace", None),
        "query": getattr(input, "query", None),
        "reply_chars": getattr(input, "reply_chars", None),
    }
    return NextCall(op=op, arguments={k: v for k, v in arguments.items() if v})


async def park(
    *, op: str, auth: AuthInfo | None, input: BaseModel, result: Any, kept: int, dropped: int
) -> NextCall | None:
    """Park the `dropped` items a cut left out after the first `kept` of `result`, the
    handler's answer to `input`, and return the call that reads them; None when none of
    them can be read again by key, or the answer is at another time, whose rows a page
    read today cannot serve. A page continues in its own list, writing nothing: at the
    first item the cut left out, or with none left out at the first ref the page did not
    read (None when it read the list to its end)."""
    if any(getattr(input, name, None) for name in _AT_ANOTHER_TIME):
        return None
    page: tuple[str, list[int], int | None] | None = getattr(result, "_parked_page", None)
    if page is not None:
        blob_key, at, end = page
        start = at[kept] if dropped else end
        if start is None:
            return None
        return _next(op, input, search_pages.make_handle(blob_key, start))
    if not dropped:
        return None
    items = _served_items(op, result)
    if len(items) != kept + dropped:
        return None  # not the answer that was cut
    book = _BOOK.get()
    refs: list[ParkedRef] = []
    for rank, (section, hit) in enumerate(items[kept:], start=kept + 1):
        ref = _ref_of(section, hit, input, book)
        if ref is not None:
            ref["rank"] = rank
            refs.append(ref)
    if not refs:
        return None
    content = json.dumps(
        {
            "v": PAGE_VERSION_REFS,
            "op": op,
            "principal": principal_of(auth),
            READ_SCOPE_KEY: stored_read_scope(request_scope()),
            "order": getattr(input, "order", "relevance"),
            "ranked_by": _ranked_by(op, result),
            "args": _continued(input),
            # The repository namespace a code scope added to the documents searched, whose
            # refs a page reads as that leg searched them ("" for none).
            "repo": getattr(result, "_repo_namespace", ""),
            # The items this answer kept within its budget, which size a page's first
            # window (`_first_window`).
            "kept": kept,
            "kept_chars": current_budget().chars,
            "refs": refs,
            "live_dropped": 0,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    blob_key = await search_pages.store_page(
        get_client(),
        org=str(getattr(input, "org", "")),
        namespace=str(getattr(input, "namespace", "")),
        agent=str(getattr(input, "agent", "") or "*"),
        user_id=str(getattr(input, "user_id", "") or "-"),
        session_id=str(getattr(input, "session_id", "") or "-"),
        run_id="-",
        content=content,
        summary="search parked references",
    )
    return _next(op, input, search_pages.make_handle(blob_key, 0))


def _ranked_by(op: str, result: Any) -> str:
    """What ranked the documents the list holds: a reranker, else the fusion."""
    knowledge = result if op == "knowledge.search" else None
    endpoint = (
        knowledge.reranked_by
        if knowledge is not None
        else str((result.knowledge or {}).get("reranked_by") or "")
    )
    return f"rerank:{endpoint}" if endpoint else "fusion"


def parker(op: str) -> Callable[[Any, AuthInfo | None, BaseModel], Any]:
    """The transport's parker factory for `op`: over the handler's answer, the caller and
    the input the handler ran on."""

    def factory(result: Any, auth: AuthInfo | None, input: BaseModel) -> Any:
        async def park_dropped(dropped: list[Any], kept: int) -> NextCall | None:
            return await park(
                op=op, auth=auth, input=input, result=result, kept=kept, dropped=len(dropped)
            )

        return park_dropped

    return factory


# ------------------------------------------------------------------------------ serving


@dataclass
class PageAnswer:
    """What a page serves: each section's surviving hits with the index of their ref in
    the list, in parked order, how many of the refs it read failed, the verdict of the
    duplicate check whose records it serves ("" for a general tracker search), and the
    index of the first ref it did not read (None when it read the list to its end)."""

    blob_key: str
    served: dict[str, list[tuple[int, Any]]]
    failed: int
    verdict: str = ""
    end: int | None = None

    def hits(self, section: str) -> list[Any]:
        return [hit for _, hit in self.served.get(section, [])]

    def at(self) -> list[int]:
        """The index of each served hit's ref, in the order the reply serves them."""
        return sorted(i for hits in self.served.values() for i, _ in hits)

    def parked_page(self) -> tuple[str, list[int], int | None]:
        """Where a cut of this page continues in its list (`park`)."""
        return self.blob_key, self.at(), self.end


def _page_tag() -> AbstractContextManager[None]:
    """The request's query tag with `search.page` after it, for the statements that read
    a page: still the request's in the query log."""
    return query_tag(f"{current_query_tag()} {PAGE_TAG}".lstrip())


async def read_page(
    op: str, org: str, namespace: str, handle: str
) -> search_pages.ParkedPage | None:
    """The page `handle` names, of any version, for `op`'s reader, which dispatches on it."""
    with _page_tag():
        return await search_pages.read_page(
            get_client(), org, namespace, handle, version=None, op=op
        )


async def serve_page(*, op: str, found: search_pages.ParkedPage | None) -> PageAnswer | None:
    """The page `found` (as read for `op`) served under the caller's current access; None
    for the expired answer: no page, one of another version or op, or one parked for
    another principal. Under a reply budget the page reads its refs in two windows at
    most: about as many as fit its budget (`_first_window`), then
    `REFILL_PER_MISSING_HIT` for each of them that failed. The refs after those are left
    to the next page. With no budget it reads every ref."""
    if found is None:
        return None
    blob_key, offset, blob = found
    if (
        blob.get("v") != PAGE_VERSION_REFS
        or blob.get("op") != op
        or blob.get("principal") != principal_of(current_auth())
    ):
        return None
    refs: list[ParkedRef] = list(blob.get("refs") or [])
    args = dict(blob.get("args") or {})
    # A page carries text from each namespace its refs name, as the search did: the
    # request's capture is narrowed to theirs in each org (`build_plan`).
    for org, namespaces in _namespaces(args, refs[offset:]).items():
        await narrow_to(org, namespaces)
    verdict = next((str(ref["verdict"]) for ref in refs if ref.get("verdict")), "")
    answer = PageAnswer(blob_key, {}, 0, verdict)
    first = _first_window(blob, len(refs))
    start = offset
    with _page_tag(), _unnoted():
        for refill in (False, True):
            missing = first - len(answer.at())
            if start >= len(refs) or missing <= 0:
                break
            end = min(len(refs), start + (REFILL_PER_MISSING_HIT * missing if refill else first))
            await _serve_window(op, args, blob, [(i, refs[i]) for i in range(start, end)], answer)
            start = end
    answer.end = start if start < len(refs) else None
    return answer


def _first_window(blob: Mapping[str, Any], total: int) -> int:
    """How many of the `total` refs of `blob` a page reads at first: as many as the first
    answer kept, scaled by the page's budget against the one they were kept within, and
    no fewer than `REFILL_PER_MISSING_HIT`, so the hits after one the first answer clipped
    to its budget are not served one a page; all of them with no budget."""
    chars = current_budget().chars
    if chars is None:
        return total
    kept, within = int(blob.get("kept") or 0), int(blob.get("kept_chars") or 0)
    scaled = math.ceil(kept * chars / within) if within else kept
    return max(REFILL_PER_MISSING_HIT, scaled)


async def _serve_window(
    op: str,
    args: dict[str, Any],
    blob: Mapping[str, Any],
    window: list[tuple[int, ParkedRef]],
    answer: PageAnswer,
) -> None:
    """Serve the refs of `window`, each with its index, into `answer`, the sections at
    once: a section that fails counts its refs failed."""
    by_section: dict[str, list[tuple[int, ParkedRef]]] = {}
    for i, ref in window:
        by_section.setdefault(str(ref.get("section") or ""), []).append((i, ref))
    names = [s for s in PARKABLE if s in by_section]
    outcomes = await asyncio.gather(
        *(_serve_section(op, s, args, blob, by_section[s]) for s in names),
        return_exceptions=True,
    )
    answer.failed += sum(len(refs) for s, refs in by_section.items() if s not in PARKABLE)
    for name, outcome in zip(names, outcomes, strict=True):
        if isinstance(outcome, Exception):
            degradations.partial(op, "page_section_unread", outcome)
            answer.failed += len(by_section[name])
            continue
        if isinstance(outcome, BaseException):
            raise outcome  # a cancellation is not a section that failed
        hits, missed = outcome
        answer.served.setdefault(name, []).extend(hits)
        answer.failed += missed


def _namespaces(args: Mapping[str, Any], refs: Sequence[ParkedRef]) -> dict[str, list[str]]:
    """The namespaces a page of `refs` reads, by org: the one the search addressed and
    each a ref was served in, in the request's org; a tracker record's in the org it was
    read in."""
    org = str(args.get("org") or "")
    named: dict[str, set[str]] = {org: {str(args.get("namespace") or "")}}
    for ref in refs:
        namespace = ref.get("ns") or (ref.get("row") or {}).get("namespace") or ""
        named.setdefault(str(ref.get("org") or org), set()).add(str(namespace))
    return {at: sorted(namespaces - {""}) for at, namespaces in named.items()}


async def _serve_section(
    op: str,
    section: str,
    args: dict[str, Any],
    blob: Mapping[str, Any],
    refs: list[tuple[int, ParkedRef]],
) -> tuple[list[tuple[int, Any]], int]:
    if section == "knowledge":
        from server.knowledge.app import parked_reads

        return await parked_reads.serve_parked_chunks(
            _knowledge_input(op, args), refs, repo_namespace=str(blob.get("repo") or "")
        )
    if section == "memory":
        return await _serve_memory(args, blob, refs)
    if request_scope().narrowed:
        # As the fresh search: a read scoped below the namespace gets neither.
        return [], len(refs)
    if section == "conversations":
        return await _serve_conversations(args, refs)
    return await _serve_tracker(refs)


def _knowledge_input(op: str, args: dict[str, Any]) -> KnowledgeSearchInput:
    """The `knowledge.search` input the fresh search of `args` ran its documents with."""
    if op == "knowledge.search":
        return KnowledgeSearchInput.model_validate(args)
    asked = SearchInput.model_validate(args)
    return knowledge_input(asked, asked.namespace_scope or "all_mine")


async def _serve_memory(
    args: dict[str, Any], blob: Mapping[str, Any], refs: list[tuple[int, ParkedRef]]
) -> tuple[list[tuple[int, Any]], int]:
    asked = SearchInput.model_validate(args)
    rows = [dict(ref.get("row") or {}) for _, ref in refs]
    served, missed = await serve_parked_rows(
        MemorySearchInput(
            org=asked.org,
            namespace=asked.namespace,
            agent="*",
            query=asked.query,
            tags=list(asked.tags),
            tags_every=asked.tags_every,
            exclude_tags=list(asked.exclude_tags),
            recipe=asked.recipe,
            bodies=asked.bodies,
            short_summaries=True,
            reviewed_only=asked.reviewed_only,
        ),
        rows,
        read_scope=blob.get(READ_SCOPE_KEY),
    )
    return [(refs[at][0], hit) for at, hit in served], missed


async def _serve_conversations(
    args: dict[str, Any], refs: list[tuple[int, ParkedRef]]
) -> tuple[list[tuple[int, Any]], int]:
    """Each parked turn read again by its ref, as `conversation.get` reads one with no
    window: in the namespace that holds its session, under the caller's reach there. One
    read of the caller's fan-out, reach and labels serves every turn
    (`read_turns_around`). Its excerpt is centred on the first call's words, as the
    search centred it."""
    org, addressed = str(args.get("org") or ""), str(args.get("namespace") or "")
    reads = await read_turns_around(
        org,
        addressed,
        [parse_ref(str(ref.get("item") or "")) for _, ref in refs],
        window=0,
        max_chars=settings.conversation_search_excerpt_chars,
        needles=excerpt_needles(*conversation_words(SearchInput.model_validate(args))),
    )
    served: list[tuple[int, Any]] = []
    for (i, ref), read in zip(refs, reads, strict=True):
        turn = next((t for t in read.turns if t.ref == ref.get("item")), None)
        if not read.found or turn is None or (read.namespace or addressed) != ref.get("ns"):
            continue
        served.append(
            (
                i,
                _ConversationHit(
                    ref=turn.ref,
                    thread_id=read.thread_id,
                    msg_id=str(ref.get("msg") or ""),
                    said=turn.said,
                    ts=turn.ts,
                    title=read.title,
                    by=turn.by,
                    content_excerpt=turn.content,
                    namespace="" if read.namespace == addressed else read.namespace,
                    source=read.source or "conversation",
                    match=_match(ref),
                    deletable=read.deletable,
                ).model_dump(),
            )
        )
    return served, len(refs) - len(served)


def _match(ref: ParkedRef) -> Any:
    """How the first answer matched a parked turn (`_ConversationHit.match`)."""
    match = (ref.get("matched_by") or ["lexical"])[0]
    return match if match in ("lexical", "semantic", "both") else "lexical"


async def _serve_tracker(
    refs: list[tuple[int, ParkedRef]],
) -> tuple[list[tuple[int, Any]], int]:
    """Each parked record read again by its number, in its tracker namespace of the org it
    was read in, while the caller still reads that namespace; ten numbers a read. A record
    of a duplicate check is served with the check's reading of it, each linked fix's title
    read again with the records."""
    names: dict[str, set[str]] = {}
    for _, ref in refs:
        org, namespace = _place(ref)
        names.setdefault(org, set()).add(namespace)
    readable = {(org, ns) for org, held in names.items() for ns in await readable_of(org, held)}
    wanted: dict[tuple[str, str], dict[int, None]] = {}
    for _, ref in refs:
        number = str(ref.get("item") or "")
        if _place(ref) in readable and number.isdigit():
            numbers = wanted.setdefault(_place(ref), {})
            numbers[int(number)] = None
            numbers.update(dict.fromkeys(int(link["number"]) for link in _links(ref)))
    reads = [
        (place, list(numbers)[start : start + 10])
        for place, numbers in wanted.items()
        for start in range(0, len(numbers), 10)
    ]
    outputs = await asyncio.gather(
        *(
            tracker_records(TrackerItemInput(org=org, namespace=ns, numbers=nums))
            for (org, ns), nums in reads
        )
    )
    found = {
        (*place, str(item["number"]), str(item["kind"])): item
        for (place, _), items in zip(reads, outputs, strict=True)
        for item in items
    }
    served: list[tuple[int, Any]] = []
    for i, ref in refs:
        place = _place(ref)
        item = found.get((*place, str(ref.get("item") or ""), str(ref.get("kind") or "")))
        if item is None:
            continue
        record = {**search_record(str(ref["ns"]), item), **(ref.get("reading") or {})}
        if links := _links(ref):
            record["links"] = [
                _titled(link, found.get((*place, str(link["number"]), "pr"))) for link in links
            ]
        served.append((i, record))
    return served, len(refs) - len(served)


def _links(ref: ParkedRef) -> list[dict[str, Any]]:
    """The linked fixes of a parked record's reading that name a number."""
    links = (ref.get("reading") or {}).get("links") or []
    return [link for link in links if str(link.get("number") or "").isdigit()]


def _titled(link: dict[str, Any], pr: Mapping[str, Any] | None) -> dict[str, Any]:
    """A parked linked fix with its pull request's title as read now, cut as the check
    cuts it; as parked when the pull request is not read."""
    return link if pr is None else {**link, "title": str(pr["title"])[:PR_TITLE_CHARS]}


def _place(ref: ParkedRef) -> tuple[str, str]:
    """The org and tracker namespace a parked record was read in."""
    return str(ref.get("org") or ""), str(ref.get("ns") or "")


def page_coverage(answer: PageAnswer, *, view: Any) -> Coverage:
    """The coverage of a page: one searched leg per section it serves refs of, and the
    refs that failed as `changed_since_page`."""
    cov = Coverage(complete=True, summary="")
    for section in PARKABLE:
        if section in answer.served:
            hits = len(answer.served[section])
            coverage_add_leg(cov, LegCoverage(leg=section, state="searched", hits=hits))
    coverage_withhold(cov, "changed_since_page", answer.failed)
    empty = not any(answer.served.values())
    return finish_coverage(cov, empty=empty, view=view)


def expired_coverage(leg: str, *, view: Any) -> Coverage:
    """The coverage of the expired answer: its one leg found no page to serve."""
    cov = Coverage(complete=False, summary="")
    coverage_add_leg(cov, LegCoverage(leg=leg, state="not_found", hits=0))
    return finish_coverage(cov, empty=True, view=view)


async def search_query_page(
    input: SearchInput, found: search_pages.ParkedPage
) -> SearchOutput | None:
    """`search.query`'s answer to a version 3 page; None for the expired answer."""
    from server.knowledge.app import parked_reads

    answer = await serve_page(op="search.query", found=found)
    if answer is None:
        return None
    memory, documents = answer.hits("memory"), answer.hits("knowledge")
    sections: dict[str, Any] = {
        "memory": memory_section(
            parked_rows_output(memory).model_dump(), input.query, input.namespace
        ),
        "knowledge": {
            "results": [hit.model_dump() for hit in documents],
            "code_note": parked_reads.served_note(documents),
        },
        "profile": {},
        "conversations": {"results": answer.hits("conversations")},
    }
    if tracker := answer.hits("tracker"):
        # A duplicate check's records keep its verdict, over the trackers they come from.
        sections["tracker"] = (
            {
                "verdict": served_verdict(answer.verdict, tracker),
                "namespaces": sorted({record["namespace"] for record in tracker}),
                "results": tracker,
            }
            if answer.verdict
            else {"mode": "search", "results": tracker}
        )
    coverage = page_coverage(answer, view=input.coverage)
    metrics.record_coverage("search.query", coverage)
    out = SearchOutput.model_validate({**sections, "coverage": coverage})
    out._memory_hits = memory
    out._parked_page = answer.parked_page()
    return out


def served_verdict(verdict: str, records: Sequence[Mapping[str, Any]]) -> str:
    """The verdict a page serves a duplicate check's `records` under: the check's, but
    `related` for a `duplicate_of` check none of whose records on the page is a duplicate.
    The check serves its duplicates first, so a cut mostly leaves out related records."""
    if verdict == "duplicate_of" and all(r.get("relation") != "duplicate" for r in records):
        return "related"
    return verdict


__all__ = [
    "PAGE_VERSION_REFS",
    "PARKABLE",
    "PageAnswer",
    "ParkedRef",
    "RefBook",
    "chunk_ref",
    "expired_coverage",
    "note",
    "note_records",
    "noting",
    "page_coverage",
    "park",
    "parker",
    "read_page",
    "ref_book",
    "search_query_page",
    "section_ref",
    "serve_page",
    "served_verdict",
]

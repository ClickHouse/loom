"""`build_plan`: what a `search.query` request reads, settled before any section starts.

The fan-out is read once here: the profile section reads its namespaces, and the
profile and memory legs name those its limit left unread. The memory and conversation
searches resolve the same fan-out again from the request's memo (`resolve_fanout`, by
org, limit and kinds), so each of their legs names namespaces from the read its search
used; the knowledge scope resolves the knowledge fan-out, with its own limit and kinds,
once here too. The knowledge and conversation legs name the namespaces their own search
left unread, and the memory leg adds those its search left past the scope ceiling.
Prompt text is captured at the most restrictive consent of every namespace read, the
code scope's repository namespace and every planned tracker namespace included, before
any section runs.

The request's order (`search_order.order_for`) and its source filter are settled
first: a query with no word lists newest first under a filter, and a source name the
caller cannot read is refused before any section runs. Its limits are checked by the
handler, before a first call is planned. The refs of `exclude` go to the section that
serves them, told apart by their form (`seen_refs`).

A request that names its namespaces (`namespaces`) reads the readable ones alone, in
every section, each up to its own cap (`named_scope`); the others, whether unreadable or
unknown, are only counted. A time field reads memory and, at a record time, the
addressed namespace's documents: what only today's state answers is refused beside one
before any section runs (`instants_asked`, `past_time.check_search`).
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Final, Literal, NamedTuple, get_args

from server.auth.fanout import named_scope
from server.code.app.repo_scope import repo_cut_in_scope, repo_namespace_in_scope
from server.core.errors import ScopeTooLargeError, ValidationError
from server.core.evidence import is_card_ref, is_hit_ref
from server.core.past_time import Instants
from server.core.read_envelope import Applied
from server.identity.app.request_scope import request_scope
from server.knowledge.api.models_knowledge import CITATION_PRIOR_RECENT
from server.knowledge.app import permission_recheck, repo_docs
from server.knowledge.app.readable import readable_named
from server.knowledge.app.source_access import ReadPlan, prepare
from server.knowledge.domain.catalog_card import CARD_URI_SCHEME
from server.knowledge.domain.search_order import Order, listing_filters, order_for, recent_words
from server.knowledge.domain.session_refs import parse_ref
from server.memory.api.models_loom_search import SearchInput, SectionName, memory_filter
from server.memory.app import past_time
from server.memory.app.loom_search.sections import SearchPlan, Seen, plan_filters
from server.memory.app.loom_search.tracker_leg import TrackerSearchPlan, prepare_tracker_search
from server.memory.app.search import date_window
from server.observability import degradations
from server.settings import settings

if TYPE_CHECKING:
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app.knowledge_search import SearchScope
    from server.memory.app.search_pages import ParkedPage

log = logging.getLogger(__name__)

# The corpora a request may select; `live` is asked for by its own field.
SECTION_NAMES: Final[tuple[str, ...]] = get_args(SectionName)
# The sections that honour `sources` and `kinds`.
SOURCE_SECTIONS: Final = frozenset({"knowledge", "catalog", "live"})
SOURCES_WITHOUT_SECTION: Final = (
    "sources and kinds filter the knowledge, catalog and live sections; add knowledge or "
    "catalog to sections or leave sources and kinds out."
)
CITATION_PRIOR_BY_DATE: Final = (
    f"{CITATION_PRIOR_RECENT} or with a query of no word, which lists by date."
)
# The knowledge options `search.query` passes to its knowledge section as sent.
PASSTHROUGH: Final = (
    "search_mode",
    "lexical_weight",
    "narrow_spans",
    "collapse_sections",
    "session_ids",
    "source_classes",
    "formats",
    "block_types",
    "brute_force",
    "rerank",
    "snippet_chars",
    "linked_to",
    "not_linked",
    "facets",
    "facet_counts",
    "facet_values",
)


class Named(NamedTuple):
    """The namespaces a request names (`namespaces`): those the caller reads, in its
    order, and how many others it named, unreadable and unknown alike; both None when it
    names none."""

    readable: tuple[str, ...] | None = None
    unread: int | None = None


async def named_set(input: SearchInput) -> Named:
    """The readable names of `input.namespaces`, each checked as a read of its own
    (`readable_named`)."""
    if not input.namespaces:
        return Named()
    readable, unread = await readable_named(input.org, input.namespace, list(input.namespaces))
    return Named(tuple(readable), unread)


def instants_asked(input: SearchInput, order: Order) -> Instants | None:
    """The instants `input`'s time fields ask for, None for none. Memory answers at
    another time, and the addressed namespace's documents at a record time alone; an
    argument only today's state answers is refused beside a time field, as is a
    selection of sections none of which answers then, or a document filter at a validity
    time, when no section that answers then reads documents (`instants_of`)."""
    validity = input.as_of is not None
    answering = {"memory"} if validity else {"memory", "knowledge"}
    return past_time.instants_of(
        "search.query",
        known_as_of=input.known_as_of,
        as_of=input.as_of,
        todays={
            "namespaces": bool(input.namespaces),
            "namespace_scope": input.namespace_scope == "all_mine",
            "live": input.live,
            "page": input.page.strip(),
            "bodies": input.bodies == "unit",
            "reviewed_only": input.reviewed_only,
            "entity_type": input.entity_type is not None,
            "since": input.since is not None,
            "until": input.until is not None,
            # The literal filters read today's chunks.
            "contains": input.contains is not None,
            "match": input.match == "all",
            "uri_prefix": bool(input.uri_prefix),
            "sections": input.sections is not None and not answering & set(input.sections),
            # The source filters read today's registry, the link filters today's links,
            # and a listing by date today's rows.
            "sources": bool(input.sources),
            "kinds": bool(input.kinds),
            "linked_to": input.linked_to is not None,
            "not_linked": input.not_linked is not None,
            "date": input.date == "created",
            "order": order == "recent",
            # A recheck asks the source whether the caller reads the item now.
            "recheck_permissions": input.recheck_permissions > 0,
            # Links are read as they stand now.
            "expand": input.expand is not None and input.expand.links is not None,
            # The document filters, which only the knowledge section honours.
            "session_ids": validity and bool(input.session_ids),
            "source_classes": validity and bool(input.source_classes),
            "formats": validity and bool(input.formats),
            "block_types": validity and bool(input.block_types),
            # The citation prior reads today's citations.
            "citation_prior": input.citation_prior > 0,
        },
    )


class ServedOrder(NamedTuple):
    """The order a `search.query` is served in (`served_order`)."""

    order: Order
    # Its `applied` entry when the rule served it otherwise than sent.
    applied: Applied | None
    # Whether the query holds no word, so the knowledge section lists what the filters keep.
    listing: bool


def served_order(input: SearchInput) -> ServedOrder:
    """The order `input` is served in (`search_order.order_for`), a word being any run of
    letters or digits of the query, as a search by date matches it
    (`search_order.recent_words`). An order by date refuses a citation prior, which
    reorders by relevance."""
    words = recent_words(input.query)
    order, applied = order_for(tokens=words, filters=listing_filters(input), requested=input.order)
    if input.citation_prior > 0 and order == "recent":
        raise ValidationError(CITATION_PRIOR_BY_DATE, field="citation_prior")
    return ServedOrder(order, applied, not words)


def continued_order(input: SearchInput, order: Order) -> ServedOrder:
    """The order a page of `input` is served in: `order`, the one its first call was
    served in. The order rule is not run again: a first call an older build served may
    hold no word and no filter, and is read by relevance. Only a page by date of a query
    with no word continues a listing."""
    return ServedOrder(order, None, order == "recent" and not recent_words(input.query))


def seen_refs(refs: Sequence[str]) -> Seen:
    """The refs of `exclude` by the section that serves them, each once: a document hit's
    ref (`is_hit_ref`), a catalogue card hit's (`is_card_ref`), a conversation turn's ref
    (`session_refs.parse_ref` reads it), a catalogue card's address (`catalog://`), else a
    memory key. A memory key may be written as a card's address, so such a ref goes to
    the memory section too."""
    documents: list[str] = []
    cards: set[str] = set()
    turns: set[str] = set()
    keys: list[str] = []
    for ref in dict.fromkeys(refs):
        if is_hit_ref(ref):
            documents.append(ref)
        elif is_card_ref(ref):
            cards.add(ref)
        elif _is_turn(ref):
            turns.add(ref)
        else:
            keys.append(ref)
            if ref.startswith(CARD_URI_SCHEME):
                cards.add(ref)
    return Seen(tuple(sorted(documents)), frozenset(turns), tuple(sorted(keys)), frozenset(cards))


def _is_turn(ref: str) -> bool:
    try:
        parse_ref(ref)
    except ValueError:
        return False
    return True


async def build_plan(
    input: SearchInput,
    *,
    parked: ParkedPage | None = None,
    cursor: str | None = None,
    continued: bool = False,
    served: ServedOrder | None = None,
    named: Named | None = None,
) -> SearchPlan:
    """The plan of `input`, addressed to the namespace the transport authorized, with the
    page its `page` names as the handler read it (`parked`), in the order `served` (the
    handler's, computed here when not given). A later page of a listing ordered by date
    (`continued`) continues its knowledge search from the `knowledge.search` cursor
    `cursor`, by date, and selects what is left of its sources: a source gone since its
    first page selects nothing instead of being refused. An `all_mine` search also reads
    the caller's memory-kind namespaces; when they cannot be resolved it narrows to
    `namespace`, never widens. A request that names its namespaces reads the readable
    ones instead (`named`, when the caller checked them already), the addressed namespace
    only when listed, no repository a code scope would add (a listed one is read as any
    other name) and the tracker namespaces among them; with none readable nothing is read
    and every section is skipped.

    The tracker search is prepared here when the request selects it, so its targets
    share the consent; its error is kept for the tracker section to report. A caller
    with no readable tracker namespace has no tracker corpus, so the section is not
    listed. Under `reviewed_only` or `entity_type`, a narrowed read, a literal or document
    filter (`plan_filters`) or a time field the search is not prepared, so no discovery
    tells whether the caller reads one: the section is listed and reports itself skipped. The
    knowledge scope and source access are prepared after the consent is narrowed,
    unless the knowledge section does not run; at a record time the knowledge section
    reads the addressed namespace's passages then, and what that read cannot honour is
    refused here. The link filters and facets are compiled before the knowledge scope is
    prepared (`compile_links`, `compile_facets`), so a filter or facet they refuse refuses
    the request."""
    from server.knowledge.app import past_time as knowledge_past
    from server.knowledge.app.knowledge_search import resolve_scope

    if served is None:
        # A page continues its first call's order: the order rule refuses none.
        served = continued_order(input, "recent") if continued else served_order(input)
    order, order_applied, listing = served
    instants = instants_asked(input, order)
    sections = set(input.sections or SECTION_NAMES)
    # A live hit is undated and carries no tag: under a window, required or excluded tags
    # or a later page the live sources are not asked, nor when the memory section alone
    # answers.
    if input.live and not (
        memory_filter(input) is not None
        or date_window.asked(input)
        or input.page.strip()
        or input.tags
        or input.exclude_tags
    ):
        sections.add("live")
    sourced = bool(input.sources or input.kinds)
    if sourced and not sections & SOURCE_SECTIONS:
        raise ValidationError(
            SOURCES_WITHOUT_SECTION,
            reason="sources_without_section",
            field="sources" if input.sources else "kinds",
        )
    seen = seen_refs(input.exclude)
    knowledge_at = None
    if instants is not None and instants.world is None and "knowledge" in sections:
        knowledge_at = knowledge_input(
            input, "this", order=order, exclude=seen.documents, known_as_of=input.known_as_of
        )
        knowledge_past.check_search(knowledge_at)
    if named is None:
        named = await named_set(input)
    names = named.readable
    # False for a named set the caller reads none of: no fan-out, repository, source,
    # tracker or knowledge scope is read for it, and every section it selects is listed
    # skipped (`run_sections`).
    reads = names != ()
    read, skipped, namespace_scope = await _fanout(input, names, instants)
    # Under a code scope the repository's documents and decisions are read too (on a later
    # page, its documents only); at another time no section reads them, and a named set
    # reads a listed repository as any other of its names.
    repo_namespace, repo_cut = "", False
    if instants is None and names is None:
        repo_namespace = await repo_namespace_in_scope(input.org)
        repo_cut = not repo_namespace and repo_cut_in_scope(input.org)
    narrowed = request_scope().narrowed
    if input.page.strip() or (
        input.sections is None and not settings.mcp_loom_search_catalog_enabled
    ):
        # The catalogue cards come with a first page alone: a later page continues the
        # hits of the others. Turned off, a search that names no sections leaves them out,
        # and one that names them hears it (`CatalogSection.applies`).
        sections.discard("catalog")
    filters = plan_filters(input)
    # The knowledge section's renderer reads the served value from its input. A search
    # whose knowledge section does not render rechecks nothing, so it names no clamp.
    renders = "knowledge" in sections and memory_filter(input) is None
    rechecks, recheck_applied = permission_recheck.clamp(
        input.recheck_permissions if renders else 0
    )
    # Refused here, before any section reads, alike for a name that does not exist and
    # one the caller cannot read; the knowledge section searches the scope resolved here.
    know_input = knowledge_input(
        input,
        namespace_scope,
        order=order,
        cursor=cursor,
        exclude=seen.documents,
        recheck_permissions=rechecks,
    )
    with named_scope(input.org, names):
        scope = await resolve_scope(know_input, refuse=not continued) if sourced and reads else None
    # Under a literal or source filter, an order by date or a time field, the tracker
    # section is skipped (`filter_skip`, `order_skip`, `time_skip`): no discovery.
    skips_tracker = filters or sourced or order == "recent" or instants is not None
    prepared = (
        reads
        and "tracker" in sections
        and memory_filter(input) is None
        and not (narrowed or skips_tracker)
    )
    tracker = await _tracker(input) if prepared else None
    if prepared and tracker is None:
        sections.discard("tracker")
    if names is not None and isinstance(tracker, TrackerSearchPlan):
        tracker = _tracker_within(tracker, input.org, names)
    # A named set's every readable name is read, each section up to its own cap.
    if reads:
        await _narrow_consent(input.org, read if names is None else names, repo_namespace, tracker)
    # The knowledge plane records no review by another person and no entity type: under
    # `reviewed_only` or `entity_type` its section is skipped, and no scope is resolved for
    # it. At another time it reads the addressed namespace alone, as `knowledge_at` asks.
    knowledge = None
    if reads and "knowledge" in sections and memory_filter(input) is None and instants is None:
        with named_scope(input.org, names):
            knowledge = await _linked_knowledge(know_input, repo_namespace, scope)
    live_deadline_s, live_applied = _live_deadline(
        input.live_deadline_ms if "live" in sections else None
    )
    return SearchPlan(
        input=input,
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        query=input.query,
        top_k=input.top_k,
        namespace_scope=namespace_scope,
        namespaces=tuple(read),
        namespaces_skipped=tuple(skipped),
        repo_namespace=repo_namespace,
        repo_cut=repo_cut,
        tracker=tracker,
        sections=frozenset(sections),
        narrowed=narrowed,
        view=input.coverage,
        knowledge=knowledge,
        min_similarity=float(
            settings.mcp_loom_search_knowledge_min_similarity
            if input.min_similarity is None
            else input.min_similarity
        ),
        filters=filters,
        live_deadline_s=live_deadline_s,
        live_applied=live_applied,
        parked=parked,
        order=order,
        listing=listing,
        order_applied=order_applied,
        recheck_applied=recheck_applied,
        source_scope=scope,
        exclude=seen,
        named=names,
        unread_count=named.unread,
        instants=instants,
        knowledge_at=knowledge_at,
    )


def memory_address(addressed: str, names: Sequence[str] | None, read: Sequence[str]) -> str:
    """The address a named memory search uses both to park a page and to read it.
    The addressed namespace is eligible only within the memory leg's limit."""
    if names and addressed not in read:
        return names[0]
    return addressed


async def page_address(input: SearchInput, named: Named) -> str | None:
    """An agent continues from its home even if it searched a team alone. Use
    the same readable names and limit as the first page, before reading a blob."""
    names = named.readable
    if names is None:
        return input.namespace
    if not names:
        return None
    read, _, _ = await _fanout(input, names, None)
    return memory_address(input.namespace, names, read)


async def _fanout(
    input: SearchInput, names: tuple[str, ...] | None, instants: Instants | None
) -> tuple[list[str], list[str], Literal["this", "all_mine"]]:
    """The namespaces `input`'s sections read, those its fan-out's limit left unread, and
    the scope they were read under: the readable names of a named set (`names`), or the
    request's scope. A fan-out that cannot be resolved narrows to the addressed
    namespace."""
    from server.auth.fanout import namespaces_to_search

    if names == ():
        return [], [], "all_mine"  # a named set the caller reads none of reads no fan-out
    # A request that sets no scope reads `all_mine`, or `this` at another time, which
    # reads the addressed namespace alone.
    unset: Literal["this", "all_mine"] = "all_mine" if instants is None else "this"
    namespace_scope: Literal["this", "all_mine"] = (
        "all_mine" if names is not None else input.namespace_scope or unset
    )
    try:
        with named_scope(input.org, names):
            read, skipped = await namespaces_to_search(input.org, input.namespace, namespace_scope)
    except Exception as e:  # noqa: BLE001 — no fan-out namespaces narrows the search, never widens
        degradations.partial("loom_search", "namespaces_unresolved", e)
        log.warning("search namespace resolution failed (non-fatal): %s", e)
        # Consent is narrowed over the addressed namespace (plus the code scope's
        # repository namespace), so no section reads wider than its consent.
        return [input.namespace], [], "this"
    return list(read), list(skipped), namespace_scope


async def _narrow_consent(
    org: str,
    read: Sequence[str],
    repo_namespace: str,
    tracker: TrackerSearchPlan | BaseException | None,
) -> None:
    """Narrow the request's capture consent over every namespace its sections read:
    `read`, the code scope's repository and the prepared tracker's namespaces, each
    under its own org."""
    from server.observability.capture_consent import narrow_to

    consent = list(read)
    if repo_namespace and repo_namespace not in consent:
        consent.append(repo_namespace)
    if isinstance(tracker, TrackerSearchPlan) and tracker.org == org:
        consent.extend(ns for ns in tracker.namespaces if ns not in consent)
    await narrow_to(org, consent)
    if isinstance(tracker, TrackerSearchPlan) and tracker.org != org:
        await narrow_to(tracker.org, list(tracker.namespaces))


def _tracker_within(
    tracker: TrackerSearchPlan, org: str, names: Sequence[str]
) -> TrackerSearchPlan | None:
    """`tracker` reading only the tracker namespaces of `org` among `names`, a duplicate
    check's targets too; None when it holds none of them, for the section to report
    itself skipped."""
    held = tuple(ns for ns in tracker.namespaces if ns in names) if tracker.org == org else ()
    if not held:
        return None
    duplicate = tracker.duplicate
    if duplicate is not None:
        duplicate = dataclasses.replace(duplicate, targets=held)
    return dataclasses.replace(tracker, namespaces=held, duplicate=duplicate)


def _live_deadline(requested: int | None) -> tuple[float, Applied | None]:
    """The live section's seconds for `live_deadline_ms`: the default when unset, the
    ceiling when past it, which `applied` then names."""
    if requested is None:
        return settings.knowledge_live_search_timeout_s, None
    max_s = settings.knowledge_live_search_timeout_max_s
    if requested / 1000 <= max_s:
        return requested / 1000, None
    applied = Applied(
        field="live_deadline_ms",
        requested=requested,
        served=int(max_s * 1000),
        setting="knowledge_live_search_timeout_max_s",
    )
    return max_s, applied


async def _tracker(input: SearchInput) -> TrackerSearchPlan | Exception | None:
    """The prepared tracker search, None when the caller reads no tracker namespace, or
    the error its preparation raised."""
    try:
        return await prepare_tracker_search(input.query, org=input.org, top_k=input.top_k)
    except Exception as e:  # noqa: BLE001 — the tracker section reports it; the others answer
        return e


def knowledge_input(
    input: SearchInput,
    namespace_scope: Literal["this", "all_mine"],
    *,
    order: Order,
    cursor: str | None = None,
    exclude: Sequence[str] = (),
    known_as_of: datetime | None = None,
    recheck_permissions: int = 0,
) -> KnowledgeSearchInput:
    """The `knowledge.search` input the knowledge section of `input` searches with, over
    `namespace_scope`, in `order`, from `cursor` when given, leaving out the document hit
    refs `exclude` (`seen_refs`), at the record time `known_as_of` when given, rechecking
    the access of `recheck_permissions` per-item hits (the served value), with the
    knowledge options `input` sends (`PASSTHROUGH`); a parked page reads its document refs
    under the same filters and rechecks none."""
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput

    # A search by date runs no literal passes: pass on only a `literal` the request sent,
    # so neither `applied` nor the cursor digest carries the default.
    literal = (
        input.literal if order == "relevance" or "literal" in input.model_fields_set else "off"
    )
    return KnowledgeSearchInput(
        org=input.org,
        namespace=input.namespace,
        query=input.query,
        top_k=input.top_k,
        tags=list(input.tags),
        tags_every=input.tags_every,
        exclude_tags=list(input.exclude_tags),
        namespace_scope=namespace_scope,
        include_turns=input.include_turns,
        since=input.since,
        until=input.until,
        lifecycle=input.lifecycle,
        contains=input.contains,
        contains_whole=input.contains_whole,
        match=input.match,
        uri_prefix=list(input.uri_prefix),
        literal=literal,
        sources=list(input.sources),
        kinds=list(input.kinds),
        date=input.date,
        order=order,
        cursor=cursor,
        exclude=list(exclude),
        dedupe=input.dedupe,
        collapse_documents=input.collapse_documents,
        prefer=list(input.prefer),
        rewrite=input.rewrite,
        known_as_of=known_as_of,
        recheck_permissions=recheck_permissions,
        # The one hit field the search reads only when named; the transport projects the rest.
        fields=["facets"] if "facets" in (input.fields or ()) else None,
        **{name: getattr(input, name) for name in PASSTHROUGH},
    )


async def _linked_knowledge(
    input: KnowledgeSearchInput, repo_namespace: str, scope: SearchScope | None
) -> tuple[repo_docs.RepoSearchRequest | Exception, ReadPlan]:
    """`_prepare_knowledge`, with `input`'s link filters and facets compiled onto it first,
    outside the preparation, whose error only the knowledge section would report: a
    filter or facet they refuse refuses the request, as on knowledge.search. Fields to
    count sent with no filter (`facet_counts` alone) filter nothing, so the other
    sections serve beside them: a read of the scope or of the declared fields that fails,
    or a scope past a read's bound, leaves the knowledge section unavailable, as a failed
    preparation does, and only a field they refuse refuses the request (`_refused`). The
    search reads the scope they were compiled over."""
    from server.knowledge.app.knowledge_search import (
        compile_facets,
        compile_links,
        faceted,
        link_filtered,
        resolve_scope,
    )

    links, facets = link_filtered(input), faceted(input)
    if not (links or facets):
        return await _prepare_knowledge(input, repo_namespace, scope)
    try:
        scope = scope or await resolve_scope(input)
        if links:
            await compile_links(input, scope=scope)
        if facets:
            await compile_facets(input, scope=scope)
    except Exception as error:  # fields to count alone leave the other sections available
        if links or input.facets or _refused(error):
            raise
        return error, ReadPlan(input.org)
    return await _prepare_knowledge(input, repo_namespace, scope)


def _refused(error: Exception) -> bool:
    """Whether `error` refuses what the request sent rather than the scope it reads: a
    ValidationError, but not a scope past a read's bound (`ScopeTooLargeError`)."""
    return isinstance(error, ValidationError) and not isinstance(error, ScopeTooLargeError)


async def _prepare_knowledge(
    input: KnowledgeSearchInput, repo_namespace: str, scope: SearchScope | None
) -> tuple[repo_docs.RepoSearchRequest | Exception, ReadPlan]:
    """The knowledge scope (with the repository's documents), over `scope` when the plan
    resolved it, and its source access, or the error resolving it raised with an empty
    access, which the knowledge section reports."""
    try:
        request = await repo_docs.resolve_repo_search(
            input, repo_namespace=repo_namespace, scope=scope
        )
        return request, await prepare(
            input.org, request.namespaces, keeps_stale=True, counts_left_out=True
        )
    except Exception as error:  # noqa: BLE001 — a failed knowledge scope leaves other sections available
        return error, ReadPlan(input.org)

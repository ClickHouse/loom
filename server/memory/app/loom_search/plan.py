"""`build_plan`: what a `search.query` request reads, settled before any section starts.

The namespaces come from one read, so the coverage never names a namespace the sections
did not read. Prompt text is captured at the most restrictive consent of every namespace
read, the code scope's repository namespace and every planned tracker namespace
included, before any section runs.
"""

from __future__ import annotations

import logging
from typing import Final, Literal, get_args

from server.code.app.repo_scope import repo_namespace_in_scope
from server.identity.app.request_scope import request_scope
from server.memory.api.models_loom_search import SearchInput, SectionName
from server.memory.app.loom_search.sections import SearchPlan
from server.memory.app.loom_search.tracker_leg import TrackerSearchPlan, prepare_tracker_search
from server.memory.app.search import date_window
from server.observability import degradations

log = logging.getLogger(__name__)

# The corpora a request may select; `live` is asked for by its own field.
SECTION_NAMES: Final[tuple[str, ...]] = get_args(SectionName)


async def build_plan(input: SearchInput) -> SearchPlan:
    """The plan of `input`, addressed to the namespace the transport authorized. An
    `all_mine` search also reads the caller's memory-kind namespaces; when they cannot
    be resolved it narrows to `namespace`, never widens.

    The tracker search is prepared here, so its targets share the consent; its error
    is kept for the tracker section to report. Under `reviewed_only` or a narrowed read
    it is not prepared and the section reports itself skipped. A caller with no
    readable tracker namespace has no tracker corpus, so the section is not listed."""
    from server.auth.fanout import namespaces_to_search
    from server.observability.capture_consent import narrow_to

    namespace_scope: Literal["this", "all_mine"] = input.namespace_scope or "all_mine"
    try:
        read, skipped = await namespaces_to_search(input.org, input.namespace, namespace_scope)
    except Exception as e:  # noqa: BLE001 — no fan-out namespaces narrows the search, never widens
        degradations.partial("loom_search", "namespaces_unresolved", e)
        log.warning("search namespace resolution failed (non-fatal): %s", e)
        # Consent is narrowed below over the addressed namespace (plus the code
        # scope's repository namespace), so no section reads wider than its consent.
        read, skipped, namespace_scope = [input.namespace], [], "this"
    # Under a code scope the repository's documents and decisions are read too (on a later
    # page, its documents only).
    repo_namespace = await repo_namespace_in_scope(input.org)
    narrowed = request_scope().narrowed
    prepared = not (input.reviewed_only or narrowed)
    tracker = await _tracker(input) if prepared else None
    consent = [*read, repo_namespace] if repo_namespace else list(read)
    if isinstance(tracker, TrackerSearchPlan) and tracker.org == input.org:
        consent.extend(ns for ns in tracker.namespaces if ns not in consent)
    await narrow_to(input.org, consent)
    if isinstance(tracker, TrackerSearchPlan) and tracker.org != input.org:
        await narrow_to(tracker.org, list(tracker.namespaces))
    sections = set(input.sections or SECTION_NAMES)
    if prepared and tracker is None:
        sections.discard("tracker")
    # A live hit is undated: under a window, tags or a later page the live sources are
    # not asked, nor under `reviewed_only`.
    if input.live and not (
        input.reviewed_only or date_window.asked(input) or input.page.strip() or input.tags
    ):
        sections.add("live")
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
        tracker=tracker,
        sections=frozenset(sections),
        narrowed=narrowed,
        view=input.coverage,
    )


async def _tracker(input: SearchInput) -> TrackerSearchPlan | BaseException | None:
    """The prepared tracker search, None when the caller reads no tracker namespace, or
    the error its preparation raised."""
    try:
        return await prepare_tracker_search(input.query, org=input.org, top_k=input.top_k)
    except Exception as e:  # noqa: BLE001 — the tracker section reports it; the others answer
        return e

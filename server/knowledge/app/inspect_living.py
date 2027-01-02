"""What knowledge.inspect reports of living documents: the namespace's anchors and open
marks, each repository the caller reads that its documents describe (check state, open
code marks and a 30-day trend across the namespaces the caller reads), and the anchors
and open marks of the documents it lists. Every count of anchors, marks and mark events
takes only those the caller's label scope serves, as a `repo` list serves them.

Both totals take the repositories the namespace's live parse records are scoped to, read
once for both. The anchor totals count every one, since they name none; a repository the
caller cannot read gets no entry of its own."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import date, timedelta

from server.core.background import bounded_gather, gather_or_cancel
from server.knowledge.api.models_inspect import (
    AnchorStateCount,
    AnchorTotals,
    InspectDocument,
    MarkTrendDay,
    RepoAnchorTotals,
)
from server.knowledge.app import anchor_views, document_rules, list_living, marks_read
from server.knowledge.app.code_readers import repo_display_names
from server.knowledge.domain.check_rules import PRECISION_WINDOW_DAYS
from server.knowledge.domain.document_review import ReviewRules
from server.knowledge.domain.mark_notes import CheckView
from server.knowledge.store import document_anchors, document_marks
from server.knowledge.store import documents as documents_repo

TREND_DAYS = 30  # not a setting: the days a repository's trend covers
# Repositories totalled at once, each holding up to two statements, so a namespace scoped
# to many keeps the process's ClickHouse slots for other requests.
REPOSITORY_CONCURRENCY = 4  # not a setting: bounds this read's concurrent statements
_OP = "knowledge.inspect"  # the op unread rules are noted under


async def anchor_totals(org: str, namespace: str, repo_ids: Sequence[str]) -> AnchorTotals:
    """The live anchors by state and channel of the namespace's live documents the
    caller's label scope serves (`document_anchors.totals`), in every repository of its
    scope (`repo_ids`) and in none, and the open marks by cause and state that scope
    serves of it (`document_marks.namespace_states`)."""
    names = repo_display_names(org)
    trunks = {names[rid] for rid in repo_ids if rid in names} | {""}
    rows, states = await asyncio.gather(
        document_anchors.totals(org, namespace, sorted(trunks)),
        document_marks.namespace_states(org, namespace),
    )
    rolled = next((r for r in rows if r["rolled"]), None)
    return AnchorTotals(
        anchored_documents=int(rolled["documents"]) if rolled else 0,
        anchors=[
            AnchorStateCount(
                state=str(r["state"]),
                channel=str(r["channel"]),
                anchors=int(r["anchors"]),
                tracking=int(r["tracking"]),
            )
            for r in rows
            if not r["rolled"]
        ],
        open_marks=sum(states.values()),
        open_marks_by_state=states,
    )


async def repositories(
    org: str, repo_ids: Sequence[str], today: date, namespaces: marks_read.MarkNamespaces
) -> list[RepoAnchorTotals]:
    """Each repository the caller reads of the namespace's scope (`repo_ids`), by name,
    with its check state, its open code marks and their last `TREND_DAYS` UTC days
    (ending `today`) across the namespaces the caller reads (`namespaces`, which the
    report's flag precision shares), counting only the marks and events its label scope
    serves."""
    page = await marks_read.marks_for(org, [], repos=repo_ids)
    views = marks_read.page_checks(page, [], repo_ids)  # a reader's only: no document names one
    return await bounded_gather(
        REPOSITORY_CONCURRENCY, (_repository(org, v, today, namespaces) for v in views)
    )


async def _repository(
    org: str, view: CheckView, today: date, namespaces: marks_read.MarkNamespaces
) -> RepoAnchorTotals:
    """The open code marks the caller's label scope serves of the namespaces the caller
    reads that hold one in the repository (`document_marks.repo_open_count`), and the
    trend over the events it serves of the ones a mark opened or closed in during the
    days (`document_marks.daily_events`), so marks that all closed still show the days
    they closed. A mark or event of a document hidden from the caller counts nowhere,
    and a namespace holding only such marks or events takes no place of either list's
    cap (`marks_read.MarkNamespaces`)."""
    repo_id = view.repo_id
    first = today - timedelta(days=TREND_DAYS - 1)
    # over the flag precision's days, which hold the trend's: the report's document check
    # read them already
    holding, active = await namespaces.of(
        repo_id, first=min(first, today - timedelta(days=PRECISION_WINDOW_DAYS)), last=today
    )
    open_now, events = await asyncio.gather(
        document_marks.repo_open_count(org, holding, repo_id),
        document_marks.daily_events(org, active, repo_id, first=first, last=today),
    )
    return RepoAnchorTotals(
        repo=repo_id,
        checked=marks_read.check_out(view),
        open_marks=open_now,
        trend=trend(open_now, events, first=first, last=today),
    )


def trend(
    open_now: int, events: Mapping[date, tuple[int, int]], *, first: date, last: date
) -> list[MarkTrendDay]:
    """Each day from `first` to `last` (today), oldest first: the marks open at its end,
    worked back from `open_now` through each later day's openings and closings, and its
    own (`events`: day -> (opened, closed); a day with neither is absent). Never below 0:
    past their caps, `open_now` and `events` cover different namespaces."""
    days: list[MarkTrendDay] = []
    open_at_end = open_now
    day = last
    while day >= first:
        raised, cleared = events.get(day, (0, 0))
        days.append(MarkTrendDay(day=day, open=open_at_end, raised=raised, cleared=cleared))
        open_at_end = max(open_at_end - raised + cleared, 0)
        day -= timedelta(days=1)
    return days[::-1]


async def document_living(
    org: str,
    docs: Sequence[InspectDocument],
    rules: Callable[[], Awaitable[Mapping[str, ReviewRules]]],
) -> None:
    """Set each live listed document's `anchors` and `marks`, as served to the caller,
    the marks' notes worded for the verdict the caller's write would get under `rules()`
    (`agent_rules`), asked only when a listed document is live. Each is read under the
    name that stores the document (`InspectDocument._stored_in`), the target's derived
    shadow for a labelled one, so a person's kept document and the shared one at its
    address each carry their own, and a document stored in the shadow is judged by its
    target's rules, as its writes are."""
    # not served: the list rows give the documents' marks; their preview is not read
    keys = [(d._stored_in, d.source_uri) for d in docs if d.deleted_at is None]
    if not keys:
        return
    uris_in: dict[str, list[str]] = {}
    for ns, uri in keys:
        uris_in.setdefault(ns, []).append(uri)
    anchors, page, rows, by_target = await asyncio.gather(
        gather_or_cancel(
            *(anchor_views.documents_served(org, ns, uris) for ns, uris in uris_in.items())
        ),
        marks_read.marks_for(org, keys),
        documents_repo.owner_rows_at(org, keys),
        rules(),
    )
    anchored = {
        (ns, uri): out
        for ns, found in zip(uris_in, anchors, strict=True)
        for uri, out in found.items()
    }
    served = marks_read.served(page)
    living = list_living.Living(org, page, served)
    by_key = {list_living.stored_at(r): living.fields(r, by_target) for r in rows}
    for doc in docs:
        key = (doc._stored_in, doc.source_uri)
        if key in by_key:
            doc.anchors = anchored.get(key, [])
            doc.marks = by_key[key].get("marks", [])


async def agent_rules(org: str, namespace: str) -> Mapping[str, ReviewRules]:
    """The namespace's review rules for an agent caller, by namespace; none for a person,
    whose write they never decide."""
    return await document_rules.rules_for_agent(org, [namespace], op=_OP) or {}

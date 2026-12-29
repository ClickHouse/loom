"""decision.review_queue: the decisions of a namespace that wait for a reviewer, newest
first, each with every kind it waits for (`review_state.REVIEW_KINDS`): a pending proposed
revision, a version a narrowing stated again from the collection's sources while the kept
text moved to a decision of the mirror (`returned`, at every date, with who had confirmed
it), a mined decision of any origin no person confirmed, an owner or decision maker
no person confirmed, and to a writer an open decision whose owner left, which only
`kind` owner_inactive lists; and with `marked_wrong` the decisions whose mark stands,
newest mark first (docs/features/tasks-and-decisions.md, "Review queue").

A narrow key page orders, filters, counts and pages one row per decision
(`server/memory/store/review_queue.py`): S-Q1 judges "waits for a person" by the
attestation `verified_by` projects, S-Q2 lists the decisions with a reject record. Then one
round of keyed reads fetches what the page's rows show, and the review records, decision
records, proposals and owners decide again: a row they find waiting for none of the kinds
the page listed it for, or whose head moved, is dropped, and so is one whose speaking
edge, which it is served by, falls outside the filters the page applied to the edge it
lists it by, so a page can be short and `total` is an upper bound. A row's kinds are every
one its reads find, whatever the filter. The records and the heads are what a row's state
and actions are judged on, so a failed read of either fails the request; a failed read of
the items' facts, of the caller's roles, of the turns around a quote or of the memory
versions that name who confirmed a `returned` version serves the rows without what it
decides, named in `degraded`.

A decision whose remaining sources are stating a version again after a privacy removal
leaves every view and count but its `memory_key` filter, which lists it with every review
action refused (`rederiving`) until that ends.

A document in another namespace than the decision's serves its facts, links and turns only
to a caller who may read that namespace; its recorded participant emails and person keys
decide only whether the caller took part, and are never served.
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Final, NamedTuple, cast

from server.auth.authz import row_reach
from server.auth.fail_closed import note_answered_unverified
from server.core.cursor_envelope import filters_digest
from server.core.cursors import decode_bound_cursor, encode_bound_cursor
from server.core.datetimes import as_aware_utc, utc_now
from server.core.errors import (
    AuthInsufficientError,
    CursorFiltersChangedError,
    OverloadedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.knowledge.api.models_discussion import LowConfidenceSpan
from server.knowledge.app import discussion_reads, field_masking
from server.knowledge.app.discussion_reads import ItemFacts
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.domain.removals import PRIVACY_CAUSES
from server.memory.api.models_decision import (
    DecisionReviewQueueInput,
    DecisionReviewQueueOutput,
    QueueItem,
    QueueQuote,
    QueueRow,
    ReturnedOut,
)
from server.memory.api.models_trust import Origin, QuoteOut
from server.memory.app import decision_owners
from server.memory.app.decision import read_class
from server.memory.app.decision_people_resolve import served_addresses
from server.memory.app.decision_review import review_fleet_ready
from server.memory.app.decision_trust import (
    ActiveRecord,
    CallerIds,
    CitedDocs,
    DocAddress,
    ReviewChoice,
    RevisionDoc,
    TrustFields,
    caller_ids,
    check_flags_out,
    cited_doc,
    cited_documents,
    cited_facts,
    decision_guidance,
    edge_versions,
    is_mined,
    masked_revision,
    owners_left,
    quote_out,
    recording_files,
    rederiving_of,
    review_choice,
    revision_docs,
    revision_out,
    row_facts,
    served_flags,
    skipped,
    source_gone_of,
    speaking_documents,
    took_part,
)
from server.memory.app.provenance import deciding_actor
from server.memory.domain import trust
from server.memory.domain.decision_people import People, PeopleAddresses, key_tags
from server.memory.domain.lineage import (
    LineageEdge,
    MemoryKey,
    Quote,
    extractor_key,
    parse_citation,
)
from server.memory.domain.review_copy import OPEN_TO_REVIEW
from server.memory.domain.review_state import (
    DEFAULT_KINDS,
    HASHED_ACTIONS,
    MINED_ORIGINS,
    PERSON_ACTIONS,
    SENSITIVE,
    WRITER_REQUIRED,
    Confirmation,
    ReviewRecord,
    RowFacts,
    adopted,
    derive_confirmation,
    live_reviews,
    own_standing,
    people_lead,
    row_kinds,
    standing_reject,
    unconfirmed_kind,
)
from server.memory.domain.use_guidance import UseGuidance
from server.memory.store import (
    decision_proposals,
    decision_rederivations,
    decision_reviews,
    decision_sources,
)
from server.memory.store import review_queue as store
from server.memory.store.decision_proposals import Proposal
from server.memory.store.reads import heads_by_ids
from server.memory.store.records import active_decision_records, writer_versions
from server.memory.store.rows import MemoryRow
from server.observability import degradations
from server.observability.budgets import request_time_left_s
from server.operations.base import Role

_OP: Final = "decision.review_queue"
_ROLLOUT: Final = "not every replica reads decision reviews yet; retry once the rollout is done"
_FILTERS: Final = "marked_wrong lists by the mark: filter it by origin or memory_key only"
_OWNERS_LEFT: Final = (
    "Decisions whose owner left are listed to a writer of the namespace, who settles them."
)
# The filters of the waiting view: the marked_wrong view lists by the mark, at every date.
# Those None when unset filter when sent (`false` too), the others when set.
_WAITING_SENT: Final = ("has_check_flags", "needs_evidence", "kind")
_WAITING_SET: Final = ("source", "participant_mine", "source_uri")
CONTEXT_CHARS: Final = 300  # not a setting: wire contract of turn_before and turn_after
MORE_QUOTES: Final = 5  # not a setting: wire contract of more_quotes
# not a setting: the most a page's guidance reads take, inside what the op's budget leaves
GUIDANCE_TIMEOUT_S: Final = 0.2

# (agent, user_id, session_id, memory_key): whose decision record a row reads.
_Writer = tuple[str, str, str, str]
# (doc_namespace, source_uri, revision): a turn map and the text it indexes.
_DocRevision = tuple[str, str, int]


def _writer(head: MemoryRow) -> _Writer:
    return (head.agent, head.user_id, head.session_id, head.memory_key)


class _Parts(NamedTuple):
    """A decision record's statement parts and its people fields, the record, and the class
    it stores; '' for a record that stores none, and with no record."""

    outcome: str
    category: str
    scenario: str
    people: People = People()
    active: ActiveRecord | None = None
    source_class: str = ""


@dataclass(slots=True)
class _Kept:
    """A page row the records left in, with what its served row is built from."""

    head: MemoryRow
    facts: RowFacts
    records: list[ReviewRecord]
    confirmation: Confirmation
    origin: str = "recorded"
    edge: LineageEdge | None = None
    # The edge that stated the text the row serves, whose check flags mark that text.
    stating: LineageEdge | None = None
    cite: tuple[str, list[str]] | None = None
    page_time: datetime | None = None  # the time S-Q1 ordered it by
    page_item: DocAddress | None = None  # the item S-Q1 listed it by
    kinds: tuple[str, ...] = ()  # what it waits for, the first the one its row names
    proposal: Proposal | None = None  # its pending proposed revision
    # The memory versions that held the words of its active version before a narrowing
    # stated it again (`returned`); () for any other row.
    held_versions: tuple[int, ...] = ()

    @property
    def high(self) -> bool:
        """Its words are read only by id, audited: the list serves none of them."""
        return self.head.sensitivity == "high"


class _Grants(NamedTuple):
    """The caller's grants on the queue's namespace."""

    write: bool  # corrects, marks wrong and confirms any decision
    admin: bool  # marks wrong what another person confirmed, reopens another's mark


class _Facts(NamedTuple):
    """The facts of the document a mined row's edge quotes, else of the one it cites, for
    the participant match, whether the caller may read the document its edge quotes, and
    the facts the row's quote, item and check flags show: that document's, none of one the
    caller may not read."""

    judged: ItemFacts | None
    readable: bool
    shown: ItemFacts | None

    @property
    def source(self) -> str:
        """The name of the source the shown document came from, as a refusal's sentence
        names it; '' for one the caller may not read."""
        return self.shown.source_name if self.shown is not None else ""


class _Context(NamedTuple):
    """What every row of a page is built from beside its own head and records."""

    caller: str
    ids: CallerIds | None  # the caller's spellings and person keys; None: unread
    grants: _Grants | None  # None: the write or admin grant could not be read
    docs: CitedDocs
    parts: Mapping[_Writer, _Parts]
    maps: Mapping[_DocRevision, TurnMap]
    texts: Mapping[_DocRevision, str]
    marked: bool  # the marked_wrong view: the outcome is the head's statement
    facts: Mapping[str, _Facts]  # memory_id -> the facts of the documents the row names
    trust: Mapping[str, TrustFields]  # memory_id -> the row's trust fields
    guidance: Mapping[str, UseGuidance]  # memory_id -> its use guidance, where decided
    addresses: Mapping[str, PeopleAddresses]  # memory_id -> its persons' addresses
    revisions: Mapping[tuple[str, str], RevisionDoc]  # a proposal's document, by address
    # The memory ids whose remaining sources are stating a version again, every action
    # refused, read under the `memory_key` filter alone: every other view leaves them
    # out. None when that read failed, which leaves the rows it lists without actions.
    rederiving: frozenset[str] | None
    # memory_id -> the content hashes its active version stated before a narrowing stated
    # it again (`_confirmed_hashes`), for a `returned` row; none when that read failed
    confirmed_hashes: Mapping[str, frozenset[str]]


class _Position(NamedTuple):
    """Where a page ends, in the order S-Q1 pages by: the row's time, then its decision's
    key ('' in the marked view, which pages by time and id alone) and id."""

    at: datetime
    memory_key: str
    memory_id: str


class _Page(NamedTuple):
    rows: list[QueueRow]
    total: int
    participant_items: int = 0
    older_total: int = 0
    last: _Position | None = None  # the next page's position; None on the last


async def handle_decision_review_queue(
    input: DecisionReviewQueueInput,
) -> DecisionReviewQueueOutput:
    """The decisions of `namespace` that wait for a reviewer, newest first; with
    marked_wrong, the decisions whose mark stands, newest mark first."""
    if input.marked_wrong:
        _check_mark_filters(input)
    if not await review_fleet_ready():
        raise OverloadedError(_ROLLOUT, retry_after_s=30)
    scope = (_OP, input.org, input.namespace)
    digest = filters_digest(input.model_dump(exclude={"cursor", "limit"}))
    after = _position(input.cursor, scope, digest)
    caller = trust.fold_principal(deciding_actor())
    ids = await _caller_ids(input.org, caller)
    view = _marked if input.marked_wrong else _waiting
    page = await view(input, caller, ids, after)
    last = page.last
    cursor = (
        encode_bound_cursor(scope, last.at, f"{digest}|{last.memory_id}|{last.memory_key}")
        if last
        else ""
    )
    return DecisionReviewQueueOutput(
        rows=page.rows,
        total=page.total,
        participant_items=page.participant_items,
        older_total=page.older_total,
        next_cursor=cursor,
        degraded=degradations.current(),
    )


def _check_mark_filters(input: DecisionReviewQueueInput) -> None:
    sent = [n for n in _WAITING_SENT if getattr(input, n) is not None]
    sent += [n for n in _WAITING_SET if getattr(input, n)]
    if sent:
        raise ValidationError(_FILTERS, reason="filters", fields=sent)


def _position(cursor: str, scope: Sequence[str], digest: str) -> _Position | None:
    """The position a cursor names; None for the first page. A cursor of other filters is
    refused: its position is in another list."""
    if not cursor:
        return None
    at, extra = decode_bound_cursor(cursor, scope)
    made_for, _, rest = extra.partition("|")
    mid, _, key = rest.partition("|")
    if made_for != digest:
        raise CursorFiltersChangedError(
            "Send the filters the cursor was made with, or start again without it."
        )
    return _Position(as_aware_utc(at), key, mid)


async def _caller_ids(org: str, caller: str) -> CallerIds | None:
    """The caller's spellings and person keys from one read of the directory
    (`caller_ids`), matched against the items' recorded emails and participant keys and
    the decisions' people tags; None when the directory cannot be read, which leaves
    every row without actions and names the caller in no people tag."""
    try:
        return await caller_ids(org, caller)
    except Exception as e:  # noqa: BLE001 — a page degrades, never fails, on the directory
        degradations.partial("decision_trust", "roles_unread", e)
        degradations.partial("decision_people", "person_unread", e)
        return None


def default_view(*, since: datetime | None) -> store.QueueFilters:
    """What S-Q1 selects with no filter: DEFAULT_KINDS of every mined origin and of the
    recorded decisions, said since `since`. The worklist's `discussion_decision` count
    reads this view, so it counts the rows the list shows."""
    return store.QueueFilters(
        origins=(*MINED_ORIGINS, "recorded"), since=since, kinds=DEFAULT_KINDS
    )


def queue_filters(input: DecisionReviewQueueInput, *, since: datetime | None) -> store.QueueFilters:
    """What S-Q1 selects for `input`: the default view narrowed to its kind, its origin
    and its filters. A filter by a source or an item leaves out the recorded decisions,
    which no item holds."""
    view = default_view(since=since)
    origins = (input.origin,) if input.origin else view.origins
    if input.source or input.source_uri:
        origins = tuple(o for o in origins if o != "recorded")
    return replace(
        view,
        origins=origins,
        kinds=(input.kind,) if input.kind else view.kinds,
        source=input.source,
        source_uri=input.source_uri,
        memory_key=input.memory_key,
        has_check_flags=input.has_check_flags,
        needs_evidence=input.needs_evidence is True,
        participant_mine=input.participant_mine,
    )


async def departed_owner_tags(org: str, namespace: str, kinds: Sequence[str]) -> tuple[str, ...]:
    """The owner tags of the people whose account left, for a list of the owner_inactive
    kind; () for any other. The kind is listed to a writer of the namespace, who settles
    it, so a caller below it, or one whose grant could not be read, is refused
    `writer_required` and is not shown who left. A directory read that fails fails the
    list: no answer then claims that an owner left, or that none did."""
    if "owner_inactive" not in kinds:
        return ()
    reach = await row_reach(org, namespace, Role.WRITER)
    if not reach:
        if reach is None:
            note_answered_unverified()
        raise AuthInsufficientError(_OWNERS_LEFT, reason=WRITER_REQUIRED)
    return tuple((await decision_owners.inactive_keys(org)).owner_tags)


async def _waiting(
    input: DecisionReviewQueueInput,
    caller: str,
    ids: CallerIds | None,
    after: _Position | None,
) -> _Page:
    org, ns, limit = input.org, input.namespace, input.limit
    days = input.window_days
    f = queue_filters(input, since=utc_now() - timedelta(days=days) if days else None)
    owner_tags = await departed_owner_tags(org, ns, f.kinds)
    matched = ids or CallerIds()
    # The tags that name the caller as a decision's owner or decision maker.
    people_tags = tuple(key_tags(sorted(matched.keys)))

    async def keyed(f: store.QueueFilters, at: _Position | None, limit: int) -> store.KeyPage:
        return await store.queue_keys(
            org,
            ns,
            f,
            aliases=matched.spellings,
            person_keys=matched.keys,
            caller=caller,
            after=at,
            limit=limit,
            owner_tags=owner_tags,
            people_tags=people_tags,
        )

    page = await keyed(f, after, limit)
    keys = page.rows[:limit]
    total, mine, older = page.total, page.participant_items, 0
    if not keys and after is not None:
        counts = await keyed(f, None, 0)
        total, mine = counts.total, counts.participant_items
    elif not keys and f.since is not None:
        older = (await keyed(replace(f, since=None), None, 0)).total
    end = keys[-1] if len(page.rows) > limit else None
    last = _Position(end.item_time, end.memory_key, end.memory_id) if end else None
    rows = await _waiting_rows(input, caller, ids, frozenset(people_tags), keys) if keys else []
    return _Page(rows, total, mine, older, last)


async def _waiting_rows(
    input: DecisionReviewQueueInput,
    caller: str,
    ids: CallerIds | None,
    people_tags: frozenset[str],
    keys: Sequence[store.QueueKey],
) -> list[QueueRow]:
    """The served rows of a waiting page: one round of keyed reads, the rows whose reads
    still find a kind the page listed them for, each with every kind they find whatever
    kind the page listed it for (`returned` from the narrowings' rows that stated their
    active records again), then the turns around their quotes and the documents of their
    proposed revisions. The page selected and counted its rows by the edge it lists them
    by; a row is served by the edge that speaks for it, so `origin`, `has_check_flags` and
    `participant_mine` are judged again on that edge, and a row that edge leaves out is
    dropped, as a settled one is."""
    org, ns = input.org, input.namespace
    cited: dict[str, set[str]] = {}
    for k in keys:
        if k.doc_namespace:
            cited.setdefault(k.doc_namespace, set()).add(k.source_uri)
    mids = [k.memory_id for k in keys]
    names = [k.memory_key for k in keys]
    mined_keys = [extractor_key(ns, key) for key in names]
    (edges, heads, parts, read), (docs, grants, pending, restated) = await asyncio.gather(
        asyncio.gather(
            decision_sources.edges_of_decisions(org, mined_keys),
            heads_by_ids(org, ns, mids),
            _statement_parts(org, ns, names),
            decision_reviews.records_of(org, [(ns, mid) for mid in mids]),
        ),
        asyncio.gather(
            _documents(org, ns, cited),
            _grants(org, ns),
            decision_proposals.pending_of(org, ns, names),
            decision_rederivations.returned_of(org, mined_keys),
        ),
    )
    # An owner who left is named only to a writer, who settles it, as memory.get names it.
    write = grants is not None and grants.write
    versions, left = await asyncio.gather(
        edge_versions(org, edges, _active(ns, parts)),
        owners_left(org, list(heads.values())) if write else skipped(set[str]()),
    )
    kept: list[_Kept] = []
    for k in keys:
        head = heads.get(k.memory_id)
        mined = extractor_key(ns, k.memory_key)
        key_edges = edges.get(mined, [])
        if head is None or head.status != "active" or _purge_pending(key_edges):
            continue
        # The edge the page row names, gone since (a cascade pass retired it): the row
        # would be judged on an item it no longer has, so it waits for the next read.
        edge = next(
            (
                e
                for e in key_edges
                if e.state == "live" and e.address == (k.doc_namespace, k.source_uri)
            ),
            None,
        )
        row = _fold(head, read) if edge is not None or not is_mined(head) else None
        if row is None:
            continue
        # The page lists the row by that edge; it is served, judged and filtered by the
        # edge that speaks for it, as every read of the decision and decision.review take
        # it: by its origin, as the marked view filters too, and by the check flags it
        # serves. A recorded decision has none.
        speaking = versions.edge(k.memory_id, mined, key_edges) or edge
        origin = speaking.origin if speaking is not None else k.origin
        if input.origin not in (None, origin):
            continue
        stating = versions.edge(k.memory_id, mined, key_edges, stated=True)
        flagged = speaking is not None and bool(served_flags(speaking, stating))
        if input.has_check_flags not in (None, flagged):
            continue
        proposal = _proposal_of(head, pending)
        held = parts.get(_writer(head))
        active = held.active if held is not None else None
        # The memory versions that held its active version's words before a narrowing
        # stated it again; None for a version no narrowing stated again.
        before = restated.get(mined, {}).get(active.record_id) if active is not None else None
        returned = before is not None
        row.kinds = _row_kinds(
            row, origin, held, proposal, owner_left=k.memory_id in left, returned=returned
        )
        row.held_versions = before or ()
        if set(k.kinds).isdisjoint(row.kinds):
            continue  # settled since the page was read
        if input.needs_evidence not in (None, row.confirmation.needs_evidence):
            continue
        row.edge, row.origin, row.page_time, row.proposal = speaking, origin, k.item_time, proposal
        row.stating, row.page_item = stating, edge.address if edge is not None else None
        kept.append(row)
    # The speaking edge may quote a document the page's edge does not name.
    edges_read = [r.edge for r in kept if r.edge is not None]
    proposals = [r.proposal for r in kept if r.proposal is not None]
    quoted, revisions = await asyncio.gather(
        speaking_documents(org, edges_read, cited, docs, {ns}, for_emails=True),
        revision_docs(org, proposals, edges, {ns}),
    )
    if input.participant_mine:
        kept = [r for r in kept if _mine(r, caller, ids or CallerIds(), people_tags, quoted)]
    return await _served(input, caller, ids, kept, quoted, parts, grants, revisions)


def _proposal_of(head: MemoryRow, pending: Mapping[str, list[Proposal]]) -> Proposal | None:
    """The decision's own pending proposed revision, the latest said; None without one."""
    key = (head.namespace, head.agent, head.user_id, head.session_id, head.memory_key)
    return next((p for p in pending.get(head.memory_key, []) if p.key == key), None)


def _row_kinds(
    row: _Kept,
    origin: str,
    parts: _Parts | None,
    proposal: Proposal | None,
    *,
    owner_left: bool,
    returned: bool = False,
) -> tuple[str, ...]:
    """Every kind the reads find the decision waiting for, whatever kind the page asked
    for, as memory.get names them but for `returned`, the queue's alone, since memory.get
    reads no re-derivation row: a pending proposal, an active version a narrowing stated
    again (`returned`) that its records read unconfirmed, a mined decision its records
    read unconfirmed, a people lead on its active record, an owner who left
    (`owner_left`)."""
    return row_kinds(
        unconfirmed=unconfirmed_kind(origin, row.confirmation.state) != "",
        lead=people_lead(parts.people if parts is not None else None),
        proposed=proposal is not None,
        owner_inactive=owner_left,
        returned=returned and row.confirmation.state == "unconfirmed",
    )


def _returned(records: Sequence[ReviewRecord], hashes: Collection[str], caller: str) -> ReturnedOut:
    """Who had confirmed or corrected the version a narrowing stated again: the newest
    standing confirmation or correction made at content that version stated before
    (`hashes`), never one of another version; '' when none stands, the version kept for
    another reason, or its content could not be read."""
    stood = [
        r for r in live_reviews(records) if r.action in PERSON_ACTIONS and r.sha256_after in hashes
    ]
    actor = stood[-1].actor if stood else ""
    return ReturnedOut(confirmed_by=actor, by_you=bool(actor) and actor == caller)


def _mine(
    r: _Kept, caller: str, ids: CallerIds, people_tags: frozenset[str], docs: CitedDocs
) -> bool:
    """Whether a waiting row is the caller's: a decision they confirmed or corrected and
    did not withdraw, one they own or decided (its row carries one of their `people_tags`),
    or one from the item it is judged on that they took part in. The page found so for the
    item it lists the row by, so only a row whose speaking edge quotes another is judged
    again, on that item's facts, as its review actions are."""
    if own_standing(r.records, caller) is not None or not people_tags.isdisjoint(r.head.tags):
        return True
    edge = r.edge
    if edge is None or edge.address == r.page_item:
        return True
    return took_part(caller, ids, r.origin, cited_facts(edge, r.cite, docs.facts))


def _purge_pending(edges: Sequence[LineageEdge]) -> bool:
    """An edge of the key carries a privacy cause: the next cascade pass purges the
    decision, so it is never offered for review."""
    return any(e.state != "deleted" and e.cause in PRIVACY_CAUSES for e in edges)


async def _marked(
    input: DecisionReviewQueueInput,
    caller: str,
    ids: CallerIds | None,
    after: _Position | None,
) -> _Page:
    org, ns, limit, key = input.org, input.namespace, input.limit, input.memory_key
    at = (after.at, after.memory_id) if after is not None else None
    page = await store.marked_keys(org, ns, memory_key=key, after=at, limit=limit)
    marks = page.rows[:limit]
    total = page.total
    if not marks and after is not None:
        total = (await store.marked_keys(org, ns, memory_key=key, after=None, limit=0)).total
    end = marks[-1] if len(page.rows) > limit else None
    last = _Position(end.marked_at, "", end.memory_id) if end else None
    rows = await _marked_rows(input, caller, ids, marks) if marks else []
    return _Page(rows, total, last=last)


async def _marked_rows(
    input: DecisionReviewQueueInput,
    caller: str,
    ids: CallerIds | None,
    marks: Sequence[store.MarkedKey],
) -> list[QueueRow]:
    """The served rows of a marked_wrong page: the page names ids only, so the heads and
    records come first, then the edges, records and items of the rows they leave in, and
    last the items their speaking edges quote that their citations do not name."""
    org, ns = input.org, input.namespace
    mids = [m.memory_id for m in marks]
    heads, read = await asyncio.gather(
        heads_by_ids(org, ns, mids), decision_reviews.records_of(org, [(ns, mid) for mid in mids])
    )
    kept: list[_Kept] = []
    for m in marks:
        head = heads.get(m.memory_id)
        row = _fold(head, read) if head is not None and head.status == "rejected" else None
        if row is not None and standing_reject(row.records) is not None:
            kept.append(row)
    mined = [r for r in kept if is_mined(r.head)]
    cited: dict[str, set[str]] = {}
    for r in mined:
        r.cite = parse_citation(r.head.source_resource_id or "")
        if r.cite is not None:
            cited.setdefault(r.cite[0], set()).update(r.cite[1])
    keys: list[MemoryKey] = [extractor_key(ns, r.head.memory_key) for r in mined]
    edges, parts, docs, grants = await asyncio.gather(
        decision_sources.edges_of_decisions(org, keys),
        _statement_parts(org, ns, [r.head.memory_key for r in kept]),
        _documents(org, ns, cited),
        _grants(org, ns),
    )
    versions = await edge_versions(org, edges, _active(ns, parts))
    for r in mined:
        mid, key = str(r.head.memory_id), extractor_key(ns, r.head.memory_key)
        r.edge = versions.edge(mid, key, edges.get(key, []))
        r.stating = versions.edge(mid, key, edges.get(key, []), stated=True)
        # A mined decision is never `recorded`, edge or none.
        r.origin = r.edge.origin if r.edge is not None else "document"
    shown = [r for r in kept if input.origin in (None, r.origin)]
    # The newest-said edge speaks, and may quote a document the citation does not name.
    speaking = [r.edge for r in shown if r.edge is not None]
    quoted = await speaking_documents(org, speaking, cited, docs, {ns}, for_emails=True)
    return await _served(input, caller, ids, shown, quoted, parts, grants, {})


def _active(namespace: str, parts: Mapping[_Writer, _Parts]) -> dict[MemoryKey, str]:
    """key -> the id of its writer's active record, as `_statement_parts` read them."""
    return {
        (namespace, *writer): p.active.record_id
        for writer, p in parts.items()
        if p.active is not None
    }


def _fold(head: MemoryRow, read: decision_reviews.RecordsRead) -> _Kept | None:
    """The row with its adopted records and the confirmation they fold to; None for a
    decision past the record limit, which is left out alone."""
    sha = served_content_sha256(head.value)
    facts = row_facts(head, current_sha256=sha)
    try:
        records = adopted(read.get(str(head.memory_id)), facts)
    except decision_reviews.RecordsTooMany:
        degradations.partial("decision_trust", "review_records_over_cap")
        return None
    confirmation = derive_confirmation(records, current_sha256=sha, head_actor=facts.head_actor)
    return _Kept(head, facts, records, confirmation)


async def _statement_parts(org: str, namespace: str, keys: Sequence[str]) -> dict[_Writer, _Parts]:
    """The outcome, category, scenario and people fields of the active decision record of
    every writer under `keys`, with the record and the class it stores."""
    if not keys:
        return {}
    found = await active_decision_records(org, namespace, sorted(set(keys)))
    out: dict[_Writer, _Parts] = {}
    for r in found:
        active = ActiveRecord.of(r)
        rec = active.record
        out[(*r.identity, r.memory_key)] = _Parts(
            str(rec.get("outcome") or ""),
            str(rec.get("category") or ""),
            str(rec.get("scenario") or ""),
            active.people,
            active,
            r.source_class,
        )
    return out


async def _documents(org: str, namespace: str, cited: Mapping[str, set[str]]) -> CitedDocs:
    """The cited documents' facts and which of their namespaces the caller reads; a
    failed grant read withholds every other namespace's facts."""
    try:
        return await cited_documents(org, cited, {namespace}, with_facts=True, for_emails=True)
    except Exception as e:  # noqa: BLE001 — a page degrades, never fails, on a document read
        degradations.partial("decision_trust", "item_facts_unread", e)
        return CitedDocs({namespace}, {}, set(cited))


async def _grants(org: str, namespace: str) -> _Grants | None:
    """The caller's write and admin grants on the namespace; None when either cannot be
    read."""
    try:
        write, admin = await asyncio.gather(
            row_reach(org, namespace, Role.WRITER), row_reach(org, namespace, Role.ADMIN)
        )
    except Exception as e:  # noqa: BLE001 — a page degrades, never fails, on a role read
        degradations.partial("decision_trust", "roles_unread", e)
        return None
    if write is None or admin is None:
        degradations.partial("decision_trust", "roles_unread")
        return None
    return _Grants(write, admin)


async def _turn_context(
    org: str, wanted: Mapping[str, set[tuple[str, int]]]
) -> tuple[dict[_DocRevision, TurnMap], dict[_DocRevision, str]]:
    """The turn maps of the quoted revisions and the text each indexes, per document
    namespace side by side; nothing, named in `degraded`, when a read fails or the field
    classes of the texts cannot be read. A revision whose text, or whose turn line as
    served (`_reads_whole`), spells a value of a field class the request does not read
    is left out, as one that cannot be read: the turns and the low-confidence spans of
    its quotes are placed by offsets into the stored text. Its text and its turn lines
    are not served, so the masking counts nothing."""
    namespaces = sorted(wanted)
    maps: dict[_DocRevision, TurnMap] = {}
    texts: dict[_DocRevision, str] = {}
    try:
        found = await asyncio.gather(
            *(
                asyncio.gather(
                    discussion_reads.turn_maps(org, n, sorted(wanted[n])),
                    discussion_reads.turn_texts(org, n, sorted(wanted[n])),
                )
                for n in namespaces
            )
        )
        for n, (by_pair, text_by_pair) in zip(namespaces, found, strict=True):
            maps.update({(n, *pair): m for pair, m in by_pair.items()})
            texts.update({(n, *pair): t for pair, t in text_by_pair.items()})
        masking = await field_masking.page_masking(org, [], also={(n, uri) for n, uri, _ in texts})
    except Exception as e:  # noqa: BLE001 — a row without its turns is still a row to review
        degradations.partial("decision_trust", "turn_context_unread", e)
        return {}, {}
    if masking is None:
        return maps, texts
    return maps, {at: t for at, t in texts.items() if _reads_whole(masking, at, t, maps.get(at))}


def _reads_whole(
    masking: field_masking.PageMasking, at: _DocRevision, text: str, tmap: TurnMap | None
) -> bool:
    """Whether a quoted revision spells no value of a field class the request does not
    read, in its stored text and in the line each turn of its map is served as: a line
    collapses the whitespace of its turn and may name its speaker, so it is compared
    as it reads before the cut."""
    key = at[:2]
    lines = "\n".join(_words(t, text) for t in tmap.turns) if tmap is not None else ""
    return masking.text(key, text) == text and masking.text(key, lines) == lines


async def _served(
    input: DecisionReviewQueueInput,
    caller: str,
    ids: CallerIds | None,
    kept: Sequence[_Kept],
    docs: CitedDocs,
    parts: Mapping[_Writer, _Parts],
    grants: _Grants | None,
    revisions: Mapping[tuple[str, str], RevisionDoc],
) -> list[QueueRow]:
    """The rows `kept` as served, after one round of reads side by side: the turns around
    their quotes in the namespaces the caller reads, the addresses of the persons of the
    rows that serve them, within what the request's budget leaves, under the `memory_key`
    filter the decisions whose remaining sources are stating a version again
    (`rederiving_of`; every other view leaves them out in its statement), and their use
    guidance's inputs, within that budget and at most GUIDANCE_TIMEOUT_S. `docs` holds
    the documents the rows cite and those their edges quote."""
    wanted: dict[str, set[tuple[str, int]]] = {}
    for r in kept:
        e = r.edge
        if e is not None and e.quotes and not r.high and e.doc_namespace in docs.readable:
            wanted.setdefault(e.doc_namespace, set()).add((e.source_uri, e.doc_revision))
    facts: dict[str, _Facts] = {}
    trusted: dict[str, TrustFields] = {}
    people: dict[str, People] = {}
    files = recording_files(docs.facts, docs.readable)
    for r in kept:
        mid = str(r.head.memory_id)
        facts[mid] = _facts_of(r, docs)
        part = parts.get(_writer(r.head))
        trusted[mid] = _trust(r, files, part.people if part is not None else None)
        if not r.high and part is not None:
            people[mid] = part.people
    left = request_time_left_s(_OP)
    guided = min(GUIDANCE_TIMEOUT_S, left)
    returned = [r for r in kept if "returned" in r.kinds]
    (maps, texts), guidance, addresses, rederiving, confirmed = await asyncio.gather(
        _turn_context(input.org, wanted) if wanted else skipped(({}, {})),
        decision_guidance(input.org, [r.head for r in kept], trusted, timeout_s=guided, op=_OP),
        served_addresses(
            input.org, list(people.values()), timeout_s=None if math.isinf(left) else left
        ),
        rederiving_of(input.org, [r.head for r in kept])
        if input.memory_key
        else skipped(frozenset[str]()),
        _confirmed_hashes(input.org, input.namespace, returned)
        if returned
        else skipped(dict[str, frozenset[str]]()),
    )
    ctx = _Context(
        caller,
        ids,
        grants,
        docs,
        parts,
        maps,
        texts,
        input.marked_wrong,
        facts,
        trusted,
        guidance,
        dict(zip(people, addresses, strict=True)),
        revisions,
        rederiving,
        confirmed,
    )
    return [_queue_row(r, ctx, include_quotes=input.include_quotes) for r in kept]


async def _confirmed_hashes(
    org: str, namespace: str, rows: Sequence[_Kept]
) -> dict[str, frozenset[str]]:
    """memory_id -> the content hashes of the memory versions that held the words of each
    of `rows`' active version before a narrowing stated it again (`_Kept.held_versions`):
    what a person who confirmed that version confirmed. One read of the rows' keys'
    versions; none, named in `degraded`, when it fails, so each row names no confirmer."""
    try:
        versions = await writer_versions(org, namespace, {_writer(r.head) for r in rows})
    except Exception as e:  # noqa: BLE001 — a row without its confirmer is still a row to review
        degradations.partial("decision_trust", "confirmer_unread", e)
        return {}
    out: dict[str, frozenset[str]] = {}
    for r in rows:
        held = set(r.held_versions)
        stated = versions.get(_writer(r.head), [])
        out[str(r.head.memory_id)] = frozenset(
            v.content_sha256 for v in stated if v.version in held
        )
    return out


def _facts_of(r: _Kept, docs: CitedDocs) -> _Facts:
    """The facts of the document a mined row's edge quotes, else of the one it cites, as
    decision.review matches a participant on them, and those the row shows: of the
    document its edge quotes when the caller may read it, of its cited one with no edge
    when the caller may read that one (`cited_doc`); none for a recorded row."""
    if not is_mined(r.head):
        return _Facts(None, False, None)
    if r.edge is None:
        doc = cited_doc(None, r.cite, docs, docs.readable)
        return _Facts(doc.cited, doc.readable, doc.shown)
    judged = cited_facts(r.edge, r.cite, docs.facts)
    readable = r.edge.doc_namespace in docs.readable
    return _Facts(judged, readable, docs.facts.get(r.edge.address) if readable else None)


def _trust(r: _Kept, files: Mapping[DocAddress, int], people: People | None) -> TrustFields:
    """The trust fields a row serves and its guidance is decided with: a high decision
    serves no check flags. A flag's offset names its recording file against its
    document's file count among `files`, those the caller may read, unknown without it;
    `people`, its active record's, say whether its owner or decision maker is a lead."""
    edge = r.edge
    if edge is None or r.high:
        flags = []
    else:
        flags = check_flags_out(edge, r.stating, r.confirmation, files=files)
    return TrustFields(
        origin=r.origin,
        check_flags=flags,
        source_gone=source_gone_of(edge),
        confirmation=r.confirmation,
        lead=people_lead(people),
    )


def _queue_row(r: _Kept, ctx: _Context, *, include_quotes: bool) -> QueueRow:
    head, edge, high = r.head, r.edge, r.high
    # A rejected head's record may be gone: the marked view serves the statement as
    # memory.get_by_id does, and the record's category and scenario while it stands.
    parts = ctx.parts.get(_writer(head))
    if parts is None:
        parts = _Parts(_statement(head.value), "", "")
    elif ctx.marked:
        parts = parts._replace(outcome=_statement(head.value))
    mid = str(head.memory_id)
    facts, readable, shown = ctx.facts[mid]
    quote, more = (None, []) if edge is None else _quotes(edge, shown, readable, ctx, high=high)
    row = QueueRow(
        origin=cast(Origin, r.origin),
        confirmation=r.confirmation,
        check_flags=ctx.trust[mid].check_flags,
        memory_id=mid,
        namespace=head.namespace,
        memory_key=head.memory_key,
        # The row's class and, where the record its text is read from stores one, that too.
        source_class=read_class(parts.source_class, head),
        sensitivity=head.sensitivity or "",
        content_sha256="" if high else r.facts.current_sha256,
        version=int(head.version or 0),
        outcome="" if high else parts.outcome,
        category=parts.category,
        scenario="" if high else parts.scenario,
        item=_item(edge, shown, r.page_time),
        quote=quote,
        more_quotes_count=len(more),
        more_quotes=more if include_quotes else [],
        use_guidance=ctx.guidance.get(mid),
        kind=r.kinds[0] if r.kinds else "",
        kinds=list(r.kinds),
        returned=_returned(r.records, ctx.confirmed_hashes.get(mid, frozenset()), ctx.caller)
        if "returned" in r.kinds
        else None,
    )
    if not high:  # a high decision's people are its words, blanked as its outcome is
        row.set_people(parts.people, ctx.addresses.get(mid))
    if r.proposal is not None:
        doc = ctx.revisions.get((r.proposal.doc_namespace, r.proposal.source_uri))
        revision = revision_out(r.proposal, parts.active, doc)
        row.proposed_revision = masked_revision(revision) if high else revision
    doc_ns = edge.doc_namespace if edge is not None else r.cite[0] if r.cite else ""
    unread = r.origin in MINED_ORIGINS and doc_ns in ctx.docs.unread
    if ctx.ids is None or ctx.grants is None or ctx.rederiving is None or unread:
        return row  # a read that could not decide the actions offers none
    choice = review_choice(
        caller=ctx.caller,
        ids=ctx.ids,
        can_write=ctx.grants.write,
        is_admin=ctx.grants.admin,
        origin=r.origin,
        facts=facts,
        row=replace(r.facts, rederiving=True) if mid in ctx.rederiving else r.facts,
        records=r.records,
        revision=row.proposed_revision,
        source=ctx.facts[mid].source,
    )
    if high:
        choice = _without_hash(choice)
    row.review_actions, row.review_refusals = choice.actions, choice.refusals
    row.review_refusal_text, row.caller_participant = choice.refusal_text, choice.participant
    row.caller_review = choice.caller_review
    return row


def _without_hash(choice: ReviewChoice) -> ReviewChoice:
    """`choice` on a row served without its content hash (a high decision): each action
    naming the hash is refused, and its sentence sends the reader to the decision, whose
    audited read by id serves the hash and the actions."""
    held = [a for a in choice.actions if a in HASHED_ACTIONS]
    if not held:
        return choice
    return choice._replace(
        actions=[a for a in choice.actions if a not in held],
        refusals={**choice.refusals, **dict.fromkeys(held, SENSITIVE)},
        refusal_text={**choice.refusal_text, **dict.fromkeys(held, OPEN_TO_REVIEW)},
    )


def _statement(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _item(
    edge: LineageEdge | None, facts: ItemFacts | None, page_time: datetime | None
) -> QueueItem:
    """The item a row was mined from; its title, topic and links only from facts the
    caller may read. Empty for a recorded decision."""
    if edge is None:
        return QueueItem(title="", source_uri="")
    when = edge.item_time or page_time
    if facts is None:
        return QueueItem(title="", source_uri=edge.source_uri, item_time=when)
    return QueueItem(
        title=facts.title,
        topic=facts.topic,
        item_time=facts.item_time or when,
        source_uri=edge.source_uri,
        source_name=facts.source_name,
        link=facts.recording_link or facts.source_link,
    )


def _quotes(
    edge: LineageEdge, facts: ItemFacts | None, readable: bool, ctx: _Context, *, high: bool
) -> tuple[QueueQuote | None, list[QuoteOut]]:
    """The outcome quote with its check-flag spans, low-confidence spans and the turns
    around it, and the other supporting quotes (at most MORE_QUOTES). A high decision's
    quotes hold its words: its outcome quote keeps only who said it, when and its link."""
    if not edge.quotes:
        return None, []
    first, *others = edge.quotes
    base = quote_out(edge.origin, edge.section, first, facts, doc_readable=readable)
    if high:
        return QueueQuote(**(base.model_dump() | {"text": ""})), []
    at = (edge.doc_namespace, edge.source_uri, edge.doc_revision)
    tmap, text = (ctx.maps.get(at), ctx.texts.get(at)) if readable else (None, None)
    before, after = _around(first, tmap, text)
    quote = QueueQuote(
        **base.model_dump(),
        check_spans=[
            (f.char_start, f.char_end)
            for f in edge.check_flags
            if f.field == "quote" and f.quote_index == 0
        ],
        low_confidence_spans=_low_confidence(first, tmap, text),
        turn_before=before,
        turn_after=after,
    )
    more = [
        quote_out(edge.origin, edge.section, q, facts, doc_readable=readable)
        for q in others[:MORE_QUOTES]
    ]
    return quote, more


def _low_confidence(q: Quote, tmap: TurnMap | None, text: str | None) -> list[LowConfidenceSpan]:
    """The turn map's low-confidence spans inside the quote, counted in `q.text`; none
    when the quote's document range cannot be mapped onto its text."""
    if tmap is None or q.char_start is None or q.char_end is None:
        return []
    start, end = q.char_start, q.char_end
    at = _quote_offsets(q, start, end, text)
    if at is None:
        return []
    spans = []
    for s, e, score, offset in tmap.low_confidence:
        if s < end and e > start:
            lo, hi = at[max(s, start) - start], min(at[min(e, end) - start], len(q.text))
            if lo < hi:
                spans.append(
                    LowConfidenceSpan(
                        char_start=lo, char_end=hi, asr_confidence=score, offset_ms=offset
                    )
                )
    return spans


def _quote_offsets(q: Quote, start: int, end: int, text: str | None) -> Sequence[int] | None:
    """For each offset of the document range `[start, end]`, the offset in `q.text`,
    which `lineage.cut_quote` cut from that range with each whitespace run collapsed to one
    space. A range as long as the text was neither collapsed nor cut; another needs the
    document's text at the quote's revision, and None when that is not at hand or does
    not read as the quote."""
    if end - start == len(q.text):
        return range(end - start + 1)
    if text is None:
        return None
    piece = text[start:end]
    if not " ".join(piece.split()).startswith(q.text):
        return None
    offsets, at, space = [], 0, False
    for ch in piece:
        offsets.append(at)
        if not ch.isspace():
            at, space = at + 1, False
        elif at and not space:  # the one space a run collapses to
            at, space = at + 1, True
    offsets.append(at)
    return offsets


def _around(q: Quote, tmap: TurnMap | None, text: str | None) -> tuple[str, str]:
    """The turn before and after the quote's, each "<speaker>: <text>"; '' without a turn
    map, or when the document was revised past the map's revision (no text)."""
    if tmap is None or text is None or q.turn_id is None:
        return "", ""
    turns = {t.turn_id: t for t in tmap.turns}
    return _line(turns.get(q.turn_id - 1), text), _line(turns.get(q.turn_id + 1), text)


def _words(turn: Turn, text: str) -> str:
    """A turn as its line reads before the cut: its text with each whitespace run
    collapsed to one space, after its speaker's label where the text does not start
    with it."""
    words = " ".join(text[turn.char_start : turn.char_end].split())
    if turn.speaker and not words.startswith(f"{turn.speaker}:"):
        words = f"{turn.speaker}: {words}"
    return words


def _line(turn: Turn | None, text: str) -> str:
    if turn is None:
        return ""
    words = _words(turn, text)
    return words if len(words) <= CONTEXT_CHARS else words[: CONTEXT_CHARS - 1] + "…"


__all__ = ["CONTEXT_CHARS", "MORE_QUOTES", "handle_decision_review_queue"]

"""decision.review_queue: the decisions of a namespace that wait for a reviewer, newest
first, each with every kind it waits for (`review_state.REVIEW_KINDS`): a pending proposed
revision, a version a narrowing stated again from the collection's sources while the kept
text moved to a decision of the mirror (`returned`, at every date, with who had confirmed
it), a mined decision of any origin no person confirmed, an owner or decision maker no
person confirmed, and to a writer an open decision whose owner left and whose sensitivity is
not `high`, which only `kind` owner_inactive lists; and with `marked_wrong` the decisions
whose mark stands, newest mark first (docs/features/tasks-and-decisions.md, "Review queue").

A narrow key page orders, filters, counts and pages one row per decision
(`server/memory/store/review_queue.py`): S-Q1 judges "waits for a person" by the attestation
`verified_by` projects, S-Q2 lists the decisions with a reject record. Then one round of
keyed reads fetches what the page's rows show (the review records after the heads where the
request reads a derived shadow, `_heads_and_records`), and the review records, decision
records, proposals and owners decide again: a row they find waiting for none of the kinds
the page listed it for, or whose head moved, is dropped, and so is one whose speaking edge,
which it is served by, falls outside the filters the page applied to the edge it lists it
by, so a page can be short and `total` is an upper bound. A row's kinds are every one its
reads find, whatever the filter. The records and the heads are what a row's state and
actions are judged on, so a failed read of either fails the request; a failed read of the
items' facts, of the caller's roles, of the turns around a quote or of the memory versions
that name who confirmed a `returned` version serves the rows without what it decides, named
in `degraded`.

A decision whose remaining sources are stating a version again after a privacy removal
leaves every view and count but its `memory_key` filter, which lists it with every review
action refused (`rederiving`) until that ends.

A decision is listed, counted and served by its shared version, the one `decision.review`
acts on: a person's kept version, which keeps the decision's id beside it in the
namespace's derived shadow and is its person's own, is never one
(`store.sql.SHARED_ROW_SQL`, `heads_by_ids` with `shared`). A decision stored in the
derived shadow is offered neither correct nor accept, which decision.review refuses there
422 `label_too_wide`, and never waits under `owner_inactive`, since decision.review
corrects no decision stored there (`RowFacts.stored_apart`,
`decision_owners.open_owned_sql`).

A collection's per-item decisions, which live in its mirror, are listed with its own: a leg
of the mirror is read by the same key page, from the same position, admitted in one check
of the caller against the list of each decision's item, and merged by the page's order
(`per_item_leg`, `merged_keys`); a full leg bounds the page, since an unread mirror row may
come before any row past it. A first page reads the newest
`decision_mirror.MIRROR_FETCH_MAX` mirror rows of the view in one leg, and the decisions it
admits are the per-item part of `total` and `participant_items`, which its cursor carries,
so every page of a list answers the same count (`_ItemCount`, capped as the worklist's
`discussion_decision` count is). A later page reads `decision_mirror.leg_size(limit)` rows
from its position, and one that ends at the bound, short of a row past the last it serves,
reads on from there (`decision_mirror.read_on_size`) until it holds one, the mirror ends or
it read that many rows. So the rows a page serves and whether a next page follows depend on
no row the caller's lists refuse; only a page that read that many can end short, or empty,
with a next page. Its cursor is sealed for its caller (`cursors.seal_bound`), since the row
a page ends at can be one its caller was not served. The `owner_unadmitted` kind reads that
many owned rows a page, as its worklist entry counts them. Each is served under the
collection with `access: per_item`, with the words of the item it governs from alone, as
memory.get serves it: its quotes, check flags and item's title, link and address only when
its speaking edge quotes that item, and a proposed revision stated in another item by its
origin, said times and changed fields alone (`_Kept.words_of`,
`decision_trust.keep_item_words`). It is reviewed as `decision_review_rights.reviewers`
says: by a writer of the collection or a person who took part in the item it governs from.
One no person the list admits may review leaves every view and count but its `memory_key`
filter, which lists it with every action refused (`no_reviewer`), and the collection's
admins read how many wait (`no_reviewer_count`). The kinds `owner_inactive` and
`owner_unadmitted` list a per-item decision only to a person who reviews it, and
`participant_mine` does not match it by an owner a read serves as a name alone. The
mirror's reads run as private work, as the list check's own do, so a page that serves no
per-item decision answers the same `Server-Timing` whatever the mirror holds.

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
from server.auth.context import caller_in
from server.auth.fail_closed import note_answered_unverified
from server.core import label_scope, request_work
from server.core.cursor_envelope import filters_digest
from server.core.cursors import open_bound, seal_bound
from server.core.datetimes import as_aware_utc, utc_now
from server.core.diagnostics import private_work
from server.core.errors import (
    AuthInsufficientError,
    CursorFiltersChangedError,
    CursorInvalidError,
    OverloadedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.core.naming import is_shadow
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
from server.memory.app import decision_mirror, decision_owners, decision_review_rights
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
    keep_item_words,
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
from server.memory.domain.decision_schema import OWNER_TAG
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
    UNDATED_KINDS,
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
# The purpose a page cursor is sealed for (`cursors.seal_bound`).
_PURPOSE: Final = "review-queue-cursor"
_RESTART: Final = (
    "cursor: not a next_cursor this list answered this caller with these filters;"
    " start again without a cursor"
)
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
    # Of a per-item decision, the item of its mirror it governs from ('' when its record
    # was not read); None for a decision of the namespace itself.
    governing_item: str | None = None

    @property
    def high(self) -> bool:
        """Its words are read only by id, audited: the list serves none of them."""
        return self.head.sensitivity == "high"

    def words_of(self, address: DocAddress | None) -> bool:
        """Whether the row serves words of the document at `address`: of any on a decision
        of the namespace, and on a per-item decision of the item it governs from alone
        (`decision_mirror.said_in_item`)."""
        item = self.governing_item
        return item is None or decision_mirror.said_in_item(address, self.head.namespace, item)


class _Grants(NamedTuple):
    """The caller's grants on the queue's namespace."""

    write: bool  # corrects, marks wrong and confirms any decision
    admin: bool  # marks wrong what another person confirmed, reopens another's mark


class _Facts(NamedTuple):
    """The facts of the document a mined row's edge quotes, else of the one it cites, for
    the participant match, whether the caller may read the document its edge quotes and
    the row serves its words, and the facts the row's quote, item and check flags show:
    that document's, none of one the caller may not read or whose words it withholds."""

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
    # Rows read in the collection's mirror: what they are served and reviewed with.
    per_item: _PerItem | None = None


class _PerItem(NamedTuple):
    """What a page's per-item decisions, read in the collection's mirror, are served and
    reviewed with (`decision_review_rights.rights`)."""

    collection: str
    # The memory ids the caller reviews: each, for a writer of the collection, else those
    # whose item they took part in.
    reviewing: frozenset[str]
    # The memory ids no person the list of their item admits may review.
    unreviewed: frozenset[str]
    # The memory ids whose owner the list was judged to refuse, when the leg judged them
    # (`decision_review_rights.unadmitted_owners`); None: the rows judge their owners.
    owners_refused: frozenset[str] | None = None


@dataclass(frozen=True, slots=True)
class _Leg:
    """The per-item decisions one page reads from the collection's mirror."""

    mirror: str
    keys: list[store.QueueKey]  # those the page may serve, in the key page's order
    bound: _Position | None  # where a full leg stopped reading: no row past it is served
    per_item: _PerItem


class _Position(NamedTuple):
    """Where a page ends, in the order S-Q1 pages by: the row's time, then its decision's
    key ('' in the marked view, which pages by time and id alone) and id."""

    at: datetime
    memory_key: str
    memory_id: str


class _ItemCount(NamedTuple):
    """The per-item part of `total` and `participant_items`: the decisions the caller's
    lists admit among the newest `decision_mirror.MIRROR_FETCH_MAX` mirror rows of the
    view, and whether more mirror rows follow once it counted one (`total_capped`). A first
    page counts it in the leg it reads, and its cursor carries it, so every page of a list
    answers the same, wherever it starts and whatever refused rows it reads."""

    total: int = 0
    mine: int = 0
    capped: bool = False


class _Resume(NamedTuple):
    """What a cursor carries: the position a page starts after, and the per-item count
    its list's first page read."""

    at: _Position
    counted: _ItemCount


class _Page(NamedTuple):
    rows: list[QueueRow]
    total: int
    participant_items: int = 0
    older_total: int = 0
    last: _Position | None = None  # the next page's position; None on the last
    no_reviewer: int = 0  # `no_reviewer_count`
    no_reviewer_capped: bool = False  # `no_reviewer_capped`
    counted: _ItemCount = _ItemCount()  # the per-item part of `total`, which its cursor carries


async def handle_decision_review_queue(
    input: DecisionReviewQueueInput,
) -> DecisionReviewQueueOutput:
    """The decisions of `namespace` that wait for a reviewer, newest first; with
    marked_wrong, the decisions whose mark stands, newest mark first."""
    if input.marked_wrong:
        _check_mark_filters(input)
    if not await review_fleet_ready():
        raise OverloadedError(_ROLLOUT, retry_after_s=30)
    scope = (_OP, caller_in(input.org), input.org, input.namespace)
    digest = filters_digest(input.model_dump(exclude={"cursor", "limit"}))
    resume = _position(input.cursor, scope, digest)
    caller = trust.fold_principal(deciding_actor())
    ids = await _caller_ids(input.org, caller)
    view = _marked if input.marked_wrong else _waiting
    page = await view(input, caller, ids, resume)
    return DecisionReviewQueueOutput(
        rows=page.rows,
        total=page.total,
        participant_items=page.participant_items,
        total_capped=page.counted.capped,
        older_total=page.older_total,
        no_reviewer_count=page.no_reviewer,
        no_reviewer_capped=page.no_reviewer_capped,
        next_cursor=_cursor(scope, digest, page.last, page.counted),
        degraded=degradations.current(),
    )


def _check_mark_filters(input: DecisionReviewQueueInput) -> None:
    sent = [n for n in _WAITING_SENT if getattr(input, n) is not None]
    sent += [n for n in _WAITING_SET if getattr(input, n)]
    if sent:
        raise ValidationError(_FILTERS, reason="filters", fields=sent)


def _cursor(scope: Sequence[str], digest: str, last: _Position | None, counted: _ItemCount) -> str:
    """The next page's cursor: `last`, the per-item count of the list's first page and the
    digest of the filters it was made with, sealed under `scope`, the op, the caller and
    the namespace (`cursors.seal_bound`), since the row a page ends at can be one its
    caller was not served: a decision its reads dropped, or the last mirror row a page that
    read `decision_mirror.MIRROR_FETCH_MAX` of them read. The count rides in the position,
    whose padded length tells nothing of it. '' on the last page."""
    if last is None:
        return ""
    at = [digest, last.at.isoformat(), last.memory_key, last.memory_id, *counted]
    return seal_bound(_PURPOSE, scope, at)


def _position(cursor: str, scope: Sequence[str], digest: str) -> _Resume | None:
    """What a cursor carries; None for the first page. A cursor not sealed here for
    `scope`, such as another caller's or one in another build's form, is refused 422
    `CURSOR_INVALID`, and one of other filters `CURSOR_FILTERS_CHANGED`: its position is
    in another list."""
    if not cursor:
        return None
    try:
        at, _ = open_bound(_PURPOSE, scope, cursor)
        made_for, when, key, mid, total, mine, capped = at
        resume = _Resume(
            _Position(as_aware_utc(datetime.fromisoformat(when)), str(key), str(mid)),
            _ItemCount(int(total), int(mine), bool(capped)),
        )
    except (ValidationError, TypeError, ValueError):
        raise CursorInvalidError(_RESTART, field="cursor") from None
    if made_for != digest:
        raise CursorFiltersChangedError(
            "Send the filters the cursor was made with, or start again without it."
        )
    return resume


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


async def departed_owner_tags(
    org: str, namespace: str, kinds: Sequence[str], *, per_item: bool
) -> tuple[tuple[str, ...], bool]:
    """The owner tags of the people whose account left, for a list of the owner_inactive
    kind, () for any other, and whether the namespace's own decisions are listed. The kind
    is listed to a writer of the namespace, who settles it, and on a per-item decision to
    a person who took part in its item: a caller below writer of a collection with
    per-item decisions (`per_item`) is listed those alone, and any other caller below it,
    or one whose grant could not be read, is refused `writer_required` and is not shown
    who left. A directory read that fails fails the list: no answer then claims that an
    owner left, or that none did. A list of the kind leaves the statements counted and
    the bytes read out of its answer, whether or not the directory holds a person who
    left."""
    if "owner_inactive" not in kinds:
        return (), True
    reach = await row_reach(org, namespace, Role.WRITER)
    if not reach:
        if reach is None:
            note_answered_unverified()
        if not per_item:
            raise AuthInsufficientError(_OWNERS_LEFT, reason=WRITER_REQUIRED)
    # A list of this kind reports no store figures, whether or not anyone left.
    request_work.withhold_store_parts()
    tags = tuple((await decision_owners.inactive_keys(org)).owner_tags)
    return tags, bool(reach)


async def _waiting(
    input: DecisionReviewQueueInput,
    caller: str,
    ids: CallerIds | None,
    resume: _Resume | None,
) -> _Page:
    org, ns, limit = input.org, input.namespace, input.limit
    after = resume.at if resume is not None else None
    days = input.window_days
    f = queue_filters(input, since=utc_now() - timedelta(days=days) if days else None)
    mirror = await decision_mirror.item_mirror(org, ns)
    owner_tags, listed = await departed_owner_tags(org, ns, f.kinds, per_item=bool(mirror))
    # A collection holds no per-item decision of its own.
    listed = listed and f.kinds != ("owner_unadmitted",)
    matched = ids or CallerIds()
    # The tags that name the caller as a decision's owner or decision maker.
    people_tags = tuple(key_tags(sorted(matched.keys)))

    async def keyed(
        f: store.QueueFilters, at: _Position | None, limit: int, *, namespace: str = ns
    ) -> store.KeyPage:
        return await store.queue_keys(
            org,
            namespace,
            f,
            aliases=matched.spellings,
            person_keys=matched.keys,
            caller=caller,
            after=at,
            limit=limit,
            owner_tags=owner_tags,
            people_tags=people_tags,
        )

    nothing = store.KeyPage([], 0, 0)
    page = await keyed(f, after, limit) if listed else nothing
    grants = await _grants(org, ns) if mirror else None
    # The owner_unadmitted leg reads as many owned rows as the worklist entry counts, so
    # its first page reaches every decision the entry counts.
    fetch_max = decision_mirror.MIRROR_FETCH_MAX
    leg_rows = fetch_max if "owner_unadmitted" in f.kinds else decision_mirror.leg_size(limit)

    async def leg_from(
        at: _Position | None, view: store.QueueFilters = f, size: int = leg_rows
    ) -> _Leg | None:
        if not mirror:
            return None
        return await per_item_leg(
            org,
            ns,
            mirror,
            view,
            caller=caller,
            ids=matched,
            writes=grants is not None and grants.write,
            size=size,
            after=at,
            owner_tags=owner_tags,
            people_tags=people_tags,
        )

    # A first page reads the newest `fetch_max` mirror rows of the view in one leg, the
    # reach its per-item count covers on every page; a later page reads from its position.
    read = leg_rows if resume is not None else fetch_max
    leg = await leg_from(after, size=read)
    keys, last = merged_keys(page.rows, leg, limit)
    # A page that ends at its full leg's bound, short of a row past the last it serves,
    # reads on from that bound until such a row is found, the mirror ends or `fetch_max`
    # mirror rows were read (`decision_mirror.read_on_size`): so what the page serves and
    # whether a next page follows depend on no mirror row the caller's lists refuse.
    while leg is not None and _ends_at_bound(leg, last) and read < fetch_max:
        size = decision_mirror.read_on_size(read)
        more = await leg_from(leg.bound, size=size)
        assert more is not None  # a leg is read only from a live mirror
        leg = _read_on(leg, more)
        read += size
        keys, last = merged_keys(page.rows, leg, limit)
    counted = resume.counted if resume is not None else _item_count(leg)
    own_count = page
    if not keys and after is not None:
        # A page with no row counts nothing: its own count is read as the first page's.
        own_count = await keyed(f, None, 0) if listed else nothing
    total = own_count.total + counted.total
    mine = own_count.participant_items + counted.mine
    # The kinds listed at every date have nothing older than the window.
    windowed = f.since is not None and not UNDATED_KINDS.issuperset(f.kinds)
    older = 0
    if not keys and last is None and after is None and windowed:
        # The window holds none of the namespace's own decisions or the per-item ones the
        # leg admits (a page whose legs admitted none leaves a next page to read first):
        # everything the same filters select at any date is older.
        every_date = replace(f, since=None)
        every = await keyed(every_date, None, 0) if listed else nothing
        older = every.total + _item_count(await leg_from(None, every_date, fetch_max)).total
    rows = await _keyed_rows(input, caller, ids, frozenset(people_tags), keys, leg)
    first = after is None and not (input.kind or input.memory_key or input.source_uri)
    no_reviewer, no_reviewer_capped = (
        await _no_reviewer_count(org, ns, mirror, grants) if first and mirror else (0, False)
    )
    return _Page(rows, total, mine, older, last, no_reviewer, no_reviewer_capped, counted)


async def _keyed_rows(
    input: DecisionReviewQueueInput,
    caller: str,
    ids: CallerIds | None,
    served: frozenset[str],
    keys: Sequence[store.QueueKey],
    leg: _Leg | None,
) -> list[QueueRow]:
    """The rows of the page's `keys`, in their order: the namespace's own read in it, the
    per-item ones in `leg`'s mirror."""
    in_leg = {k.memory_id for k in leg.keys} if leg is not None else set()
    own = [k for k in keys if k.memory_id not in in_leg]
    per_item = [k for k in keys if k.memory_id in in_leg]
    ns = input.namespace
    rows = await _waiting_rows(input, caller, ids, served, own, namespace=ns) if own else []
    if per_item and leg is not None:
        rows += await _waiting_rows(
            input, caller, ids, served, per_item, namespace=leg.mirror, per_item=leg.per_item
        )
        place = {k.memory_id: i for i, k in enumerate(keys)}
        rows.sort(key=lambda r: place[r.memory_id])
    return rows


def _ends_at_bound(leg: _Leg, last: _Position | None) -> bool:
    """Whether a page ends at `leg`'s bound (`merged_keys`): the leg came back full and the
    page holds no row past the last it serves before that bound."""
    return leg.bound is not None and last == leg.bound


def _read_on(leg: _Leg, more: _Leg) -> _Leg:
    """`leg` and `more`, the leg read on from its bound: the keys of both in the key page's
    order, bounded where `more` stopped, reviewed as each of them says. The
    `owner_unadmitted` leg, which sets `owners_refused`, reads its whole reach at once and
    is never read on."""
    a, b = leg.per_item, more.per_item
    per_item = _PerItem(a.collection, a.reviewing | b.reviewing, a.unreviewed | b.unreviewed)
    return _Leg(leg.mirror, [*leg.keys, *more.keys], more.bound, per_item)


def _item_count(leg: _Leg | None) -> _ItemCount:
    """The per-item count of a first page's leg, read from no position and as far as
    `decision_mirror.MIRROR_FETCH_MAX` rows (`_ItemCount`): capped when the leg came back
    full and counted a decision, never to a caller it counted none for, who would learn of
    rows their items' lists refuse them."""
    if leg is None:
        return _ItemCount()
    held = leg.keys
    mine = sum(k.caller_item for k in held)
    return _ItemCount(len(held), mine, bool(held) and leg.bound is not None)


def _order(k: store.QueueKey) -> tuple[float, str, str]:
    """A key's place in the key page's order: newest first, then by key and id."""
    return (-k.item_time.timestamp(), k.memory_key, k.memory_id)


def _place(p: _Position) -> tuple[float, str, str]:
    """A position's place in the key page's order (`_order`)."""
    return (-p.at.timestamp(), p.memory_key, p.memory_id)


def _after(k: store.QueueKey) -> _Position:
    """The position of the key `k`, from which the next page reads the keys after it."""
    return _Position(k.item_time, k.memory_key, k.memory_id)


def merged_keys(
    rows: Sequence[store.QueueKey], leg: _Leg | None, limit: int
) -> tuple[list[store.QueueKey], _Position | None]:
    """The page's keys, at most `limit`, from the namespace's key page (`rows`, at most
    `limit + 1`) and the per-item leg merged in the page's order, and the next page's
    position: after the last key served while more follow, else, when the leg was full,
    after the last key it read, since an unread mirror row may come before any row past
    it, which the page therefore leaves for the next. None on the last page."""
    merged = _merged(rows, leg)
    bound = leg.bound if leg is not None else None
    if bound is not None:
        merged = [k for k in merged if _order(k) <= _place(bound)]
    keys = merged[:limit]
    if len(merged) > limit:
        return keys, _after(keys[-1])
    return keys, bound


def newest_keys(
    rows: Sequence[store.QueueKey], leg: _Leg | None, limit: int
) -> list[store.QueueKey]:
    """The newest `limit` keys of the namespace's key page (`rows`) and the per-item leg,
    in the page's order, for a list with no next page (the worklist's): unlike
    `merged_keys`, no row past the leg's bound is left for a page that never comes, so
    which of the namespace's own rows are listed does not depend on how many rows the
    mirror holds."""
    return _merged(rows, leg)[:limit]


def _merged(rows: Sequence[store.QueueKey], leg: _Leg | None) -> list[store.QueueKey]:
    """The namespace's key page `rows` and the keys of the per-item leg, in the page's
    order (`_order`)."""
    held = leg.keys if leg is not None else []
    return sorted([*rows, *held], key=_order) if held else list(rows)


async def per_item_leg(
    org: str,
    collection: str,
    mirror: str,
    f: store.QueueFilters,
    *,
    caller: str,
    ids: CallerIds,
    writes: bool,
    size: int,
    after: _Position | None = None,
    owner_tags: tuple[str, ...] = (),
    people_tags: tuple[str, ...] = (),
) -> _Leg:
    """The per-item decisions of `collection`, read in its live `mirror`, a page of the
    view `f` may serve: at most `size` of the key page of the mirror from the page's
    position `after`, those the list of their item admits the caller to, but one no person
    the list admits may review (save under the `memory_key` filter), and under the kind
    `owner_inactive` one the caller does not review: they review each when they write the
    collection (`writes`), else those whose item they took part in (`ids`,
    `decision_review_rights.page_rights`). The kind `owner_unadmitted` reads its own leg
    (`_unadmitted_leg`). The worklist's `discussion_decision` count reads this leg too, so
    it counts the rows the list shows. A request no per-item decision may be served to
    reads an empty leg (`decision_mirror.serves_items`)."""
    if not decision_mirror.serves_items(collection):
        return _Leg(mirror, [], None, _PerItem(collection, frozenset(), frozenset()))
    if "owner_unadmitted" in f.kinds:
        return await _unadmitted_leg(
            org,
            collection,
            mirror,
            f,
            caller=caller,
            ids=ids,
            writes=writes,
            size=size,
            after=after,
            people_tags=people_tags,
        )
    with private_work():
        page = await store.queue_keys(
            org,
            mirror,
            f,
            aliases=ids.spellings,
            person_keys=ids.keys,
            caller=caller,
            after=after,
            limit=size,
            owner_tags=owner_tags,
            people_tags=people_tags,
        )
    read = page.rows[:size]
    bound = _after(read[-1]) if len(page.rows) > size else None
    # Under `owner_inactive` only the rows the caller reviews are kept, so none is judged
    # for having no reviewer.
    settles = "owner_inactive" in f.kinds
    rights = await decision_review_rights.page_rights(
        org,
        collection,
        mirror,
        _writers(read),
        writes=writes,
        spellings=ids.spellings,
        keys=ids.keys,
        judge=not settles,
    )
    keys = [
        k
        for k in read
        if k.memory_id in rights.items
        and (k.memory_id in rights.reviewing or not settles)
        and (f.memory_key or k.memory_id not in rights.unreviewed)
    ]
    return _Leg(mirror, keys, bound, _PerItem(collection, rights.reviewing, rights.unreviewed))


async def _unadmitted_leg(
    org: str,
    collection: str,
    mirror: str,
    f: store.QueueFilters,
    *,
    caller: str,
    ids: CallerIds,
    writes: bool,
    size: int,
    after: _Position | None,
    people_tags: tuple[str, ...],
) -> _Leg:
    """The `owner_unadmitted` leg: of the `size` open owned rows of `mirror` after
    `after`, in the key page's order, those `decision_review_rights.unadmitted_owners`
    finds the caller reviews and the list of their item refuses the owner of, as the key
    page of `f` serves them; bounded where that read stopped, so the next page reads on
    from there and the pages reach every one."""
    found, stop = await decision_review_rights.unadmitted_owners(
        org,
        collection,
        mirror,
        writes=writes,
        spellings=ids.spellings,
        keys=ids.keys,
        limit=size,
        after=after,
    )
    bound = _Position(*stop) if stop is not None else None
    if not found:
        return _Leg(mirror, [], bound, _PerItem(collection, frozenset(), frozenset(), frozenset()))
    with private_work():
        page = await store.queue_keys(
            org,
            mirror,
            f,
            aliases=ids.spellings,
            person_keys=ids.keys,
            caller=caller,
            after=after,
            limit=size,
            people_tags=people_tags,
            unadmitted=[w.memory_id for w in found],
        )
    judged = frozenset(k.memory_id for k in page.rows)
    return _Leg(mirror, page.rows, bound, _PerItem(collection, judged, frozenset(), judged))


def _writers(keys: Sequence[store.QueueKey]) -> dict[str, tuple[str, str]]:
    """Each of `keys`' memory id -> (its decision's key, its writer's agent), by which its
    active record in the mirror is read (`decision_review_rights.records_by_id`)."""
    return {k.memory_id: (k.memory_key, k.agent) for k in keys}


async def _no_reviewer_count(
    org: str, collection: str, mirror: str, grants: _Grants | None
) -> tuple[int, bool]:
    """For an admin of `collection` (`grants`, the caller's there) whose live `mirror`
    holds its per-item decisions, how many of those the default view would list at any
    date no person the list of their item admits may review, whichever of them the list
    admits the admin to, among the newest `decision_mirror.MIRROR_FETCH_MAX` it lists; and
    whether more follow those, so the count is a floor, said only of a count above 0, as
    the worklist's `capped` is. The view is fixed, so no filter of the list narrows the
    count to tell those decisions apart, and none of their content is read past the items
    they govern from. (0, False) for anyone else, when a grant could not be read, and,
    reading no mirror row, for a request no per-item decision may be served to
    (`decision_mirror.serves_items`)."""
    if grants is None or not grants.admin or not decision_mirror.serves_items(collection):
        return 0, False
    size = decision_mirror.MIRROR_FETCH_MAX
    with private_work():
        page = await store.queue_keys(
            org, mirror, default_view(since=None), aliases=(), after=None, limit=size
        )
    records = await decision_review_rights.records_by_id(org, mirror, _writers(page.rows[:size]))
    items = {mid: decision_mirror.governing_item(rec) for mid, rec in records.items()}
    counted = len(await decision_review_rights.unreviewed(org, mirror, items, for_count=True))
    return counted, counted > 0 and len(page.rows) > size


async def _waiting_rows(
    input: DecisionReviewQueueInput,
    caller: str,
    ids: CallerIds | None,
    people_tags: frozenset[str],
    keys: Sequence[store.QueueKey],
    *,
    namespace: str,
    per_item: _PerItem | None = None,
) -> list[QueueRow]:
    """The served rows of a waiting page of `namespace`: one round of keyed reads (the review
    records after the heads where a derived shadow is read, `_heads_and_records`), the rows
    whose reads still find a kind the page listed them for, each with every kind they find
    whatever kind the page listed it for (`returned` from the narrowings' rows that stated their
    active records again), then the turns around their quotes and the documents of their
    proposed revisions. The page selected and counted its rows by the edge it lists them by; a
    row is served by the edge that speaks for it, so `origin`, `has_check_flags` and
    `participant_mine` are judged again on that edge, and a row that edge leaves out is dropped,
    as a settled one is. With `per_item`, `namespace` is the collection's mirror: the grants are
    read on the collection, an owner its item's list no longer admits is served as a name alone,
    the kinds that name an owner are found only for a row the caller reviews, and a row serves
    the words of the item it governs from alone (`_Kept.words_of`)."""
    org, ns = input.org, namespace
    cited = _cited(keys)
    mids = [k.memory_id for k in keys]
    names = [k.memory_key for k in keys]
    mined_keys = [extractor_key(ns, key) for key in names]
    (edges, (heads, read), parts), (docs, grants, pending, restated) = await asyncio.gather(
        asyncio.gather(
            decision_sources.edges_of_decisions(org, mined_keys),
            _heads_and_records(org, ns, mids),
            _statement_parts(org, ns, names),
        ),
        asyncio.gather(
            _documents(org, ns, cited),
            _grants(org, per_item.collection if per_item is not None else ns),
            decision_proposals.pending_of(org, ns, names),
            decision_rederivations.returned_of(org, mined_keys),
        ),
    )
    parts, unadmitted, unowned = await _owners_served(org, ns, parts, heads, per_item)
    # An owner who left is named only to a person who settles it, as memory.get names it:
    # a writer, and on a per-item decision a person who took part in its item; and on no
    # `high` decision (`owners_left`).
    write = grants is not None and grants.write
    settling = [h for h in heads.values() if write or _reviews(per_item, h)]
    versions, left = await asyncio.gather(
        edge_versions(org, edges, _active(ns, parts)),
        owners_left(org, settling) if settling else skipped(frozenset[str]()),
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
        before = _held_before(restated.get(mined, {}), held)
        not_admitted = _writer(head) in unadmitted and k.memory_id not in left
        row.kinds = _row_kinds(
            row,
            origin,
            held,
            proposal,
            owner_left=k.memory_id in left,
            owner_unadmitted=not_admitted and _reviews(per_item, head),
            returned=before is not None,
        )
        row.held_versions = before or ()
        if set(k.kinds).isdisjoint(row.kinds):
            continue  # settled since the page was read
        if input.needs_evidence not in (None, row.confirmation.needs_evidence):
            continue
        row.edge, row.origin, row.page_time, row.proposal = speaking, origin, k.item_time, proposal
        row.stating, row.page_item, row.governing_item = (
            stating,
            edge.address if edge is not None else None,
            _governing(per_item, held),
        )
        kept.append(row)
    # The speaking edge may quote a document the page's edge does not name.
    edges_read = [r.edge for r in kept if r.edge is not None]
    proposals = [r.proposal for r in kept if r.proposal is not None]
    quoted, revisions = await asyncio.gather(
        speaking_documents(org, edges_read, cited, docs, {ns}, for_emails=True),
        revision_docs(org, proposals, edges, {ns}),
    )
    if input.participant_mine:
        matched = ids or CallerIds()
        kept = [
            r
            for r in kept
            if _mine(
                r, caller, matched, people_tags, quoted, owner_served=_writer(r.head) not in unowned
            )
        ]
    return await _served(
        input, caller, ids, kept, quoted, parts, grants, revisions, namespace=ns, per_item=per_item
    )


def _cited(keys: Sequence[store.QueueKey]) -> dict[str, set[str]]:
    """The items `keys` are listed by, by the namespace that holds them."""
    cited: dict[str, set[str]] = {}
    for k in keys:
        if k.doc_namespace:
            cited.setdefault(k.doc_namespace, set()).add(k.source_uri)
    return cited


def _held_before(
    restated: Mapping[str, tuple[int, ...]], parts: _Parts | None
) -> tuple[int, ...] | None:
    """The memory versions that held the words of the active version in `parts` before a
    narrowing stated it again (`restated`, by record id); None for a version no narrowing
    stated again."""
    active = parts.active if parts is not None else None
    return restated.get(active.record_id) if active is not None else None


def _governing(per_item: _PerItem | None, parts: _Parts | None) -> str | None:
    """The item of its mirror a per-item decision governs from, as its active record in
    `parts` names it ('' with none read); None for a row of the namespace itself."""
    if per_item is None:
        return None
    active = parts.active if parts is not None else None
    return decision_mirror.governing_item(active.record) if active is not None else ""


def _reviews(per_item: _PerItem | None, head: MemoryRow) -> bool:
    """Whether the caller reviews the per-item decision `head` as a writer does; False for
    a row of the namespace itself, which its write grant decides."""
    return per_item is not None and str(head.memory_id) in per_item.reviewing


async def _owners_served(
    org: str,
    mirror: str,
    parts: Mapping[_Writer, _Parts],
    heads: Mapping[str, MemoryRow],
    per_item: _PerItem | None,
) -> tuple[dict[_Writer, _Parts], frozenset[_Writer], frozenset[_Writer]]:
    """`parts` of per-item decisions read in `mirror` (their `heads` by memory id) with
    each owner the list of its item does not admit, or cannot be judged to, served as a
    name alone; the writers whose owner the list was judged to refuse; and the writers
    whose owner was served so. Judged here (`decision_review_rights.served_owners`), or,
    when the page's leg judged them, given by memory id in `per_item.owners_refused`.
    `parts` as read, refusing no owner, for a page of the namespace's own decisions (no
    `per_item`)."""
    if per_item is None:
        return dict(parts), frozenset(), frozenset()
    refused = per_item.owners_refused
    if refused is None:
        held = {w: (p.active.record, p.people) for w, p in parts.items() if p.active is not None}
        served, judged = await decision_review_rights.served_owners(org, mirror, held)
    else:
        judged = frozenset(_writer(h) for mid, h in heads.items() if mid in refused)
        served = {
            w: decision_review_rights.name_alone(parts[w].people) for w in judged & parts.keys()
        }
    out = dict(parts)
    for writer, people in served.items():
        part = out[writer]
        active = part.active._replace(people=people) if part.active is not None else None
        out[writer] = part._replace(people=people, active=active)
    unowned = frozenset(w for w, people in served.items() if people != parts[w].people)
    return out, judged, unowned


def _proposal_of(head: MemoryRow, pending: Mapping[str, list[Proposal]]) -> Proposal | None:
    """The decision's own pending proposed revision, the latest said; None without one."""
    key = decision_proposals.stored_key(
        (head.namespace, head.agent, head.user_id, head.session_id, head.memory_key)
    )
    return next((p for p in pending.get(head.memory_key, []) if p.key == key), None)


def _row_kinds(
    row: _Kept,
    origin: str,
    parts: _Parts | None,
    proposal: Proposal | None,
    *,
    owner_left: bool,
    owner_unadmitted: bool,
    returned: bool = False,
) -> tuple[str, ...]:
    """Every kind the reads find the decision waiting for, whatever kind the page asked
    for, as memory.get names them but for `returned`, the queue's alone, since memory.get
    reads no re-derivation row: a pending proposal, an active version a narrowing stated
    again (`returned`) that its records read unconfirmed, a mined decision its records
    read unconfirmed, a people lead on its active record, an owner who left
    (`owner_left`), an owner the list of a per-item decision's item no longer admits
    (`owner_unadmitted`)."""
    return row_kinds(
        unconfirmed=unconfirmed_kind(origin, row.confirmation.state) != "",
        lead=people_lead(parts.people if parts is not None else None),
        proposed=proposal is not None,
        owner_inactive=owner_left,
        owner_unadmitted=owner_unadmitted,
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
    r: _Kept,
    caller: str,
    ids: CallerIds,
    people_tags: frozenset[str],
    docs: CitedDocs,
    *,
    owner_served: bool = True,
) -> bool:
    """Whether a waiting row is the caller's: a decision they confirmed or corrected and
    did not withdraw, one they own or decided (its row carries one of their `people_tags`;
    without `owner_served`, a per-item decision whose owner a read serves as a name alone,
    only a decision maker's tag counts), or one from the item it is judged on that they
    took part in. The page found so for the item it lists the row by, so only a row whose
    speaking edge quotes another is judged again, on that item's facts, as its review
    actions are; and without `owner_served` every row is, since the page also matched the
    owner's tags."""
    tags = r.head.tags if owner_served else [t for t in r.head.tags if not t.startswith(OWNER_TAG)]
    if own_standing(r.records, caller) is not None or not people_tags.isdisjoint(tags):
        return True
    edge = r.edge
    if edge is None:
        # A recorded decision names no item: the page matched its tags or a confirmation.
        return owner_served
    if owner_served and edge.address == r.page_item:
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
    resume: _Resume | None,
) -> _Page:
    org, ns, limit, key = input.org, input.namespace, input.limit, input.memory_key
    after = resume.at if resume is not None else None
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
    heads, read = await _heads_and_records(org, ns, mids)
    kept: list[_Kept] = []
    for m in marks:
        head = heads.get(m.memory_id)
        if head is None or head.status != "rejected":
            continue
        row = _fold(head, read)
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
    return await _served(input, caller, ids, shown, quoted, parts, grants, {}, namespace=ns)


async def _heads_and_records(
    org: str, namespace: str, mids: Sequence[str]
) -> tuple[dict[str, MemoryRow], decision_reviews.RecordsRead]:
    """The heads of `mids` the request reads of `namespace`, and their review records
    (`_stored_records`): read beside the heads when the request reads no derived shadow of
    the namespace (`label_scope.read_names`, the names the heads read takes), where every
    head is the namespace's own and folds every record of its id, and after them otherwise,
    since a head stored in a shadow folds the records of its version alone."""
    names = label_scope.read_names(await label_scope.scope(org, [namespace]))
    if not any(map(is_shadow, names)):
        pairs = [(namespace, mid) for mid in mids]
        return await asyncio.gather(
            heads_by_ids(org, namespace, mids, shared=True),
            decision_reviews.records_of(org, pairs),
        )
    heads = await heads_by_ids(org, namespace, mids, shared=True)
    return heads, await _stored_records(org, heads)


async def _stored_records(org: str, heads: Mapping[str, MemoryRow]) -> decision_reviews.RecordsRead:
    """The review records of each of `heads` under the name it is stored in (`head.namespace`):
    decision.review records a review there, and the trust fields and the cascade read it
    there. A head stored in the derived shadow folds only the records made on its version or
    on one of its versions the request's label scope admits (`decision_reviews.records_of`'s
    `apart`), as decision.review and the trust read fold them."""
    if not heads:
        return decision_reviews.RecordsRead({}, frozenset())
    apart = [
        decision_reviews.Apart(
            h.namespace, h.agent, h.user_id, h.session_id, h.memory_key, mid, int(h.version or 0)
        )
        for mid, h in heads.items()
        if is_shadow(h.namespace)
    ]
    pairs = [(h.namespace, mid) for mid, h in heads.items()]
    return await decision_reviews.records_of(org, pairs, apart=apart)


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
    *,
    namespace: str,
    per_item: _PerItem | None = None,
) -> list[QueueRow]:
    """The rows `kept`, read in `namespace`, as served, after one round of reads side by
    side: the turns around their quotes in the namespaces the caller reads, the addresses
    of the persons of the rows that serve them, within what the request's budget leaves,
    under the `memory_key` filter the decisions whose remaining sources are stating a
    version again (`rederiving_of`; every other view leaves them out in its statement),
    the content hashes a `returned` row's confirmers confirmed (`_confirmed_hashes`), and
    their use guidance's inputs, within that budget and at most GUIDANCE_TIMEOUT_S. `docs`
    holds the documents the rows cite and those their edges quote."""
    wanted: dict[str, set[tuple[str, int]]] = {}
    facts: dict[str, _Facts] = {}
    trusted: dict[str, TrustFields] = {}
    people: dict[str, People] = {}
    files = recording_files(docs.facts, docs.readable)
    for r in kept:
        mid = str(r.head.memory_id)
        facts[mid] = _facts_of(r, docs)
        e = r.edge
        if e is not None and e.quotes and not r.high and facts[mid].readable:
            wanted.setdefault(e.doc_namespace, set()).add((e.source_uri, e.doc_revision))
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
        _confirmed_hashes(input.org, namespace, returned)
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
        per_item,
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
    document its edge quotes when the caller may read it and the row serves its words
    (`_Kept.words_of`), of its cited one with no edge when the caller may read that one
    (`cited_doc`); none for a recorded row."""
    if not is_mined(r.head):
        return _Facts(None, False, None)
    if r.edge is None:
        doc = cited_doc(None, r.cite, docs, docs.readable if r.words_of(None) else ())
        return _Facts(doc.cited, doc.readable, doc.shown)
    judged = cited_facts(r.edge, r.cite, docs.facts)
    readable = r.edge.doc_namespace in docs.readable and r.words_of(r.edge.address)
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
    quoted = edge.address if edge is not None else None
    quote, more = (None, []) if edge is None else _quotes(edge, shown, readable, ctx, high=high)
    row = QueueRow(
        origin=cast(Origin, r.origin),
        confirmation=r.confirmation,
        check_flags=ctx.trust[mid].check_flags,
        memory_id=mid,
        namespace=label_scope.present(head.namespace),
        memory_key=head.memory_key,
        # The row's class and, where the record its text is read from stores one, that too.
        source_class=read_class(parts.source_class, head),
        sensitivity=head.sensitivity or "",
        content_sha256="" if high else r.facts.current_sha256,
        version=int(head.version or 0),
        outcome="" if high else parts.outcome,
        category=parts.category,
        scenario="" if high else parts.scenario,
        item=_item(edge, shown, r.page_time, named=r.words_of(quoted)),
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
    per_item = ctx.per_item
    if per_item is not None:
        row.namespace, row.access = per_item.collection, decision_mirror.PER_ITEM
    if not high:  # a high decision's people are its words, blanked as its outcome is
        row.set_people(parts.people, ctx.addresses.get(mid))
    stated = None
    if r.proposal is not None:
        stated = (r.proposal.doc_namespace, r.proposal.source_uri)
        revision = revision_out(r.proposal, parts.active, ctx.revisions.get(stated))
        row.proposed_revision = masked_revision(revision) if high else revision
    if r.governing_item is not None:
        keep_item_words(
            row, quoted=quoted, stated=stated, mirror=head.namespace, item=r.governing_item
        )
    doc_ns = edge.doc_namespace if edge is not None else r.cite[0] if r.cite else ""
    unread = r.origin in MINED_ORIGINS and doc_ns in ctx.docs.unread
    if ctx.ids is None or ctx.grants is None or ctx.rederiving is None or unread:
        return row  # a read that could not decide the actions offers none
    choice = review_choice(
        caller=ctx.caller,
        ids=ctx.ids,
        can_write=ctx.grants.write or (per_item is not None and mid in per_item.reviewing),
        is_admin=ctx.grants.admin,
        origin=r.origin,
        facts=facts,
        row=replace(
            r.facts,
            rederiving=mid in ctx.rederiving,
            no_reviewer=per_item is not None and mid in per_item.unreviewed,
        ),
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
    edge: LineageEdge | None,
    facts: ItemFacts | None,
    page_time: datetime | None,
    *,
    named: bool,
) -> QueueItem:
    """The item a row was mined from; its title, topic and links only from facts the
    caller may read, and its address only when the row may name it (`named`): a per-item
    decision names no item but the one it governs from. Empty for a recorded decision."""
    if edge is None:
        return QueueItem(title="", source_uri="")
    when = edge.item_time or page_time
    uri = edge.source_uri if named else ""
    if facts is None:
        return QueueItem(title="", source_uri=uri, item_time=when)
    return QueueItem(
        title=facts.title,
        topic=facts.topic,
        item_time=facts.item_time or when,
        source_uri=uri,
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


__all__ = [
    "CONTEXT_CHARS",
    "MORE_QUOTES",
    "default_view",
    "handle_decision_review_queue",
    "merged_keys",
    "newest_keys",
    "per_item_leg",
    "queue_filters",
]

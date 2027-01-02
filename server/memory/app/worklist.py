"""A namespace's worklist: what waits for a person's decision, by kind.

A kind of live memory rows is read by the ranking statement, the most served key first,
with the proposals `memory.proposals` lists the caller: the captures of others are left
out as `capture_review.visible_to` reads them, once a call. Three statements make that part
of the answer: the ranking read, the listed rows' own usage totals, and the sum of the
served reads in the window of the rows the caller may read; while a conflicted row waits, a
fourth counts the open conflicts as `conflicts.list` counts them. Each listed row is keyed
by the name it is stored in, a labelled row's derived shadow, where a person's kept version
shares the shared row's identity and id: its served reads, kind state and trust fields are
its own row's, and the reads beside the ranking take no version an open publication
request lets in, as a report on the namespace reads none; a version only such a request
lets the caller read, which a review kind lists, takes no kind state or trust field. A
failed ranking or usage read fails the call: a list ordered without its counts would be a
wrong answer. The served sum is read apart, within its own 2 seconds: one that fails
answers no total and names `served_total_unread` in `degraded`, never a zero that would
say no read was recorded. The rows of the changed-evidence kind are those the curator's
citing rule names (`stale_citing`), read before the ranking statement on every call that
counts the kind; that read failing makes its own kind unavailable and the other kinds
answer. The runs the listed keys were served to are read next, from the read receipts,
where the deployment records them; that read failing leaves the run numbers unread and
the list whole. A kind that is not a memory row is read by its lister, after the
statements and one lister after another; a lister that fails makes its own kind
unavailable and the others answer. A kind above the caller's role is not read at all.
The citing read, the ranking and the served sum each read by name and apply the label
condition after the read, so a call that makes any of them holds the request's store
figures back under its label scope before the first (`request_work.scope_and_withhold`).
Nothing is written, except that listing change requests closes the ones their memories
settled, after the response.

A count-only call, as a badge makes, answers for the kinds it names alone and lists none:
it reads the citing rule and the ranking statement only when it counts their kinds, each
lister it counts for its total, and no usage, served or run read.

The `review` kind's lister reads the stewardship derivation, and its answer carries the
stewards that derivation names: every item and entry is given its steward from them, so
a call makes one stewardship read. Where that read did not answer, no steward is known.

A call holds one ClickHouse statement at a time, whatever kinds the table has: as many
calls as the pool has slots run at once with none waiting for a slot, and a kind added
to the table takes none from the calls beside it.

A lister's read runs once at a time for one kind, namespace, limit, upstream key, read
scope and label scope, and for whether the call reads sequentially (`_shared`): the calls
that ask for it while it runs share the read after it, whoever makes them (`ANY_CALLER`),
so forty of them at once cost two reads of each kind and not forty. The read of any other
kind is shared only by the calls of one caller under one principal, token, org host,
per-item scope and reach. The rows the read served are noted for each call it answers, as
the call's own read would note them, whether the read answers or fails: on the run's record
of reads, with their labels for the request's audit rows, and with the mark that a read of
a mirror served the answer. So are the degradations of a read that answers. What the
read's checks noted (the platform grants that admitted the caller, the namespaces the
audience cut, a check that could not be verified) is noted for each call of a kind read
per caller, whose checks are that call's own; a read every caller shares ran its checks as
another caller, and they stay with the request it ran under. Nothing is kept once they are
answered.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
from collections.abc import Awaitable, Callable, Hashable, Sequence
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Any, Final, NamedTuple

from server.assistant.app.feedback import answer_reports_waiting
from server.auth import fail_closed, namespace_labels, org_host, reach
from server.auth.context import current_auth
from server.auth.jwt import AuthInfo
from server.core import label_scope, request_work
from server.core.ch import own_write_reads, sequential_reads_active
from server.core.datetimes import naive_utc_now, to_naive_utc, utc_now
from server.core.errors import LoomServerError, OverloadedError
from server.core.naming import SENTINEL
from server.identity.app.ontology_worklist import stale_terms
from server.identity.app.request_scope import request_scope
from server.identity.app.skill_worklist import stale_published_skills, waiting_drafts
from server.identity.domain.read_scope import ReadFilters
from server.knowledge.app.worklist import (
    accountable_people_needed,
    acknowledgements_due,
    channels_proposed,
    channels_waiting,
    corrections_waiting,
    declarations_due,
    document_drafts_waiting,
    extractors_due,
    masked_for_request,
    observed_waiting,
    open_reports,
    stale_sections,
    suite_drafts_waiting,
    with_open_drafts,
)
from server.memory.api.models_decision import DecisionReviewQueueInput
from server.memory.api.models_kinds import kind_state
from server.memory.api.models_stewardship import StewardshipItem
from server.memory.app import (
    capture_review,
    change_requests,
    decision_mirror,
    decision_orphans,
    decision_owners,
    decision_review_rights,
    definition_disputes,
    items_gone,
    link_suggestions,
    publish_requests,
    stewardship,
)
from server.memory.app.clean_up import misleading_memories
from server.memory.app.curator_citing import stale_citing
from server.memory.app.decision_review import review_fleet_ready
from server.memory.app.decision_trust import caller_ids
from server.memory.app.entity_suggestions import EntitySuggestionRead, entity_suggestions_waiting
from server.memory.app.labelled_list import labelled_outputs_waiting
from server.memory.app.names_replaced_worklist import list_names_replaced
from server.memory.app.provenance import acting_actor, deciding_actor
from server.memory.app.review_queue import default_view, newest_keys, per_item_leg
from server.memory.app.upstream_worklist import UpstreamRead, list_upstream_changed
from server.memory.app.user_corrections_worklist import contradicted_by_users
from server.memory.domain import trust
from server.memory.domain.definition_disputes import BOTH_STAND
from server.memory.domain.definitions import (
    CURATOR_DRAFT_KIND,
    LIVE_OPERATION_DRAFT_KIND,
    PRIVATE_CANDIDATE_KINDS,
)
from server.memory.domain.provenance import copied_of
from server.memory.domain.record_kinds import NON_DECISION_KINDS
from server.memory.domain.stewardship import WAITING_STATES
from server.memory.domain.worklist import (
    ACCOUNTABLE_PERSON_NEEDED,
    ACKNOWLEDGEMENT_DUE,
    ANSWER_REPORT,
    CHANGE_REQUEST,
    CHANNEL_PENDING_NOTICE,
    CHANNEL_PROPOSED,
    DECISION_ORPHANED,
    DECISION_OWNER_INACTIVE,
    DECISION_OWNER_UNADMITTED,
    DECLARATION_DUE,
    DISCUSSION_DECISION,
    DOCUMENT_DRAFT,
    ENTITY_SUGGESTION,
    EVIDENCE_CHANGED,
    EXTRACTOR_AUDIT_DUE,
    KEPT_PERSON_INACTIVE,
    KINDS,
    LABEL_ITEM_GONE,
    LABELLED_OUTPUT,
    LEARNING,
    LINK_SUGGESTION,
    MISLEADING_MEMORY,
    NAMES_REPLACED,
    OBSERVED_WAITING,
    PUBLICATION_DECLINED,
    PUBLICATION_REQUESTED,
    RUNS_EXAMINED,
    SKILL_EVIDENCE_CHANGED,
    STALE_SECTION,
    STALE_TERM,
    UPSTREAM_CHANGED,
    Caller,
    Counted,
    Entry,
    Kind,
    Listed,
    NotListed,
    RunsEvidence,
    Steward,
    Stewards,
    Waiting,
    holds,
    may_list,
    run_numbers,
    steward_fields,
)
from server.memory.store import conflicts as conflicts_store
from server.memory.store import learnings, receipt_reads, served, usage
from server.memory.store import review_queue as decision_queue
from server.memory.store import worklist as store
from server.memory.store.curator import SCAN_CAP
from server.memory.store.lifecycle import served_rows
from server.memory.store.reads import kind_state_heads
from server.memory.store.rows import key_in_namespace, version_time
from server.observability import degradations
from server.observability.budget_shape import note_costlier_budget_shape
from server.settings import settings
from server.tasks.app.questions import open_questions_for

log = logging.getLogger(__name__)

# The budget shape of a call whose served total is matched to the rows the caller may read
# (`served.read_sum` under a label scope that is not plain), which reads `loom.memory` and
# the window's ledger twice after the ranking (`OP_SHAPE_BUDGETS_P99_MS`).
MATCHED_TOTAL_SHAPE: Final = "matched_served_total"

# What a lister answers for `(org, namespace, limit, caller)`: the kind's whole count,
# whether its read stopped at a scan cap, and at most `limit` entries in the kind's own
# order. A `limit` of 0 counts only.
_Read = tuple[int, bool, list[Entry]]
Lister = Callable[[str, str, int, Caller], Awaitable[_Read]]


def _waits_since(item: StewardshipItem) -> datetime:
    """Since when an item's review waits: the time its confirmed review ran out when it
    is overdue, the assignment when no review is recorded or the item is unavailable,
    else the last review. An item with no such time fails the kind: the time of the
    read would be served as a fact."""
    if item.state == "overdue":
        since = item.next_review_at
    elif item.state in ("missing", "never_reviewed") or item.last_review is None:
        since = item.assigned_at
    else:
        since = item.last_review.reviewed_at
    if since is None:
        raise LoomServerError(f"{item.target_key} is {item.state} with no time it waits since")
    return to_naive_utc(since)


class _Reviews(tuple[int, bool, list[Entry]]):
    """The `review` kind's answer with the stewards its derivation names: the one
    stewardship read of a call answers the kind and every steward field."""

    stewards: Stewards


async def _reviews(org: str, namespace: str, limit: int, caller: Caller) -> _Reviews:
    """The namespace's items under stewardship whose review waits for a person, in the
    order `stewardship.list` keeps. Every item is derived, so the count is exact; a read
    the list would fail (a head that moved, a namespace past the read's cap) fails here
    and leaves the kind unavailable. An item with a state is under stewardship, and the
    answer names its steward as the list does; an ended stewardship has no state and
    names none."""
    now = naive_utc_now()
    derived = await stewardship.listed_attention(org, namespace, now)
    waits = sorted(
        (i for i in derived.items if i.state in WAITING_STATES), key=stewardship.listing_key
    )
    entries = [
        Entry(
            kind="review",
            target_kind=i.target_kind,
            target_key=i.target_key,
            agent=i.agent,
            # The target is the address `stewardship.review` takes.
            ref="",
            revision=None,
            state=str(i.state),
            label=i.target_key,
            waiting_since=_waits_since(i),
        )
        for i in waits[:limit]
    ]
    answer = _Reviews((len(waits), False, entries))
    answer.stewards = Stewards(
        by_target={
            (i.target_kind, i.target_key, i.agent): Steward(
                i.steward, i.responsible, i.problem or ""
            )
            for i in derived.items
            if i.state
        },
        fallback=derived.fallback,
        fallback_problem=derived.fallback_problem or "",
    )
    return answer


# The longest label of a disputed name's entry, in characters.
_DISPUTE_LABEL_CHARS = 120


async def _definition_disputes(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The names whose current definitions disagree with nothing recorded that lets them
    both stand, in the order `memory.definitions.disputes` keeps. The read is the op's
    own, whole whatever the limit, and a read that left definitions or names uncompared
    makes the count a floor. An entry names the dispute's names and its state, and waits since
    its newest definition was written; it holds nothing else of a definition. Its label
    joins names those definitions hold, so the entry names the strictest copied class
    among them (`provenance.copied_of`), by which a reader fences the label; none when
    each definition was written in Loom."""
    # The caller's own revision is compared, as the op compares it.
    with own_write_reads():
        read = await definition_disputes.disputes(org, namespace, None)
    waits = [d for d in read.disputes if d.state not in BOTH_STAND]
    entries = []
    for d in waits[:limit]:
        label = ", ".join(d.names)
        if len(label) > _DISPUTE_LABEL_CHARS:
            label = label[: _DISPUTE_LABEL_CHARS - 1] + "…"
        entries.append(
            Entry(
                kind="definition_dispute",
                target_kind="definition",
                # Any name of a dispute is what the dispute read takes as `term`.
                target_key=d.names[0],
                agent="-",
                # No definition of the dispute is preferred, so no memory id is named.
                ref="",
                revision=None,
                state=d.state,
                label=label,
                waiting_since=version_time(max(c.version for c in d.claims)),
                source_class=copied_of(*(c.source_class for c in d.claims)) or None,
            )
        )
    return len(waits), read.capped or bool(read.unread_names), entries


# The most waiting candidates one read counts, of the drafted answers or of the other
# learnings: past it the kind's total is a floor.
# not a setting: a bound on one count
CANDIDATE_COUNT_CAP = 1000


async def _curator_drafts(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The curator's drafted answers that wait for review, the oldest proposed first:
    the count up to `CANDIDATE_COUNT_CAP`, and at most `limit` of them. The kind's listing
    role already asked the caller for admin, the role that reads and decides a draft. An
    entry names the candidate, and the key and agent an accepted draft is written under;
    it holds no text of the draft, its question or its evidence."""
    counted = await learnings.open_drafts(
        org, namespace, CURATOR_DRAFT_KIND, limit=CANDIDATE_COUNT_CAP + 1
    )
    total, capped = min(counted, CANDIDATE_COUNT_CAP), counted > CANDIDATE_COUNT_CAP
    if limit == 0:
        return total, capped, []
    rows = await learnings.open_draft_rows(org, namespace, CURATOR_DRAFT_KIND, limit=limit)
    entries = [
        Entry(
            kind=CURATOR_DRAFT_KIND,
            target_kind="memory",
            target_key=str(r["memory_key"]),
            agent=str(r["agent"]) or SENTINEL,
            # The id the settling op takes.
            ref=str(r["candidate_id"]),
            revision=None,
            state="pending",
            label=str(r["memory_key"]),
            waiting_since=r["proposed_at"],
        )
        for r in rows
    ]
    return total, capped, entries


async def _operation_drafts(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The named operations proposed from live sources' proven queries that wait for
    review, the oldest proposed first: the count up to `CANDIDATE_COUNT_CAP`, and at most
    `limit` of them. The kind's listing role already asked the caller for admin, the role
    that reads and decides one. An entry names the candidate, its live source and the
    operation it proposes (`<source>/<operation id>`); it holds no statement."""
    counted = await learnings.open_drafts(
        org, namespace, LIVE_OPERATION_DRAFT_KIND, limit=CANDIDATE_COUNT_CAP + 1
    )
    total, capped = min(counted, CANDIDATE_COUNT_CAP), counted > CANDIDATE_COUNT_CAP
    if limit == 0:
        return total, capped, []
    entries = []
    for r in await learnings.open_draft_rows(
        org, namespace, LIVE_OPERATION_DRAFT_KIND, limit=limit
    ):
        value = json.loads(r["proposed_value"])
        name = str(value["registration"]).rpartition("/")[2]
        entries.append(
            Entry(
                kind=LIVE_OPERATION_DRAFT_KIND,
                target_kind="live_source",
                target_key=name,
                agent=SENTINEL,
                # The id the settling op takes.
                ref=str(r["candidate_id"]),
                revision=None,
                state="pending",
                label=f"{name}/{value['operation']['id']}",
                waiting_since=r["proposed_at"],
            )
        )
    return total, capped, entries


async def _learnings(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The candidates the seeders proposed that wait for review, as `learnings.list` shows
    them to the caller, the curator's drafted answers and the proposed live operations
    left out (kinds of their own): to an admin every other seeder's, below admin none of
    the drafted definitions, which only an admin reads. The count up to
    `CANDIDATE_COUNT_CAP`, and at most `limit` of them, the newest proposed first, as the
    op lists them: a listed one is among the newest of its seeder, which
    `loom learnings show --source-kind` reads. An entry names the candidate, its key and
    its seeder; it holds no proposed value or rationale."""
    excluded = (
        (CURATOR_DRAFT_KIND, LIVE_OPERATION_DRAFT_KIND)
        if caller.role == "admin"
        else PRIVATE_CANDIDATE_KINDS
    )
    counted = await learnings.open_learnings(
        org, namespace, excluded=excluded, limit=CANDIDATE_COUNT_CAP + 1
    )
    total, capped = min(counted, CANDIDATE_COUNT_CAP), counted > CANDIDATE_COUNT_CAP
    if limit == 0:
        return total, capped, []
    rows = await learnings.open_learning_rows(org, namespace, excluded=excluded, limit=limit)
    entries = [
        Entry(
            kind=LEARNING,
            target_kind="memory",
            target_key=str(r["memory_key"]),
            agent=str(r["agent"]) or SENTINEL,
            # The id the settling op takes.
            ref=str(r["candidate_id"]),
            revision=None,
            # The seeder that proposed it, such as `memory_supporters`.
            state=str(r["source_kind"]),
            label=str(r["memory_key"]),
            waiting_since=r["proposed_at"],
        )
        for r in rows
    ]
    return total, capped, entries


# What `decision.review_queue` lists by default: the decisions of the last this many days.
_DISCUSSION_WINDOW_DAYS = DecisionReviewQueueInput.model_fields["window_days"].default


async def _discussion_decisions(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The decisions that wait for a reviewer, as `decision.review_queue`'s default view
    lists them to the caller: every one of the last 30 days with a pending proposed
    revision, mined from any source and confirmed by no person, or holding an owner or
    decision maker no person confirmed, and, whatever its date, every one whose version a
    narrowing stated again (`returned`), its key page's count and rows, newest first, with
    the collection's per-item decisions the list of their item admits the caller to but
    those no person it admits may review (`review_queue.per_item_leg`). The count is the
    op's `total`, an upper bound: the key page judges a decision by its row's attestation,
    its records and its proposals as stored, and the op then drops from its page a row its
    reads find waiting for nothing, or whose head moved, which this count and these
    entries keep. Its per-item part counts the newest `decision_mirror.MIRROR_FETCH_MAX`
    rows of the mirror, a floor when more follow: the kind is then capped, but only on a
    count that part added to, since a caller it counted none for would learn of rows their
    items' lists refuse them. The entries are the newest of the rows both parts read
    (`review_queue.newest_keys`): a worklist has no next page to leave a row for. While a
    replica runs a build that reads no review record the kind is unavailable, as the op
    is."""
    if not await review_fleet_ready():
        raise OverloadedError("not every replica reads decision reviews yet", retry_after_s=30)
    since = utc_now() - timedelta(days=_DISCUSSION_WINDOW_DAYS)
    view = default_view(since=since)
    page = await decision_queue.queue_keys(
        org,
        namespace,
        view,
        aliases=(),
        after=None,
        limit=limit,
    )
    mirror = await decision_mirror.item_mirror(org, namespace)
    leg = None
    if mirror:
        # Raises when the directory cannot be read: no count then leaves out what the
        # caller reviews.
        ids = await caller_ids(org, deciding_actor())
        # A count reads the most a leg reads, whatever the entries' limit.
        leg = await per_item_leg(
            org,
            namespace,
            mirror,
            view,
            caller=trust.fold_principal(deciding_actor()),
            ids=ids,
            writes=holds(caller, "writer"),
            size=decision_mirror.MIRROR_FETCH_MAX,
        )
    # A count-only read (`limit` 0) lists no entry, so it has no page to merge.
    keys = newest_keys(page.rows, leg, limit) if limit else []
    entries = [
        Entry(
            kind=DISCUSSION_DECISION,
            target_kind="memory",
            target_key=k.memory_key,
            # The decision's writer: the extractor for a mined one.
            agent=k.agent,
            # The row decision.review takes.
            ref=k.memory_id,
            revision=None,
            # What it waits for first: proposed_revision, returned, unconfirmed or
            # people_lead.
            state=k.kinds[0] if k.kinds else "",
            label=k.memory_key,
            waiting_since=to_naive_utc(k.item_time),
        )
        for k in keys
    ]
    if leg is None:
        return page.total, False, entries
    return page.total + len(leg.keys), bool(leg.keys) and leg.bound is not None, entries


# The label of the one `decision_owner_unadmitted` entry: it names no person or decision.
OWNERS_UNADMITTED_LABEL = "Decisions whose owner lost access"


async def _owners_unadmitted(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The collection's per-item decisions the caller reviews whose owner the list of
    their item no longer admits (`decision_review_rights.unadmitted_owners`, the list the
    queue's `kind=owner_unadmitted` pages through): one entry with their count among the
    newest `decision_mirror.MIRROR_FETCH_MAX` open owned decisions, a floor with `state`
    `capped` when more are open, and the oldest counted one's said time, naming no person
    or decision; none when none of those is. A collection with no live mirror reads
    nothing more; else a directory read that fails fails the kind."""
    mirror = await decision_mirror.item_mirror(org, namespace)
    if not mirror:
        return 0, False, []
    ids = await caller_ids(org, deciding_actor())
    waiting, stop = await decision_review_rights.unadmitted_owners(
        org,
        namespace,
        mirror,
        writes=holds(caller, "writer"),
        spellings=ids.spellings,
        keys=ids.keys,
    )
    if not waiting:
        return 0, False, []
    entry = Entry(
        kind=DECISION_OWNER_UNADMITTED,
        target_kind="memory",
        target_key="",
        agent=SENTINEL,
        ref="",
        revision=None,
        state="open" if stop is None else "capped",
        label=OWNERS_UNADMITTED_LABEL,
        waiting_since=to_naive_utc(min(w.said for w in waiting)),
        open_count=len(waiting),
    )
    return 1, False, [entry][:limit]


# Kind name → the lister of a kind that is not a memory row. A lister of another plane
# lives in that plane's `app` package and is named here.
LISTERS: dict[str, Lister] = {
    ACCOUNTABLE_PERSON_NEEDED: accountable_people_needed,
    ACKNOWLEDGEMENT_DUE: acknowledgements_due,
    ANSWER_REPORT: answer_reports_waiting,
    CHANGE_REQUEST: change_requests.waiting_for_worklist,
    CHANNEL_PENDING_NOTICE: channels_waiting,
    CHANNEL_PROPOSED: channels_proposed,
    "correction": corrections_waiting,
    CURATOR_DRAFT_KIND: _curator_drafts,
    DECISION_ORPHANED: decision_orphans.orphaned_waiting,
    DECISION_OWNER_INACTIVE: decision_owners.owners_inactive,
    DECISION_OWNER_UNADMITTED: _owners_unadmitted,
    DECLARATION_DUE: declarations_due,
    "definition_dispute": _definition_disputes,
    DISCUSSION_DECISION: _discussion_decisions,
    DOCUMENT_DRAFT: document_drafts_waiting,
    ENTITY_SUGGESTION: entity_suggestions_waiting,
    EXTRACTOR_AUDIT_DUE: extractors_due,
    LABELLED_OUTPUT: labelled_outputs_waiting,
    LEARNING: _learnings,
    LINK_SUGGESTION: link_suggestions.waiting_for_worklist,
    LIVE_OPERATION_DRAFT_KIND: _operation_drafts,
    MISLEADING_MEMORY: misleading_memories,
    OBSERVED_WAITING: observed_waiting,
    "question": open_questions_for,
    "report": open_reports,
    "review": _reviews,
    "skill_draft": waiting_drafts,
    SKILL_EVIDENCE_CHANGED: stale_published_skills,
    "suite_draft": suite_drafts_waiting,
    "user_contradicted": contradicted_by_users,
    STALE_SECTION: stale_sections,
    STALE_TERM: stale_terms,
    UPSTREAM_CHANGED: list_upstream_changed,
    NAMES_REPLACED: list_names_replaced,
    PUBLICATION_REQUESTED: publish_requests.requested_waiting,
    PUBLICATION_DECLINED: publish_requests.declined_waiting,
    LABEL_ITEM_GONE: items_gone.gone_waiting,
    KEPT_PERSON_INACTIVE: items_gone.kept_inactive_waiting,
}

# The kinds whose lister answers every caller of a namespace under one label scope the
# same: one read of such a kind answers the calls of them all. The read of a kind not
# named here is shared by the calls of one caller only, so a lister that reads its
# caller is left out: `UPSTREAM_CHANGED` counts on each entry the rows the caller did not
# write, `LEARNING` shows an admin more seeders than a caller below, `LINK_SUGGESTION`
# shows a held row's suggestions only to who sees the held row, `CHANGE_REQUEST` counts
# the memories the caller may read, `MISLEADING_MEMORY` lists the rows in the caller's
# read scope, `NAMES_REPLACED` reads its rows in the caller's label scope,
# `DECISION_OWNER_INACTIVE` counts and names only the decisions the caller's label
# condition admits and those of a private item's list they review, `DISCUSSION_DECISION`
# and `DECISION_OWNER_UNADMITTED` count the private decisions the caller's item lists
# admit, `LABEL_ITEM_GONE` lists a person the rows kept for them,
# `KEPT_PERSON_INACTIVE` answers a bot's token nothing, `SKILL_EVIDENCE_CHANGED`
# judges each memory a skill cites under the caller's label scope of the namespace it is
# cited in, which the label scope of the worklist's namespace in the read's key does not
# hold, and `STALE_TERM` serves each entry's state and time from the refs into the
# repositories the caller reads.
ANY_CALLER: frozenset[str] = frozenset(
    {
        ACCOUNTABLE_PERSON_NEEDED,
        ACKNOWLEDGEMENT_DUE,
        ANSWER_REPORT,
        CHANNEL_PENDING_NOTICE,
        CHANNEL_PROPOSED,
        CURATOR_DRAFT_KIND,
        DECISION_ORPHANED,
        DECLARATION_DUE,
        "definition_dispute",
        DOCUMENT_DRAFT,
        ENTITY_SUGGESTION,
        EXTRACTOR_AUDIT_DUE,
        LIVE_OPERATION_DRAFT_KIND,
        OBSERVED_WAITING,
        "report",
        "review",
        "skill_draft",
        "suite_draft",
        "user_contradicted",
        STALE_SECTION,
    }
)


def _unavailable(kind: Kind, error: Exception) -> NotListed:
    """The kind as one whose read failed, with the error's code and a note that the
    answer is smaller than the whole. The log line holds the error's class, not its
    text."""
    log.warning("worklist kind %s could not be read: %s", kind.kind, type(error).__name__)
    code = error.code if isinstance(error, LoomServerError) else LoomServerError.code
    degradations.partial("namespace.worklist", "kind_unavailable", kind.kind)
    return NotListed(kind.kind, "unavailable", kind.listing_role, code)


async def _changed_evidence(
    kind: Kind, org: str, namespace: str
) -> tuple[dict[store.EvidenceRow, str], bool] | NotListed:
    """The served facts whose cited document changed or is gone, each row with the citing
    rule's code, and whether the rule's scan stopped at its cap; or the kind as
    unavailable when that read fails. Which fact is stale is the citing rule's alone."""
    try:
        findings, cut = await stale_citing(org, namespace, SCAN_CAP)
    except Exception as e:  # noqa: BLE001 — a failed citing read must not hide the other kinds
        return _unavailable(kind, e)
    # Restoring a copy can give a second key the same id. Keep the stored
    # namespace too, since a labelled row can live in a shadow.
    evidence: dict[store.EvidenceRow, str] = {}
    for finding in findings:
        if finding.at_key is None or finding.stored_namespace is None:
            cut = True
            continue
        evidence[(finding.memory_id, finding.stored_namespace, *finding.at_key)] = finding.code
    return evidence, cut


async def _rows(
    org: str,
    namespace: str,
    since: date,
    limit: int,
    scope: ReadFilters,
    listed: frozenset[str],
    evidence: dict[store.EvidenceRow, str],
    count_conflicts: bool,
) -> tuple[dict[str, int], list[Listed], int]:
    """The memory-row kinds: each kind's whole count, the rows of the kinds in `listed`
    under the limit and, when `count_conflicts` asks while a conflicted row waits, the open
    conflicts as `conflicts.list` counts them (else 0). `evidence` holds the rows of the
    changed-evidence kind by id and key, each with the state its item carries. The proposals are
    those `memory.proposals` lists the caller (`capture_review.visible_to`)."""
    # Whose captures the caller is shown among the proposals, read once for both
    # statements.
    visible_to = await capture_review.visible_to(org, namespace)
    # The statement has no count-only form: each kind's first row carries the kind's
    # whole count, so one row a kind answers the totals.
    ranked = await store.ranked(
        org,
        namespace,
        since,
        limit if listed else 1,
        scope=scope,
        evidence_rows=list(evidence),
        visible_to=visible_to,
    )
    totals = {str(r["kind"]): int(r["total"]) for r in ranked}
    open_conflicts = 0
    if count_conflicts and totals.get("conflict"):
        # The Review queue's count statement: its other two counts are not used.
        _, _, open_conflicts = await conflicts_store.count_review(
            org, namespace, scope=scope, visible_to=visible_to
        )
    # After the limit: a row whose head the Postgres authority no longer serves at this
    # version leaves the list and stays in its kind's count. Each row is checked under the
    # namespace it is stored in, a labelled row's derived shadow.
    kept = await served_rows([r for r in ranked if r["kind"] in listed])
    # Each row's `used` and `harm`: the credits recorded under its id and the name it is
    # stored in.
    credited = await usage.usage_totals_of(org, [(str(r["namespace"]), str(r["id"])) for r in kept])
    items: list[Listed] = []
    for r in kept:
        used, harm, _ = credited.get((str(r["namespace"]), str(r["id"])), (0, 0, 0))
        items.append(
            Listed(
                kind=str(r["kind"]),
                memory_key=str(r["memory_key"]),
                memory_id=str(r["id"]),
                namespace=str(r["namespace"]),
                version=int(r["version"]),
                agent=str(r["agent"]),
                user_id=str(r["user_id"]),
                session_id=str(r["session_id"]),
                source_class=str(r["source_class"]),
                sensitivity=str(r["sensitivity"]),
                updated_at=r["updated_at"],
                verified_by=str(r["verified_by"]),
                verified_at=r["verified_at"],
                served_count=int(r["served_count"]),
                served_agents=int(r["served_agents"]),
                last_served_at=r["last_served_at"],
                used_count=used,
                harm_count=harm,
                state=(
                    evidence.get((str(r["id"]), str(r["namespace"]), *key_in_namespace(r)), "")
                    if r["kind"] == EVIDENCE_CHANGED
                    else ""
                ),
                memory_type=str(r.get("memory_type") or ""),
                requested_only=bool(r.get("requested_only")),
            )
        )
    return totals, items, open_conflicts


async def _with_runs(
    org: str, namespace: str, since: date, items: list[Listed]
) -> tuple[RunsEvidence, list[Listed]]:
    """The items with the runs their keys were served to on the days after `since`, and
    whether those numbers could be read. One read answers every listed key; no item
    makes none. Where the deployment records no read receipt, or the read fails, the
    items keep no run number: a zero would say no run was served."""
    if not settings.read_receipts_enabled:
        return "not_recorded", items
    if not items:
        return "recorded", items
    try:
        by_key = await receipt_reads.runs_behind_keys(
            org,
            namespace,
            [i.memory_key for i in items],
            # The first second of the window's first UTC day: the days the served rows
            # cover.
            since=datetime.combine(since + timedelta(days=1), time.min),
            examined=RUNS_EXAMINED,
        )
    except Exception as e:  # noqa: BLE001 — the run evidence must not hide the list
        log.warning("worklist run evidence could not be read: %s", type(e).__name__)
        # The answer says so in `runs_evidence`; the note says it is smaller than the whole.
        degradations.partial("namespace.worklist", "runs_unavailable")
        return "unavailable", items
    return "recorded", [replace(i, **run_numbers(by_key.get(i.memory_key))) for i in items]


# What one read of a lister answers for: the kind, the arguments the lister's answer
# depends on (the caller, with the request's principal, its token, its org host, the
# per-item scope its item checks run under and the reach it reads for, only for a kind
# outside `ANY_CALLER`, and the upstream key), the request's read scope, its label scope
# over the namespace (`LabelScope.cache_key`) and whether the request reads sequentially.
# Two calls with the same key are answered the same.
_ReadKey = tuple[
    str,
    str,
    str,
    int,
    tuple[Caller, str, AuthInfo | None, str, Hashable, reach.Reach | None] | None,
    str | None,
    ReadFilters,
    tuple[Any, ...],
    bool,
]


class _Noted(NamedTuple):
    """What one read answers the calls that share it: the lister's answer, or the error
    its read raised, and what the read noted, which each call notes for its own request
    (`_note`): the degradations of an answer (a failed read keeps none: its kind is
    unavailable), the rows it read and served (`request_work.rows_apart`), and what its
    checks noted for the request it ran under: the platform grants that admitted the
    caller (`request_work.platform_access_seen`), the namespaces the audience cut
    (`reach.cuts_seen`) and whether a check could not be verified
    (`fail_closed.noting_unverified`). A failed read keeps all but its degradations, as a
    call's own read would have left them noted."""

    answer: _Read | Exception
    degraded: list[degradations.Entry]
    rows: request_work.RowsNoted
    platform: set[tuple[str, str]]
    cuts: reach.Cuts
    unverified: bool


# The read of a key that has not started: the calls that ask for it are answered by it.
_next: dict[_ReadKey, asyncio.Task[_Noted]] = {}
# The read of a key that runs: the one in `_next` starts when it ends.
_running: dict[_ReadKey, asyncio.Task[_Noted]] = {}
# How many calls wait for a read.
_waiting: dict[asyncio.Task[_Noted], int] = {}


async def _shared(key: _ReadKey, read: Callable[[], Awaitable[_Noted]]) -> _Noted:
    """What `read` answers, with one read of `key` running at a time in this process. A
    call that asks while one runs is answered by the read after it, with every other
    call that asked meanwhile. That read starts after the call asked, so it holds what
    the caller wrote before asking, as the call's own read would. It runs under the
    request of the call that asked first; a call that is cancelled leaves it running
    for the others, and it fails for each call it answers. A read whose every call was
    cancelled is cancelled: it must not hold the next one. The answer is shared, so no
    call writes to it."""
    turn = _next.get(key)
    if turn is None:
        turn = _next[key] = asyncio.create_task(_turn(key, read, _running.get(key)))
        turn.add_done_callback(lambda ended: _turn_ended(key, ended))
    _waiting[turn] = _waiting.get(turn, 0) + 1
    try:
        return await asyncio.shield(turn)
    finally:
        _waiting[turn] -= 1
        if not _waiting[turn]:
            del _waiting[turn]
            # Only a cancelled call leaves a read that has not ended.
            if not turn.done():
                # No later call joins it: that call would be cancelled with it.
                if _next.get(key) is turn:
                    del _next[key]
                turn.cancel()


async def _turn(
    key: _ReadKey, read: Callable[[], Awaitable[_Noted]], before: asyncio.Task[_Noted] | None
) -> _Noted:
    if before is not None:
        # Whatever it answers: its failure is for the calls it answers.
        await asyncio.wait([before])
    # A call that asks from here on is answered by the read after this one.
    _running[key] = _next.pop(key)
    return await read()


def _turn_ended(key: _ReadKey, ended: asyncio.Task[_Noted]) -> None:
    for turns in (_next, _running):
        if turns.get(key) is ended:
            del turns[key]
    if not ended.cancelled():
        ended.exception()  # read here: every call may have left before it failed


async def _noted(lister: Lister, org: str, namespace: str, limit: int, caller: Caller) -> _Noted:
    """A lister's answer, or the error its read raised, with what the read noted. The read
    runs under the request of one of the calls it answers, so the rows it served are kept
    out of that request, and each call notes them for its own when it takes the answer
    (`_note`). What its checks noted is noted for that request as well as kept, so what
    the read decides from it stands."""

    async def read() -> _Read | Exception:
        try:
            return await lister(org, namespace, limit, caller)
        except Exception as e:  # noqa: BLE001 — a failed read's notes still reach each call
            return e

    with (
        degradations.scoped() as degraded,
        request_work.rows_apart() as rows,
        request_work.platform_access_seen() as platform,
        reach.cuts_seen() as cuts,
    ):
        answer, unverified = await fail_closed.noting_unverified(read())
    failed = isinstance(answer, Exception)
    return _Noted(answer, [] if failed else degraded, rows, platform, cuts, unverified)


def _note(noted: _Noted, *, own_checks: bool) -> _Read:
    """The answer of a read another call may share, once what the read noted is noted for
    this call's request, as its own read would have noted it; the read's error raised.
    With `own_checks`, for a read only calls of one caller under one token and reach
    share, what its checks noted is noted too: the read's checks are the call's. A read
    every caller shares ran its checks as the caller of another call, whose grants and
    cuts are not this call's."""
    request_work.note_rows(noted.rows)
    if own_checks:
        for org, namespace in noted.platform:
            request_work.note_platform_access(org, namespace)
        reach.note_cuts(noted.cuts)
        if noted.unverified:
            fail_closed.note_answered_unverified()
    if isinstance(noted.answer, Exception):
        raise noted.answer
    degradations.restore(noted.degraded)
    return noted.answer


async def _entries(
    kind: Kind,
    org: str,
    namespace: str,
    limit: int,
    caller: Caller,
    upstream_key: str | None = None,
) -> _Read | NotListed:
    """One lister's answer, once what its read noted is noted for this call's request
    (`_note`), or the kind as unavailable when its read fails. `upstream_key` narrows the
    `UPSTREAM_CHANGED` kind to the rows resting on that key."""
    own_checks = kind.kind not in ANY_CALLER
    try:
        lister: Lister = (
            LISTERS[kind.kind]
            if upstream_key is None
            else functools.partial(list_upstream_changed, upstream_key=upstream_key)
        )
        key = (
            kind.kind,
            org,
            namespace,
            limit,
            # A lister that reads its caller may read the request's principal: one
            # subject is two principals under a person's token and an agent's. It reads
            # under the request's token, whose claims bound what it reads past the
            # namespace, on the request's org host, off which alone a token's
            # `platform_admin` counts and its checks act across orgs
            # (`AuthorizationClaims.wielded_roles`, `authz.may_act_in_org`), and for its
            # audience, which moves the label scope of every other namespace it reads.
            # It may check items' lists too (`decision_mirror.admit`), whose answer the
            # request's per-item scope and audience move: a call without
            # `include_per_item` is served no item.
            None
            if not own_checks
            else (
                caller,
                acting_actor(),
                current_auth(),
                org_host.current(),
                namespace_labels.item_view(),
                reach.current(),
            ),
            upstream_key,
            request_scope(),
            # A lister reads the namespace's rows under the request's label scope, which
            # the audience the request reads for moves: a call shares only a read made
            # under a scope that renders its own condition.
            (await label_scope.scope(org, [namespace])).cache_key,
            # Under the Postgres authority a call the barrier sends to sequential reads
            # shares no read with a call that reads plain.
            sequential_reads_active(),
        )
        noted = await _shared(key, lambda: _noted(lister, org, namespace, limit, caller))
        return _note(noted, own_checks=own_checks)
    except Exception as e:  # noqa: BLE001 — one kind's read must not hide the others
        return _unavailable(kind, e)


async def _served_total(org: str, namespace: str, since: date) -> int | None:
    """Every served read since `since` of a row the caller may read, of any key
    (`served.read_sum`): what a row's served count is a share of, and what tells an
    unserved list from a namespace that records nothing. It is read apart from the
    ranking, after it, within its own 2 s; a read that fails answers None and names
    `namespace.worklist: served_total_unread` in `degraded`. A call whose sum is matched to
    the rows the caller may read, under a label scope that is not plain, is priced as
    `MATCHED_TOTAL_SHAPE`, noted in the request's own context: the handler awaits this
    read."""
    try:
        if not (await served.sum_scope(org, namespace)).plain:
            note_costlier_budget_shape("namespace.worklist", MATCHED_TOTAL_SHAPE)
        return await served.read_sum(org, namespace, since)
    except Exception as e:  # noqa: BLE001 — the served total never fails the worklist
        log.warning("worklist served total could not be read: %s", type(e).__name__)
        degradations.partial("namespace.worklist", "served_total_unread", e)
        return None


async def waiting(
    org: str,
    namespace: str,
    window_days: int,
    limit: int,
    scope: ReadFilters,
    *,
    caller: Caller,
    kinds: list[str] | None,
    upstream_key: str | None = None,
    count_only: bool = False,
) -> Waiting:
    """Each kind the caller may list with its whole count, and at most `limit` rows or
    entries of each kind `kinds` names (every kind when it is None), in kind order. The
    window is `window_days` UTC days, today included. `upstream_key` lists only the
    `UPSTREAM_CHANGED` entries resting on that key. `count_only` answers for the kinds
    `kinds` names alone and lists none of them, with no served sum."""
    # The served rows' `day` is the UTC date the server wrote; the cutoff is bound in it
    # too, whatever the ClickHouse server's own zone.
    since = naive_utc_now().date() - timedelta(days=window_days)
    known = {k.kind for k in KINDS}
    # A count-only call answers for the kinds it names alone.
    shown = [k for k in KINDS if k.kind in kinds] if count_only and kinds is not None else KINDS
    readable = [k for k in shown if may_list(k, caller)]
    named = {k.kind for k in readable} if kinds is None else set(kinds)
    listed: set[str] = set() if count_only else named
    listers = [k for k in readable if not k.row]
    rows = frozenset(k.kind for k in readable if k.row and k.kind in listed)
    # The citing read, the memory rows, the served sum, then the listers: one statement
    # at a time. The citing read runs whenever its kind is counted: the kind's total
    # needs it. A failed row statement fails the call before any lister reads.
    if any(k.row for k in readable) or not count_only:
        # Held before the first of the citing read, the ranking and the served sum.
        await request_work.scope_and_withhold(org, [namespace])
    read: dict[str, _Read | NotListed] = {}
    evidence: dict[store.EvidenceRow, str] = {}
    # Whether the citing rule's scan stopped at its cap.
    cut = False
    citing = next((k for k in readable if k.kind == EVIDENCE_CHANGED), None)
    if citing is not None:
        found = await _changed_evidence(citing, org, namespace)
        if isinstance(found, NotListed):
            read[citing.kind] = found
        else:
            evidence, cut = found
    count_conflicts = any(k.kind == "conflict" for k in readable)
    totals, items, open_conflicts = (
        await _rows(org, namespace, since, limit, scope, rows, evidence, count_conflicts)
        if any(k.row for k in readable)
        else ({}, [], 0)
    )
    served_total = 0 if count_only else await _served_total(org, namespace, since)
    runs_evidence, items = await _with_runs(org, namespace, since, items)
    for k in listers:
        read[k.kind] = await _entries(
            k,
            org,
            namespace,
            limit if k.kind in listed else 0,
            caller,
            upstream_key if k.kind == UPSTREAM_CHANGED else None,
        )
    counted: list[Counted] = []
    entries: list[Entry] = []
    not_listed: list[NotListed] = []
    # None until the stewardship derivation answers: no steward is known without it.
    stewards: Stewards | None = None
    for k in shown:
        answer = read.get(k.kind)
        if k not in readable:
            not_listed.append(NotListed(k.kind, "role", k.listing_role, ""))
        elif isinstance(answer, NotListed):
            not_listed.append(answer)
        elif k.row:
            opened = open_conflicts if k.kind == "conflict" else None
            counted.append(
                Counted(k, totals.get(k.kind, 0), cut and k is citing, open_conflicts=opened)
            )
        elif answer is not None:
            groups = answer.groups if isinstance(answer, UpstreamRead) else None
            suggested = answer.open_total if isinstance(answer, EntitySuggestionRead) else None
            counted.append(Counted(k, answer[0], answer[1], groups, open_total=suggested))
            entries.extend(answer[2])
            if isinstance(answer, _Reviews):
                stewards = answer.stewards
    # The shared answer's stale sections, with their documents' drafts for this caller,
    # then the headings and notes they spell masked for this request.
    entries = await with_open_drafts(org, namespace, entries, caller)
    entries = await masked_for_request(org, namespace, entries)
    order = {k.kind: n for n, k in enumerate(KINDS)}
    return Waiting(
        kinds=counted,
        # The statement orders by served reads across kinds; the sort is stable, so a
        # kind keeps the statement's order.
        items=sorted(
            (
                replace(
                    i,
                    **steward_fields(
                        stewards,
                        "memory",
                        i.memory_key,
                        i.agent,
                        shared=i.user_id == SENTINEL and i.session_id == SENTINEL,
                    ),
                )
                for i in items
            ),
            key=lambda item: order[item.kind],
        ),
        # A lister's answer is shared by the calls it answers: an entry is copied, never
        # written to. A report and a suggestion name a memory by its key alone, under no
        # agent; an entry that names its row's whole identity names a user's or a session's
        # row.
        entries=[
            replace(
                e,
                **steward_fields(
                    stewards,
                    e.target_kind,
                    e.target_key,
                    e.agent,
                    shared=e.user_id in (None, SENTINEL) and e.session_id in (None, SENTINEL),
                    any_agent=e.kind in ("report", LINK_SUGGESTION),
                ),
            )
            for e in entries
        ],
        not_listed=not_listed,
        unknown_kinds=list(dict.fromkeys(n for n in kinds or () if n not in known)),
        served_total=served_total,
        runs_evidence=runs_evidence,
        fallback_steward=stewards.fallback if stewards else None,
        fallback_problem=stewards.fallback_problem if stewards else None,
    )


async def apply_kind_states(org: str, pairs: Sequence[tuple[Any, Listed]]) -> None:
    """Set `kind_state` on each item of a requirement, hypothesis or experiment row, paired
    with the row it was made from, from one read of those rows' heads by their whole
    identity under the name each is stored in (`reads.kind_state_heads`): a person's kept
    version and the shared row beside it, with one identity and id, each take their own
    row's state. A decision item serves its stage as `stage`, and the ranking statement
    reads no tags, so a page without those items reads nothing more. The read takes the
    head whatever its status, as the ranking lists a proposal or an expired row too, and
    only one the request may read, with no version an open publication request lets in.
    An item whose head is gone or another row's (another id) keeps none; a failed read
    leaves every one without it."""
    kinds = [(i, r) for i, r in pairs if r.memory_type in NON_DECISION_KINDS]
    if not kinds:
        return
    keys = [(org, r.namespace, r.agent, r.user_id, r.session_id, r.memory_key) for _i, r in kinds]
    try:
        heads = await kind_state_heads(sorted(set(keys)))
    except Exception as e:  # noqa: BLE001 — kind state never fails the worklist
        log.warning("worklist kind state could not be read: %s", type(e).__name__)
        degradations.partial("namespace.worklist", "kind_state_unread")
        return
    for (item, row), key in zip(kinds, keys, strict=True):
        head = heads.get(key)
        if head is not None and str(head["memory_id"]) == row.memory_id:
            item.kind_state = kind_state(str(head["memory_type"]), head["tags"] or ())

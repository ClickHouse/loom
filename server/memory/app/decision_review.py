"""Review records of decisions, written and converged (docs/architecture/memory-architecture.md,
"Decision reviews"). The records in `loom.decision_reviews` are the truth of a decision's
confirmation and of a person's mark; the decision's status, its lineage edges and
`loom.memory.verified_by` follow them. `verified_by` is written only here
(`sync_projection`), by memory.verify from `on_verify`'s plan, or by a user erasure's
principal rewrite (`memory_principals.scrub`), which leaves it `human:<erased>` or
`process:<erased>`.

`decision.review` confirms (a `confirm` record naming the people fields no person
confirmed, then those fields turned `reviewed`); corrects (the reviewer's version first,
its text or people fields, then a `correct` record that confirms it); marks wrong (a
`reject` record, then the decision rejected at the content marked); withdraws the
caller's own confirmation or mark, a withdrawn mark reopening the decision, as does a
namespace admin's withdraw of another person's mark; or accepts a pending proposed
revision (its version written as the current one, then a `correct` record that confirms
it, then the proposal `accepted`) or declines it (the proposal `declined`; no record).
Each runs under the decision's review lease, then `converge` writes what still differs:
the status `review_state.expected_status` asks (a standing mark beats a later extractor
write; any other write after the deciding record, such as another path's Contract after
a withdraw, wins), the edges `review_state.edge_moves` names, then the attestation.
`memory.verify` and `stewardship.review` of a decision write their record under the
same lease, then the attestation the records project.

A write that fails after its record stands is finished by a retry (a repeat, which writes
no record) or by the review leg of the decision_cascade worker: it converges every
decision with a record since its cursor, and every decision with a reject record each
BACKFILL_EVERY_S (the reject sweep), each write leaving a `decision.review.reconcile`
audit row, and stores an upgrade record for each attestation no record explains.

Records and the leg are written only once every replica runs the build that reads them
(`review_fleet_ready`)."""

from __future__ import annotations

import asyncio
import itertools
import logging
import re
import time
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, NamedTuple

from fastapi import HTTPException

from server.auth import aliases, machines
from server.auth.authz import row_reach
from server.auth.fail_closed import note_answered_unverified, private_answer
from server.core import audit_label, ch, governance_journal, leases, org_registry, request_work
from server.core.ch import own_write_reads
from server.core.datetimes import as_aware_utc, parse_iso_dt, to_naive_utc, utc_now
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import served_content_sha256
from server.core.label_scope import ItemRef
from server.core.listed_names import quoted_name
from server.core.naming import is_mirror_name, is_shadow, target_of
from server.core.pg_lease import PublicationPending
from server.core.principals import HUMAN_PREFIX, PROCESS_PREFIX
from server.erasure.app import ledger_reads
from server.erasure.domain.scopes import ERASED, may_cover
from server.identity.app.policy_gate import gate_row
from server.knowledge.app import discussion_reads
from server.knowledge.app.discussion_reads import ItemFacts
from server.memory.api.models_decision import (
    CorrectFields,
    DecisionReviewInput,
    DecisionReviewOutput,
)
from server.memory.api.models_trust import DecisionPeopleOut, ProposedRevisionOut
from server.memory.app import (
    decision_gates,
    decision_lineage_links,
    decision_mirror,
    decision_people_resolve,
    decision_review_rights,
    labels,
)
from server.memory.app import decisions as svc
from server.memory.app.decision import (
    DecisionChangedError,
    NoActiveDecisionError,
    read_class,
    rewrite_decision,
)
from server.memory.app.decision_people_resolve import served_addresses
from server.memory.app.decision_trust import (
    ActiveRecord,
    CallerIds,
    ReviewOffer,
    caller_ids,
    cited_facts,
    edge_versions,
    fallback_origins,
    is_mined,
    review_offer,
    review_record_stamp,
    revision_out,
    row_facts,
    served_flags,
    skipped,
)
from server.memory.app.id_namespace import live_head_by_id, namespace_for_id, refuse_wildcard_row
from server.memory.app.log_once import LogOnce
from server.memory.app.provenance import deciding_actor, hold_mark
from server.memory.app.read_receipts import row_label
from server.memory.app.records import RecordChange, restamp_records
from server.memory.domain import decision_statement, protection, trust
from server.memory.domain.decision_people import (
    NAME_CHARS,
    Basis,
    People,
    PersonRef,
    read_people,
    to_record,
    unconfirmed,
)
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import LineageEdge, MemoryKey, is_pr_address, parse_citation
from server.memory.domain.lock import assert_unlocked
from server.memory.domain.protection import MemoryProtectedError
from server.memory.domain.provenance import (
    DeclaredSourceClass,
    copied_of,
    fenced_class,
    is_declarable,
)
from server.memory.domain.review_copy import CHANGED, ERROR_COPY, refusal_text
from server.memory.domain.review_state import (
    ADMIN_REQUIRED,
    AS_ADMIN,
    AS_AGENT,
    CORRECTABLE_FIELDS,
    DECISION_REVIEW_MIGRATION,
    DRY_RUN,
    FIELDS,
    HASH,
    HASHED_ACTIONS,
    KEY_CHANGE,
    MARKED_WRONG,
    NO_CHANGE,
    NO_PENDING_REVISION,
    NOT_A_DECISION,
    NOTHING_TO_WITHDRAW,
    PEOPLE_FIELDS,
    PERSON_REQUIRED,
    PROPOSAL_ACTIONS,
    PROPOSED_REVISION_STALE,
    REASON,
    REDERIVING,
    REVIEW_HISTORY_FULL,
    REVISION_ID,
    REWRITE_ACTIONS,
    TEXT_FIELDS,
    WRITER_REQUIRED,
    Confirmation,
    Projection,
    ReviewRecord,
    RowFacts,
    adopted,
    attestation_agrees,
    deciding_record,
    derive_confirmation,
    edge_moves,
    expected_status,
    kind_of,
    next_at,
    next_second,
    own_reject,
    own_standing,
    projection,
    reject_reason_text,
    reopens,
    repeat_of,
    standing_reject,
    stands_at,
)
from server.memory.domain.sensitivity import ATTRIBUTE_TAG_PREFIX, SENSITIVITY_TAG_PREFIX
from server.memory.store import (
    decision_proposals,
    decision_rederivations,
    decision_sources,
    protection_gate,
)
from server.memory.store import decision_reviews as store
from server.memory.store.decision_proposals import Proposal
from server.memory.store.history import status_at_version
from server.memory.store.lifecycle import reject_by_identity, reopen_by_id
from server.memory.store.pg_memory import AdmissionContendedError, HeadMoved
from server.memory.store.reads import heads_by_ids, heads_by_ids_for_write
from server.memory.store.records import (
    WriterRecord,
    active_decision_records,
    decision_record_lock,
    live_writer_record,
)
from server.memory.store.rows import MemoryRow
from server.observability import audit, degradations
from server.operations.base import Role
from server.workers import pass_context
from server.workers.status import set_worker_identity

log = logging.getLogger(__name__)

WORKER: Final = "decision_cascade"
REVIEW_LEASE_TTL_S: Final = 15  # not a setting: one review's reads and writes
FLEET_READY_CACHE_S: Final = 60  # not a setting: a true fleet answer is kept this long
RECONCILE_ACTOR: Final = "process:loom-review-reconcile"
PROJECTION_ATTEMPTS: Final = 3  # not a setting: re-reads of a head that moved
BACKFILL_ROWS: Final = 500  # not a setting: one statement's page per namespace per pass
BACKFILL_EVERY_S: Final = 6 * 3600  # not a setting: the backfill's period once it found none
RECONCILE_MARGIN_S: Final = 120  # not a setting: the review lease's TTL plus clock skew
PENDING_MAX: Final = 500  # not a setting: rows the leg could not repair, read again next pass
# What this build's leg repairs; a stored state naming fewer steps is read as no cursor.
CONVERGES: Final = ("status", "edges", "projection")
_VERIFY: Final = "memory.verify"
_STEWARD: Final = "stewardship.review"
_REVIEW: Final = "decision.review"
_ROLLOUT: Final = "not every replica records decision reviews yet; retry once the rollout is done"
_NOT_FOUND: Final = "no decision with that id"
_NO_RECORD: Final = "the decision has no live record to correct; read it again"
# The tags the server works out again on every write.
_SERVER_LABELS: Final = (SENSITIVITY_TAG_PREFIX, ATTRIBUTE_TAG_PREFIX)
# The people fields that name a person, which a correction keys as the person sent.
_PERSONS: Final = ("decision_maker", "owner")
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
# The confirmation states under which a decision's check flags read as checked.
_CHECKED: Final = ("confirmed", "corrected")
_BUSY: Final = "another review of this decision is being saved; retry"
_LAPSED: Final = "the review's hold lapsed; retry it"
_CHANGED: Final = "the decision changed since it was read; read it again and review what it says"

_ready_until = 0.0
_decision_logged = LogOnce()
# The orgs warned of a stuck backfill, apart from `_decision_logged`: the leg repairs before
# it backfills, and a day whose repairs fill that set leaves the org's warning its room.
_past_bound_logged = LogOnce()


class VerifyPlan(NamedTuple):
    """What memory.verify writes for a decision: the projection, and whether to write it.
    False while the stored attestation agrees, for a revoke that wrote no record and for an
    agent's verify of a decision a person's own confirmation stands on."""

    projection: Projection
    write: bool


class LegCounts(NamedTuple):
    reconciled: int = 0
    backfilled: int = 0


class ProjectionBehind(Exception):
    """The attestation still differs from what the records project: a retry of the action
    or the review leg writes it."""


# Inside `via`, the `repeat` of the op whose own records already stand while memory.verify
# writes their projection; None outside it.
_VIA_REPEAT: ContextVar[bool | None] = ContextVar("decision_review_via", default=None)


@contextmanager
def via(*, repeat: bool) -> Iterator[None]:
    """While set, `on_verify` inserts no record: the op (stewardship.review) wrote its
    own, and memory.verify writes only their projection. `repeat`: the op found its
    actor's confirmation standing and wrote none, so the projection moves `verified_at`
    past every record as a repeat's does; otherwise it takes the op's new record's time."""
    token = _VIA_REPEAT.set(repeat)
    try:
        yield
    finally:
        _VIA_REPEAT.reset(token)


async def review_fleet_ready() -> bool:
    """Every live replica runs a build that reads review records; a true answer is kept
    FLEET_READY_CACHE_S, a false one never. The fleet's read is the request's private work
    (`ch.uncounted_in_request`)."""
    global _ready_until
    if time.monotonic() < _ready_until:
        return True
    with ch.uncounted_in_request():
        ready = await machines.fleet_at(ch.get_client(), DECISION_REVIEW_MIGRATION)
    if ready:
        _ready_until = time.monotonic() + FLEET_READY_CACHE_S
    return ready


@asynccontextmanager
async def review_lease(org: str, memory_id: str, *, wait_s: float = 5.0) -> AsyncIterator[None]:
    """Hold the decision's review lease for the block: one review's reads, record and
    writes at a time. Busy, unavailable or lapsed answers 503 OVERLOADED; a lapsed hold
    may leave the record standing, and the retry takes the repeat path. A lease failure
    of the block's own writes goes up as it is: a lease store outage is no contention."""
    name = f"decision_review:{org}:{memory_id}"
    held = False
    try:
        async with leases.cluster_lease(name, ttl_s=REVIEW_LEASE_TTL_S, wait_s=wait_s):
            held = True
            yield
    except (leases.LeaseBusy, leases.LeaseUnavailable) as e:
        if held:
            raise
        retry = 1 if isinstance(e, leases.LeaseBusy) else 2
        raise OverloadedError(_BUSY, retry_after_s=retry) from e
    except leases.LeaseLost as e:
        if e.args != (name,):
            raise
        raise OverloadedError(_LAPSED, retry_after_s=2) from e


def _now() -> datetime:
    return utc_now()


def _second(at: datetime | None) -> datetime | None:
    """A projection time as `loom.memory.verified_at` stores it: naive UTC, whole seconds."""
    return None if at is None else to_naive_utc(at.replace(microsecond=0))


def _identity(row: MemoryRow) -> dict[str, Any]:
    return {
        "namespace": row.namespace,
        "agent": row.agent,
        "user_id": row.user_id,
        "session_id": row.session_id,
        "memory_key": row.memory_key,
    }


def _new_record(
    row: MemoryRow,
    records: Sequence[ReviewRecord],
    *,
    action: str,
    via_op: str,
    actor: str,
    sha: str,
    participant: bool = False,
    note: str = "",
    withdraws: str = "",
    sha_after: str = "",
    fields: tuple[str, ...] = (),
    reason: str = "",
) -> ReviewRecord:
    """A record of `action` on content `sha` (a correction's: leaving `sha_after`), timed
    after every record and after the head's attestation."""
    ats = [r.at for r in records]
    if row.verified_at is not None:
        # A steward's repeat dates `verified_at` to the next whole second: a record older
        # than it would make `adopted` read it as an older build's confirmation.
        ats.append(as_aware_utc(row.verified_at))
    newest = max(ats, default=None)
    return ReviewRecord(
        review_id=uuid.uuid4().hex,
        memory_id=str(row.memory_id),
        action=action,
        via=via_op,
        actor=actor if actor == ERASED else trust.fold_principal(actor),
        at=next_at(_now(), newest),
        participant=participant,
        sha256_before=sha,
        sha256_after=sha_after or sha,
        fields=fields,
        reason=reason,
        note=note,
        withdraws=withdraws,
    )


def _stored_row(row: MemoryRow, r: ReviewRecord) -> dict[str, Any]:
    """`r`'s row, made on `row`: the head the review acted on, or the version a correction
    wrote."""
    return store.record_row(
        row.org,
        _identity(row),
        r.memory_id,
        at=r.at,
        review_id=r.review_id,
        action=r.action,
        via=r.via,
        actor=r.actor,
        participant=r.participant,
        sha_before=r.sha256_before,
        sha_after=r.sha256_after,
        reviewed_version=int(row.version or 0),
        fields=r.fields,
        reason=r.reason,
        note=r.note,
        withdraws=r.withdraws,
    )


def _decision_records(read: store.RecordsRead, memory_id: str) -> list[ReviewRecord]:
    """The decision's records; a decision past the record limit refuses the review before
    anything is written."""
    try:
        return read.get(memory_id)
    except store.RecordsTooMany as e:
        raise ValidationError(ERROR_COPY[REVIEW_HISTORY_FULL], reason=REVIEW_HISTORY_FULL) from e


class _WriteFold(NamedTuple):
    """The records a write over a decision folds (`_write_fold`). `write`: those its writes
    fold (the upgrade record, the status and the edges, a withdraw's target and reopen, a
    new record's time). `head_set`: those its projection folds, the records every reader
    of its head reads (`_head_set_records`). `past_limit`: a decision stored in a derived
    shadow past the record limit among every record of its id, whose `write` is
    `head_set`: no write reopens it or moves an edge of it back to live, since a mark no
    reader of its head reads may hold it rejected."""

    write: list[ReviewRecord]
    head_set: list[ReviewRecord]
    past_limit: bool


def _write_fold(
    every: store.RecordsRead, memory_id: str, head_set: list[ReviewRecord] | None
) -> _WriteFold:
    """The records a write over the decision `memory_id` folds, from `every`, a read of
    every record of its id, and `head_set`, the records every reader of its head reads
    (None for a row of a namespace's own name, which folds every record): every record,
    or past the record limit among them, the head-set records, as with no record of a
    version a reader of the head does not read. RecordsTooMany past the limit among those
    it folds."""
    if head_set is None:
        records = every.get(memory_id)
        return _WriteFold(records, records, False)
    if every.unread(memory_id):
        return _WriteFold(head_set, head_set, True)
    return _WriteFold(every.get(memory_id), head_set, False)


class _Stored(NamedTuple):
    """The stored records of a decision as a review folds them (`_stored`): `write`,
    `head_set` and `past_limit` as `_WriteFold` has them, and `answered`, what the answer
    about the row folds, the records its caller reads (`_reread`'s `served`). A row of a
    namespace's own name holds every record in each."""

    write: list[ReviewRecord]
    head_set: list[ReviewRecord]
    answered: list[ReviewRecord]
    past_limit: bool


async def _stored(row: MemoryRow, every: store.RecordsRead | None = None) -> _Stored:
    """The records of the decision `row`, read where its last record was written, from
    `every` (a read of every record of its id, read here when None). For a decision stored
    in a derived shadow, the records every reader of `row` reads and those its caller
    reads are read beside it, whatever `every` holds, so the record reads a review sends
    depend on no record its caller does not read. Past the record limit among every
    record, its writes fold the records every reader of `row` reads (`_write_fold`): the
    limit refuses the review (422 `review_history_full`) past it among the records its
    caller reads, which hold those, and past it among every record only a withdraw that
    would reopen the decision (`_dispatch`); the review leg folds the same records
    (`_repair_pairs`)."""
    mid, pair = str(row.memory_id), [(row.namespace, str(row.memory_id))]
    apart = _apart(row)
    reads = [store.records_of(row.org, pair)] if every is None else []
    if apart:
        reads.append(store.records_of(row.org, pair, apart=apart, head_set=True))
        reads.append(store.records_of(row.org, pair, apart=apart))
    with own_write_reads():
        got = list(await asyncio.gather(*reads))
    every = every if every is not None else got.pop(0)
    if not apart:
        records = _decision_records(every, mid)
        return _Stored(records, records, records, False)
    answered = _decision_records(got[1], mid)
    fold = _write_fold(every, mid, _decision_records(got[0], mid))
    return _Stored(fold.write, fold.head_set, answered, fold.past_limit)


async def _head_set_records(row: MemoryRow, records: Sequence[ReviewRecord]) -> list[ReviewRecord]:
    """The records of the decision `row` its projection folds, the ones every reader of
    `row` reads: for a decision stored in a derived shadow, those made on `row`'s version
    or on a version of its row key under its label set that carries no removal entry
    `row` does not (`store.records_of`'s `head_set`), read where the last record was
    written; for a row of a namespace's own name, `records`, every record of its id. A
    record of a version under another label set (a person's kept version before a share
    or relabel of the same text), of one that carries another removal entry, of another
    row key of the id or with no version moves no `verified_by` that every reader of
    `row` is served."""
    apart = _apart(row)
    if not apart:
        return list(records)
    mid = str(row.memory_id)
    with own_write_reads():
        read = await store.records_of(row.org, [(row.namespace, mid)], apart=apart, head_set=True)
    return _decision_records(read, mid)


async def _spellings(org: str, subject: str) -> list[str] | None:
    """The spellings of `subject` (`aliases.spellings`), none for no subject; None when
    more pairs of handle and address name it than that read takes."""
    try:
        return await aliases.spellings(org, subject) if subject else []
    except aliases.TooManySpellings:
        return None


async def _erasure_reaching(
    org: str, namespace: str, actor: str, *, users_since: int, namespaces_since: int
) -> Literal["user", "namespace", "unreadable", "past_bound"] | None:
    """Which erasure an upgrade record by `actor` in `namespace` meets: a namespace erasure
    running since `namespaces_since`, else a user erasure of the actor in the ledger since
    `users_since`; "unreadable" when the ledger or the directory cannot be read.
    "past_bound" when more pairs of handle and address name the actor than the spellings
    read takes (`aliases.TooManySpellings`) and the ledger holds a user erasure of the
    org since `users_since`: no read says whether it names the actor. The ledger's rows
    are read whatever the spellings read answers, so an actor past that read meets no
    erasure in an org whose ledger holds no user erasure since `users_since`."""
    margin = ledger_reads.LEDGER_CLOCK_MARGIN_S
    subject = trust.subject_of(actor) if actor.startswith(HUMAN_PREFIX) else ""
    try:
        users, others, spellings = await asyncio.gather(
            ledger_reads.unfinished_reaching(org, namespace, None, users_since, margin),
            ledger_reads.unfinished_reaching(org, namespace, None, namespaces_since, margin),
            _spellings(org, subject),
        )
    except Exception as e:  # noqa: BLE001 — an unread ledger refuses the store
        log.warning("decision reviews: erasure ledger unread: %s", type(e).__name__)
        return "unreadable"
    if any(
        r["scope_type"] != "user_id"
        and may_cover(str(r["scope_type"]), str(r["scope_value"]), namespace)
        for r in others
    ):
        return "namespace"
    erased = {str(r["scope_value"]).casefold() for r in users if r["scope_type"] == "user_id"}
    if spellings is None:
        return "past_bound" if erased else None
    return "user" if erased & {s.casefold() for s in spellings} else None


async def _refusal(org: str, namespace: str, forbidden: str | None) -> Exception:
    """The refusal of a store on a request path: a retryable 503, or, for an actor past
    the spellings read (`past_bound`) and a caller with the admin role on the decision's
    namespace (`authz.row_reach` on `target_of(namespace)`: grants name no derived
    shadow), the 409 that names the bound and the accounts to release, which no retry
    clears."""
    if forbidden == "past_bound" and await row_reach(org, target_of(namespace), Role.ADMIN):
        return PreconditionFailedError(
            f"more than {aliases.WHOLE_TIE_ROWS:,} pairs of handle and address name the "
            "person whose confirmation this decision holds, more than the check for their "
            "erasure reads: nothing is stored; release the accounts that store the address "
            "without holding it (`loom claim-release`), then review again",
            reason="too_many_spellings",
        )
    return OverloadedError(
        "a namespace erasure is running, or the erasure ledger could not be read; retry",
        retry_after_s=2,
    )


async def persist_adopted(
    org: str,
    namespace: str,
    row: MemoryRow,
    record: ReviewRecord,
    *,
    on_unread: Literal["skip", "refuse"],
) -> ReviewRecord | None:
    """Store the upgrade record `adopted` built for an attestation no record explains,
    unless an erasure forbids it, and answer the record as stored: by `<erased>` when a
    user erasure of its actor is in the ledger (one completed by a build whose erasure did
    not rewrite `verified_by` left the name there until the re-verify repair rewrites
    it); nothing while a namespace erasure runs or the ledger cannot be read (`refuse`:
    503, `skip`: None), or for an actor that more pairs of handle and address name than
    the spellings read takes while the ledger holds a user erasure of the org (`refuse`:
    409 `too_many_spellings` to an admin of the namespace and 503 to any other caller,
    `_refusal`; `skip`: None). The first read takes every user erasure the ledger holds,
    so the record of such an actor is stored as it is only where none could name them. The
    ledger is read again after the insert, from the first read's start, so an erasure that
    began meanwhile deletes or scrubs what was stored: the ledger holds an erasure before
    its first step runs, and one that begins after the second read finds the record
    stored."""
    stored, forbidden = await _stored_or_forbidden(org, namespace, row, record)
    if stored is None and on_unread == "refuse":
        raise await _refusal(org, namespace, forbidden)
    return stored


async def _stored_or_forbidden(
    org: str, namespace: str, row: MemoryRow, record: ReviewRecord
) -> tuple[ReviewRecord | None, str | None]:
    """`persist_adopted`'s store: the record as stored, or None and what forbids storing it
    (`_erasure_reaching`'s "namespace", "unreadable" or "past_bound")."""
    started = int(time.time())
    hit = await _erasure_reaching(
        org, namespace, record.actor, users_since=0, namespaces_since=started
    )
    if hit in ("namespace", "unreadable", "past_bound"):
        return None, hit
    stored = replace(record, actor=ERASED) if hit == "user" else record
    await store.insert_records([_stored_row(row, stored)])
    again = await _erasure_reaching(
        org, namespace, record.actor, users_since=started, namespaces_since=started
    )
    if again is None or (again == "user" and stored.actor == ERASED):
        return stored, None
    with governance_journal.not_journalled("erasure.fence"):
        await store.delete_by_review_ids(org, namespace, record.memory_id, [record.review_id])
    if again != "user":
        return None, again
    stored = replace(record, actor=ERASED)
    await store.insert_records([_stored_row(row, stored)])
    return stored, None


def _unstored(
    records: Sequence[ReviewRecord], folded: Sequence[ReviewRecord]
) -> ReviewRecord | None:
    """The upgrade record `adopted` added to `records`, or None."""
    known = {r.review_id for r in records}
    return next((r for r in folded if r.review_id not in known), None)


async def _adopted_stored(row: MemoryRow, facts: RowFacts) -> tuple[list[ReviewRecord], _Answered]:
    """The row's records as its writes fold them (`_Stored.write`), adopted, with the
    upgrade record stored first (`_store_adopted`), and as its answer and projection fold
    them (`_answered`)."""
    stored = await _stored(row)
    write = await _store_adopted(row, facts, stored.write)
    return adopted(write, facts), _answered(row, facts, stored, write)


async def _store_adopted(
    row: MemoryRow, facts: RowFacts, records: list[ReviewRecord]
) -> list[ReviewRecord]:
    """`records`, the row's stored records, with the upgrade record of an attestation no
    record explains stored and added: a review never writes over a confirmation it does
    not hold as a record. An erasure that forbids storing it refuses the review (503),
    and so does a confirmer past the spellings read while the ledger holds a user erasure
    of the org (409 to an admin of the namespace, else 503; `persist_adopted`)."""
    extra = _unstored(records, adopted(records, facts))
    if extra is None:
        return records
    stored = await persist_adopted(row.org, row.namespace, row, extra, on_unread="refuse")
    return [*records, stored] if stored is not None else records


async def _insert_records(
    row: MemoryRow, projected: Sequence[ReviewRecord], new: Sequence[ReviewRecord], sha: str
) -> None:
    """Store `new`, the caller's records of the decision `row` beside `projected`, the
    records its projection folds (`_Answered.projected`). The review leg writes what they
    project, whoever made them, so ones that would end a person's own verification of a
    protected decision are refused (423) first."""
    head_actor = trust.fold_principal(row.actor)
    after = projection([*projected, *new], current_sha256=sha, head_actor=head_actor)
    if protection.person_verified(row) and not after.persons_own:
        await protection_gate.refuse_early([row], "unverify")
    await store.insert_records([_stored_row(row, r) for r in new])


async def on_verify(row: MemoryRow, *, actor: str, revoke: bool, sha: str) -> VerifyPlan:
    """memory.verify of a decision, under its review lease: the record the call makes, if any,
    and the projection memory.verify writes. An attestation by an actor whose confirmation
    already stands at this content, among the records a read of the decision folds for the
    caller that its projection folds too (`_Answered.head_set`), writes no record and still
    moves `verified_at` past every record the projection folds (what clears an out-of-date
    mark), but an agent's leaves a person's own confirmation as it is; a revoke writes
    `cleared` only when a confirmation or a process check stands at this content among the
    records that read folds for the caller, and otherwise answers that there was nothing to
    revoke unless the attestation columns are behind. The projection folds the records
    every reader of `row` reads (`_Answered.projected`). Under `via` the op's own records
    stand already and none is written; with `via`'s `repeat` False, no repeat is looked for.
    `row` is the head read under the lease."""
    mark = await hold_mark()
    facts = row_facts(row, current_sha256=sha)
    records, answered = await _adopted_stored(row, facts)
    via_repeat = _VIA_REPEAT.get()
    repeat: ReviewRecord | None = None
    # Under `via` with no repeat, the confirm the op just wrote is what a repeat would find.
    if not revoke and via_repeat is not False:
        repeat = repeat_of(answered.head_set, actor=actor, current_sha256=sha, mark=mark)
    new: ReviewRecord | None = None
    if via_repeat is None:
        if revoke and stands_at(answered.folded, sha):
            new = _new_record(row, records, action="cleared", via_op=_VERIFY, actor=actor, sha=sha)
        elif repeat is None and not revoke:
            action, fields = _confirming(actor, mark)
            new = _new_record(
                row, records, action=action, via_op=_VERIFY, actor=actor, sha=sha, fields=fields
            )
        if new is not None:
            await _insert_records(row, answered.projected, [new], sha)
    after = [*answered.projected, new] if new is not None else answered.projected
    proj = projection(after, current_sha256=sha, head_actor=facts.head_actor)
    # A process's check is never a person's own call, on a server without sign-in either.
    by_agent = bool(mark) or actor.startswith(PROCESS_PREFIX)
    kept = not revoke and by_agent and proj.persons_own
    if repeat is not None and not kept and proj.actor and repeat.action in kind_of(proj.actor):
        proj = proj._replace(at=next_second(_now(), max(r.at for r in after)))
    says_more = new is not None if revoke else not kept
    return VerifyPlan(proj, says_more or not attestation_agrees(facts, after, proj))


def _confirming(actor: str, mark: str) -> tuple[str, tuple[str, ...]]:
    """The action and `fields` of the record `actor`'s confirmation makes: a service
    account's check, or a person's confirm, marked when an agent makes it for them (`mark`,
    `provenance.hold_mark`)."""
    if actor.startswith(PROCESS_PREFIX):
        return "process_checked", ()
    return "confirm", (AS_AGENT,) if mark else ()


async def on_stewardship(row: MemoryRow, *, result: str, actor: str) -> bool:
    """stewardship.review of a decision, under its own review lease, released before the
    memory.verify that follows takes it: `confirmed` records a confirm (none for the steward's
    repeat, decided on the records a read of the decision folds for the caller that its
    projection folds too, `_Answered.head_set`); `correction_requested` clears a confirmation
    or process check standing among the records that read folds; `needs_evidence` clears one
    and records the request unless one stands among them. Where no verify follows (a result
    other than `confirmed` on `row`'s columns that attest nothing) it writes the projection
    itself. The records fold the head read under the lease; one gone or holding other content
    than `row`, the content the steward reviewed, refuses (409) before anything is written.
    True for the steward's repeat of a confirmation (`via`'s `repeat`)."""
    mark = await hold_mark()
    async with review_lease(row.org, str(row.memory_id)):
        sha = trust.row_content_sha256(row)
        head = await _head(row.org, row.namespace, str(row.memory_id))
        live = trust.row_content_sha256(head) if head is not None else ""
        if head is None or live != sha:
            raise PreconditionFailedError(
                _CHANGED,
                # A refusal leaves no audit row, so it carries no hash of a `high` row.
                current_sha256="" if head is None or head.sensitivity == "high" else live,
            )
        facts = row_facts(head, current_sha256=sha)
        records, answered = await _adopted_stored(head, facts)
        new: list[ReviewRecord] = []
        repeat = False

        def record(action: str, fields: tuple[str, ...] = ()) -> None:
            new.append(
                _new_record(
                    head,
                    [*records, *new],
                    action=action,
                    via_op=_STEWARD,
                    actor=actor,
                    sha=sha,
                    fields=fields,
                )
            )

        if result == "confirmed":
            repeat = (
                repeat_of(answered.head_set, actor=actor, current_sha256=sha, mark=mark) is not None
            )
            if not repeat:
                record("confirm", (AS_AGENT,) if mark else ())
        else:
            if stands_at(answered.folded, sha):
                record("cleared")
            if result == "needs_evidence":
                # A request stands only where a reader folds it: a repeat, decided so.
                folded = derive_confirmation(
                    [*answered.folded, *new], current_sha256=sha, head_actor=facts.head_actor
                )
                if not folded.needs_evidence:
                    record("needs_evidence")
        await _insert_records(head, answered.projected, new, sha)
        # `row`'s columns, as the caller's choice of whether a verify follows reads them.
        if result != "confirmed" and not trust.attests(row.verified_by, row.verified_sha256, sha):
            await _project_now(head, [*records, *new], actor=actor, cause=result)
        return repeat


async def _project_now(
    row: MemoryRow, records: Sequence[ReviewRecord], *, actor: str, cause: str
) -> None:
    """The projection a stewardship result no memory.verify follows, over `row`, the head
    read under the lease, from `records`, the records its writes fold with those it just
    stored: no other writer stores a record under the lease, and a head that moved since
    is read again (`sync_projection`). One still behind is left to the leg."""
    try:
        await sync_projection(row, records, cause=cause, caller=actor)
    except Exception as e:  # noqa: BLE001 — the record stands; the leg finishes the rest
        log.warning("stewardship.review: projection of %s behind: %s", row.memory_id, e)
        degradations.partial("stewardship.review", "followup_behind", e)


async def project_copied(org: str, namespace: str, memory_id: str, *, actor: str) -> None:
    """The attestation of the decision `memory_id`, whose review records were copied from
    another decision (a narrowing's copy of a version in the mirror), projected from those
    records as a review projects it: the copy's own write stored none."""
    head, records = await _reread(org, namespace, memory_id, for_write=True)
    if head is not None:
        await sync_projection(head, records, cause="copied", caller=actor)


async def reviewed_state(org: str, namespace: str, memory_id: str) -> tuple[int, int]:
    """The decision's head version (0 for none) and how many review records it holds, read
    where their last writes went: what a copy of the decision was made from, which its
    writer compares again under the review lease before it changes the original."""
    head, records = await _reread(org, namespace, memory_id, for_write=True)
    return (0 if head is None else int(head.version), len(records or ()))


async def _head(
    org: str, namespace: str, memory_id: str, *, for_write: bool = False
) -> MemoryRow | None:
    """The decision's shared head, read where its last write went: under the review lease,
    the version another review wrote while this one waited for it. A person's kept version,
    which keeps the id beside the shared one, is never it (`shared`). The head is read
    under the label scope of the namespace the decision is stored for (`target_of`), its
    derived shadow included where the scope reads it, and one the scope leaves out reads as
    None, unless `for_write`: a status, edge or projection write goes on from the head
    under the name it is stored under, whatever its caller may read
    (`heads_by_ids_for_write`)."""
    with own_write_reads():
        if for_write:
            heads = await heads_by_ids_for_write(
                org, namespace, [memory_id], strong=True, shared=True
            )
        else:
            heads = await heads_by_ids(
                org, target_of(namespace), [memory_id], strong=True, shared=True
            )
    return heads.get(memory_id)


async def _reread(
    org: str,
    namespace: str,
    memory_id: str,
    *,
    for_write: bool = False,
    served: MemoryRow | None = None,
) -> tuple[MemoryRow | None, list[ReviewRecord]]:
    """The decision's head (`_head`) and records, read where their last writes went. With
    `served`, the row an answer serves, a decision stored in a derived shadow reads only
    the records made on `served`'s version or on one of its versions the request's label
    scope admits (`store.records_of`'s `apart`): the answer folds no record of a version
    of the row's key its caller does not read."""
    with own_write_reads():
        head, read = await asyncio.gather(
            _head(org, namespace, memory_id, for_write=for_write),
            store.records_of(
                org, [(namespace, memory_id)], apart=_apart(served) if served is not None else []
            ),
        )
    return head, read.get(memory_id)


async def _write_reread(
    org: str, namespace: str, memory_id: str
) -> tuple[MemoryRow | None, _WriteFold]:
    """The decision's head and the records a write over it folds (`_write_fold`), read
    where their last writes went: for a decision stored in a derived shadow, the records
    every reader of the head reads are read after it, whatever every record holds.
    RecordsTooMany past the limit among those it folds."""
    with own_write_reads():
        head, every = await asyncio.gather(
            _head(org, namespace, memory_id, for_write=True),
            store.records_of(org, [(namespace, memory_id)]),
        )
    if head is None:
        return None, _WriteFold([], [], False)
    if not is_shadow(head.namespace):
        return head, _write_fold(every, memory_id, None)
    pair = [(namespace, memory_id)]
    with own_write_reads():
        read = await store.records_of(org, pair, apart=_apart(head), head_set=True)
    return head, _write_fold(every, memory_id, read.get(memory_id))


class _Answered(NamedTuple):
    """The decision's records as the answer about a row folds them (`_answered`): `folded`,
    adopted; `head_set`, those of them stored where the projection folds them; and
    `projected`, the records the projection folds, adopted. `head_set` leaves out an
    upgrade record `adopted` built for attestation columns no record the projection folds
    explains (only one it does not: an older build's, or one made on a version under
    another label set before a share or relabel carried its columns), which stands as no
    record of the row every reader of it reads, so it is no one's repeat or standing
    review and its actor's confirm records anew; and so does a record the caller reads on
    such a version (a person's kept version before they shared it)."""

    folded: list[ReviewRecord]
    head_set: list[ReviewRecord]
    projected: list[ReviewRecord]


def _answered(
    row: MemoryRow, facts: RowFacts, stored: _Stored, write: Sequence[ReviewRecord]
) -> _Answered:
    """The decision `row`'s records as the answer about `row` folds them and as its
    projection folds them (`stored`'s `answered` and `head_set`), with the upgrade record
    `write` holds beyond `stored.write`, one `_store_adopted` just stored on `row`'s
    version, among both, each adopted, and those the answer folds that the projection
    folds too (`_Answered.head_set`). A repeat, and the actions offered, are decided on
    these, so a record the answer or the projection does not fold leaves the caller's
    action to store one of its own, and whether a confirmation stands to clear is decided
    on what the answer folds; the upgrade record, the status and the edges, and a new
    record's time take `write`. A row of a namespace's own name folds `write` in each."""
    if not is_shadow(row.namespace):
        records = adopted(write, facts)
        return _Answered(records, records, records)
    upgrade = [] if (u := _unstored(stored.write, write)) is None else [u]
    folded = adopted([*stored.answered, *upgrade], facts)
    head_set = [*stored.head_set, *upgrade]
    ids = {r.review_id for r in head_set}
    return _Answered(folded, [r for r in folded if r.review_id in ids], adopted(head_set, facts))


async def sync_projection(
    row: MemoryRow,
    records: Sequence[ReviewRecord],
    *,
    cause: str,
    caller: str,
    head_set: Sequence[ReviewRecord] | None = None,
) -> int | None:
    """Rewrite the attestation columns to what the records every reader of `row` reads
    project (`_head_set_records`: of a decision stored in a derived shadow, those of
    `row`'s version and of its row key's versions under its label set that carry no
    removal entry `row` does not; `records`, every record of the id, otherwise), adopted,
    when they disagree; the version written, None when nothing was (the columns agree, or
    the head is gone). `records` are those the review's writes fold (`_Stored.write`): an
    upgrade record (an attestation a build without decision reviews wrote after every one
    of them) is stored before any rewrite, which would otherwise erase the only trace of
    that confirmation. `head_set`, the records every reader of `row` reads as read with
    it, spares the first attempt that read. A head that moved is read again with the
    records its writes fold and those every reader of it reads (`_write_reread`), at most
    PROJECTION_ATTEMPTS times; a memory deletion's fence raises at once."""
    from server.memory.app.verify import write_attestation

    for _ in range(PROJECTION_ATTEMPTS):
        facts = row_facts(row)
        if head_set is None:
            projected = await _head_set_records(row, records)
        else:
            projected, head_set = list(head_set), None
        folded = adopted(projected, facts)
        proj = projection(folded, current_sha256=facts.current_sha256, head_actor=facts.head_actor)
        if attestation_agrees(facts, folded, proj):
            return None
        if (extra := _unstored(records, adopted(records, facts))) is not None:
            stored = await persist_adopted(row.org, row.namespace, row, extra, on_unread="skip")
            if stored is None:
                raise ProjectionBehind("an attestation no record explains could not be stored")
            records = [*records, stored]
            folded = adopted([*projected, stored], facts)
            proj = projection(
                folded, current_sha256=facts.current_sha256, head_actor=facts.head_actor
            )
            if attestation_agrees(facts, folded, proj):
                return None
        try:
            version = await write_attestation(
                row,
                actor=proj.actor,
                verified_at=_second(proj.at),
                sha=facts.current_sha256,
                via=proj.via,
            )
        except (HeadMoved, AdmissionContendedError, OverloadedError):
            head, fold = await _write_reread(row.org, row.namespace, str(row.memory_id))
            if head is None:
                return None
            row, records, head_set = head, fold.write, fold.head_set
            continue
        await audit.emit(
            "decision.review.projection",
            org=row.org,
            namespace=row.namespace,
            actor=caller,
            subject={
                "memory_id": str(row.memory_id),
                "cause": cause,
                "projected_actor": proj.actor,
            },
        )
        return version
    raise ProjectionBehind(f"the attestation of {row.memory_id} moved {PROJECTION_ATTEMPTS} times")


# ---------------------------------------------------------------------------------------
# decision.review


class _ReviewReads(NamedTuple):
    """What a review decides on, read under the decision's review lease."""

    head: MemoryRow | None  # gone or past its expiry: None
    records: store.RecordsRead
    edges: list[LineageEdge]  # every edge of a mined decision's key, any state
    # The row's own edge that speaks for it, for a mined decision (`decision_trust.own_edge`),
    # and the one that stated the text it serves, whose check flags mark that text.
    edge: LineageEdge | None
    stating: LineageEdge | None
    cite: tuple[str, list[str]] | None  # its citation: (doc_namespace, candidate uris)
    # the facts of the document the speaking edge quotes, with its speaker's keys, else of
    # the cited one, for the participant match
    document: ItemFacts | None
    ids: CallerIds  # the caller's spellings and person keys
    may_write: bool | None  # the caller's write grant on the namespace; None: unread
    may_admin: bool | None  # the caller's admin grant on the namespace; None: unread


async def handle_decision_review(input: DecisionReviewInput) -> DecisionReviewOutput:
    """Confirm, correct or mark wrong a decision, withdraw your own confirmation or mark,
    or accept or decline its proposed revision. The records are the source of truth; the
    status, the edges and `verified_by` follow them, written through the memory write
    path. The action runs under the decision's review lease, so two reviews of one
    decision are ordered, and decides on the head read under it. Accept and decline wait
    for every live server to keep one record per mined decision (503
    `rollout_incomplete`). While a mined decision's remaining sources state its version
    again after a privacy removal stripped it, every action answers 409 with `reason:
    "rederiving"`: there is no text to review until that ends. A per-item decision is
    found only for a caller the list of its item admits, and reviewed as
    `decision_review_rights.rights` says: by a writer of its collection or a person who
    took part in the item it governs from, and by no one, every action refused
    `no_reviewer`, when no person the list admits is either. A correction's `dry_run` runs
    outside the lease, since it writes nothing: it checks the review, whether its text may
    be stored and what it changes (`_dry_correct`), and answers as the decision stands."""
    if not await review_fleet_ready():
        raise OverloadedError(_ROLLOUT, retry_after_s=30)
    row, collection = await _reviewed_row(input.org, input.memory_id)
    await gate_row("decision.review")
    if row.memory_type != "decision":
        message = ERROR_COPY[NOT_A_DECISION].format(memory_type=row.memory_type)
        raise ValidationError(message, reason=NOT_A_DECISION)
    actor = trust.fold_principal(deciding_actor())
    if not actor:
        reason = PERSON_REQUIRED
        raise AuthInsufficientError(
            refusal_text(input.action, reason, origin="recorded"), reason=reason
        )
    # Before the checks below: a version of a shadow row would sit apart from its record.
    if input.action in REWRITE_ACTIONS:
        labels.refuse_kind_row_in_shadow(_REVIEW, row.namespace, row.memory_type, row.tags)
    _check_version(input, row)
    if input.action in HASHED_ACTIONS:
        _check_hash(row, input.if_match_sha256)  # refused early; decided under the lease
        _check_lock(row, input.action)
    if input.fields is not None and input.action != "correct":
        raise ValidationError(ERROR_COPY[FIELDS], reason=FIELDS, field="fields")
    if input.reason and input.action != "reject":
        raise ValidationError(ERROR_COPY[REASON], reason=REASON, field="reason")
    if input.dry_run and input.action != "correct":
        raise ValidationError(ERROR_COPY[DRY_RUN], reason=DRY_RUN, field="dry_run")
    if bool(input.proposed_revision_id) != (input.action in PROPOSAL_ACTIONS):
        raise ValidationError(
            ERROR_COPY[REVISION_ID], reason=REVISION_ID, field="proposed_revision_id"
        )
    if input.action in PROPOSAL_ACTIONS and not await decision_gates.versions_ready():
        raise OverloadedError(
            machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
        )
    lease = nullcontext() if input.dry_run else review_lease(row.org, str(row.memory_id))
    # A new decision can change the owner without changing the statement. Keep the
    # record steady from the version check through a confirm or its repeated restamp.
    guard = (
        decision_record_lock(row.org, target_of(row.namespace), row.memory_key)
        if _versioned(input) and not input.dry_run
        else nullcontext()
    )
    async with lease, guard:
        out, rule = await _review(input, row, actor, collection)
    if collection:  # every answer, an accept's, a decline's and a dry run's included
        out.namespace, out.review_rule = collection, rule
    if out.changed and input.action in ("correct", "accept"):
        # A version written, sent once the lease is released: the set is sent under it.
        identity = (row.agent, row.user_id, row.session_id)
        await decision_lineage_links.after_rewrite(row.org, row.namespace, row.memory_key, identity)
    return out


def _not_found(memory_id: str) -> NotFoundError:
    """The refusal for a decision that is not there. It is the refusal for an id no
    namespace holds, so the call's ledger row names no namespace the lookup noted
    (`request_work.drop_row_namespace`)."""
    request_work.drop_row_namespace()
    return NotFoundError(_NOT_FOUND, memory_id=memory_id)


async def _reviewed_row(org: str, memory_id: str) -> tuple[MemoryRow, str]:
    """The row `memory_id` names, in the one namespace holding it that the caller
    reads, and for a per-item decision the collection it is read through ('' for any
    other row): the list of its item must admit the caller now, before any role is asked
    (`decision_mirror.collection_of_id`, `admitted_item`). A row the caller cannot read
    answers as a missing one, and a per-item decision's row is read as private work until
    its list admits the caller, so a refused one answers as an id nobody holds, its
    `Server-Timing` included. It answers nothing the row holds: the rules of the row's
    namespace judge the call before its type is named. The row is the shared version: a
    person's kept version, which keeps the id beside it, is never reviewed in its place
    (`live_head_by_id` with `shared`), so a review lands on the row the review queue
    serves and its records count for that row. A per-item decision's key and item are kept
    for the review's audit row (`_note_per_item_audit`) and, once admitted, ride the call's
    access rows under the collection (`decision_mirror.note_admitted_item`)."""
    ns = await namespace_for_id(org, memory_id, Role.VIEWER, strong=True)
    collection = ""
    if ns is None and (found := await decision_mirror.collection_of_id(org, memory_id)):
        collection, ns = found
    with private_answer(bool(collection)):
        row = await live_head_by_id(org, ns, memory_id, shared=True) if ns is not None else None
    item = ""
    if collection and row is not None:
        item = await decision_mirror.admitted_item(
            row.org, collection, row.namespace, row.memory_key
        )
    if row is None or (collection and not item):
        raise _not_found(memory_id)
    if collection:
        decision_mirror.note_admitted_item(
            org, collection, row.namespace, row.memory_key, item, row
        )
    refuse_wildcard_row(row.namespace)
    if collection:
        _note_per_item_audit(row, collection, item)
    return row, collection


def _note_per_item_audit(row: MemoryRow, collection: str, item: str) -> None:
    """Keep for the review's audit row, filed under `collection`, the key of the per-item
    decision `row` and the entry of `item`, the item it governs from, by the keyed hash of
    its address (`audit_label.per_item_field`): `audit_label.served` lists the row only to
    a reader the decision's own check admits through that item, and to nobody once the
    decision moves, is purged or governs from another item (`review_audit_subject`)."""
    digest = decision_mirror.item_hmac(row.namespace, item)
    request_work.note_audit(
        memory_key=row.memory_key,
        **audit_label.per_item_field(row, collection, row.namespace, digest),
    )


def _changed(row: MemoryRow | None) -> PreconditionFailedError:
    """The 409 of a review of other content than the decision holds. A refusal leaves no
    audit row, so it carries no hash of a `high` row."""
    sha = "" if row is None or row.sensitivity == "high" else served_content_sha256(row.value)
    return PreconditionFailedError(CHANGED, current_sha256=sha)


def _versioned(input: DecisionReviewInput) -> bool:
    return input.if_version is not None or input.if_record_version is not None


def _check_version(input: DecisionReviewInput, row: MemoryRow) -> None:
    """An owner, decision maker or due date can change without changing the statement."""
    if input.if_version is not None and row.version != int(input.if_version):
        raise _changed(row)


def _check_hash(row: MemoryRow, if_match: str) -> str:
    """The row's content hash, which `if_match` must name: 422 for a malformed hash, 409
    for one of another content."""
    if not _SHA256.fullmatch(if_match):
        raise ValidationError(ERROR_COPY[HASH], reason=HASH, field="if_match_sha256")
    sha = served_content_sha256(row.value)
    if sha != if_match:
        raise _changed(row)
    return sha


def _check_lock(row: MemoryRow, action: str) -> None:
    """A mark of an active decision is a Contract: a lock refusing a delete refuses it
    (423) before any record."""
    if action == "reject" and row.status != "rejected":
        assert_unlocked(row, "delete", op=_REVIEW)


def _note_unread_grant(action: str, why: str, reads: _ReviewReads) -> None:
    """Count the refusal `why` of `action` as the server's when a grant that could not be
    read decided it: the write grant decides a confirm's refusal and a writer_required,
    the admin grant an admin_required and the reopen of a mark another person made."""
    if why == ADMIN_REQUIRED or (why == MARKED_WRONG and action == "withdraw"):
        unread = reads.may_admin is None
    elif why == MARKED_WRONG:
        unread = False  # only a withdraw reopens a decision marked wrong
    else:
        unread = (action == "confirm" or why == WRITER_REQUIRED) and reads.may_write is None
    if unread:
        note_answered_unverified()


def _check_offered(
    action: str, head: MemoryRow, reads: _ReviewReads, offer: ReviewOffer, *, origin: str
) -> None:
    """Refuse a new record of `action` that `offer` refuses or does not hold, a refusal an
    unread grant decided counted as the server's."""
    if reason := offer.refusals.get(action):
        _note_unread_grant(action, reason, reads)
        raise AuthInsufficientError(
            refusal_text(action, reason, origin=origin, participant=offer.participant),
            reason=reason,
        )
    if action not in offer.actions:
        why = MARKED_WRONG if head.status == "rejected" else NOTHING_TO_WITHDRAW
        _note_unread_grant(action, why, reads)
        raise ValidationError(ERROR_COPY[why], reason=why)


async def _head_reads(
    memory_id: str, row: MemoryRow, collection: str
) -> tuple[_ReviewReads, MemoryRow]:
    """The reads a review of `row` decides on, made under the lease but for a correction's
    dry run, and the head they hold. The records, edges and source rights belong to the
    row selected before the lease, so a head that is gone or sits under another name of
    the namespace's key (it is another row) answers as a missing decision."""
    reads = await _review_reads(row, collection)
    head = reads.head
    if head is None or _row_key(head) != _row_key(row):
        raise _not_found(memory_id)
    return reads, head


async def _review(
    input: DecisionReviewInput, row: MemoryRow, actor: str, collection: str
) -> tuple[DecisionReviewOutput, decision_review_rights.ReviewRule]:
    """The review, under the lease except for a correction's dry run: decide on the head and
    records read now, the actions offered and a repeat on the records its answer folds
    (`_answered`; for a confirm, those its projection folds too), record the action (none for
    a repeat: a person's repeated confirm restamps the people fields its record names that
    are still unconfirmed, where a new confirm would be offered), converge the status, edges
    and attestation, and answer: a correction whose version's publication is pending answers
    that instead. A per-item decision of `collection` is reviewed as its rights say
    (`_per_item_rights`); the answer comes with the rule that let the caller review it ('' for
    a decision of the namespace). A correction's dry run stores nothing, an upgrade record
    included, and answers once its checks pass (`_dry_correct`)."""
    reads, head = await _head_reads(input.memory_id, row, collection)
    action = input.action
    sha, active = await _checked_inputs(input, head)
    facts = row_facts(head, current_sha256=sha)
    records_read = await _stored(head, reads.records)
    stored = records_read.write
    stored = stored if input.dry_run else await _store_adopted(head, facts, stored)
    records = adopted(stored, facts)
    answered = _answered(head, facts, records_read, stored)
    origin = await _origin(head, reads)
    named = input.proposed_revision_id
    revision = await _revision_of(head, named, active) if named else None
    may_write, rule, facts = await _rights(head, reads, facts, collection)

    def offer_over(held: Sequence[ReviewRecord]) -> ReviewOffer:
        # A named revision in any state: accept and decline need a writer in each.
        return review_offer(
            caller=actor,
            ids=reads.ids,
            can_write=bool(may_write),
            is_admin=bool(reads.may_admin),
            origin=origin,
            facts=reads.document,
            row=facts,
            records=held,
            revision=revision.out if revision is not None else None,
        )

    # A confirmation only the row's columns stand for (`_Answered.head_set` leaves it out)
    # does not close its actor's confirm; their withdraw takes back the record behind it.
    basis = answered.head_set if action == "confirm" else answered.folded
    offer = offer_over(basis)
    if offer.refusals.get(action) == PERSON_REQUIRED:
        raise AuthInsufficientError(
            refusal_text(action, PERSON_REQUIRED, origin=origin), reason=PERSON_REQUIRED
        )
    mark = await hold_mark()
    if named:
        if revision is None:
            raise _no_revision()
        decided = await _review_revision(
            input,
            head,
            reads,
            stored,
            records,
            revision,
            actor,
            sha,
            offer,
            origin=origin,
            mark=mark,
            past_limit=records_read.past_limit,
        )
        return decided, rule
    record = _repeated(action, basis, actor, facts, offer.actions, mark=mark)
    changed = record is None
    before = derive_confirmation(answered.folded, current_sha256=sha, head_actor=facts.head_actor)
    after: MemoryRow | None = head
    pending: PublicationPending | None = None
    if record is not None:
        if action == "reject":
            after = await _reject_again(head, record, sha, may_write=may_write, origin=origin)
        elif action == "confirm" and actor.startswith(HUMAN_PREFIX):
            # A restamp is a confirm's own effect: only where a new confirm would be offered,
            # judged over the records without the caller's.
            fresh = offer_over([r for r in answered.folded if r.actor != actor])
            changed = "confirm" in fresh.actions and await _confirm_again(head, record)
    else:
        # After the repeats: a retry is not refused by what changed since.
        _check_offered(action, head, reads, offer, origin=origin)
        if input.dry_run:
            dry = await _dry_correct(input, head, before, actor, sha, offer.participant, active)
            return dry, rule
        record, after, pending = await _dispatch(
            input,
            head,
            records,
            actor,
            sha,
            offer.participant,
            active=active,
            mark=mark,
            folded=answered.folded,
            projected=answered.projected,
            admin=bool(reads.may_admin),
            past_limit=records_read.past_limit,
        )
        stored = [*stored, record]
    if after is not None:
        await _converge(
            after,
            stored,
            reads.edges,
            caller=actor,
            cause=action,
            past_limit=records_read.past_limit,
        )
    if pending is not None:
        raise pending  # committed and converged; ClickHouse does not hold the version yet
    out = await _answer(
        after or head,
        stored,
        record,
        changed=changed,
        sha=sha,
        action=action,
        reopening=head.status == "rejected" or (not changed and await _reopened_by(head, record)),
    )
    if before.state not in _CHECKED and out.confirmation.state in _CHECKED:
        out.check_flags_reviewed = _flag_count(reads)
    return out, rule


async def _reopened_by(head: MemoryRow, record: ReviewRecord | None) -> bool:
    """Whether the withdraw `record`, which a repeat answers, was made on a rejected decision
    (the version it names, read in the history as the caller's label scope reads it), so
    that it reopened it or its reopen is the leg's to finish: the repeat answers as the
    withdraw did. A record a build before migration 535 stored names version 0, and that
    build offered the withdraw of a mark on a rejected decision alone. A version the
    history does not hold for the caller answers no reopen."""
    if record is None or record.action != "withdraw":
        return False
    if not record.reviewed_version:
        return True
    return await status_at_version(head, record.reviewed_version) == "rejected"


def _flag_count(reads: _ReviewReads) -> int:
    """How many check flags the decision's stating edge serves; 0 without an edge."""
    return len(served_flags(reads.edge, reads.stating)) if reads.edge is not None else 0


async def _rights(
    head: MemoryRow, reads: _ReviewReads, facts: RowFacts, collection: str
) -> tuple[bool | None, decision_review_rights.ReviewRule, RowFacts]:
    """The caller's write grant on the decision (None: unread), the rule that lets them
    review it, and its row facts: the namespace's grant for a decision of the namespace,
    and for a per-item decision of `collection` what its rights say (`_per_item_rights`),
    with its no-reviewer state."""
    if not collection:
        return reads.may_write, "", facts
    rights = await _per_item_rights(head, reads)
    return rights.review, rights.rule, replace(facts, no_reviewer=rights.no_reviewer)


async def _per_item_rights(head: MemoryRow, reads: _ReviewReads) -> decision_review_rights.Rights:
    """The caller's rights on the per-item decision `head`, whose item's list admitted
    them: a writer of its collection (`reads.may_write`, read there) or a person who took
    part in the item its active record governs from reviews it; for anyone else the
    decision has no reviewer when no person the list admits is either
    (`decision_review_rights.reviewers`)."""
    if reads.may_write:
        return decision_review_rights.rights(writer=True, participant=False, unreviewed=False)
    reviewing, nobody = await decision_review_rights.reviewers(
        head.org,
        head.namespace,
        {"": await _governing_item(head)},
        writes=False,
        spellings=reads.ids.spellings,
        keys=reads.ids.keys,
    )
    return decision_review_rights.rights(
        writer=False, participant=bool(reviewing), unreviewed=bool(nobody)
    )


async def _governing_item(head: MemoryRow) -> str:
    """The address in its mirror of the item the per-item decision `head` is read through:
    the one its active record governs from (`decision_mirror.governing_item`); '' with
    none."""
    active = await _active_record(head)
    return decision_mirror.governing_item(active.record) if active is not None else ""


async def _checked_inputs(
    input: DecisionReviewInput, head: MemoryRow
) -> tuple[str, ActiveRecord | None]:
    """Check the head and the version of the record the reviewer can read.
    A correction or proposal uses that same record for its write."""
    _check_version(input, head)
    active = None
    if (
        input.if_record_version is not None
        or input.action == "correct"
        or input.proposed_revision_id
    ):
        active = await _active_record(head)
    if input.if_record_version is not None:
        # A record write or the retirement of a revision can change the owner
        # without changing the memory row. Check before recording any review.
        stamp = review_record_stamp(active)
        if stamp != input.if_record_version:
            raise _changed(head)
    if input.action in HASHED_ACTIONS:
        sha = _check_hash(head, input.if_match_sha256)
        _check_lock(head, input.action)
    else:
        sha = served_content_sha256(head.value)
    await _unless_rederiving(input.org, head)
    return sha, active


async def _unless_rederiving(org: str, head: MemoryRow) -> None:
    """409 while a mined decision's remaining sources state a version of it again (read
    under its namespace's key, `_key_of`): there is no text to review until that ends.
    Raised before any write, the record of an attestation no record explains included."""
    if is_mined(head) and await decision_rederivations.pending_of(org, [_key_of(head)]):
        raise PreconditionFailedError(ERROR_COPY[REDERIVING], reason=REDERIVING)


async def _review_reads(row: MemoryRow, collection: str = "") -> _ReviewReads:
    """The head, the records, the edges of a mined decision's key, the cited document's
    facts, the caller's spellings and person keys and whether they may write and administer
    the decision's namespace, side by side, each read where the decision's last write went;
    then, when its edges name versions, its active record and proposals, which tell the
    edge that speaks for it (`decision_trust.edge_versions`); then, when that edge quotes
    another document, that one's facts: the caller's part is judged on the document the
    decision's origin comes from. A document in a namespace the caller cannot read is read
    for its participants' emails and keys only. A grant that could not be read is no grant,
    and marks only a refusal it decided as the server's (`_note_unread_grant`). A per-item
    decision's grants are read on its `collection`: its mirror opens to no token. Any
    other decision's are read on the namespace it is stored for (`target_of`), its edges
    under that namespace's key (`_key_of`), and its records where they were stored."""
    org, ns, mid = row.org, row.namespace, str(row.memory_id)
    granted = collection or target_of(ns)
    key = _key_of(row)
    mined = is_mined(row)
    cite = parse_citation(row.source_resource_id or "") if mined else None
    with own_write_reads():
        head, read, edges, docs, ids, (may_write, may_admin) = await asyncio.gather(
            live_head_by_id(org, ns, mid, shared=True),
            store.records_of(org, [(ns, mid)]),
            decision_sources.edges_of_decisions(org, [key]) if mined else skipped({}),
            discussion_reads.item_facts(org, cite[0], cite[1]) if cite else skipped({}),
            caller_ids(org, deciding_actor()),
            asyncio.gather(
                row_reach(org, granted, Role.WRITER), row_reach(org, granted, Role.ADMIN)
            ),
        )
        key_edges = edges.get(key, [])
        versions = await edge_versions(org, {key: key_edges}, {})
        edge = versions.edge(mid, key, key_edges)
        stating = versions.edge(mid, key, key_edges, stated=True)
        by_address = {(cite[0], uri): f for uri, f in docs.items()} if cite else {}
        if edge is not None and edge.address not in by_address:
            quoted_ns, uri = edge.address
            found = await discussion_reads.item_facts(org, quoted_ns, [uri])
            by_address |= {(quoted_ns, u): f for u, f in found.items()}
    document = cited_facts(edge, cite, by_address)
    return _ReviewReads(
        head, read, key_edges, edge, stating, cite, document, ids, may_write, may_admin
    )


def _key_of(row: MemoryRow) -> MemoryKey:
    """The decision `row`'s key under the namespace it is stored for, whichever name holds
    the row: its edges, rederivations and proposals are stored under that namespace's key,
    and a labelled write that moves the row into the derived shadow moves none of them."""
    return (target_of(row.namespace), row.agent, row.user_id, row.session_id, row.memory_key)


def _row_key(row: MemoryRow) -> MemoryKey:
    """The decision `row`'s key under the name that holds it, where its versions are
    stored (`_apart`)."""
    return (row.namespace, row.agent, row.user_id, row.session_id, row.memory_key)


def _apart(row: MemoryRow) -> list[store.Apart]:
    """The decision `row`, a row a read is served or a write goes over, with its label set
    and removal entries, as `store.records_of` reads the records of a decision stored in a
    derived shadow (`apart`); none for a row of a namespace's own name."""
    if not is_shadow(row.namespace):
        return []
    version, label_set = int(row.version or 0), int(row.label_set_id or 0)
    removed = tuple(sorted(row.reach_removed or ()))
    return [store.Apart(*_row_key(row), str(row.memory_id), version, label_set, removed)]


async def _origin(head: MemoryRow, reads: _ReviewReads) -> str:
    """Where the decision came from: its edge's origin, else for a mined decision the one
    its cited document's head gives, else `recorded`."""
    if reads.edge is not None:
        return reads.edge.origin
    if not is_mined(head):
        return "recorded"
    mid = str(head.memory_id)
    return (await fallback_origins(head.org, {mid: reads.cite})).get(mid, "document")


async def _refuse_drawn_text(input: DecisionReviewInput, head: MemoryRow) -> None:
    """Refuse a review that writes the caller's own text when per-item reads attribute it
    (`labels.refuse_drawn_from_items`): a correction's fields, served to every reader of
    the decision's namespace, and a record's note or reason, served to its writers. A
    per-item decision lives in its collection's mirror, read through the item its active
    record governs from (`_governing_item`, read only once the reads hold an item), so
    text drawn from that item alone is stored there for its readers, and reads of any
    other item refuse it (`labels.refuse_drawn_from_other_items`). Run by the writes a new
    record makes (`_dispatch`, `_accept`) and by a correction's dry run, which counts no
    refusal, once the review's existence and permission checks passed and before its first
    write; a decline and a repeat write no text."""
    if not (input.action == "correct" or input.note or input.reason):
        return
    ctx = labels.WriteContext.current(head.org, head.namespace, _REVIEW, dry_run=input.dry_run)
    if not is_mirror_name(head.namespace):
        await labels.refuse_drawn_from_items(ctx)
        return

    async def read_through() -> ItemRef | None:
        item = await _governing_item(head)
        return ItemRef(head.namespace, item) if item else None

    await labels.refuse_drawn_from_other_items(ctx, read_through)


def _repeated(
    action: str,
    records: Sequence[ReviewRecord],
    actor: str,
    facts: RowFacts,
    offered: Collection[str],
    *,
    mark: str,
) -> ReviewRecord | None:
    """The caller's record a repeat of `action` finds standing, which it writes no record
    over: their confirmation (a process's check) at this content for a confirm; their
    standing mark of this content for a reject; for a withdraw with nothing of theirs left
    to undo (no confirmation of theirs, nor a mark of theirs standing on an active
    decision, as `_own_to_withdraw` takes them), their newest record when it is a withdraw.
    On a rejected decision that withdraw must have reopened it, and for a caller `offered`
    a withdraw (a namespace admin) `converge` must still finish that reopen: a rejection
    since is a new one, which their withdraw reopens with a record of its own. Another
    caller's repeat answers as it is: another path's reject after their withdraw wins."""
    sha = facts.current_sha256
    if action == "confirm":
        return repeat_of(records, actor=actor, current_sha256=sha, mark=mark)
    if action == "reject":
        mine = own_reject(records, actor)
        return mine if mine is not None and mine.sha256_before == sha else None
    if action != "withdraw":
        return None  # a correction's retry meets the content it wrote (409)
    rejected = facts.status == "rejected"
    if rejected and standing_reject(records) is not None:
        return None  # a mark to withdraw
    if not rejected and (own_standing(records, actor) or own_reject(records, actor)) is not None:
        return None  # a confirmation, or a mark standing on an active decision, to withdraw
    last = next((r for r in reversed(records) if r.actor == actor), None)
    if last is None or last.action != "withdraw":
        return None
    if rejected and not reopens(last, records):
        return None
    if rejected and "withdraw" in offered and expected_status(records, facts) != "active":
        return None  # rejected again since their reopen
    return last


async def _dispatch(
    input: DecisionReviewInput,
    head: MemoryRow,
    records: Sequence[ReviewRecord],
    actor: str,
    sha: str,
    participant: bool,
    *,
    active: ActiveRecord | None,
    mark: str,
    folded: Sequence[ReviewRecord],
    projected: Sequence[ReviewRecord],
    admin: bool,
    past_limit: bool,
) -> tuple[ReviewRecord, MemoryRow | None, PublicationPending | None]:
    """Record the caller's action and make its own write: a correction's version, a mark's
    status, a reopen's status. The record written, the head to converge (None for one gone
    since) and a correction's pending publication, raised once the head converged. `mark`:
    an agent acts for the person (`provenance.hold_mark`); `folded`, the records the answer
    folds (`_answered`), which a withdraw's offer was made on; `projected`, those the
    projection folds, which the protection check reads; `admin`, the caller's admin grant
    on the namespace, which a withdraw of another person's mark needs; `past_limit`, the
    decision is past the record limit among every record (`_WriteFold`), where a withdraw
    that would reopen it is refused (422 `review_history_full`) before its record: a mark
    no reader of it reads may hold it rejected, which only every record shows."""
    await _refuse_drawn_text(input, head)
    if input.action == "correct":
        return await _correct(
            input, head, records, actor, sha, participant, active=active, mark=mark
        )
    if input.action == "reject":
        # Before the record, which the leg would apply.
        await protection_gate.refuse_early([head], "reject")
        record = _new_record(
            head,
            records,
            action="reject",
            via_op=_REVIEW,
            actor=actor,
            sha=sha,
            participant=participant,
            reason=input.reason,
            note=input.note,
        )
        await store.insert_records([_stored_row(head, record)])
        after = await _write_reject(head, [*records, record], record, sha, undo=True)
        return record, after, None
    active = None
    leads: tuple[str, ...] = ()
    if input.action == "confirm" and actor.startswith(HUMAN_PREFIX):
        active, leads = await _people_leads(head)
    record = _review_record(
        input,
        head,
        records,
        actor,
        sha,
        participant=participant,
        mark=mark,
        confirmed=leads,
        folded=folded,
        admin=admin,
    )
    reopens = record.action == "withdraw" and head.status == "rejected"
    reopens = reopens and _reopens_now(records, record)
    if reopens and past_limit:
        raise ValidationError(ERROR_COPY[REVIEW_HISTORY_FULL], reason=REVIEW_HISTORY_FULL)
    await _insert_records(head, projected, [record], sha)
    # After the record that names them: a restamp left undone is its repeat's to finish.
    await _restamp_people(head, active, leads)
    if reopens:
        # Written here, not left to `converge`: a mark's own status write may share the
        # withdraw's second, which `expected_status` cannot order by time alone.
        return record, await _reopen(head), None
    return record, head, None


def _reopens_now(records: Sequence[ReviewRecord], record: ReviewRecord) -> bool:
    """Whether the withdraw `record` of a rejected decision reopens it: it takes back the
    mark standing among every record of the decision (`records`), or none stands there (a
    namespace admin's reopen of a rejection no record explains, or a mark only a withdraw
    no reader folds took back). A withdraw of a mark standing only in the records its
    answer folds (the caller's own, or an admin's target), or an admin's withdraw that
    finds no mark there, leaves a mark the caller cannot read standing, and the decision
    rejected. Past the record limit, where `records` are those every reader of the head
    reads, a withdraw this answers True for is refused instead (`_dispatch`)."""
    standing = standing_reject(records)
    return standing is None or standing.review_id == record.withdraws


def _review_record(
    input: DecisionReviewInput,
    head: MemoryRow,
    records: Sequence[ReviewRecord],
    actor: str,
    sha: str,
    *,
    participant: bool,
    mark: str,
    confirmed: tuple[str, ...] = (),
    folded: Sequence[ReviewRecord],
    admin: bool,
) -> ReviewRecord:
    """The record of a confirm (a process's check), naming the people fields it confirms
    (`confirmed`), which are turned `reviewed` after it, or of a withdraw: of the caller's
    standing confirmation or else their own standing mark (`_own_to_withdraw`), or on a
    rejected decision of their own standing mark or, as a namespace admin (`admin`), of
    the standing mark, another person's or one no record explains. A withdraw of the
    caller's own record finds it in every record of the decision, or else in those its
    answer folds (`folded`), which its offer was made on: a withdraw that folds for no
    reader of the version served (an older build's, or one made on a version the caller
    no longer reads) may have taken it back in the first and leaves it standing in the
    second. An admin's withdraw finds the standing mark in `folded` alone, so a mark the
    admin cannot read is never its target and decides nothing it stores; that mark stays,
    and keeps the decision rejected (`_reopens_now`)."""
    withdraws = ""
    fields: tuple[str, ...] = ()
    if input.action == "confirm":
        action, marked = _confirming(actor, mark)
        fields = (*confirmed, *marked)
    elif head.status == "rejected" and admin:
        action, target = "withdraw", standing_reject(folded)
        withdraws = target.review_id if target is not None else ""
        if target is None or target.actor != actor:
            fields = (AS_ADMIN,)
    elif head.status == "rejected":
        action, target = "withdraw", own_reject(records, actor) or own_reject(folded, actor)
        withdraws = target.review_id if target is not None else ""
    else:
        action, mine = "withdraw", _own_to_withdraw(records, folded, actor)
        withdraws = mine.review_id if mine is not None else ""
    return _new_record(
        head,
        records,
        action=action,
        via_op=_REVIEW,
        actor=actor,
        sha=sha,
        participant=participant,
        note=input.note,
        withdraws=withdraws,
        fields=fields,
    )


def _own_to_withdraw(
    records: Sequence[ReviewRecord], folded: Sequence[ReviewRecord], actor: str
) -> ReviewRecord | None:
    """What `actor`'s withdraw of an active decision takes back: their standing confirmation,
    or else their standing mark, which `review_state.allowed_actions` offers to withdraw too,
    each in `records`, every record of the decision, or else in `folded`, those its answer
    folds."""
    return (
        own_standing(records, actor)
        or own_standing(folded, actor)
        or own_reject(records, actor)
        or own_reject(folded, actor)
    )


def corrected_fields(
    fields: CorrectFields | None, current: Mapping[str, Any], *, writer_agent: str
) -> dict[str, Any]:
    """The fields a correction changes in the decision's record `current`: the outcome,
    reasoning and alternatives given that differ once stripped (a blank one changes
    nothing), and the owner, due date and decision maker given that differ from the people
    `current` holds for its writer `writer_agent` ('' clears one: None). A category or
    scenario that differs is refused (`key_change`): the key stays, and a new key is a new
    decision. Nothing changed is refused (`no_change`)."""
    given = fields or CorrectFields()
    for name in ("category", "scenario"):
        value = getattr(given, name)
        if value is not None and value.strip() != str(current.get(name) or "").strip():
            raise ValidationError(ERROR_COPY[KEY_CHANGE], reason=KEY_CHANGE)
    changed: dict[str, Any] = {}
    for name in ("outcome", "reasoning"):
        value = (getattr(given, name) or "").strip()
        if value and value != str(current.get(name) or "").strip():
            changed[name] = value
    if given.alternatives is not None:
        alternatives = svc.clean_alternatives(given.alternatives)
        if alternatives != svc.clean_alternatives(decision_statement.alternatives(current)):
            changed["alternatives"] = alternatives
    people = read_people(current, writer_agent=writer_agent)
    for name in _PERSONS:
        value = getattr(given, name)
        if value is None:
            continue
        held = getattr(people, name)
        name_given = value.strip()[:NAME_CHARS]
        if name_given != (held.name if held is not None else ""):
            changed[name] = name_given or None
    if given.due is not None:
        due = given.due or None
        if due != people.due:
            changed["due"] = due
    if not changed:
        raise ValidationError(ERROR_COPY[NO_CHANGE], reason=NO_CHANGE)
    return changed


def given_fields(fields: CorrectFields | None) -> frozenset[str]:
    """The fields a correction gives a value for, whether or not it changes the record: an
    outcome or reasoning that is not blank (a blank one changes nothing), and the
    alternatives, owner, due date and decision maker given. They are the reviewer's, for
    the decision write to judge; every other value of the version is the record's."""
    given = fields or CorrectFields()
    blank = {n for n in ("outcome", "reasoning") if not (getattr(given, n) or "").strip()}
    return frozenset(
        n for n in CORRECTABLE_FIELDS if n not in blank and getattr(given, n) is not None
    )


def reviewed_people(
    people: People, changed: Mapping[str, Any], refs: Mapping[str, PersonRef]
) -> People:
    """`people` as a person's review leaves them: each people field of `changed` set (None
    clears one) as `reviewed`, and each other one no person confirmed
    (`decision_people.unconfirmed`: `field` or `asserted`) turned `reviewed`; a `stated`
    or `self` one keeps its basis. A person set is the one `refs` keys the value sent as
    (`decision_people_resolve.identify_sent`), else a name alone, linked to no person."""
    restamped = {*changed, *unconfirmed(people)}

    def person(name: str, held: PersonRef | None) -> PersonRef | None:
        if name not in changed:
            return held
        value = changed[name]
        return (refs.get(value) or PersonRef(value)) if value else None

    maker = person("decision_maker", people.decision_maker)
    owner = person("owner", people.owner)
    due = changed["due"] if "due" in changed else people.due

    def basis(name: str, value: object, held: Basis | None) -> Basis | None:
        if value is None:
            return None
        return "reviewed" if name in restamped else held

    return People(
        decision_maker=maker,
        decision_maker_basis=basis("decision_maker", maker, people.decision_maker_basis),
        owner=owner,
        owner_basis=basis("owner", owner, people.owner_basis),
        due=due,
        due_basis=basis("due", due, people.due_basis),
        due_text=people.due_text if due is not None and "due" not in changed else "",
    )


async def _correct(
    input: DecisionReviewInput,
    head: MemoryRow,
    records: Sequence[ReviewRecord],
    actor: str,
    sha: str,
    participant: bool,
    *,
    active: ActiveRecord | None,
    mark: str,
) -> tuple[ReviewRecord, MemoryRow, PublicationPending | None]:
    """A reviewer's correction: the decision's record and row written again with the
    fields changed, under the same key, by the reviewer (which freezes the row against the
    extractor), only over the content they read; then their `correct` record, which
    confirms the new content. An owner or decision maker set is stored with the person
    keys of the person it names verifiably (`decision_people_resolve.identify_sent`), and
    the row's people tags follow them. The version comes first: its hash is what the record
    confirms. Under Postgres a 'high' row's version may be committed and its publication
    pending (`WrittenDecision.pending`): the record is written all the same, and the pending
    returned for the caller to raise once the head converged."""
    writer, current, changed, people_ready = await _correction(input, head, active)
    payload = current | {k: v for k, v in changed.items() if k in TEXT_FIELDS}
    if people_ready:
        sent = [changed.get(name) or "" for name in _PERSONS]
        refs = await decision_people_resolve.identify_sent(head.org, sent)
        held = read_people(current, writer_agent=writer.agent)
        payload |= to_record(reviewed_people(held, changed, refs))
    payload["alternatives"] = svc.clean_alternatives(decision_statement.alternatives(payload))
    payload["made_at"] = writer.created_at.isoformat()
    # A field the reviewer gave is theirs, changed or not; the others are restated.
    payload = svc.restated(payload, sent=given_fields(input.fields))
    fields = tuple(f for f in CORRECTABLE_FIELDS if f in changed)
    return await _write_reviewed(
        input,
        head,
        writer,
        payload,
        records,
        actor,
        sha,
        fields=fields,
        participant=participant,
        mark=mark,
    )


class _Correction(NamedTuple):
    writer: WriterRecord  # the live record of the decision's own writer
    current: dict[str, Any]  # that record's fields
    changed: dict[str, Any]  # the fields the correction changes in it
    people_ready: bool  # every live server keeps the people fields


async def _correction(
    input: DecisionReviewInput, head: MemoryRow, active: ActiveRecord | None
) -> _Correction:
    """What a correction of `head` changes, decided before anything is written: its
    writer's live record (`_live_writer`) and the fields it changes there
    (`corrected_fields`), refused 503 `rollout_incomplete` for a people field until every
    live server keeps them."""
    if active is None:
        raise await _correction_refused(head, no_record=True)
    writer = await _live_writer(head, active)
    current = active.record
    changed = corrected_fields(input.fields, current, writer_agent=writer.agent)
    people_ready = await decision_gates.people_ready()
    if not people_ready and set(changed) & set(PEOPLE_FIELDS):
        raise OverloadedError(
            machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
        )
    return _Correction(writer, current, changed, people_ready)


async def _dry_correct(
    input: DecisionReviewInput,
    head: MemoryRow,
    confirmation: Confirmation,
    actor: str,
    sha: str,
    participant: bool,
    active: ActiveRecord | None,
) -> DecisionReviewOutput:
    """A correction's dry run, past the checks the review made: whether its text may be
    stored (`_refuse_drawn_text`, refusing as the correction would) and what it changes
    (`_correction`: no_change, key_change, the people-field rollout gate), then the
    decision as it stands, from the head read and the `confirmation` its records derive.
    The checks of the version itself (the blacklist, sensitivity and attribute screening,
    a per-item owner) run on the save alone. Nothing is stored, and no row is noted as
    served: the answer holds no text."""
    await _refuse_drawn_text(input, head)
    await _correction(input, head, active)
    out = _answer_as_it_stands(
        head, sha, confirmation, changed=False, actor=actor, sha_before=sha, participant=participant
    )
    out.dry_run = True
    return out


async def _live_writer(head: MemoryRow, active: ActiveRecord) -> WriterRecord:
    """Only rewrite the record the reviewer could read. The live writer query
    also sees records that a label hides from this reviewer. It is read under the name
    `head` is stored under: a version is rewritten there with no label
    (`rewrite_decision`), and a decision's records are kept only beside a row of the
    namespace itself; a decision stored in the derived shadow is refused before this read
    (`handle_decision_review`)."""
    writer = await live_writer_record(head.org, head.namespace, head.memory_key)
    if (
        writer is None
        or (writer.agent, writer.user_id, writer.session_id)
        != (head.agent, head.user_id, head.session_id)
        or (writer.record_id, writer.version) != (active.record_id, active.version)
    ):
        raise await _correction_refused(head, no_record=True)
    return writer


async def _write_reviewed(
    input: DecisionReviewInput,
    head: MemoryRow,
    writer: WriterRecord,
    payload: dict[str, Any],
    records: Sequence[ReviewRecord],
    actor: str,
    sha: str,
    *,
    fields: tuple[str, ...],
    participant: bool,
    mark: str,
    valid_at: datetime | None = None,
    own_class: DeclaredSourceClass | None = None,
) -> tuple[ReviewRecord, MemoryRow, PublicationPending | None]:
    """Write `payload` as the decision's next version by the reviewer, under its writer
    `writer`'s identity, only over the content they read (`sha`) and the version they
    named, when given. The version takes effect at
    `valid_at` (None: when the decision did), stored with the class of the source's
    statement it writes (`own_class`, None for a correction, which writes none) beside
    the decision's (`rewrite_decision`); then their `correct` record naming `fields`,
    marked when an agent acts for the reviewer (`mark`, `provenance.hold_mark`), which
    confirms the new content. The version comes first: its hash is what the record
    confirms."""
    mid = str(head.memory_id)
    # The row's tags without the server's labels, which the write works out again.
    tags = [t for t in head.tags if not t.startswith(_SERVER_LABELS)]
    try:
        written = await rewrite_decision(
            head,
            writer,
            payload,
            tags=tags,
            if_match_sha256=sha,
            reviewed_head=(mid, head.version) if _versioned(input) else None,
            valid_at=valid_at,
            own_class=own_class,
        )
    except NoActiveDecisionError:
        # The writer's record was retired since it was read.
        raise await _correction_refused(head, no_record=True) from None
    except DecisionChangedError:
        # Another record of the key since it was read.
        raise await _correction_refused(head, no_record=False) from None
    except HTTPException as e:
        # memory.set's hash mismatch, its fence finding the key deleted since the read, or
        # a row found deleted once its record was written.
        if not isinstance(e.detail, dict) or e.detail.get("code") != "PRECONDITION_FAILED":
            raise
        raise await _correction_refused(head, no_record=False) from None
    new = await _head(head.org, head.namespace, mid)
    if new is None:
        raise _not_found(mid)
    record = _new_record(
        new,
        records,
        action="correct",
        via_op=_REVIEW,
        actor=actor,
        sha=sha,
        sha_after=served_content_sha256(new.value),
        fields=(*fields, *((AS_AGENT,) if mark else ())),
        participant=participant,
        note=input.note,
    )
    await store.insert_records([_stored_row(new, record)])
    return record, new, written.pending


async def _active_record(head: MemoryRow) -> ActiveRecord | None:
    """The active record of the decision `head` by its own writer, read where its last
    write went, under the namespace it is stored for (`target_of`): a decision's records
    are kept only there, never in its derived shadow; None without one."""
    with own_write_reads(), ch.decision_reads():
        found = await active_decision_records(
            head.org, target_of(head.namespace), [head.memory_key]
        )
    writer = (head.agent, head.user_id, head.session_id)
    return next((ActiveRecord.of(rec) for rec in found if rec.identity == writer), None)


async def _people_leads(head: MemoryRow) -> tuple[ActiveRecord | None, tuple[str, ...]]:
    """The active record of the decision `head` and its people fields no person confirmed
    (`decision_people.unconfirmed`), which a person's confirm turns `reviewed`; none
    before every live server keeps the people fields."""
    if not await decision_gates.people_ready():
        return None, ()
    active = await _active_record(head)
    return active, unconfirmed(active.people) if active is not None else ()


async def _restamp_people(
    head: MemoryRow, active: ActiveRecord | None, fields: Collection[str]
) -> bool:
    """Turn the people `fields` of the decision `head`'s active record `active` `reviewed`
    in place, over the version read: only their basis keys change, so the names, the refs,
    the people tags and the content hash stay and no memory version is written. False
    when there is none to turn, or the record moved since the read (another rewrite, such
    as an erasure's scrub, landed first and stands). The record is rewritten where it is
    kept, under the namespace the decision is stored for (`target_of`)."""
    if active is None or not fields:
        return False
    record = active.record | {f"{f}_basis": "reviewed" for f in fields}
    written = await restamp_records(
        head.org,
        target_of(head.namespace),
        SCHEMA_NAME,
        head.memory_key,
        {active.record_id: RecordChange(record, read_version=active.version)},
    )
    return bool(written)


async def _confirm_again(head: MemoryRow, record: ReviewRecord) -> bool:
    """A repeat of the person's confirm `record` restamps the people fields it names
    that are still unconfirmed, a restamp its first attempt left undone; whether it
    restamped one."""
    active, leads = await _people_leads(head)
    return await _restamp_people(head, active, [f for f in leads if f in record.fields])


async def _correction_refused(
    head: MemoryRow, *, no_record: bool
) -> NotFoundError | PreconditionFailedError:
    """The refusal of a correction its record read or its write turned down, decided on
    its head read again: a decision deleted since `head` was read answers as one that is
    not there, whenever the delete landed; a live one whose writer has no live record
    (`no_record`) answers `_NO_RECORD`, and any other the 409 with its current hash."""
    mid = str(head.memory_id)
    now = await _head(head.org, head.namespace, mid)
    if now is None:
        return _not_found(mid)
    if no_record:
        return NotFoundError(_NO_RECORD, memory_id=mid)
    return _changed(now)


class _Revision(NamedTuple):
    """A proposed revision a review names, as read under the review lease."""

    proposal: Proposal
    active: ActiveRecord | None  # the decision's active record by its own writer
    # Its served form: stale once the active record is not the one it was proposed over.
    out: ProposedRevisionOut

    @property
    def pending(self) -> bool:
        return self.proposal.state == "pending"


async def _revision_of(
    head: MemoryRow, proposal_id: str, active: ActiveRecord | None
) -> _Revision | None:
    """The proposed revision `proposal_id` of the decision `head`, in any state, with the
    decision's active record; None when the decision holds none by that id."""
    proposal = await decision_proposals.by_id(
        head.org, decision_proposals.stored_key(_key_of(head)), proposal_id
    )
    if proposal is None:
        return None
    return _Revision(proposal, active, revision_out(proposal, active, None))


def _no_revision() -> PreconditionFailedError:
    return PreconditionFailedError(ERROR_COPY[NO_PENDING_REVISION], reason=NO_PENDING_REVISION)


async def _review_revision(
    input: DecisionReviewInput,
    head: MemoryRow,
    reads: _ReviewReads,
    stored: list[ReviewRecord],
    records: Sequence[ReviewRecord],
    revision: _Revision,
    actor: str,
    sha: str,
    offer: ReviewOffer,
    *,
    origin: str,
    mark: str,
    past_limit: bool,
) -> DecisionReviewOutput:
    """Accept or decline the proposed revision `revision`, over the decision's `stored` review
    records as `records` reads them. An accept reaches here only for a row of the namespace's
    own name (the handler refuses one stored in the derived shadow), so its answer folds every
    record. A revision already in the state the action asks for (another person's decision
    first, a decline sent again, or an accept sent again with the decision's current
    content_sha256) is a repeat, answered with nothing written, an accept with the caller's own
    standing review its answer folds; an accept sent again with the hash it was first sent with
    was refused 409 `CHANGED` before this, as a correction's retry is. One otherwise no longer
    pending (a later statement replaced it, or it was decided the other way) refuses 409
    `no_pending_revision`, and an accept of one whose base is no longer the current version 409
    `proposed_revision_stale`. A caller below writer is refused either action in every state,
    and a decision marked wrong takes neither. Who decided is not kept on the proposal: the
    audit row names them, and an accept's review record."""
    action = input.action
    decided = {"accept": "accepted", "decline": "declined"}[action]
    p = revision.proposal
    reason = offer.refusals.get(action)
    if reason and reason != PROPOSED_REVISION_STALE:
        _note_unread_grant(action, reason, reads)
        raise AuthInsufficientError(
            refusal_text(action, reason, origin=origin, participant=offer.participant),
            reason=reason,
        )
    if not revision.pending:
        if p.state != decided:
            raise _no_revision()
        record = own_standing(records, actor) if action == "accept" else None
        return await _answer(
            head, stored, record, changed=False, sha=sha, action=action, reopening=False
        )
    if reason == PROPOSED_REVISION_STALE:
        raise PreconditionFailedError(ERROR_COPY[reason], reason=reason)
    if action not in offer.actions:
        raise ValidationError(ERROR_COPY[MARKED_WRONG], reason=MARKED_WRONG)
    if action == "decline":
        if not await decision_proposals.set_state(head.org, p, decided, decided=True):
            raise _no_revision()
        return await _answer(
            head, stored, None, changed=True, sha=sha, action=action, reopening=False
        )
    record, after, pending = await _accept(
        input, head, records, revision, actor, sha, offer, mark=mark
    )
    stored = [*stored, record]
    if after is not None:
        await _converge(
            after, stored, reads.edges, caller=actor, cause=action, past_limit=past_limit
        )
    if not await decision_proposals.set_state(head.org, p, decided, decided=True):
        # The version stands, confirmed; a later statement replaced the proposal meanwhile.
        log.warning("decision.review: accepted revision of %s moved", head.memory_id)
    if pending is not None:
        raise pending
    return await _answer(
        after or head, stored, record, changed=True, sha=sha, action=action, reopening=False
    )


def _stated_class(p: Proposal) -> str:
    """The class the proposal's statement declared: the one it stores, a class Loom does
    not know read as `imported` (`fenced_class`). A proposal that stores none was written
    by a build that kept none, or its statement declared none: one at a pull request's
    address (`is_pr_address`, a document stored at such an address included) is then read
    as `external`, the strictest class a pull request's statement declares
    (`pr_source_class`), and any other adds none."""
    if p.source_class:
        return fenced_class(p.source_class)
    return "external" if is_pr_address(p.source_uri) else ""


async def _accept(
    input: DecisionReviewInput,
    head: MemoryRow,
    records: Sequence[ReviewRecord],
    revision: _Revision,
    actor: str,
    sha: str,
    offer: ReviewOffer,
    *,
    mark: str,
) -> tuple[ReviewRecord, MemoryRow, PublicationPending | None]:
    """Write the proposed revision as the decision's current version, under its writer's
    identity, said when its statement was, its people fields no person confirmed turned
    `reviewed`, only over the content and record the caller read; then their `correct`
    record naming the fields it changed, which confirms the new content. The edges that
    name no version name the version it replaces first, as a source's own version does.
    The version is the proposal's record as stored, the words of its source, so it is
    written with the class its statement declared (`_stated_class`) when a write may
    declare it, as the version that statement writes directly is; the row's class and
    the record's join it (`decision.kept_class`)."""
    await _refuse_drawn_text(input, head)
    p = revision.proposal
    stated = _stated_class(p)
    if revision.active is None:
        raise await _correction_refused(head, no_record=True)
    writer = await _live_writer(head, revision.active)
    proposed = svc.parse_record_json(p.record_json)
    payload = proposed | to_record(
        reviewed_people(read_people(proposed, writer_agent=writer.agent), {}, {})
    )
    # The reviewer sends none of it: a value the proposal stores that its field refuses is
    # left out, as a version restates one of the record it is written over.
    payload = svc.restated(payload, sent=())
    with own_write_reads():
        edges = await decision_sources.edges_of_decisions(head.org, [_key_of(head)])
    await decision_sources.pin_edges(head.org, edges.get(_key_of(head), []), p.base_record_id)
    changed = {c.field for c in revision.out.changes}
    return await _write_reviewed(
        input,
        head,
        writer,
        payload,
        records,
        actor,
        sha,
        fields=tuple(f for f in CORRECTABLE_FIELDS if f in changed),
        participant=offer.participant,
        mark=mark,
        valid_at=p.said_at,
        own_class=stated if is_declarable(stated) else None,
    )


async def _write_reject(
    head: MemoryRow,
    records: Sequence[ReviewRecord],
    record: ReviewRecord,
    sha: str,
    *,
    undo: bool,
) -> MemoryRow | None:
    """The status of the mark `record`: the decision rejected at the content it marked,
    then its head read again, which `converge` decides on (None: gone since). With `undo`
    (the mark's first attempt), a definitive refusal (a lock or a person's hold since, the
    row gone or its content moved) first records the mark as withdrawn by its maker, not applied."""
    mid = str(head.memory_id)
    try:
        written = await reject_by_identity(
            head.org,
            head.namespace,
            head.agent,
            head.user_id,
            head.memory_key,
            reject_reason_text(record.review_id),
            skip=lambda h: str(h.memory_id) != mid or served_content_sha256(h.value) != sha,
        )
    except (HTTPException, MemoryProtectedError) as e:
        if undo and e.status_code == 423:
            await _not_applied(head, records, record, "locked")
        raise
    fresh = await _head(head.org, head.namespace, mid)
    if written:
        return fresh
    if undo:
        await _not_applied(head, records, record, "gone" if fresh is None else "changed")
    if fresh is None:
        raise _not_found(mid)
    raise _changed(fresh)


async def _not_applied(
    head: MemoryRow, records: Sequence[ReviewRecord], record: ReviewRecord, why: str
) -> None:
    """Withdraw a mark its status write could not apply, in its maker's name: an impossible
    action leaves no standing record."""
    undo = _new_record(
        head,
        records,
        action="withdraw",
        via_op=_REVIEW,
        actor=record.actor,
        sha=record.sha256_before,
        note=f"not applied: {why}",
        withdraws=record.review_id,
    )
    await store.insert_records([_stored_row(head, undo)])


async def _reject_again(
    head: MemoryRow,
    record: ReviewRecord,
    sha: str,
    *,
    may_write: bool | None,
    origin: str,
) -> MemoryRow | None:
    """The rejecter's retry of a mark that stands: on a decision still active (a first
    attempt whose status write failed, even in the second of the write before it, which
    `expected_status` leaves), the status written as the first attempt would have; the
    head to converge. Only a writer marks: one who lost the grant since is refused."""
    if not may_write:
        if may_write is None:
            note_answered_unverified()
        reason = WRITER_REQUIRED
        raise AuthInsufficientError(refusal_text("reject", reason, origin=origin), reason=reason)
    if head.status == "rejected":
        return head
    return await _write_reject(head, [record], record, sha, undo=False)


class Converged(NamedTuple):
    """What `converge` wrote."""

    status: str = ""  # the status written; '' for none
    edges: int = 0  # the edges rewritten
    projection: int | None = None  # the attestation version written


class ReviewBehind(Exception):
    """An edge write was cut short twice: the review leg finishes it."""


def _status_move(records: Sequence[ReviewRecord], facts: RowFacts, *, held: bool) -> str:
    """The status to write: `rejected` on an active decision, `active` on a rejected one,
    when the records ask it (`expected_status`), but never `active` when `held`
    (`_WriteFold.past_limit`); '' when the status agrees."""
    want = expected_status(records, facts)
    if (want, facts.status) == ("rejected", "active") or (
        (want, facts.status) == ("active", "rejected") and not held
    ):
        return str(want)
    return ""


def _edge_moves(
    facts: RowFacts, standing: ReviewRecord | None, edges: Sequence[LineageEdge], *, held: bool
) -> tuple[str, list[LineageEdge]]:
    """`edge_moves`, but no move back to live when `held` (`_WriteFold.past_limit`)."""
    target, moved = edge_moves(facts, standing, edges)
    return ("", []) if held and target == "live" else (target, moved)


async def converge(
    row: MemoryRow,
    records: Sequence[ReviewRecord],
    edges: Sequence[LineageEdge],
    *,
    caller: str,
    cause: str,
    past_limit: bool,
    head_set: Sequence[ReviewRecord] | None = None,
) -> Converged:
    """Bring the status, the edges and the attestation of the decision `row` in line with
    its records, in that order, writing only what differs; called under its review lease
    with the records its writes fold and `edges` (its key's, as read) read where their
    last writes went. Past the record limit (`past_limit`, `_WriteFold`) it writes no
    reopen and moves no edge back to live. A status written is read back before the edges
    are judged. `head_set`, the records the projection folds as read with `row`, spares
    the projection that read while `row` stands. The review leg's writes (`caller`
    RECONCILE_ACTOR) each leave a `decision.review.reconcile` audit row."""
    facts = row_facts(row)
    folded = adopted(records, facts)
    standing = standing_reject(folded)
    status = _status_move(folded, facts, held=past_limit)
    if status:
        head = await _write_status(row, standing)
        if head is None:
            return Converged()
        if head.status == status:
            unapplied = "reject_unapplied" if status == "rejected" else "reopen_unapplied"
            await _reconciled(head, caller, status, deciding_record(folded), unapplied)
        else:
            status = ""  # the write's guard left a head that moved since the read
        row, facts, head_set = head, row_facts(head), None
    moved, behind = await _move_edges(row, facts, standing, edges, held=past_limit)
    if moved:
        state = "refused" if standing is not None else "live"
        await _reconciled(row, caller, facts.status, standing, f"edges_{state}")
    written = await sync_projection(row, records, cause=cause, caller=caller, head_set=head_set)
    if behind:
        raise ReviewBehind(f"the edges of {row.memory_id} moved while they were written")
    return Converged(status, moved, written)


async def _write_status(row: MemoryRow, standing: ReviewRecord | None) -> MemoryRow | None:
    """Reject the decision at the content `row` holds for the standing reject, or reopen it
    when none stands (`expected_status` asks `rejected` only with one, `active` only
    without); its head read again."""
    if standing is None:
        return await _reopen(row)
    mid = str(row.memory_id)
    sha = served_content_sha256(row.value)
    await reject_by_identity(
        row.org,
        row.namespace,
        row.agent,
        row.user_id,
        row.memory_key,
        reject_reason_text(standing.review_id),
        skip=lambda h: (
            str(h.memory_id) != mid
            or served_content_sha256(h.value) != sha
            or h.status == "rejected"
        ),
    )
    return await _head(row.org, row.namespace, mid, for_write=True)


async def _reopen(row: MemoryRow) -> MemoryRow | None:
    """Set the rejected decision `row` back to active; its head read again."""
    await reopen_by_id(row.org, row.namespace, str(row.memory_id))
    return await _head(row.org, row.namespace, str(row.memory_id), for_write=True)


async def _move_edges(
    row: MemoryRow,
    facts: RowFacts,
    standing: ReviewRecord | None,
    edges: Sequence[LineageEdge],
    *,
    held: bool,
) -> tuple[int, bool]:
    """The edges `_edge_moves` names, rewritten over the versions read; an answer cut short
    (another write landed on an edge) reads them again and decides again once. The edges
    rewritten, and whether the second answer was cut short too."""
    target, moved = _edge_moves(facts, standing, edges, held=held)
    if not moved:
        return 0, False
    written = await decision_sources.set_edge_state(moved, state=target)
    if written == len(moved):
        return written, False
    with own_write_reads():
        again = await decision_sources.edges_of_decisions(row.org, [_key_of(row)])
    target, moved = _edge_moves(facts, standing, again.get(_key_of(row), []), held=held)
    if not moved:
        return written, False
    more = await decision_sources.set_edge_state(moved, state=target)
    return written + more, more != len(moved)


async def _reconciled(
    row: MemoryRow, caller: str, status: str, record: ReviewRecord | None, cause: str
) -> None:
    """The review leg's audit row of one status or edge write; none for a person's
    review, whose own audit row names it."""
    if caller != RECONCILE_ACTOR:
        return
    await audit.emit(
        "decision.review.reconcile",
        org=row.org,
        namespace=row.namespace,
        actor=RECONCILE_ACTOR,
        subject={
            "memory_id": str(row.memory_id),
            "status": status,
            "review_id": record.review_id if record is not None else "",
            "cause": cause,
        },
    )


async def _converge(
    head: MemoryRow,
    records: Sequence[ReviewRecord],
    edges: Sequence[LineageEdge],
    *,
    caller: str,
    cause: str,
    past_limit: bool,
) -> None:
    """`converge` at the end of every action and repeat; a write still behind is the
    review leg's to finish."""
    try:
        await converge(head, records, edges, caller=caller, cause=cause, past_limit=past_limit)
    except Exception as e:  # noqa: BLE001 — the record stands; the leg finishes the rest
        log.warning("decision.review: writes of %s behind: %s", head.memory_id, e)
        degradations.partial(_REVIEW, "followup_behind", e)


async def _answer(
    head: MemoryRow,
    records: Sequence[ReviewRecord],
    record: ReviewRecord | None,
    *,
    changed: bool,
    sha: str,
    action: str,
    reopening: bool,
) -> DecisionReviewOutput:
    """The answer, from the head and records read again: the review may have written
    versions. `records` answer when the read finds the decision past the record limit.
    A withdraw answers `reopened` only where the review found the decision rejected, or
    repeats a withdraw made on a rejected decision, whose reopen the leg may have finished
    since (`reopening`, `_reopened_by`): a withdraw of a mark still standing on an active
    decision reopens nothing, and its repeat answers so too.
    `record` None: a decline, which writes none. A confirm, correct or accept also
    answers the people fields its active record holds now, once every live server keeps
    them, but of a high decision, whose people are its words. The answer serves the
    decision's row, so the row is noted as the run's read with the label columns its fetch
    selected, and names the copied class of the row and, with the people, of the record
    that holds them (`read_class`), so the fence reads them as it does on a decision row.
    A per-item decision's owner is served as its reads serve it
    (`decision_review_rights.served_owners`). A decision stored in a derived shadow folds
    only the records of versions its caller reads (`_reread`'s `served`), and none past
    the record limit, where `records` may hold others."""
    try:
        fresh, read = await _reread(head.org, head.namespace, str(head.memory_id), served=head)
    except store.RecordsTooMany:
        fresh, read = None, [] if is_shadow(head.namespace) else list(records)
    now = fresh or head
    request_work.note_served_row(now.namespace, **row_label(now))
    now_sha = served_content_sha256(now.value)
    facts = row_facts(now, current_sha256=now_sha)
    confirmation: Confirmation = derive_confirmation(
        adopted(read, facts), current_sha256=now_sha, head_actor=facts.head_actor
    )
    out = _answer_as_it_stands(
        now,
        now_sha,
        confirmation,
        changed=changed,
        actor=record.actor if record is not None else trust.fold_principal(deciding_actor()),
        sha_before=sha,
        participant=record.participant if record is not None else False,
    )
    if record is not None:
        out.review_id = record.review_id
        if action == "withdraw":
            out.reopened = (
                reopening and out.status == "active" and reopens(record, [*records, *read])
            )
            out.as_admin = AS_ADMIN in record.fields
    people = action in ("confirm", "correct", "accept") and now.sensitivity != "high"
    if people and await decision_gates.people_ready():
        active = await _active_record(now)
        if active is not None:
            served = active.people
            if is_mirror_name(now.namespace):
                owned, _ = await decision_review_rights.served_owners(
                    now.org, now.namespace, {"": (active.record, served)}
                )
                served = owned[""]
            (addresses,) = await served_addresses(now.org, [served])
            out.source_class = read_class(active.source_class, now)
            out.stored_people = DecisionPeopleOut()
            out.stored_people.set_people(served, addresses)
    return out


def _answer_as_it_stands(
    row: MemoryRow,
    sha: str,
    confirmation: Confirmation,
    *,
    changed: bool,
    actor: str,
    sha_before: str,
    participant: bool,
) -> DecisionReviewOutput:
    """A review's answer for the decision `row` as it stands, at content `sha` with
    `confirmation`: whether the review `changed` it, by `actor`, over the content
    `sha_before`, and whether the caller took part (`participant`)."""
    return DecisionReviewOutput(
        changed=changed,
        memory_id=str(row.memory_id),
        namespace=row.namespace,
        source_class=copied_of(row.source_class),
        version=int(row.version or 0),
        content_sha256=sha,
        status=str(row.status or "active"),
        confirmation=confirmation,
        actor=actor,
        sha256_before=sha_before,
        participant=participant,
    )


def review_audit_subject(inp: DecisionReviewInput, out: dict[str, Any]) -> dict[str, Any]:
    """What a review's audit row records: ids, the action and whether the caller took
    part, whether a withdraw reopened the decision, as a namespace admin, the proposed
    revision an accept or decline names, on a per-item decision the rule that let the
    caller review it (`review_rule`), and a correction's `dry_run`, which changed nothing
    and records no review; never the reason, the note or a field's text,
    which `loom.audit_log` would keep past an erasure, nor the decision's hashes before and
    after, which any viewer of the namespace could test a guess of a `high` decision's
    text against (the review row keeps them). A per-item decision's row, filed under its
    collection, also names the decision's key and carries the entry of the item it governs
    from (`_note_per_item_audit`), so it is listed only to a reader the decision is served
    to."""
    subject = {
        "memory_id": str(out["memory_id"]),
        "action": inp.action,
        "via": _REVIEW,
        "participant": bool(out["participant"]),
        "review_id": str(out["review_id"]),
        "changed": bool(out["changed"]),
    }
    if inp.proposed_revision_id:
        subject["proposed_revision_id"] = inp.proposed_revision_id
    if inp.dry_run:
        subject["dry_run"] = True
    for flag in ("reopened", "as_admin"):
        if out.get(flag):
            subject[flag] = True
    if out.get("review_rule"):
        # Set only for a per-item decision: a row with it and no item entry is served to
        # nobody (`audit_label.PER_ITEM_REVIEW`).
        subject[audit_label.PER_ITEM_REVIEW] = str(out["review_rule"])
    per_item = request_work.audit_notes()
    if audit_label.FIELD not in per_item:
        return subject
    subject["memory_key"] = str(per_item["memory_key"])
    collection = str(out["namespace"])
    return audit_label.with_labels(inp.org, collection, subject, per_item[audit_label.FIELD])


# ---------------------------------------------------------------------------------------
# The review leg of the decision_cascade worker


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


def _when(raw: Any) -> datetime | None:
    at = parse_iso_dt(raw) if isinstance(raw, str) else None
    return None if at is None else at if at.tzinfo else at.replace(tzinfo=UTC)


def _pair(raw: Any) -> tuple[str, str] | None:
    if isinstance(raw, list) and len(raw) == 2 and all(isinstance(p, str) for p in raw):
        return (raw[0], raw[1])
    return None


def _usable(state: Mapping[str, Any]) -> dict[str, Any]:
    """The stored state, read as no cursor when it names fewer repairs than this build
    makes: a build that repaired less may have passed a row this one repairs."""
    out = dict(state)
    if not set(CONVERGES) <= set(out.get("converges") or ()):
        for key in ("reconciled_through", "after", "run_started_at"):
            out.pop(key, None)
    out["converges"] = list(CONVERGES)
    return out


def _once_a_day(what: str, memory_id: str) -> bool:
    """Whether to log `what` of the decision `memory_id`: once a day a process, while the
    day's keys leave room (`LogOnce`)."""
    return _decision_logged.first((what, memory_id), _now().date())


async def review_records_leg(org: str, refused: Collection[str], *, stop_at: float) -> LegCounts:
    """One org's review leg, stopping at `stop_at` (monotonic): converge the status, edges
    and attestation of every decision with a record written since the stored cursor;
    then, when due, of every decision with a reject record (a build without the
    extractor's guards may have revived one with no new record), and store an upgrade
    record for each attested decision that has none. Runs only on a fleet that reads
    review records, whatever decision_cascade_enabled says."""
    if not org_registry.takes_work(org, refused):
        return LegCounts()
    set_worker_identity(WORKER, org=org, namespace="")
    if not await review_fleet_ready():
        return LegCounts()
    state = _usable(await store.leg_state(org))
    reconciled = await _reconcile(org, state, stop_at)
    if _due(state, "rejects_completed_at") and time.monotonic() < stop_at:
        reconciled += await _reject_sweep(org, state, stop_at)
    backfilled = 0
    if _due(state, "backfill_completed_at") and time.monotonic() < stop_at:
        backfilled = await _backfill(org, state, stop_at)
    return LegCounts(reconciled, backfilled)


def _due(state: Mapping[str, Any], completed: str) -> bool:
    """A periodic run whose last completion `state[completed]` is BACKFILL_EVERY_S old, or
    that never completed."""
    done = _when(state.get(completed))
    return done is None or _now() - done >= timedelta(seconds=BACKFILL_EVERY_S)


def _pending(pairs: Iterable[Sequence[str]]) -> list[list[str]]:
    """The pairs still to repair, each once, in order, cut one past PENDING_MAX: an
    overflow holds `reconciled_through` back."""
    unique = dict.fromkeys((ns, mid) for ns, mid in pairs)
    return [list(p) for p in itertools.islice(unique, PENDING_MAX + 1)]


async def _reconcile(org: str, state: dict[str, Any], stop_at: float) -> int:
    """Pending rows first, then the decisions with a record since `reconciled_through`, a
    keyset page at a time from `after`; the state is stored after each page and on stop.
    A pass that examined no row, resumed no run and left the pending rows as they were
    stores nothing and keeps the older `reconciled_through`, which the `at` minmax index
    reads from cheaply."""
    stored_pending = state.get("pending") or []
    resumed = bool(state.get("after"))
    pending = [p for raw in stored_pending if (p := _pair(raw)) is not None]
    repaired, left = await _repair_pairs(org, pending[:PENDING_MAX])
    state["pending"] = _pending(left)
    since = _when(state.get("reconciled_through")) or datetime(1970, 1, 1, tzinfo=UTC)
    if not resumed:
        state["run_started_at"] = _iso(_now())
    after = _pair(state.get("after"))
    examined_any = False

    async def save() -> None:
        if examined_any or resumed or state["pending"] != stored_pending:
            await store.save_leg_state(org, state)

    while True:
        pass_context.check_stop()
        if time.monotonic() >= stop_at:
            await save()
            return repaired
        page = await store.reviewed_since(
            org, to_naive_utc(since), after=after, limit=BACKFILL_ROWS + 1
        )
        examined = page[:BACKFILL_ROWS]
        fixed, left = await _repair_pairs(org, examined)
        repaired += fixed
        state["pending"] = _pending([*state["pending"], *left])
        if examined:
            examined_any = True
            after = examined[-1]
            state["after"] = list(after)
        if len(page) <= BACKFILL_ROWS:
            break
        await store.save_leg_state(org, state)
    started = _when(state.pop("run_started_at", None)) or _now()
    state.pop("after", None)
    if len(state["pending"]) <= PENDING_MAX:
        state["reconciled_through"] = _iso(started - timedelta(seconds=RECONCILE_MARGIN_S))
    state["pending"] = state["pending"][:PENDING_MAX]
    await save()
    return repaired


async def _reject_sweep(org: str, state: dict[str, Any], stop_at: float) -> int:
    """Every decision with a reject record, a keyset page at a time from `rejects_after`,
    through the same check and repair as a reviewed one: a marked-wrong decision a build
    without the extractor's guards revived is rejected again with no new record. The
    state is stored after each page; the end clears the keyset and stores
    `rejects_completed_at`, which holds the next sweep back BACKFILL_EVERY_S."""
    after = _pair(state.get("rejects_after"))
    repaired = 0
    while True:
        pass_context.check_stop()
        if time.monotonic() >= stop_at:
            return repaired
        page = await store.decisions_with_rejects(org, after=after, limit=BACKFILL_ROWS + 1)
        examined = page[:BACKFILL_ROWS]
        fixed, left = await _repair_pairs(org, examined)
        repaired += fixed
        state["pending"] = _pending([*(state.get("pending") or []), *left])[:PENDING_MAX]
        if len(page) <= BACKFILL_ROWS:
            break
        after = examined[-1]
        state["rejects_after"] = list(after)
        await store.save_leg_state(org, state)
    state.pop("rejects_after", None)
    state["rejects_completed_at"] = _iso(_now())
    await store.save_leg_state(org, state)
    return repaired


def _disagrees(head: MemoryRow, fold: _WriteFold, edges: Sequence[LineageEdge]) -> bool:
    """The status, an edge or the attestation of `head` differs from what the records a
    write over it folds ask (`fold`): what `converge` would write."""
    facts = row_facts(head)
    folded = adopted(fold.write, facts)
    if _status_move(folded, facts, held=fold.past_limit):
        return True
    if _edge_moves(facts, standing_reject(folded), edges, held=fold.past_limit)[1]:
        return True
    folded = adopted(fold.head_set, facts)
    proj = projection(folded, current_sha256=facts.current_sha256, head_actor=facts.head_actor)
    return not attestation_agrees(facts, folded, proj)


async def _head_set_reads(org: str, heads: Iterable[MemoryRow]) -> store.RecordsRead:
    """The records each of `heads` stored in a derived shadow projects
    (`_head_set_records`), in one read; none for the others."""
    apart = [a for h in heads for a in _apart(h)]
    if not apart:
        return store.RecordsRead({}, frozenset())
    pairs = [(a.namespace, a.memory_id) for a in apart]
    return await store.records_of(org, pairs, apart=apart, head_set=True)


async def _key_edges(org: str, heads: Iterable[MemoryRow]) -> dict[MemoryKey, list[LineageEdge]]:
    """The edges of the mined decisions among `heads`, by key."""
    keys = [_key_of(h) for h in heads if is_mined(h)]
    return await decision_sources.edges_of_decisions(org, keys) if keys else {}


async def _repair_pairs(
    org: str, pairs: Sequence[tuple[str, str]]
) -> tuple[int, list[tuple[str, str]]]:
    """Check each decision and repair one whose status, edges or attestation disagree with
    its records; the repairs made and the pairs still to repair. Read one namespace at a
    time. A decision stored in a derived shadow past the record limit among every record of
    its id is checked over the records every reader of its head reads, as a review of it
    folds them (`_Stored.write`); one past the limit among the records it folds is left,
    and logged once a day."""
    by_ns: dict[str, list[str]] = defaultdict(list)
    for ns, mid in pairs:
        by_ns[ns].append(mid)
    repaired = 0
    left: list[tuple[str, str]] = []
    for ns, ids in by_ns.items():
        heads, read = await asyncio.gather(
            heads_by_ids_for_write(org, ns, ids, strong=True, shared=True),
            store.records_of(org, [(ns, i) for i in ids]),
        )
        edges, head_sets = await asyncio.gather(
            _key_edges(org, heads.values()), _head_set_reads(org, heads.values())
        )
        for mid in ids:
            head = heads.get(mid)
            if head is None:
                continue  # a gone head needs nothing
            shadow = is_shadow(head.namespace)
            if (read.unread(mid) and not shadow) or head_sets.unread(mid):
                if _once_a_day("over_cap", mid):
                    log.warning("decision review leg: %s holds too many records to fold", mid)
                continue
            fold = _write_fold(read, mid, head_sets.get(mid) if shadow else None)
            if not _disagrees(head, fold, edges.get(_key_of(head), [])):
                continue
            try:
                repaired += await _repair(org, ns, mid)
            except Exception as e:  # noqa: BLE001 — one row's repair must not stop the org's
                if _once_a_day("pending", mid):
                    log.warning("decision review leg: %s kept pending: %s", mid, type(e).__name__)
                left.append((ns, mid))
    return repaired, left


async def _repair(org: str, namespace: str, memory_id: str) -> int:
    """One decision's status, edges and projection converged under its review lease, never
    waited for: 1 when anything was written, 0 when the row read under the lease needed
    nothing (gone, or a review since wrote it). An edge write cut short twice raises, and
    the row stays pending."""
    async with review_lease(org, memory_id, wait_s=0):
        head, fold = await _write_reread(org, namespace, memory_id)
        if head is None:
            return 0
        records = fold.write
        with own_write_reads():
            edges = await _key_edges(org, [head])
        with protection.exempt("review_record"):  # each was judged when it was stored
            done = await converge(
                head,
                records,
                edges.get(_key_of(head), []),
                caller=RECONCILE_ACTOR,
                cause="reconcile",
                past_limit=fold.past_limit,
                head_set=fold.head_set,
            )
    if done.projection is not None:
        await audit.emit(
            "decision.review.reconcile",
            org=org,
            namespace=namespace,
            actor=RECONCILE_ACTOR,
            subject={
                "memory_id": memory_id,
                "review_id": records[-1].review_id if records else "",
                "cause": "projection",
            },
        )
    return int(bool(done.status or done.edges or done.projection is not None))


async def _backfill(org: str, state: dict[str, Any], stop_at: float) -> int:
    """An upgrade record for each attested decision of the org that has none; the records
    stored. A run that finds no candidate stores its completion time. A decision whose
    confirmer is past the spellings read while the ledger holds a user erasure
    (`persist_adopted`) stays a candidate, so the run is due at every pass until the
    accounts are released: its count is logged (`_warn_past_bound`)."""
    stored = found = past_bound = 0
    for ns in await store.namespaces_with_attested_decisions(org):
        pass_context.check_stop()
        if time.monotonic() >= stop_at:
            _warn_past_bound(org, past_bound)
            return stored
        candidates = await store.attested_without_records(org, ns, limit=BACKFILL_ROWS)
        found += len(candidates)
        for c in candidates:
            outcome = await _backfill_one(org, ns, str(c["mid"]))
            stored += outcome == "stored"
            past_bound += outcome == "past_bound"
    _warn_past_bound(org, past_bound)
    if not found:
        state["backfill_completed_at"] = _iso(_now())
        await store.save_leg_state(org, state)
    return stored


def _warn_past_bound(org: str, skipped: int) -> None:
    """One warning a day for an org whose backfill left `skipped` upgrade records
    unstored for a confirmer past the spellings read: the org and the count, never a
    decision or a person. Its keys are the orgs of the day (`_past_bound_logged`), so the
    decisions warned of that day take none of its room."""
    if skipped and _past_bound_logged.first(org, _now().date()):
        log.warning(
            "decision review leg: %d upgrade records of org %s are not stored: more than "
            "%d pairs of handle and address name each one's confirmer while the ledger "
            "holds a user erasure; release the accounts that store the address without "
            "holding it (`loom claim-release`)",
            skipped,
            quoted_name(org),
            aliases.WHOLE_TIE_ROWS,
        )


async def _backfill_one(
    org: str, namespace: str, memory_id: str
) -> Literal["stored", "past_bound"] | None:
    """The upgrade record of one decision that still has none and still attests: "stored"
    when it is, "past_bound" when its confirmer is past the spellings read while the
    ledger holds a user erasure. Its id is the attestation's, so running it twice stores
    one record."""
    try:
        async with review_lease(org, memory_id, wait_s=0):
            head, records = await _reread(org, namespace, memory_id, for_write=True)
            if head is None or records:
                return None
            folded = adopted([], row_facts(head))
            if not folded:
                return None
            stored, forbidden = await _stored_or_forbidden(org, namespace, head, folded[0])
            if stored is not None:
                return "stored"
            return "past_bound" if forbidden == "past_bound" else None
    except OverloadedError:
        return None  # another review holds the decision: the next run tries again


__all__ = [
    "CONVERGES",
    "RECONCILE_ACTOR",
    "Converged",
    "LegCounts",
    "ProjectionBehind",
    "ReviewBehind",
    "VerifyPlan",
    "converge",
    "corrected_fields",
    "handle_decision_review",
    "on_stewardship",
    "on_verify",
    "persist_adopted",
    "project_copied",
    "review_fleet_ready",
    "review_audit_subject",
    "review_lease",
    "review_records_leg",
    "reviewed_state",
    "sync_projection",
    "via",
]

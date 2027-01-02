"""Erasure saga engine behind `erasure.request` (the op handlers live in
`server/erasure/app/handlers.py`).

Each step is idempotent: re-running an erasure produces the same end state.
After every step we checkpoint progress into `erasure_requests` (a new
ReplacingMergeTree row with an updated `steps_completed` array). The recovery
worker (`server/erasure/workers/recovery.py`) replays sagas stuck in
`in_progress`, skipping steps already in `steps_completed` — so a Control
Plane restart mid-Saga doesn't leave a half-erased user.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from server.core import (
    governance_journal,
    lease_writes,
    object_store,
    pg,
    ttl_cache,
    write_deadline,
)
from server.core.background import create_deferred_task
from server.core.datetimes import as_aware_utc, iso_utc_ms
from server.core.error_summary import error_summary
from server.core.errors import (
    ErasureUnfinished,
    GovernanceOutboxUnavailable,
    HoldsUnreadableError,
    MoveHoldsWriters,
    NamespaceRestoring,
    caller_text,
)
from server.core.governance_fields import FiledOn
from server.core.naming import is_mirror_name
from server.erasure.api.erasure import (
    CopyReachedOut,
    ErasureRequestInput,
    ErasureRequestOutput,
    _ErasureStepResult,
)
from server.erasure.app import backends as erasure_backends
from server.erasure.app import count_state, import_guard, label_reach, owner_notices, speaker_saga
from server.erasure.app.backends import ErasureBackendError, ExternalEraseBackend, StubBackend
from server.erasure.app.saga_steps import (
    DOCUMENT_PEOPLE_STEP,
    DOCUMENT_STEPS,
    HOLD_WAITS_STEP,
    JOB_DELETE_STEPS,
    MEDIA_JOBS_CUT,
    NAMESPACE_STEPS,
    PG_AUTHORITY_STEPS,
    PG_ONLY_STEPS,
    SESSION_STEPS,
    USER_STEPS,
    ErasureStepError,
    SpeakerShardsHeld,
    _step_verify_residue,
    authority_steps,
    beside_holds,
    census_contact_keys,
    census_spellings,
    erased_scope,
    mirrors_reached,
    pass_cut,
    pin_person_hashes,
    pinning_in,
    record_held_waits,
)
from server.erasure.domain import receipts
from server.erasure.domain.failure_reason import SPEAKER_HANDED_OFF
from server.erasure.domain.receipts import audit_subject, receipt_version
from server.erasure.domain.scopes import (
    census_scope_type,
    parse_external_flag,
    parse_namespace_list,
    parse_session_scope,
    parse_speaker_scope,
    shown_scope,
)
from server.erasure.domain.step_claims import StepClaimBusy
from server.erasure.store import census as erasure_census
from server.erasure.store import ledger as erasure_ledger
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import pg_ledger as erasure_pg_ledger
from server.erasure.store.provider_copies import fold_census
from server.erasure.store.rows import CheckpointRow, RequestRow, VerifyColumns, census_kept
from server.knowledge.app.mcp_worker_credentials import CleanupProgressed
from server.knowledge.domain.legal_holds import HoldsUnreadable, unreadable_message
from server.memory.app import webhooks
from server.memory.app.kind_status import WaitsForErasure
from server.memory.app.provenance import writer_actor
from server.memory.domain import protection
from server.observability import audit
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

# The census scopes whose steps delete document originals from the bucket; a session's
# and a person's steps delete none, so their receipts name no bucket copy.
_ORIGINALS_SCOPES = frozenset({"namespace", "user_id"})

# Failures of the moment (an erasure backend that failed or timed out, a store that cannot
# answer now or a busy lease, as `pg.STORE_NOT_NOW` lists them, legal holds that could not
# be read, a write another unfinished erasure holds back, a ClickHouse replica that did not
# answer, a wait for a mutation its pass's deadline cut, documents on content shards a legal
# hold names): one warning line, no traceback.
_TRANSIENT_FAILURES = (
    ErasureBackendError,
    *pg.STORE_NOT_NOW,
    HoldsUnreadableError,
    ErasureUnfinished,
    erasure_mutations.ReplicaUnreachable,
    erasure_mutations.WaitCut,
    SpeakerShardsHeld,
)


def _gives_back_attempt(e: BaseException) -> bool:
    """Whether a failed run does not count its attempt: a step found a claim another
    erasure's step holds (`StepClaimBusy.by_erasure`): a namespace's credit-retraction
    claim, which that step keeps for at most one mutation wait, or its spelling rebuild
    claim, kept for one delete and fold. Claims are taken in namespace order, so no two
    wait on each other. A claim a retraction or a CLI rebuild holds counts: steady
    retraction traffic, which `take` does not queue behind, then still ends the saga
    abandoned for a person to see.
    A step that found this process's Postgres connections or sessions all in use
    (`pg.PgPoolBusyError`, `pg.PgSessionBusyError`) does not count either: their holders
    all end, and overload never abandons a deletion. Nor does a worker-credential pass that
    deleted rows and left more (`CleanupProgressed`): each such pass leaves fewer accounts,
    so the passes end. Nor does a drain that met a write fence left to expire
    (`FenceUnavailableError(kind='left_to_expire')`): the fence frees by its TTL, and while
    the erasure's ledger row is open every intake send of its scope refuses at its policy
    read, so no new one appears. Nor does a step that could not read the legal holds of its
    scope (`HoldsUnreadableError`), or whose read of every ClickHouse replica one did not
    answer, or whose partition drop an inactive replica left unfinished
    (`ReplicaUnreachable`): an outage never abandons a deletion. A replica that refuses
    that read, as one whose remote user lacks the grant, counts: the saga ends abandoned
    until a person fixes the grant and resumes it. Nor does a step or census whose wait for
    a mutation its worker pass's end cut (`WaitCut`, `pass_cut`): the pass ran out, not the
    wait. A wait that ran out its own limit counts (`MutationStillRunning`), so it abandons
    the saga only where that limit ends first, as outside a worker pass; in the recovery
    worker, at the default limit, the saga stays `failed` under `LoomErasureBehind` and
    runs again at each pass. Nor does a step refused while a namespace is being restored
    (`NamespaceRestoring`): a restore ends, or waits for an operator, so it never abandons
    a deletion. Nor does a user saga's hypothesis status step that waits for another
    unfinished erasure (`kind_status.WaitsForErasure`): no erasure's steps wait for it, so
    that one ends. Nor does a step whose write another unfinished erasure holds back
    (`ErasureUnfinished`, a speaker rewrite in a namespace under erasure): no namespace,
    list or session step writes through a held path, so that erasure ends. A step whose
    rows still wait for mutations on their table once its wait ran out (`MutationsAhead`)
    counts, where the cut does not come first: such a mutation may keep failing, and other
    writers' may never leave the table idle. A person erasure's step whose removal found a
    document written after the removal read it (`SpeakerDocumentsWrittenSince`), or a head
    ClickHouse does not hold (`SpeakerHeadsUnpublished`), counts: the next attempt reads
    the address again, a writer may write it at every attempt, and only a reconcile ends
    the second.
    A content page whose writers a move holds (`MoveHoldsWriters`) does not count: the
    move's leases go back at its flip or as it fails, or expire with its process, and a
    split holds them for its range's `term_df` recount, up to an hour, longer than the
    attempts last. Nor does a speaker census that found nothing left but documents on
    content shards a legal hold names (`SpeakerShardsHeld`): no wait keeps them for the
    release, so the saga runs until no hold names them."""
    cause = getattr(e, "cause", None)
    if isinstance(cause, StepClaimBusy) and cause.by_erasure:
        return True
    if isinstance(cause, (WaitsForErasure, ErasureUnfinished)):
        return True
    if isinstance(e, HoldsUnreadableError) or isinstance(cause, HoldsUnreadableError):
        return True
    if isinstance(cause, (erasure_mutations.ReplicaUnreachable, erasure_mutations.WaitCut)):
        return True
    if isinstance(cause, (NamespaceRestoring, MoveHoldsWriters, SpeakerShardsHeld)):
        return True
    if isinstance(cause, CleanupProgressed):
        return True
    if isinstance(cause, lease_writes.FenceUnavailableError) and cause.kind == "left_to_expire":
        return True
    busy = (pg.PgPoolBusyError, pg.PgSessionBusyError)
    return isinstance(e, busy) or isinstance(cause, busy)


def _log_transient_failure(erasure_id: str, e: ErasureStepError) -> None:
    """One warning for a step that failed for the moment: whether its attempt counts,
    the cause's kind and fence id, and for a fence left to expire the seconds until it
    frees. The message stays last, where other causes carry their detail."""
    cause = e.cause
    frees_in = ""
    if isinstance(cause, lease_writes.FenceUnavailableError) and cause.kind == "left_to_expire":
        frees_in = f" frees_in_s={cause.extra.get('retry_after_s')}"
    log.warning(
        "erasure %s failed at step %s (transient, will retry, %s): %s%s: %s",
        erasure_id,
        e.step,
        "attempt not counted" if _gives_back_attempt(e) else "attempt counted",
        lease_writes.cause_summary(cause),
        frees_in,
        cause,
    )


@asynccontextmanager
async def saga_session() -> AsyncIterator[None]:
    """The long Postgres session a saga's steps run on (`pg.reserve_long`), for the
    block: taken before the saga records anything, so a busy process answers 503
    OVERLOADED and leaves no erasure behind. Nothing under the ClickHouse authority."""
    if not pg.enabled():
        yield
        return
    async with pg.reserve_long():
        yield


async def run_on_saga_session(run: Callable[[], Awaitable[object]], *, busy_log: str) -> bool:
    """`run()` on the saga's long session (`saga_session`), True once it ran. With every
    long session of this process open, logs `busy_log` and returns False without running
    it. The errors `run()` raises pass through, a busy session among them."""
    async with AsyncExitStack() as stack:
        try:
            await stack.enter_async_context(saga_session())
        except pg.PgSessionBusyError:
            log.info(busy_log)
            return False
        await run()
        return True


def _held_by_another_run(e: BaseException) -> bool:
    """A step found its claim held by another run of this saga, still working (a recovery
    copy of a saga whose mutation outlasts the stale threshold): that run writes the saga's
    row, so this one writes nothing, no failed checkpoint, audit row or census."""
    cause = getattr(e, "cause", None)
    return isinstance(cause, StepClaimBusy) and cause.same_saga


def audit_namespace(scope_type: str, scope_value: str) -> str:
    """The namespace an erasure's audit rows carry: the scope's own for a
    single-namespace or session scope, `-` for one that spans namespaces or is a mirror."""
    if scope_type == "session":
        return parse_session_scope(scope_value).namespace
    return shown_scope(scope_type, scope_value) if scope_type == "namespace" else "-"


# ============================================================
# erasure.request
# ============================================================


def input_from_ledger_row(row: Mapping[str, Any]) -> ErasureRequestInput:
    """The request a saga's ledger row records, for a resume. `external` is
    not a ledger column: a `namespace_list` scope_value carries it, and the
    saga reads it back from there."""
    return ErasureRequestInput(
        org=row["org"],
        scope_type=row["scope_type"],
        scope_value=row["scope_value"],
        requester=row["requester"],
        urgency=row["urgency"] or "normal",
        reference=str(row.get("reference") or ""),
    )


# The actor the recovery worker writes as: a process, no principal.
RECOVERY_WORKER_ACTOR = "erasure-recovery-worker"

# The steps that delete a session's rows, which a run from the apply's checkpoint runs none
# of: the ClickHouse authority's, which the apply runs under and a saga of the copy's
# ledger checkpoints (`restore_carry._ledger_unproven`).
SESSION_CARRIED_STEPS = frozenset(
    name for name, _ in SESSION_STEPS if name not in PG_AUTHORITY_STEPS
)

# The first schema whose builds write every saga's receipt before its completed row, and
# a session saga's start before its ledger rows, failing the request, or the saga, when
# one is not written (`begin_erasure`, `audit.receipt`).
RECEIPTS_MIGRATION = 566  # tests/unit/test_erasure_session_scope.py ties it to the file


def audit_actor(row: Mapping[str, Any]) -> str:
    """The actor of a saga's failed and completed rows: the ledger row's, else (a
    row an older build wrote) the resuming process."""
    return row["actor"] or writer_actor(RECOVERY_WORKER_ACTOR)


def request_row_template(
    *,
    erasure_id: str,
    input: ErasureRequestInput,
    actor: str,
    requested_at: datetime,
    attempts: int,
    mirror_marked: bool = False,
    reference: str,
    detail: str,
) -> RequestRow:
    """Common columns for every erasure_requests row we write. `actor` is the
    request's audit actor (`writer_actor` at request time, '' on a row an older
    build wrote); `requester` is what the body declares. `reference` and `detail` have
    no default: a resume that left them out would blank a speaker saga's counts and the
    request's ticket id on its next checkpoint."""
    return {
        "id": erasure_id,
        "org": input.org,
        "scope_type": input.scope_type,
        "scope_value": input.scope_value,
        "requester": input.requester,
        "actor": actor,
        "urgency": input.urgency,
        # Every saga deletes its scope's rows; a row an older build wrote may say it did
        # not (`loom erasure-re-verify --purge`).
        "purge": True,
        "attempts": attempts,
        "mirror_marked": mirror_marked,
        "requested_at": requested_at,
        "reference": reference,
        "detail": detail,
    }


async def checkpoint(
    *,
    row: RequestRow,
    status: str,
    steps_completed: list[str],
    current_step: int,
    failure_reason: str = "",
    completed_at: datetime | None = None,
    extra: VerifyColumns | None = None,
) -> None:
    """Write a state-transition row. Used after every Saga step and at terminal states.
    `extra` carries the verification columns on terminal rows, and the census time on the
    checkpoint `complete_session_carried` writes."""
    ck: CheckpointRow = {
        **row,
        **(extra or VerifyColumns()),
        "status": status,
        "current_step": current_step,
        "failure_reason": failure_reason[:512],
        "completed_at": completed_at,
        "steps_completed": steps_completed,
        "last_checkpoint_at": datetime.now(UTC).replace(tzinfo=None),
        "version": receipt_version(time.time_ns(), mirror_marked=bool(row.get("mirror_marked"))),
    }
    await erasure_ledger.insert_request_checkpoint(ck)


async def _checkpoint_running(row: RequestRow, completed: set[str]) -> None:
    """The `in_progress` checkpoint of a running saga. Checkpoint before reopening
    Postgres's row: until then ClickHouse's row may read abandoned, and a recovery pass
    would copy that back over the reopened row (docs/architecture/storage-authority.md)."""
    await checkpoint(
        row=row,
        status="in_progress",
        steps_completed=sorted(completed),
        current_step=len(completed),
    )
    if pg.enabled():
        await erasure_pg_ledger.reopen(row["org"], str(row["id"]))


def _filed(input: ErasureRequestInput) -> tuple[str, FiledOn]:
    """Where an erasure's governance records are filed: on the scope's namespace when its
    audit rows carry one (`audit_namespace`), else on the org."""
    namespace = audit_namespace(input.scope_type, input.scope_value)
    return ("", "org") if namespace == "-" else (namespace, "namespace")


def _erasure_change(
    input: ErasureRequestInput, erasure_id: str, actor: str
) -> governance_journal.Change:
    """The erasure's restrictive record, the same for every run of its saga. Its scope is
    kept whole up to the kind's bound (`governance_journal.BODY_BOUNDS`), so a replay after
    a restore runs it again; a longer one is named by its SHA-256, and the erasure ledger
    keeps the whole value under the same erasure id. It carries the requester, which the
    journal seals, and the urgency, so an erasure a restore took back before it completed
    resumes under both; a requester over `TEXT_RECORD_MAX` is named by its SHA-256, sealed
    too, so the rest of the body stays under BODY_MAX_BYTES (`text_field`)."""
    body = {
        "erasure_id": erasure_id,
        "scope_type": input.scope_type,
        **governance_journal.text_field("requester", input.requester),
        "urgency": input.urgency,
        **governance_journal.text_field("scope_value", input.scope_value, "erasure.request"),
    }
    namespace, filed_on = _filed(input)
    return governance_journal.removal_change(
        "erasure.request",
        org=input.org,
        namespace=namespace,
        body=body,
        actor=actor,
        filed_on=filed_on,
        record_id=governance_journal.erasure_record_id(erasure_id),
    )


async def record_erasure_again(input: ErasureRequestInput, erasure_id: str, actor: str) -> None:
    """Write the record of erasure `erasure_id` for a run outside its saga (`loom
    reconcile` running or requeuing it) or a run again of its abandoned saga under the
    Postgres authority (`_run_steps`), before that run's first write: the erasure's
    record under the record id `begin_erasure` used, with the scope value of the run's
    input, so an outbox that holds it keeps its one row. GovernanceOutboxUnavailable when
    it cannot be written."""
    await governance_journal.record(_erasure_change(input, erasure_id, actor))


def _receipt_change(
    run: _Run,
    completed_at: datetime,
    census: dict[str, int] | None,
    reach: Sequence[receipts.CopyReached] | None,
) -> governance_journal.Change:
    """The erasure's completion record, filed where its request's record is: what a replay
    after a restore that lost the ledger row needs beside that record, ids, times, counts
    and the requester, which the journal seals, named by its SHA-256 over
    `TEXT_RECORD_MAX` as in the request's record, so the body stays under BODY_MAX_BYTES.
    `residue` and `copies_reached` are None when `census` is, the census having left a
    store uncounted; each store reached is `[store, rows, residue]`, which keeps a
    namespace scope's every census table within the body bound. Its id is the erasure's,
    so the journal keeps the body of the first run that wrote it: a run that stops before
    its completed row leaves a receipt whose times, steps and counts are its own, not
    those of the run that completes the ledger row."""
    return _completion_change(
        run.input,
        run.row,
        run.erasure_id,
        requested_at=run.requested_at,
        completed_at=completed_at,
        steps_completed=sorted(run.completed),
        census=census,
        reach=reach,
    )


def _completion_change(
    input: ErasureRequestInput,
    row: RequestRow,
    erasure_id: str,
    *,
    requested_at: datetime,
    completed_at: datetime,
    steps_completed: list[str],
    census: dict[str, int] | None,
    reach: Sequence[receipts.CopyReached] | None,
) -> governance_journal.Change:
    """`_receipt_change` of the erasure's fields, for a completion no run of its steps
    wrote too (`_complete_carried`)."""
    namespace, filed_on = _filed(input)
    reached = None if reach is None else [[r.store, r.rows, r.residue] for r in reach]
    return governance_journal.evidence_change(
        "erasure.receipt",
        erasure_id,
        org=input.org,
        namespace=namespace,
        filed_on=filed_on,
        body={
            "erasure_id": erasure_id,
            "scope_type": input.scope_type,
            **governance_journal.text_field("requester", input.requester),
            "urgency": input.urgency,
            "requested_at": iso_utc_ms(requested_at),
            "completed_at": iso_utc_ms(completed_at),
            "steps_completed": steps_completed,
            "residue": None if census is None else sum(census.values()),
            "mirror_marked": bool(row.get("mirror_marked")),
            "copies_reached": reached,
        },
        actor=audit_actor(row),
    )


async def begin_erasure(
    input: ErasureRequestInput, *, erasure_id: str | None = None, detail: str = ""
) -> tuple[ErasureRequestInput, RequestRow, str, datetime]:
    """Register a saga: normalise a `namespace_list` scope, write the
    `in_progress` checkpoint and the `erasure.started` audit row (a session saga's
    before the checkpoint, failing the request when it is not written). Returns what
    `run_saga` needs. Authorization is the caller's — `erasure.request`
    checks admin on the target first; `code.repo.remove` has
    already passed the transport's ADMIN gate on the namespace it retires, and
    `code.repo.remove_all` checks ADMIN on each branch's namespace. `erasure_id`:
    an id the caller generated to name the saga before it exists (a removal request
    taken for it), else a new one. `detail`: the ledger row's first `detail`: a speaker
    saga's (`speaker_saga.registered_detail`), or a namespace erasure's reach plan over the
    rows other namespaces hold labelled with an erased name (`label_reach.plan_detail`),
    which the saga's `label_reached.erase` step reads."""
    # A CLI process configured for another deployment's Postgres is refused here,
    # before the ledger row a recovery worker would later run.
    await pg.verify_deployment()
    erasure_id = erasure_id or str(uuid.uuid4())
    now = datetime.now(UTC).replace(tzinfo=None)
    if input.scope_type == "namespace_list":
        # An `external` already inside the scope_value object wins over the field
        # default, and the object keeps it for a resume.
        _external = parse_external_flag(input.scope_value, default=bool(input.external))
        input = input.model_copy(
            update={
                "external": _external,
                "scope_value": json.dumps(
                    {"namespaces": parse_namespace_list(input.scope_value), "external": _external}
                ),
            }
        )
    row = request_row_template(
        erasure_id=erasure_id,
        input=input,
        # Never '': that marks a row an older build wrote, which a resume names
        # after the resuming process.
        actor=writer_actor(input.requester) or "-",
        requested_at=now,
        attempts=1,
        reference=input.reference,
        detail=detail,
    )

    # Before the saga's first write, so a restore past this point erases the scope again.
    await governance_journal.record(_erasure_change(input, erasure_id, row["actor"]))
    session = input.scope_type == "session"
    try:
        if pg.enabled():
            # First, so a ClickHouse restore cannot lose an erasure ClickHouse never recorded.
            await erasure_pg_ledger.record(row)
        if session:
            # Before its checkpoint, so no session delete runs without a lasting record:
            # the ledger drops the saga's rows 7 days after its request, and
            # `loom restore-carry export` refuses a session this row names that no row of
            # its run, receipt or failed row, closes (`restore_carry._SESSIONS_OPEN`).
            await audit_started(input, row, erasure_id, erasure_id, strict=True)
        await checkpoint(
            row=row,
            status="in_progress",
            steps_completed=[],
            current_step=0,
        )
    except Exception:
        if pg.enabled():
            # The request fails: its open ledger row goes, or a reconcile after a
            # ClickHouse restore would find it and run an erasure its caller was told had
            # failed. Not marked ended: the checkpoint's insert may have landed, and a saga
            # the recovery worker then resumes records the row again (`run_saga`). The
            # delete follows whichever write raised: the ledger write is one statement
            # sent alone, which reports a commit whose answer was lost as not committed
            # (`pg.execute`).
            await _forget_ledger_row(input.org, erasure_id)
        raise

    if not session:
        await audit_started(input, row, erasure_id, erasure_id)
    return input, row, erasure_id, now


async def audit_started(
    input: ErasureRequestInput,
    row: RequestRow,
    erasure_id: str,
    run_id: str,
    *,
    strict: bool = False,
) -> None:
    """The `erasure.started` audit row of one run of the saga, `run_id`, which its receipt
    names too (`_audit_completed`): the first run's is the request's id. `strict` raises
    when it is not written."""
    emit = audit.emit_strict if strict else audit.emit
    await emit(
        event_type="erasure.started",
        org=input.org,
        namespace=audit_namespace(input.scope_type, input.scope_value),
        actor=row["actor"],
        subject={
            "erasure_id": erasure_id,
            "scope_type": input.scope_type,
            "scope_value": shown_scope(input.scope_type, input.scope_value),
            "requester": input.requester,
            "run": run_id,
        },
        request_id=erasure_id,
    )


# Detached sagas stay referenced until they finish — an asyncio task nothing holds can
# be collected mid-flight.
_DETACHED: set[asyncio.Task[Any]] = set()


def _detached_done(task: asyncio.Task[Any]) -> None:
    _DETACHED.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.warning("erasure: detached saga ended with %s: %s", type(exc).__name__, exc)


async def run_erasure_detached(
    input: ErasureRequestInput, *, erasure_id: str | None = None, detail: str = ""
) -> str:
    """Register the saga and run it in the background; the
    caller gets the erasure id at once. Every step checkpoints, so a process
    that dies mid-saga leaves an `in_progress` row the erasure_recovery worker
    resumes; `erasure.status` follows it. Used by `code.repo.remove` and
    `code.repo.remove_all`, whose caller is a maintainer clicking a button, not
    an operator waiting on a mutation. That caller has already retired the
    repository, so the registration waits for Postgres as background work does,
    up to the statement timeout, and only then answers 503 OVERLOADED. A saga
    that finds no long session free within that wait leaves its recorded row to
    erasure_recovery, which resumes it once the row is stale. Nor is the
    registration refused past the call's write deadline (`write_deadline`): a
    retry would find no repository to purge. The saga is held to it
    (`run_saga`). `erasure_id` and `detail` as `begin_erasure` takes them."""
    with pg.background_waits(), write_deadline.lifted():
        input, row, erasure_id, now = await begin_erasure(
            input, erasure_id=erasure_id, detail=detail
        )

    run = run_on_saga_session(
        lambda: run_saga(
            input=input,
            row=row,
            erasure_id=erasure_id,
            requested_at=now,
            previously_completed=set(),
            started=True,
        ),
        busy_log=f"erasure {erasure_id}: no long Postgres session free; left to recovery",
    )
    task = create_deferred_task(run, name=f"erasure-{erasure_id[:8]}")
    _DETACHED.add(task)
    task.add_done_callback(_detached_done)
    return erasure_id


async def _reopen_checkpointed_steps(
    org: str,
    erasure_id: str,
    previously_completed: set[str],
    residue: Mapping[str, Any] | str | None,
    census_scope: str,
) -> set[str]:
    """The checkpointed steps a run of the saga skips. The census always runs again: a
    run that stopped between it and the terminal row left no census on the ledger, so a
    resume that skipped it would complete without one. A user saga's rewrite of the
    user's name on other writers' documents always runs again too: the census counts a
    name under `documents.tombstone`, which rewrites none. So does the record of held
    documents: a hold placed since the last run makes a step that runs again skip a
    document no row waits for. A step that owns a table the last census found rows in
    runs again, and under Postgres its mark in the ledger row is dropped
    (`pg_ledger.unmark_steps`); `memory.refusals.delivered` runs again whenever
    `pg_memory.delete` does."""
    always = {"verify.residue", DOCUMENT_PEOPLE_STEP, HOLD_WAITS_STEP}
    completed = set(previously_completed) - always
    reopened = erasure_census.steps_to_reopen(residue, census_scope) & completed
    if reopened:
        log.warning(
            "erasure %s: re-opening %s — the last census found rows in tables these "
            "checkpointed steps own",
            erasure_id,
            sorted(reopened),
        )
        completed -= reopened
        marked = reopened & (PG_ONLY_STEPS | speaker_saga.SPEAKER_PG_STEPS)
        if pg.enabled() and marked:
            await erasure_pg_ledger.unmark_steps(org, erasure_id, sorted(marked))
    if "pg_memory.delete" not in completed:
        # Its rerun waits out the deliveries it removes again, and only the capture after it
        # finds what lands during that wait.
        completed.discard("memory.refusals.delivered")
    return completed


class MirrorMarkUnavailable(RuntimeError):
    """The scope's privacy mark could not be persisted: no census may count it."""


async def _mark_mirrored(row: RequestRow, scope: str | Sequence[str], completed: set[str]) -> None:
    if row.get("mirror_marked") or not any(
        is_mirror_name(ns) for ns in erasure_mutations.namespaces_of(scope)
    ):
        return
    # Failure paths must already be opaque if persisting the mark fails.
    row["mirror_marked"] = True
    try:
        if pg.enabled():
            await erasure_pg_ledger.record(row)
        await _checkpoint_running(row, completed)
    except Exception as e:  # no mirror count precedes its durable privacy mark
        raise MirrorMarkUnavailable from e


@dataclass
class _Run:
    """One run of the saga: its request, its ledger row, and what its steps leave for its
    answer and terminal rows."""

    input: ErasureRequestInput
    row: RequestRow
    erasure_id: str
    requested_at: datetime
    # The steps done: the checkpointed ones it does not run again, then each one it ends.
    completed: set[str]
    # What the census counts: the scope, a `namespace_list`'s names once parsed.
    scope_value: str | Sequence[str]
    # The id its start, receipt and failed row name (`audit_started`): the request's for
    # the run that follows `begin_erasure`, a fresh one for a run again. Never empty: a
    # receipt naming none is an older build's or an apply's (`restore_carry._SESSIONS_OPEN`).
    run_id: str
    # A run again of a saga the recovery worker abandoned (`run_saga`).
    resumes_abandoned: bool = False
    # Its `erasure.started` row is written (`run_saga`).
    started: bool = False
    # The session saga's latest row, the checkpoint `complete_session_carried` wrote or a
    # completed row of an apply: the run runs no step (`_run_steps`).
    carried: erasure_ledger.CarriedHead | None = None
    steps: list[_ErasureStepResult] = field(default_factory=list)
    # Filled by the verify step, or by the census tail after a step failed.
    verify: dict[str, Any] = field(default_factory=dict)
    # A speaker run that completed a step or recorded an item: its hand-off gives the
    # attempt back.
    progressed: bool = False


async def run_saga(
    *,
    input: ErasureRequestInput,
    row: RequestRow,
    erasure_id: str,
    requested_at: datetime,
    previously_completed: set[str],
    residue: Mapping[str, Any] | str | None = None,
    resumes_abandoned: bool = False,
    started: bool = False,
    answers_its_id: bool = False,
) -> ErasureRequestOutput:
    """Execute (or resume) the Saga. Recovery worker calls this too.

    `residue` is the last census over this saga's scope (the ledger's `residue` column,
    or a fresh count): the steps that own its tables are re-run even if
    `previously_completed` names them. A checkpoint is a claim that a step ran; the
    census is evidence of what it left. Without this, a saga an older build tombstoned
    would fail `verify.residue` on every resume, its tombstone steps checkpointed. A
    session saga's run from a checkpoint `complete_session_carried` wrote runs no step and
    no census (`_run_steps`).

    `resumes_abandoned`: a run again of a saga the recovery worker abandoned (`loom
    erasure-re-verify --resume`), whose row reads `in_progress` before any step runs.

    `started`: the run follows `begin_erasure`, which wrote the `erasure.started` row. A
    session saga's run otherwise writes its own before any step (`_run_steps`), or, from
    a checkpoint `complete_session_carried` wrote, only the receipt and the completed row,
    and after a completed row of the apply nothing.

    `answers_its_id`: a run that raises, such as when its own row could not be written,
    answers `in_progress` with the steps done so far. Its row stays open and
    erasure_recovery resumes it. Without it the error goes to the caller.

    A saga a call runs, in its handler or in a task it spawned, is held to the call's
    write deadline (`write_deadline`). Its steps are stopped `HANDOFF_BEFORE_DEADLINE_S`
    before it, as a recovery pass is stopped at its own deadline, and do not start with
    less left. The saga then answers `in_progress` with the steps done so far, and
    erasure_recovery resumes its row from the last checkpoint once the row is stale. A
    saga whose steps ended writes its terminal rows in the time left. A worker pass and a
    CLI command have no such deadline, except a speaker saga's, held to
    `speaker_saga.SPEAKER_RUN_S`; a speaker run that stops hands its row off at once
    (`_handed_off`), and the next recovery pass resumes it.
    """
    run = _Run(
        input=input,
        row=row,
        erasure_id=erasure_id,
        requested_at=requested_at,
        completed=set(previously_completed),
        scope_value=input.scope_value,
        resumes_abandoned=resumes_abandoned,
        started=started,
        run_id=erasure_id if started else str(uuid.uuid4()),
    )
    try:
        return await _run_to_its_answer(run, residue)
    except Exception as e:  # the answer names the recorded erasure
        if not answers_its_id:
            raise
        if isinstance(e, pg.STORE_NOT_NOW):
            log.warning("erasure %s: left to recovery: %s", erasure_id, error_summary(e))
        else:
            log.exception("erasure %s: its run raised; left to recovery", erasure_id)
        return _in_progress(run)


async def _run_to_its_answer(
    run: _Run, residue: Mapping[str, Any] | str | None
) -> ErasureRequestOutput:
    """`run_saga`'s steps up to the hand-off before the call's deadline, then its terminal
    rows."""
    left = write_deadline.left_s()
    handoff = write_deadline.HANDOFF_BEFORE_DEADLINE_S
    if left is None and run.input.scope_type == "speaker":
        left = speaker_saga.SPEAKER_RUN_S + handoff
    if left is not None and left <= handoff:
        if run.resumes_abandoned:
            return _not_resumed(run, residue)
        return await _handed_off(run)  # not started
    stop = asyncio.timeout(None if left is None else left - handoff)
    waiting_for_import = True
    try:
        async with stop:
            if not await import_guard.drained(run.input.org):
                if run.resumes_abandoned:
                    return _not_resumed(run, residue)
                return _in_progress(run)
            waiting_for_import = False
            error = await _run_steps(run, residue)
    except TimeoutError:
        if not stop.expired():
            raise  # the saga's own, not the hand-off
        if waiting_for_import and run.resumes_abandoned:
            return _not_resumed(run, residue)
        return await _handed_off(run)
    if error is None and run.carried is not None:
        return await _record_carried(run, run.carried)
    if error is None:
        return await _record_completed(run)
    if _held_by_another_run(error):
        log.info(
            "erasure %s: another run of the saga holds a claim; leaving the row to it",
            run.erasure_id,
        )
        return _in_progress(run)
    return await _record_failed(run, error)


def _not_resumed(run: _Run, residue: Mapping[str, Any] | str | None) -> ErasureRequestOutput:
    # Recovery cannot pick up an abandonment before the reopening checkpoint.
    counts = erasure_census.parse_residue(residue)
    return ErasureRequestOutput(
        erasure_id=run.erasure_id,
        status="failed",
        failure_reason="Erasure remains abandoned. Retry --resume when the import lease clears.",
        steps=[],
        requested_at=run.requested_at,
        steps_completed=sorted(run.completed),
        residue=counts,
        residue_count=sum(counts.values()),
    )


def _in_progress(run: _Run) -> ErasureRequestOutput:
    return ErasureRequestOutput(
        erasure_id=run.erasure_id,
        status="in_progress",
        steps=[],
        requested_at=run.requested_at,
        steps_completed=sorted(run.completed),
    )


async def _handed_off(run: _Run) -> ErasureRequestOutput:
    """A run stopped before its deadline. A speaker run writes one checkpoint that the
    recovery worker resumes at its next pass, whatever the row's age, and gives its attempt
    back when it progressed; another scope's row waits until it is stale."""
    log.warning(
        "erasure %s: stopped before its call's write deadline; left to recovery", run.erasure_id
    )
    if run.input.scope_type == "speaker":
        if run.progressed:
            run.row["attempts"] = max(0, int(run.row["attempts"]) - 1)
        await checkpoint(
            row=run.row,
            status="in_progress",
            steps_completed=sorted(run.completed),
            current_step=len(run.completed),
            failure_reason=SPEAKER_HANDED_OFF,
        )
    return _in_progress(run)


# The steps with a Postgres side: the authority's own, the replay answers' (a cache with a
# Postgres copy), the attribution opt-out adder's (the registry row it rewrites is a head),
# the audience bindings' accountable person's (the source registry rows it rewrites are
# heads) and the label reach's (the heads of other namespaces labelled with an erased name),
# which a Postgres restore undoes, and a speaker saga's that write through the memory and
# knowledge funnels or delete the runs' reads Postgres holds (`speaker.pg_reads`;
# `speaker.suppress` writes in ClickHouse only, and `speaker.receipts` deletes there, whose one
# Postgres write is the watermark move). Sagas of either authority run `idempotency.delete`,
# `namespaces.forget_optout_adder`, `knowledge_sources.forget_accountable` and
# `label_reach.STEP`, and none of the four marks the ledger row: each runs again after a
# restore of either store, the label reach's ClickHouse half finding what it took gone. A
# run again of an abandoned saga runs those its ledger row does not record (`_run_steps`); a
# reconcile after a restore replays them or takes them off a checkpoint
# (`erasure.app.replay`).
PG_STEPS = (
    PG_ONLY_STEPS
    | {
        "idempotency.delete",
        "namespaces.forget_optout_adder",
        "knowledge_sources.forget_accountable",
        label_reach.STEP,
    }
    | speaker_saga.SPEAKER_PG_STEPS
)


async def _run_steps(run: _Run, residue: Mapping[str, Any] | str | None) -> Exception | None:
    """`run_saga`'s steps, and the census after a step that failed: what a hand-off stops.
    Returns the failure that stopped the steps, None when they all ran, or when the
    apply's checkpoint stands for them (`run.carried`)."""
    input, row, erasure_id = run.input, run.row, run.erasure_id
    await pg.verify_deployment()  # a resumed saga too: refused before any step writes
    if run.resumes_abandoned and pg.enabled():
        # The erasure's record before this run's first write. Then the marks: a Postgres
        # step commits its mark with its writes or after its last one, before a checkpoint
        # names it, so one the ledger row does not record runs in this run, as do those
        # of `PG_STEPS` that mark nothing.
        await record_erasure_again(input, erasure_id, row["actor"])
        run.completed -= PG_STEPS - await erasure_pg_ledger.pg_steps(input.org, erasure_id)
    if pg.enabled():
        # A saga a process of the previous build registered has no Postgres ledger row,
        # and its Postgres steps would mark none (`steps_pg._mark_step`).
        await erasure_pg_ledger.record(row)
    # What the census tail counts if a step fails before `verify.residue`.
    census_scope = census_scope_type(input.scope_type)
    if input.scope_type == "session" and not run.started and not _IN_APPLY.get():
        # `complete_session_carried` may have checkpointed this saga as every step done,
        # under the apply's actor and with the census time it carries, and its receipt or
        # completed row did not land: the copy holds the saga's deletes and the turns
        # written to the session since that census, which a step would delete. A census
        # counts those turns, so no residue a run is given reopens a step here. The
        # checkpoint stands while it is the saga's latest row: a restore of another backup
        # replaces it, and a run of the saga writes over it. So does a completed row under
        # the apply's actor, a run's from it or the apply's own run's: the saga is done,
        # and a run listed before that row writes nothing. The latest row is read whatever
        # row the run resumes: the recovery worker lists without sequential consistency,
        # so a replica behind the apply's rows lists an earlier checkpoint. The receipt and
        # completed row are the apply's, as the checkpoint is. The apply's own run reads no
        # such row: the copy may hold an earlier apply's, of a run the record follows.
        if (head := await erasure_ledger.carried_head(input.org, erasure_id)) is not None:
            run.carried = head
            row["actor"], row["requested_at"] = head.actor, head.requested_at
            run.requested_at = head.requested_at
            return None
    run.completed = await _reopen_checkpointed_steps(
        input.org, erasure_id, run.completed, residue, census_scope
    )
    if input.scope_type == "session" and not run.started:
        # A run again deletes the turns written since the last one, and after the ledger's
        # rows leave, the audit log is its only record: a start before any step, which only
        # its own receipt or failed row closes (`restore_carry._SESSIONS_OPEN`). After the
        # reopen: a run that fails here leaves the reopened steps out of its failed row.
        try:
            await audit_started(input, row, erasure_id, run.run_id, strict=True)
        except Exception as e:  # noqa: BLE001 — the run's failure, retried as a step's
            log.warning("erasure %s: start not written: %s", erasure_id, error_summary(e))
            return ErasureStepError("audit.started", e)
        # Then its checkpoint, so the last checkpoint, which the recovery worker waits out,
        # follows every start: one not written fails the run before any step, and its
        # failed row follows the start.
        try:
            await _checkpoint_running(row, run.completed)
        except Exception as e:  # noqa: BLE001 — the run's failure, retried as a step's
            log.warning("erasure %s: checkpoint not written: %s", erasure_id, error_summary(e))
            return ErasureStepError("checkpoint", e)
    elif run.resumes_abandoned:
        # Its row reads abandoned until a checkpoint: the fences would miss this run.
        await _checkpoint_running(row, run.completed)
    # The saga id names every mutation this run submits,
    # so a resumed step finds its own pending mutation instead of adding one. A user
    # saga's row pins the person hashes its entity step and census key. Inside a worker
    # pass each wait for a mutation ends before the pass does (`pass_cut`).
    with (
        erasure_mutations.saga_scope(erasure_id),
        pass_cut(),
        erasure_mutations.recorded_scope(run.requested_at),
        governance_journal.journalled_by("erasure.request"),
        pinning_in(row) if input.scope_type == "user_id" else nullcontext(),
    ):
        try:
            if input.scope_type == "user_id":
                run.steps = await _saga_user_id(
                    input.org,
                    input.scope_value,
                    completed=run.completed,
                    row=row,
                    verify=run.verify,
                )
            elif input.scope_type == "namespace":
                run.steps = await _saga_namespace(
                    input.org,
                    input.scope_value,
                    completed=run.completed,
                    row=row,
                    verify=run.verify,
                )
            elif input.scope_type == "namespace_list":
                # One saga over a list of namespaces — every step
                # runs its predicate as `namespace IN (...)`, one mutation per
                # table.
                run.scope_value = parse_namespace_list(input.scope_value)
                run.steps = await _saga_namespace(
                    input.org,
                    run.scope_value,
                    completed=run.completed,
                    row=row,
                    verify=run.verify,
                    external=parse_external_flag(input.scope_value, default=bool(input.external)),
                )
            elif input.scope_type == "session":
                run.steps = await _saga_session(
                    input.org,
                    input.scope_value,
                    completed=run.completed,
                    row=row,
                    verify=run.verify,
                )
            elif input.scope_type == "speaker":
                run.steps = await _saga_speaker(
                    input.org,
                    input.scope_value,
                    completed=run.completed,
                    row=row,
                    verify=run.verify,
                    erasure_id=erasure_id,
                    on_progress=lambda: setattr(run, "progressed", True),
                )
            else:  # pragma: no cover — Pydantic enforces ScopeType
                raise ValueError(f"unsupported scope_type: {input.scope_type}")
        except Exception as e:
            if _held_by_another_run(e):
                return e
            # A backend that refused, timed out or dropped its connection is the
            # fail-closed path working: the recovery worker retries it, so log one line;
            # a traceback is for the unexpected case.
            cause = getattr(e, "cause", None)
            if isinstance(e, ErasureStepError) and (
                isinstance(cause, _TRANSIENT_FAILURES)
                or (cause is not None and pg.is_outage(cause))
            ):
                _log_transient_failure(erasure_id, e)
            else:
                log.exception("erasure %s failed mid-saga", erasure_id)
            # The census tail: the census runs whether or not the steps did, so a
            # step that fails ahead of `verify.residue` does not leave readable
            # residue under `residue_count = 0`. The tail fills the holder and
            # never replaces the step's error: the reason stays the step's, the
            # residue is evidence beside it.
            if not isinstance(getattr(e, "cause", e), MirrorMarkUnavailable):
                await _census_tail(
                    input.org,
                    census_scope,
                    run.scope_value,
                    run.verify,
                    row=row,
                    completed=run.completed,
                )
            return e
    return None


async def _record_failed(run: _Run, error: Exception) -> ErasureRequestOutput:
    """The failed row and audit row of a run whose steps `error` stopped."""
    input, row, erasure_id = run.input, run.row, run.erasure_id
    # What the requester reads: the step and `caller_text` of the cause; a failure outside
    # a step (a checkpoint's insert) is its `caller_text` alone. The text is in the log.
    reason = str(error) if isinstance(error, ErasureStepError) else caller_text(error)
    census = _census(run.verify)
    bucket = await _bucket_reach(run, census)
    completed_at = datetime.now(UTC).replace(tzinfo=None)
    reach = _reach(run, census, completed_at, bucket)
    row["detail"] = receipts.with_reach(row.get("detail", ""), reach, completed_at)
    # a wait on another's work or a pass that progressed, not a failure to count
    if _gives_back_attempt(error):
        row["attempts"] = max(0, int(row["attempts"]) - 1)
    await checkpoint(
        row=row,
        status="failed",
        steps_completed=sorted(run.completed),
        current_step=len(run.completed),
        failure_reason=reason,
        completed_at=completed_at,
        extra=_verify_columns(run.verify),
    )
    await audit.emit(
        event_type="erasure.failed",
        org=input.org,
        namespace=audit_namespace(input.scope_type, input.scope_value),
        actor=audit_actor(row),
        subject=audit_subject(
            row,
            {
                "erasure_id": erasure_id,
                "requester": input.requester,
                "error": reason[:512],
                "steps_completed": sorted(run.completed),
                # The run that stopped, whose start it closes (`audit_started`).
                "run": run.run_id,
            },
        ),
        request_id=erasure_id,
    )
    return ErasureRequestOutput(
        erasure_id=erasure_id,
        status="failed",
        steps=run.steps,
        requested_at=run.requested_at,
        completed_at=completed_at,
        residue_count=int(run.verify.get("count") or 0),
        residue={t: n for t, n in (run.verify.get("per_table") or {}).items() if n},
        verified_at=run.verify.get("verified_at"),
        census=census,
        copies_reached=_reach_out(reach),
        failure_reason=reason[:512],
        steps_completed=sorted(run.completed),
    )


async def _record_completed(run: _Run) -> ErasureRequestOutput:
    """The terminal rows of a run whose steps all ran: the webhook event, the governance
    receipt, the audit receipt, the rows of the erasures of its scope it ends the wait of
    (`_end_waits`), the completed row and the Postgres ledger row; then a speaker saga's
    removal requests. A refused governance receipt leaves the saga open
    (`_receipt_refused`)."""
    input, row, erasure_id = run.input, run.row, run.erasure_id
    # After the census and before the checkpoint: a crash in between reopens the saga,
    # which announces again under the same event id. The event names the erasure only,
    # never the user or a key.
    await webhooks.announce_erasure(
        input.org, _erased_namespaces(input.scope_type, run.scope_value), erasure_id
    )
    census = _census(run.verify)
    # The bucket's rules are read before the completion is stamped, and the stores the
    # run reached are judged at that stamp, which the receipts carry: the completed row
    # lands within the governance and audit receipts' inserts, the writes of the waits it
    # ends and its own (`restore_carry.margin`).
    bucket = await _bucket_reach(run, census)
    completed_at = datetime.now(UTC).replace(tzinfo=None)
    reach = _reach(run, census, completed_at, bucket)
    # Before the receipt and the completed row, so every erasure this run completes has its
    # record; one whose wait it ends (`_end_waits`) gets none from it. A run that stops in
    # between writes the same record id again, and the first body is kept.
    try:
        await governance_journal.record(_receipt_change(run, completed_at, census, reach))
    except GovernanceOutboxUnavailable as e:
        return await _receipt_refused(run, e)
    verified = run.verify.get("verified_at")
    # The ledger drops a saga's rows with its TTL, a session saga's 7 days after its
    # request, and then the receipt is its only record (`loom restore-carry export` reads
    # it): written before the completed row, one not written fails the run, which runs again.
    try:
        await _audit_completed(
            input,
            row,
            erasure_id,
            steps=run.steps,
            census=census,
            reach=reach,
            requested_at=run.requested_at,
            verified_at=verified,
            run_id=run.run_id,
        )
    except Exception as e:  # noqa: BLE001 — the run's failure, retried as a step's
        log.warning("erasure %s: receipt not written: %s", erasure_id, error_summary(e))
        return await _record_failed(run, ErasureStepError("audit.receipt", e))
    row["detail"] = receipts.with_reach(row.get("detail", ""), reach, completed_at)
    # The count state the request recorded, read again now its steps ran and stamped with
    # this completion: what decides which counts each reader is told.
    row["detail"] = await count_state.recorded_again(
        row["detail"], input.org, input.scope_type, input.scope_value, completed_at=completed_at
    )
    # Before the completed row: a read or the write of the waiting rows that fails here
    # leaves this erasure open, and its next run ends the waits. After that row no run
    # would.
    await _end_waits(run, completed_at)
    await checkpoint(
        row=row,
        status="completed",
        steps_completed=sorted(run.completed),
        current_step=99,
        completed_at=completed_at,
        extra=_verify_columns(run.verify),
    )
    if pg.enabled():
        await _complete_ledger_row(input.org, erasure_id, completed_at)

    # After the receipt: the requests the saga answers wait on it, never the other way.
    if input.scope_type == "speaker":
        await speaker_saga.after_saga(input.org, erasure_id)

    return ErasureRequestOutput(
        erasure_id=erasure_id,
        status="completed",
        steps=run.steps,
        requested_at=run.requested_at,
        completed_at=completed_at,
        residue_count=int(run.verify.get("count") or 0),
        residue={},
        verified_at=run.verify.get("verified_at"),
        census=census,
        copies_reached=_reach_out(reach),
        steps_completed=sorted(run.completed),
    )


def _erased_what_it_would(
    row: Mapping[str, Any], waiting: Mapping[str, Any], *, pin_required: bool
) -> bool:
    """Whether the run whose ledger row is `row` erased at least what the erasure of the
    same stored scope whose waiting row is `waiting` would: every person hash that row
    pins is one `row` pins, and that row holds no label reach plan or the plan `row`
    holds, compared as decoded JSON. False for a `detail` that is no JSON object or
    whose pin is no list, which shows neither, and with `pin_required` for a row that
    pins none."""
    detail = str(waiting.get("detail") or "")
    try:
        held = json.loads(detail) if detail else {}
    except ValueError:
        return False
    if not isinstance(held, dict):
        return False
    pinned = receipts.pinned_person_hashes(waiting)
    if pinned is None and (pin_required or receipts.PINNED_PERSON_HASHES in held):
        return False
    if not set(pinned or ()) <= set(receipts.pinned_person_hashes(row) or ()):
        return False
    plan = held.get(label_reach.PLAN_KEY)
    mine = receipts.key_of(str(row.get("detail") or ""), label_reach.PLAN_KEY)
    return plan is None or plan == mine


async def _end_waits(run: _Run, completed_at: datetime) -> None:
    """Write as completed at `completed_at` the erasures of the run's stored scope left
    waiting for `loom reconcile` that were requested no later than it and that it erased
    at least what they would (`_erased_what_it_would`): their rows refuse the intake the
    scope may reach, and nothing else of the deployment ends them. Under the Postgres
    authority a row also keeps waiting while its Postgres ledger row lists a shared head
    or a summary entry, which its own ClickHouse steps delete by and no other erasure
    reads, and a user's row while it pins no person hash, since its Postgres ledger row
    may hold a pin it lacks; each erasure ended is completed in the Postgres ledger, which
    the policy read lists there. Each gets an `erasure.completed` audit row under its own
    id that names this erasure. A run that stops after the write leaves that audit row
    unwritten and the Postgres row to the recovery pass: its next run no longer reads the
    row as waiting, and completes this erasure at a later time. An erasure whose id the
    write does not answer, its row having stopped waiting since the read, gets neither.
    None for a speaker erasure, which refuses no memory intake and whose saga owes its
    removal requests. A read or the write of the waiting rows that fails raises; a
    Postgres completion that fails is left to the recovery pass (`_complete_ledger_row`),
    and the audit write never raises."""
    input, row = run.input, run.row
    if input.scope_type == "speaker":
        return
    postgres = pg.enabled()
    ended: list[dict[str, Any]] = []
    for waiting in await erasure_ledger.waiting(
        input.org, input.scope_type, input.scope_value, until=run.requested_at
    ):
        if str(waiting["id"]) == run.erasure_id or not _erased_what_it_would(
            row, waiting, pin_required=postgres and input.scope_type == "user_id"
        ):
            continue
        if postgres and any(await erasure_pg_ledger.shared_erased(input.org, str(waiting["id"]))):
            continue
        ended.append(waiting)
    if not ended:
        return
    written = await erasure_ledger.end_waits(
        [(input.org, str(w["id"])) for w in ended], completed_at
    )
    for waiting in ended:
        if str(waiting["id"]) not in written:
            continue
        if postgres:
            await _complete_ledger_row(input.org, str(waiting["id"]), completed_at)
        await audit.emit(
            event_type="erasure.completed",
            org=input.org,
            namespace=audit_namespace(input.scope_type, input.scope_value),
            actor=audit_actor(row),
            subject={
                "erasure_id": str(waiting["id"]),
                "scope_type": input.scope_type,
                "scope_value": shown_scope(input.scope_type, input.scope_value),
                "requester": str(waiting["requester"]),
                "ended_by": run.erasure_id,
            },
            request_id=str(waiting["id"]),
        )


async def _receipt_refused(run: _Run, e: GovernanceOutboxUnavailable) -> ErasureRequestOutput:
    """Every step ran and the census found nothing, but the outbox refused the receipt:
    the saga answers `in_progress`, and the recovery worker completes it from the
    checkpoint written here once the row is stale. The attempt is given back, since an
    outage never abandons a deletion."""
    log.warning(
        "erasure %s: receipt refused, left to recovery: %s", run.erasure_id, error_summary(e)
    )
    run.row["attempts"] = max(0, int(run.row["attempts"]) - 1)
    await checkpoint(
        row=run.row,
        status="in_progress",
        steps_completed=sorted(run.completed),
        current_step=len(run.completed),
    )
    return _in_progress(run)


def _reach(
    run: _Run,
    census: dict[str, int] | None,
    completed_at: datetime,
    bucket: receipts.BucketReach | None,
) -> tuple[receipts.CopyReached, ...] | None:
    """The stores the run reached (`receipts.copies_reached`), from its census and steps;
    None with no complete census. What the document bucket does with an erased original
    is `bucket`, as `_bucket_reach` read it. A person's census counts only what is left,
    so every table it counts is named, with 0 when none is."""
    if census is None:
        return None
    scope = census_scope_type(run.input.scope_type)
    if scope == "speaker":
        census = dict.fromkeys(erasure_census.census_tables(scope), 0) | census
    return receipts.copies_reached(
        census,
        [(s.step, s.rows_affected) for s in run.steps],
        erasure_census.step_owners(scope),
        completed_at=completed_at,
        bucket=bucket,
        cache_ttl_s=ttl_cache.ENTRY_LIFE_MAX_S,
        mirrors=int(run.verify.get("mirrors") or 0),
    )


async def _bucket_reach(run: _Run, census: dict[str, int] | None) -> receipts.BucketReach | None:
    """What the document bucket does with an erased original, for `_reach`: a namespace
    scope's verify step left it; a run of a scope whose steps delete originals without it
    (a user's, whose deleted keys cannot be listed again, or a namespace's that stopped
    before that step) reads the bucket's rules here, once: the run keeps them where the
    verify step keeps its own, for the failed row of a receipt that was not written. A
    refused read of them is noted on the record, never a failure: the doctor's
    `document_bucket_lifecycle` line is the gate. None with no complete census, or when no
    bucket holds originals."""
    if census is None:
        return None
    bucket: receipts.BucketReach | None = run.verify.get("bucket")
    scope = census_scope_type(run.input.scope_type)
    if bucket is None and settings.document_s3_bucket and scope in _ORIGINALS_SCOPES:
        try:
            rules = await object_store.bucket_rules_async(
                settings.document_s3_bucket, object_store.root_prefix()
            )
            bucket = receipts.BucketReach(rules.versioned, rules.days, not rules.error)
        except Exception as e:  # noqa: BLE001 — a receipt's record never fails the erasure
            log.warning("erasure %s: bucket rules unread: %s", run.erasure_id, error_summary(e))
            bucket = receipts.BucketReach(False, None, False)
        run.verify["bucket"] = bucket
    return bucket


def _reach_out(reach: Sequence[receipts.CopyReached] | None) -> list[CopyReachedOut] | None:
    """The records as `erasure.request` answers them, each with its label."""
    if reach is None:
        return None
    return [CopyReachedOut.of(receipts.reach_entry(r)) for r in reach]


# Set while `loom restore-carry apply` runs or completes a saga in its own process, which
# runs with every other process stopped: its receipt says so (`restore_carry`), and closes
# the session starts before it (`restore_carry._SESSIONS_OPEN`). A run the recovery worker
# resumes from the apply's rows runs beside the deployment, and its receipt says nothing.
_IN_APPLY: ContextVar[bool] = ContextVar("erasure_in_restore_carry_apply", default=False)


@contextmanager
def restore_carry_apply() -> Iterator[None]:
    """The scope of `loom restore-carry apply`'s runs of sagas (`_IN_APPLY`)."""
    token = _IN_APPLY.set(True)
    try:
        yield
    finally:
        _IN_APPLY.reset(token)


async def _audit_completed(
    input: ErasureRequestInput,
    row: RequestRow,
    erasure_id: str,
    *,
    steps: list[_ErasureStepResult],
    census: dict[str, int] | None,
    reach: Sequence[receipts.CopyReached] | None,
    requested_at: datetime,
    verified_at: datetime | None,
    run_id: str,
) -> None:
    """The durable receipt: written whole (`receipts.audit_subject`) and cut for each
    caller who reads it (`failure_reason.caller_audit_subject`), since its counts take rows
    not every reader is served. Raises when its row is not written. The census is in it
    already, so of the stores reached it adds only those that are no census key: the
    noncurrent versions, the process caches and the mirrors. `verified_at` is when the
    census found the scope empty: a session's turns written after it stay
    (`restore_carry._erasure`). `run_id` names the run whose start it closes
    (`audit_started`); an apply's, which ran no step, names none. One the apply wrote in
    its own process says so (`restore_carry_apply`)."""
    extra = [
        receipts.reach_entry(r)
        for r in reach or ()
        if r.store in (receipts.NONCURRENT_RESIDUE, receipts.PROCESS_CACHES, receipts.MIRRORS)
    ]
    receipt: dict[str, Any] = {
        "erasure_id": erasure_id,
        "scope_type": input.scope_type,
        "scope_value": shown_scope(input.scope_type, input.scope_value),
        "requester": input.requester,
        # The ledger's row of it leaves, for a session's after 7 days.
        "requested_at": as_aware_utc(requested_at).isoformat(),
        "steps": [s.model_dump() for s in steps],
        # The copy of the receipt's counts that outlives the ledger row.
        "census": census,
        "reach_extra": extra,
        "verified_at": as_aware_utc(verified_at).isoformat() if verified_at else None,
        "run": run_id,
    }
    if _IN_APPLY.get():
        receipt["restore_carry"] = True
    await audit.emit_strict(
        event_type="erasure.completed",
        org=input.org,
        namespace=audit_namespace(input.scope_type, input.scope_value),
        actor=audit_actor(row),
        subject=audit_subject(row, receipt),
        request_id=erasure_id,
    )


async def complete_session_carried(
    input: ErasureRequestInput, row: RequestRow, erasure_id: str, verified_at: datetime
) -> None:
    """A session saga's receipt and completed row with no step run, for `loom
    restore-carry apply` on a copy later than its last census, which found the session
    empty at `verified_at`: the copy holds its deletes and the turns written since, which
    the saga kept. A run would delete those, and so would the recovery worker's resume of
    a checkpoint the copy holds, whose census reopens the steps. First a checkpoint of
    every step under `row`'s actor, the apply's, that carries `verified_at`: when the
    receipt or the completed row is not written, a run of the saga from that checkpoint
    writes them and runs no step (`run_saga`). The receipt is written before the
    completed row, as `_record_completed` writes it, and raises when it is not."""
    steps = sorted(SESSION_CARRIED_STEPS)
    await checkpoint(
        row=row,
        status="in_progress",
        steps_completed=steps,
        current_step=len(steps),
        extra={"verified_at": verified_at},
    )
    await _complete_carried(input, row, erasure_id, verified_at)


async def _complete_carried(
    input: ErasureRequestInput, row: RequestRow, erasure_id: str, verified_at: datetime
) -> datetime:
    """The governance receipt, the audit receipt, then the completed row, of a saga
    `complete_session_carried` checkpointed, which ran no step in this store, each written
    before the next, as `_record_completed` writes them: the row names every step and the
    census time; returns its `completed_at`. A refused governance receipt raises
    GovernanceOutboxUnavailable, and nothing after it is written."""
    requested = row["requested_at"]
    completed_at = datetime.now(UTC).replace(tzinfo=None)
    await governance_journal.record(
        _completion_change(
            input,
            row,
            erasure_id,
            requested_at=requested,
            completed_at=completed_at,
            steps_completed=_carried_steps(),
            census=None,
            reach=None,
        )
    )
    await _audit_completed(
        input,
        row,
        erasure_id,
        steps=[],
        census=None,
        reach=None,
        requested_at=requested,
        verified_at=verified_at,
        run_id="",
    )
    await checkpoint(
        row=row,
        status="completed",
        steps_completed=_carried_steps(),
        current_step=99,
        completed_at=completed_at,
        extra={"residue_count": 0, "residue": "{}", "verified_at": verified_at},
    )
    return completed_at


async def _record_carried(run: _Run, head: erasure_ledger.CarriedHead) -> ErasureRequestOutput:
    """The terminal rows of a run from a checkpoint `complete_session_carried` wrote: the
    receipt, the completed row and the Postgres ledger row, with no step, census or event.
    One not written leaves that checkpoint the saga's latest row, which the recovery
    worker's next pass runs from again: `carried_head` takes no failed row, and a run
    from one would count the session again and reopen the steps. After a completed row of
    the apply, none: the run is left to the one that wrote it."""
    if head.completed:
        log.info("erasure %s: an apply's completed row stands; nothing to write", run.erasure_id)
        return _in_progress(run)
    verified_at = head.verified_at
    try:
        completed_at = await _complete_carried(run.input, run.row, run.erasure_id, verified_at)
    except Exception as e:  # noqa: BLE001 — run again from the checkpoint
        log.warning(
            "erasure %s: carried completion not written: %s", run.erasure_id, error_summary(e)
        )
        pass_context.note_failure(e, "erasure.carried")
        return _in_progress(run)
    if pg.enabled():
        await _complete_ledger_row(run.input.org, run.erasure_id, completed_at)
    return ErasureRequestOutput(
        erasure_id=run.erasure_id,
        status="completed",
        steps=[],
        requested_at=run.requested_at,
        completed_at=completed_at,
        residue_count=0,
        residue={},
        verified_at=verified_at,
        steps_completed=_carried_steps(),
    )


def _carried_steps() -> list[str]:
    return sorted([*SESSION_CARRIED_STEPS, "verify.residue"])


async def _forget_ledger_row(org: str, erasure_id: str) -> None:
    """The open Postgres ledger row of a request whose registration failed, at its ledger
    write or its first checkpoint, deleted; never raises, since the request's own error is
    what it reports."""
    try:
        await erasure_pg_ledger.forget(org, erasure_id)
    except Exception as e:  # noqa: BLE001 — the request already fails with its own error
        log.warning(
            "erasure %s: ledger row of a failed request not closed: %s",
            erasure_id,
            error_summary(e),
        )


async def _complete_ledger_row(org: str, erasure_id: str, completed_at: datetime) -> None:
    """The Postgres ledger row marked completed, tried three times. A row left open is
    copied completed from ClickHouse's ledger by the recovery pass (`pg_ledger.backfill`),
    and a reconcile after a ClickHouse restore that finds the restored row completed
    completes it (`replay.requeue`)."""
    for attempt in range(3):
        try:
            await erasure_pg_ledger.complete(org, erasure_id, completed_at)
            return
        except Exception as e:  # noqa: BLE001 — the erasure is done; the pass copies the state
            log.warning(
                "erasure %s: ledger row not completed (attempt %d): %s",
                erasure_id,
                attempt + 1,
                error_summary(e),
            )
            if attempt < 2:
                await asyncio.sleep(0.5 * (attempt + 1))


async def _census_tail(
    org: str,
    scope_type: str,
    scope_value: str | Sequence[str],
    verify: dict[str, Any],
    *,
    row: RequestRow,
    completed: set[str],
) -> None:
    """Run the residue census after a step failure, filling `verify` as the step does
    (`verified_at` only when every store was counted, and the mirrors it reached), never
    raising: residue here is evidence on the failed row, not a second failure. A no-op once
    the verify step ran."""
    if verify:
        return
    mirrors = 0
    try:
        if scope_type == "speaker":
            run = await speaker_saga.start_run(org, str(row["id"]), str(scope_value), row)
            per_table: dict[str, int] = await speaker_saga.speaker_residue(run)
            unread: dict[str, Exception] = {}
        else:
            per_table, unread, mirrors = await _evidence_tail(
                org, scope_type, scope_value, row, completed
            )
    except Exception as e:  # noqa: BLE001 — the step's error is the reason; this is a footnote
        log.warning("erasure: census tail failed after a step failure: %s", error_summary(e))
        return
    for store, error in unread.items():
        log.warning("erasure: census tail could not read %s: %s", store, error_summary(error))
    verify["per_table"] = per_table
    verify["count"] = sum(per_table.values())
    verify["mirrors"] = mirrors
    if not unread:
        verify["verified_at"] = datetime.now(UTC).replace(tzinfo=None)


async def _evidence_tail(
    org: str,
    scope_type: str,
    scope_value: str | Sequence[str],
    row: RequestRow,
    completed: set[str],
) -> tuple[dict[str, int], dict[str, Exception], int]:
    """The census of a scope the evidence census counts: (counts, the stores unread, the
    mirrors reached), over the scope `erased_scope` expands, as the verify step counts."""
    spellings = await census_spellings(org, scope_type, scope_value)
    contact_keys = await census_contact_keys(org, scope_type, scope_value)
    async with erased_scope(org, scope_type, scope_value) as scope:
        mirrors = 0
        if scope_type == "namespace":
            await _mark_mirrored(row, scope, completed)
            mirrors = mirrors_reached(scope)
        per_table, unread = await erasure_census.evidence_census(
            org, scope_type, scope, spellings=spellings, contact_keys=contact_keys
        )
    return per_table, unread, mirrors


def verify_columns_from_output(out: ErasureRequestOutput | None) -> VerifyColumns:
    """The verify columns of a saga's returned output, for a checkpoint written
    by someone other than the saga (the recovery worker's terminal row): a census that
    found residue is kept even when it could not count every store (`census_kept`)."""
    if out is None or not census_kept(out.verified_at, out.residue_count):
        return {}
    return {
        "residue_count": out.residue_count,
        "verified_at": out.verified_at,
        "residue": json.dumps(out.residue, sort_keys=True),
        "census": _census_column(out.census),
    }


def _verify_columns(verify: dict[str, Any]) -> VerifyColumns:
    """erasure_requests columns from the verify holder; empty when no census ran (the
    census tail raised), or when it found nothing and left a store uncounted
    (`census_kept`)."""
    if not census_kept(verify.get("verified_at"), verify.get("count")):
        return {}
    return {
        "residue_count": int(verify.get("count") or 0),
        "verified_at": verify.get("verified_at"),
        "residue": json.dumps(
            {t: n for t, n in (verify.get("per_table") or {}).items() if n}, sort_keys=True
        ),
        "census": _census_column(_census(verify)),
    }


def _erased_namespaces(scope_type: str, scope_value: str | Sequence[str]) -> list[str] | None:
    """The namespaces an erasure webhook names; None for a user's erasure (every one), none
    for a session's, which erased no memory row; a speaker erasure's scope namespaces, or
    None (every one) when its stored scope cannot be read."""
    if scope_type == "user_id":
        return None
    if scope_type == "session":
        return []
    if scope_type == "speaker":
        try:
            return list(parse_speaker_scope(str(scope_value)).namespaces)
        except ValueError:
            return None
    return [scope_value] if isinstance(scope_value, str) else list(scope_value)


def _census_column(census: dict[str, int] | None) -> str:
    """The ledger's `census` text: '' for no receipt."""
    return json.dumps(census, sort_keys=True) if census is not None else ""


def _census(verify: dict[str, Any]) -> dict[str, int] | None:
    """Every count of a census that counted every store, the rebuild copies folded
    into one key; None when a store went uncounted (`verified_at` unset)."""
    if verify.get("verified_at") is None:
        return None
    return fold_census({str(t): int(n) for t, n in (verify.get("per_table") or {}).items()})


async def _do_step(
    *,
    step_name: str,
    step_fn: Callable[[], Awaitable[int]],
    completed: set[str],
    row: RequestRow,
    stub: bool = False,
) -> _ErasureStepResult:
    """Run one Saga step unless it's already in `completed`; checkpoint after.

    `step_fn` returns rows_affected; `stub` marks an unconfigured backend's
    step, whose 0 is noted as such.
    """

    if step_name in completed:
        return _ErasureStepResult(
            step=step_name,
            rows_affected=0,
            notes="skipped (resumed from checkpoint)",
        )
    # On exception, propagate so the saga wrapper records `failed` with the green steps
    # preserved — recovery resumes past them without re-doing them. Named after the
    # step: the reason on the ledger says which step stopped the saga, whatever the
    # cause's own message.
    try:
        # An erasure is asked by an administrator and by law: it takes a protected memory.
        with erasure_mutations.step_scope(step_name), protection.exempt("erasure"):
            n = await step_fn()
    except HoldsUnreadable as e:
        # Unread holds keep every document: the step is not done, and runs again.
        unread = HoldsUnreadableError(unreadable_message("holds"))
        raise ErasureStepError(step_name, unread) from e
    except Exception as e:
        raise ErasureStepError(step_name, e) from e
    notes = ""
    if stub and n == 0:
        notes = "stub: not configured"
    result = _ErasureStepResult(step=step_name, rows_affected=n, notes=notes)
    completed.add(step_name)
    await _checkpoint_running(row, completed)
    return result


async def _saga_user_id(
    org: str,
    user_id: str,
    *,
    completed: set[str],
    row: RequestRow,
    verify: dict[str, Any] | None = None,
) -> list[_ErasureStepResult]:
    verify = verify if verify is not None else {}
    results: list[_ErasureStepResult] = []

    async def _step(name: str, fn: Callable[..., Awaitable[int]], *args: Any, **kw: Any) -> None:
        results.append(
            await _do_step(
                step_name=name, step_fn=lambda: fn(*args), completed=completed, row=row, **kw
            )
        )

    # Before any step: `personal.retire` unties the user's emails in the directory, and the
    # entity step and every census key the person hashes pinned here.
    await pin_person_hashes(org, user_id, row, completed)

    # A user erasure mutates rows in every namespace of the org; the write
    # marks' views see inserts only. Mark the org as moved first so no
    # precedent answer is served past this point without a fresh retrieval.
    # Best-effort: not a saga step, never blocks erasure.
    from server.core import namespace_write_marks as _marks

    await _marks.bump(org, _marks.ORG_WIDE, "erasure")

    steps = dict(authority_steps(USER_STEPS))
    people = steps.pop(DOCUMENT_PEOPLE_STEP)  # held back: run after the backends
    # Held back behind the rewrite; a ClickHouse-authority saga's step alone.
    copy = steps.pop("authority_copy.forget", None)
    for name, fn in steps.items():
        if name in DOCUMENT_STEPS and name != "chunk_vectors.drop":
            await _step(name, _beside_holds_by_user, fn, org, user_id)
        else:
            await _step(name, fn, org, user_id)
    # The deletes write no mark: one after the last of them, so a stored answer retrieved
    # before this point is not served without a fresh retrieval.
    await _marks.bump(org, _marks.ORG_WIDE, "erasure")

    # External backends fail closed: they raise ErasureBackendError on a
    # transient failure and return 0 only for "nothing to erase". `_do_step`
    # lets the exception propagate, so the saga is recorded `failed` with the
    # failed step left out of `completed` for an idempotent retry.
    for backend in erasure_backends.all_backends():
        await _step(
            f"{backend.name}.delete_user",
            backend.delete_user_id,
            org,
            user_id,
            stub=isinstance(backend, StubBackend),
        )
    # The user's name on other writers' documents, after the deletes and the external
    # backends and before the record of held documents and the census: the step fails
    # while a name is still stored, and no delete of a store that serves waits behind it.
    await _step(DOCUMENT_PEOPLE_STEP, _beside_holds_by_user, people, org, user_id)
    # The user's namespaces out of a pre-copy, after the rewrite: a pass that copies
    # between the two then copies the rewritten name. A run that stops before this
    # leaves the copy, which serves no read, as it was, and the next run reaches it.
    if copy is not None:
        await _step("authority_copy.forget", copy, org, user_id)
    # The held documents the steps skipped, kept until their holds are released.
    await _step(
        HOLD_WAITS_STEP,
        _record_waits,
        org,
        "user_id",
        user_id,
        row,
    )
    # Verified forgetting: the census is the last step, after the name rewrite, which
    # fails on a name still stored, and the record of held documents.
    await _step("verify.residue", _step_verify_residue, org, "user_id", user_id, verify)
    return results


async def _beside_holds_by_user(
    fn: Callable[[str, str], Awaitable[int]], org: str, user_id: str
) -> int:
    return await beside_holds(org, "user_id", user_id, lambda: fn(org, user_id), user_id=user_id)


async def _record_waits(
    org: str, scope_type: str, scope: str | Sequence[str], row: RequestRow
) -> int:
    stored = str(row.get("scope_type") or scope_type)
    return await record_held_waits(
        org,
        stored,
        scope,
        erasure_id=str(row.get("id") or ""),
        reference=str(row.get("reference") or ""),
    )


async def _saga_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    completed: set[str],
    row: RequestRow,
    verify: dict[str, Any] | None = None,
    external: bool = True,
) -> list[_ErasureStepResult]:
    verify = verify if verify is not None else {}
    results: list[_ErasureStepResult] = []

    async def _step(name: str, fn: Callable[..., Awaitable[int]], *args: Any, **kw: Any) -> None:
        results.append(
            await _do_step(
                step_name=name, step_fn=lambda: fn(*args), completed=completed, row=row, **kw
            )
        )

    async def _marked(fn: Callable[..., Awaitable[int]]) -> int:
        async with erased_scope(org, "namespace", namespace) as scope:
            await _mark_mirrored(row, scope, completed)
            return await fn(org, scope)

    def _held(fn: Callable[..., Awaitable[int]]) -> Callable[..., Awaitable[int]]:
        async def run(o: str, scope: str | Sequence[str]) -> int:
            return await beside_holds(o, "namespace", scope, lambda: fn(o, scope))

        return run

    # The deletes write no mark: the org is marked as moved before the first step, so a
    # stored answer retrieved before this point is not served without a fresh retrieval.
    from server.core import namespace_write_marks as _marks

    await _marks.bump(org, _marks.ORG_WIDE, "erasure")
    # Before the sources retire: what each table and push source's owner is told.
    await _step(
        owner_notices.CAPTURE_STEP,
        _marked,
        lambda o, scope: owner_notices.capture_namespace(o, scope, row),
    )
    with label_reach.request_scope(row):
        for name, fn in authority_steps(NAMESPACE_STEPS):
            if name == MEDIA_JOBS_CUT and name not in completed and completed & JOB_DELETE_STEPS:
                continue  # resumed past the jobs' delete: no count rather than a false 0
            if name in DOCUMENT_STEPS and name != "chunk_vectors.drop":
                await _step(name, _marked, _held(fn))
            else:
                await _step(name, _marked, fn)
    # And after the last delete, for a stored answer retrieved while the steps ran.
    await _marks.bump(org, _marks.ORG_WIDE, "erasure")
    # Once Loom's own deletes are done, the outbox's among them: each owner told, and what
    # was sent checkpointed even when the call's deadline stops the step. The external
    # backends below hold no source copies.
    await _step(
        owner_notices.NOTIFY_STEP,
        owner_notices.notify_namespace,
        org,
        row,
        lambda: _checkpoint_running(row, completed),
    )

    # External backends fail closed — see _saga_user_id. A namespace_list erasure may
    # run loom-only (`external=false`): the backends erase per namespace — Langfuse
    # looks up traces by tag, ClickStack counts then mutates each OTel table — and a
    # 200-namespace GC of throwaway bench namespaces is not what they are for.
    if not external:
        log.info(
            "erasure: external backends skipped for a loom-only namespace_list saga "
            "(%d namespaces)",
            len(erasure_mutations.namespaces_of(namespace)),
        )
    for backend in erasure_backends.all_backends() if external else []:

        async def _delete_each(b: ExternalEraseBackend = backend) -> int:
            return await erasure_backends.delete_namespaces(
                b, org, erasure_mutations.namespaces_of(namespace)
            )

        await _step(
            f"{backend.name}.delete_namespace",
            _delete_each,
            stub=isinstance(backend, StubBackend),
        )
    # The held documents the steps skipped, kept until their holds are released.
    await _step(
        HOLD_WAITS_STEP,
        _marked,
        lambda o, ns: _record_waits(o, "namespace", ns, row),
    )
    # Verified forgetting: the census is the last step and the
    # only one that can fail the saga on its own evidence.
    await _step(
        "verify.residue",
        _marked,
        lambda o, ns: _step_verify_residue(o, "namespace", ns, verify, row),
    )
    return results


async def _saga_speaker(
    org: str,
    scope_value: str,
    *,
    completed: set[str],
    row: RequestRow,
    verify: dict[str, Any],
    erasure_id: str,
    on_progress: Callable[[], None],
) -> list[_ErasureStepResult]:
    """A speaker saga's steps under its claim, one run at a time, with a heartbeat that
    keeps the row fresh while a step outlives the stale threshold. Every checkpoint
    carries the run's `detail`."""
    results: list[_ErasureStepResult] = []
    async with speaker_saga.saga_claim(org, erasure_id):
        run = await speaker_saga.start_run(
            org, erasure_id, scope_value, row, on_progress=on_progress
        )

        async def save() -> None:
            row["detail"] = json.dumps(run.detail, sort_keys=True, separators=(",", ":"))
            await checkpoint(
                row=row,
                status="in_progress",
                steps_completed=sorted(completed),
                current_step=len(completed),
            )

        run.save = save
        steps: list[tuple[str, Callable[[], Awaitable[int]]]] = [
            (name, functools.partial(fn, run)) for name, fn in speaker_saga.SPEAKER_STEPS
        ]
        # Once its documents are rewritten and removed: each owner told.
        steps.append((owner_notices.CAPTURE_STEP, lambda: owner_notices.capture_speaker(run)))
        steps.append((owner_notices.NOTIFY_STEP, lambda: owner_notices.notify_speaker(run)))
        steps.append(("verify.residue", lambda: speaker_saga.step_verify(run, verify)))
        async with speaker_saga.beating(save):
            for name, fn in steps:
                done = name in completed
                results.append(
                    await _do_step(step_name=name, step_fn=fn, completed=completed, row=row)
                )
                if not done:
                    on_progress()
    return results


async def _saga_session(
    org: str,
    scope_value: str,
    *,
    completed: set[str],
    row: RequestRow,
    verify: dict[str, Any],
) -> list[_ErasureStepResult]:
    """One session's raw turns, thread and extraction jobs: its steps, the Postgres
    authority's own only under that authority, then the census. No external backend holds
    a session's turns (`SESSION_STEPS`)."""
    session = parse_session_scope(scope_value)
    results: list[_ErasureStepResult] = []

    async def _step(name: str, fn: Callable[..., Awaitable[int]], *args: Any) -> None:
        results.append(
            await _do_step(step_name=name, step_fn=lambda: fn(*args), completed=completed, row=row)
        )

    for name, fn in authority_steps(SESSION_STEPS):
        await _step(name, fn, org, session.namespace, session.session_id)
    await _step("verify.residue", _step_verify_residue, org, "session", scope_value, verify)
    return results

"""knowledge.source.worker.claim and knowledge.source.worker.commit: a worker subject
opens and closes one turn of one document source assigned to it.

A worker beside an account host has no listener, and the server holds no credential for
it, so the worker asks for work. `claim` answers the caller's source that has been due
longest and takes the source's turn lease, the one a native sync turn of the name would
hold, for the turn's whole bound; `commit` records progress and, with `done`, the outcome
that schedules the next turn (`domain.source_worker_schedule`). No document moves here.

Both ops require the assignment: the caller is a service account calling as itself whose
subject is the row's `worker_subject`. Anyone else is answered as for a source that does
not exist: `none` by claim, CLAIM_LOST by commit. A claim needs nothing more; a commit
names its namespace, so the transport requires the writer role there first.

A claim is `w1.<row version>.<32 random bytes>`. Only its SHA-256 is kept, as the holder
of the lease row and, beside the row version, as the state's `turn`. A turn ends by its
last commit, by its age (the lease's TTL, never renewed), and by any rewrite of the
registry row, which changes the version the claim names.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import math
import secrets
from datetime import datetime
from typing import Any, NamedTuple

from server.auth import agents
from server.auth.context import current_auth, current_caller
from server.core import leases
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import ClaimLostError, ValidationError
from server.core.ratelimit import admit_route
from server.core.shielded import finish_cleanup, shielded
from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerAttention,
    KnowledgeSourceWorkerClaimInput,
    KnowledgeSourceWorkerClaimOutput,
    KnowledgeSourceWorkerCommitInput,
    KnowledgeSourceWorkerCommitOutput,
    KnowledgeSourceWorkerItem,
    KnowledgeSourceWorkerTurn,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    AssignedSourceRefused,
    decode_assigned_source,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as store
from server.observability.traffic_class import current_traffic_class
from server.settings import settings

log = logging.getLogger(__name__)

_CLAIM_FORM = "w1"
ATTENTION_MAX = 8  # not a setting: the claim op's wire contract
MIN_RETRY_SECONDS = 15  # not a setting: the claim op's wire contract


def _worker_subject(org: str) -> str:
    """The subject of a service account calling as itself in `org`; '' for a call with no
    auth context, a token acting for another subject or pinned to a reader, and any
    other caller."""
    auth = current_auth()
    if (
        auth is None
        or not auth.is_service_account
        or auth.impersonated_by
        or auth.read_user_id
        or auth.reads_as_creator
        or auth.org != org
    ):
        return ""
    return auth.subject or ""


def _holder(claim: str) -> str:
    """The turn lease's holder for `claim`: its digest, never the claim."""
    return "ws:" + hashlib.sha256(claim.encode("utf-8")).hexdigest()


def _new_claim(version: int) -> str:
    nonce = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    return f"{_CLAIM_FORM}.{version}.{nonce}"


def _claimed_version(claim: str) -> int | None:
    """The row version a claim names; None for text that is no claim."""
    form, _, rest = claim.partition(".")
    version, _, nonce = rest.partition(".")
    if form != _CLAIM_FORM or not version.isdecimal() or not nonce:
        return None
    return int(version)


def _turn_id(version: int, holder: str) -> str:
    """A turn as the sync state names it: the row version it runs on and its holder."""
    return f"{version}.{holder}"


def _lost() -> ClaimLostError:
    return ClaimLostError("the claim is not current; claim the source's next turn")


class _Due(NamedTuple):
    src: KnowledgeSource
    config: AssignedSourceConfig
    items: tuple[AssignedItem, ...]
    state: schedule.TurnState


async def handle_knowledge_source_worker_claim(
    input: KnowledgeSourceWorkerClaimInput,
) -> KnowledgeSourceWorkerClaimOutput:
    idle = int(settings.knowledge_source_sync_interval_seconds)
    subject = _worker_subject(input.org)
    home = agents.home_of(subject) if subject else ""
    if not home:
        return KnowledgeSourceWorkerClaimOutput(status="none", retry_after_s=idle)
    # A claim names no namespace, so the transport draws no bucket for it: the poll's
    # buckets are drawn here, on the caller's home, before the first read.
    admit_route(
        "knowledge.source.worker.claim",
        home,
        org=input.org,
        actor=subject,
        traffic_class=current_traffic_class(),
    )
    with sequential_reads():  # a registration another replica just wrote is the current one
        rows = await store.assigned_to(
            input.org, home, subject, limit=int(settings.knowledge_sources_max_per_namespace)
        )
        states = await store.read_states(input.org, home, [row.name for row in rows])
    now = utc_now()
    due: list[_Due] = []
    waiting: list[KnowledgeSourceWorkerAttention] = []
    next_due: datetime | None = None

    def claimable(found: _Due) -> bool:
        """Whether `found` may start a turn now; one that may not is counted among the
        sources that wait for a person, or towards the earliest due time."""
        nonlocal next_due
        src, config, _items, state = found
        if schedule.needs_person(state, src.version):
            waiting.append(
                KnowledgeSourceWorkerAttention(
                    namespace=src.namespace, name=src.name, status=state.status, reason=state.reason
                )
            )
            return False
        at = schedule.due_at(
            state, version=src.version, interval=source_ops.assigned_interval(config), now=now
        )
        if at > now:
            next_due = at if next_due is None else min(next_due, at)
            return False
        return True

    for src in rows:
        try:
            config, items = decode_assigned_source(src)
        except AssignedSourceRefused:
            continue
        if (
            config.paused
            or config.reader not in input.readers
            or config.profile_digest not in input.profile_digests
        ):
            continue
        detail = domain.json_object((states.get(src.name) or {}).get("detail", ""))
        found = _Due(src, config, items, schedule.turn_state(detail))
        if claimable(found):
            due.append(found)
    # The turn that ended longest ago first, so a busy source hides no other.
    for found in sorted(due, key=lambda d: d.state.turn_ended_at):
        src = found.src
        claim = await _take(src)
        if not claim:
            continue
        lease_name = domain.turn_lease_name(src.org, src.namespace, src.name)
        # Another replica of the caller may have ended the source's turn between the
        # read above and the lease: the state read under the lease decides whether a
        # turn starts, and is the one the answer is built from.
        try:
            stored = await source_ops._read_state(src)
        except BaseException:
            # Nobody was told this claim: its lease is given back, to the end even when
            # the request was cancelled.
            await finish_cleanup(
                _release(lease_name, _holder(claim)), name="knowledge.source.worker.claim.release"
            )
            raise
        fresh = found._replace(
            state=schedule.turn_state(domain.json_object(stored.get("detail", "")))
        )
        if claimable(fresh):
            return _claimed(fresh, claim, now)
        # No longer due, and nobody was told this claim: a request cancelled here still
        # gives the lease back.
        await shielded(
            _release(lease_name, _holder(claim)), name="knowledge.source.worker.claim.release"
        )
    retry = idle
    if next_due is not None:
        retry = max(MIN_RETRY_SECONDS, min(idle, math.ceil((next_due - now).total_seconds())))
    return KnowledgeSourceWorkerClaimOutput(
        status="none", retry_after_s=retry, attention=waiting[:ATTENTION_MAX]
    )


async def _take(src: KnowledgeSource) -> str:
    """A claim of `src`'s turn, taken now, or '' while the source is being retired or
    another holder keeps its turn lease. The lease lives for the turn's whole bound and
    is never renewed."""
    with sequential_reads():
        # Queued before the row goes inactive: a removal in progress starts no turn.
        if await source_ops._retirement_pending(src):
            return ""
    claim = _new_claim(src.version)
    # An attempt that failed or was cancelled may have landed: `take` deletes a key
    # nobody was told of.
    lease = await leases.take(
        domain.turn_lease_name(src.org, src.namespace, src.name),
        ttl_s=float(settings.knowledge_source_sync_max_pass_seconds),
        holder=_holder(claim),
    )
    return claim if lease is not None else ""


def _claimed(found: _Due, claim: str, now: datetime) -> KnowledgeSourceWorkerClaimOutput:
    src, config, items, state = found
    # A cursor is the registration's it was stored for: another row version starts over.
    same = state.turn.startswith(f"{src.version}.")
    return KnowledgeSourceWorkerClaimOutput(
        status="claimed",
        claim=claim,
        turn_ends_in_s=int(settings.knowledge_source_sync_max_pass_seconds),
        source=KnowledgeSourceWorkerTurn(
            namespace=src.namespace,
            name=src.name,
            source_id=src.source_id,
            reader=config.reader,
            ref=config.ref,
            generation=config.generation,
            profile_digest=config.profile_digest,
            selection=config.selection,
            changed_since=config.changed_since,
            items=[KnowledgeSourceWorkerItem(id=item.id) for item in items],
            full=schedule.full(
                state,
                version=src.version,
                full_interval=int(settings.knowledge_source_sync_full_interval_seconds),
                now=now,
            ),
            checkpoint=state.checkpoint if same else "",
            remaining_documents=config.max_documents,
        ),
    )


class Turn(NamedTuple):
    """A proved turn: the registry row read fresh, its assignment, the turn's holder and
    when its lease was taken (None for a turn already recorded as ended)."""

    src: KnowledgeSource
    config: AssignedSourceConfig
    holder: str
    claimed_at: datetime | None
    # The stored sync state, read with the row.
    stored: dict[str, str]


async def current(
    org: str, namespace: str, name: str, claim: str, *, ended_ok: bool = False
) -> Turn:
    """Prove `claim` is the current turn of the caller's source, in order: the caller
    rule; the row read fresh still names the caller and has the version inside the
    claim; one read of the lease row shows the claim's digest holds it and the hold has
    not lapsed. Any failure: CLAIM_LOST, and a row that is gone or has another version
    also releases the lease.
    `ended_ok`: a turn the state records as ended by this claim passes without its
    lease, which its last commit released. The caller holds `sources_lease`, so no
    rewrite of the row lands between this proof and the caller's write."""
    subject = _worker_subject(org)
    version = _claimed_version(claim)
    if not subject or version is None:
        raise _lost()
    holder = _holder(claim)
    lease_name = domain.turn_lease_name(org, namespace, name)
    with sequential_reads():
        src = await store.get_source(org, namespace, name)
        if src is None or src.version != version:
            # The row the claim names is gone or rewritten: its turn ended. The release
            # is keyed by the claim's digest, so it frees no lease another claim holds.
            await _release(lease_name, holder)
            raise _lost()
        if not domain.is_assigned(src) or src.worker_subject != subject:
            raise _lost()
        try:
            config, _items = decode_assigned_source(src)
        except AssignedSourceRefused:
            raise _lost() from None
        stored = await source_ops._read_state(src)
    state = schedule.turn_state(domain.json_object(stored.get("detail", "")))
    if ended_ok and state.turn == _turn_id(version, holder) and state.turn_done:
        return Turn(src, config, holder, None, stored)
    try:
        row = await store.turn_holder(lease_name)
    except Exception as e:  # noqa: BLE001 — an unreadable lease row proves no turn
        log.warning("knowledge.source.worker: the turn lease read failed: %s", type(e).__name__)
        raise _lost() from None
    if row is None or row.holder != holder or row.stale:
        raise _lost()
    return Turn(src, config, holder, row.acquired_at, stored)


async def _release(lease_name: str, holder: str) -> None:
    """Give the turn lease up; a failure leaves it to expire by its TTL."""
    try:
        await store.release_turn(lease_name, holder)
    except Exception as e:  # noqa: BLE001 — the lease expires by its TTL
        log.warning("knowledge.source.worker: the turn lease release failed: %s", type(e).__name__)


def _next_due_s(after: dict[str, Any], version: int, interval: int, now: datetime) -> int:
    state = schedule.turn_state(after)
    if schedule.needs_person(state, version):
        return int(settings.knowledge_source_sync_interval_seconds)
    wait = schedule.due_at(state, version=version, interval=interval, now=now) - now
    return max(0, math.ceil(wait.total_seconds()))


async def handle_knowledge_source_worker_commit(
    input: KnowledgeSourceWorkerCommitInput,
) -> KnowledgeSourceWorkerCommitOutput:
    if input.error and input.error not in schedule.ERROR_CODES:
        raise ValidationError(f"error: '' or one of {', '.join(schedule.ERROR_CODES)}")
    if len(input.checkpoint.encode("utf-8")) > schedule.MAX_CHECKPOINT_BYTES:
        raise ValidationError(f"checkpoint: at most {schedule.MAX_CHECKPOINT_BYTES} bytes")
    name = domain.normalize_name(input.name)
    async with source_ops.sources_lease(input.org, input.namespace):
        turn = await current(input.org, input.namespace, name, input.claim, ended_ok=True)
        src = turn.src
        lease_name = domain.turn_lease_name(src.org, src.namespace, src.name)
        answer = KnowledgeSourceWorkerCommitOutput(status="ok", source_id=src.source_id)
        detail = domain.json_object(turn.stored.get("detail", ""))
        state = schedule.turn_state(detail)
        turn_id = _turn_id(src.version, turn.holder)
        now = utc_now()
        interval = source_ops.assigned_interval(turn.config)
        if turn.claimed_at is None:
            # The turn's last commit landed and this is its retry: the release is too,
            # and the answer names the next turn as the first one did.
            await _release(lease_name, turn.holder)
            answer.next_due_s = _next_due_s(detail, src.version, interval, now)
            return answer
        if state.turn == turn_id and input.seq <= state.turn_seq:
            return answer  # a replay: an older commit moves nothing back
        if state.status == schedule.REVOKED and state.decided_version == src.version:
            raise _lost()  # no commit clears `revoked`: only a new row version does
        after = dict(detail)
        if input.done:
            after = schedule.ended(
                detail,
                version=src.version,
                listing=input.listing,
                error=input.error,
                interval=interval,
                full_interval=int(settings.knowledge_source_sync_full_interval_seconds),
                claimed_at=turn.claimed_at,
                now=now,
            )
        after.update(
            checkpoint=input.checkpoint,
            turn=turn_id,
            turn_seq=input.seq,
            turn_done=input.done,
            counts=input.counts.model_dump(),
        )
        await store.write_state(
            src.org,
            src.namespace,
            src.name,
            state_value=turn.stored.get("state_value", ""),
            detail=after,
        )
        if input.done:
            await _release(lease_name, turn.holder)
            answer.next_due_s = _next_due_s(after, src.version, interval, now)
    return answer


def worker_commit_audit_subject(
    input: KnowledgeSourceWorkerCommitInput, response: Any
) -> dict[str, Any]:
    """Which source's turn a worker subject committed and how it ended: never the claim
    or the checkpoint."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "name": domain.normalize_name(input.name),
        "source_id": response["source_id"],
        "worker_subject": current_caller()[0],
        "done": input.done,
        "listing": input.listing,
        "error": input.error,
        "counts": input.counts.model_dump(),
    }


__all__ = [
    "Turn",
    "current",
    "handle_knowledge_source_worker_claim",
    "handle_knowledge_source_worker_commit",
    "worker_commit_audit_subject",
]

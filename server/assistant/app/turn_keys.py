"""A request's turn key: one answer per key across replicas.

While an answer with the key runs, it holds the key's lease in the deployment's lease
store (`server.core.leases`), renewed until the answer ends, so a second request with the
key on any replica is refused `running` with the first answer's run id. An answer that
completed leaves a marker under the key in the idempotency store
(`idempotency.record_marker`) for `assistant_turn_key_window_s`, which refuses a request
within that window as `completed`: a streamed answer once its checks passed, a whole one
once its response was delivered (`complete`). An answer that failed, was cancelled, lost
its client or was withheld leaves none, so the key runs again.

A claim store that cannot answer runs the answer anyway, reported as
`turn_key_checked: false` and counted: refusing would lose the question, while a duplicate
costs one more answer (docs/architecture/assistant.md, "Turn keys").
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, NoReturn

from server.assistant.app.agent import RUN_ID
from server.assistant.domain import limits
from server.auth.jwt import AuthInfo
from server.core import idempotency, leases, request_tail, request_work, shielded, write_deadline
from server.core.ch import query_step_tag
from server.core.error_summary import error_summary
from server.core.errors import AnswerAlreadyStartedError, ValidationError
from server.core.principals import subject_in
from server.identity.domain.read_scope import pinned_user
from server.observability import metrics
from server.observability.ledger import acting_party
from server.settings import settings

log = logging.getLogger(__name__)

# not a setting: a replica that dies holding a key frees it within this.
LEASE_TTL_S = 60
# The status a marker row records: the answer a request with its key meets.
_MARKER_STATUS = 409

TurnState = Literal["none", "claimed", "unchecked"]


@dataclass
class TurnClaim:
    """What one answer holds for its request's turn key.

    `checked` is None when the request sent no key, False when the claim store could not
    answer and the answer runs unchecked. `owner` is the key's scoped row (None with no
    key); `lease` the key's lease while the answer runs (None when it could not be
    taken). `settled` once the claim's end is decided: released, marked, or handed to the
    response (`complete`)."""

    checked: bool | None = None
    lease: leases.Lease | None = None
    owner: idempotency.Scope | None = None
    settled: bool = False

    @property
    def state(self) -> TurnState:
        """`checked` as the ledger names it."""
        return "none" if self.checked is None else "claimed" if self.checked else "unchecked"


async def claim(auth: AuthInfo, org: str, *, turn_key: str | None, run_id: str) -> TurnClaim:
    """The claim of `turn_key` for the answer `run_id` that `auth` asks in `org`, or
    ANSWER_ALREADY_STARTED when an answer with the key runs (`running`) or completed
    within the window (`completed`). The key is the caller's own: scoped by its org,
    subject, pinned end user and acting party, so another caller, or the same person
    through another bot, holds another key. A key out of shape is VALIDATION_FAILED
    `turn_key_invalid`, before the claim reads or writes anything."""
    if turn_key is None:
        return TurnClaim()
    if not limits.valid_turn_key(turn_key):
        raise ValidationError(
            "the turn key must be 1-128 of A-Z, a-z, 0-9, '.', '_', ':' and '-'",
            reason="turn_key_invalid",
            field="turn_key",
        )
    from server.assistant.app.runtime import ASSISTANT_OP

    owner = idempotency.scope(
        json.dumps([acting_party(auth), turn_key]),
        org=auth.org,
        subject=auth.subject,
        operation=ASSISTANT_OP,
        pinned_user=pinned_user(auth),
        acting_parties={},  # the client key above holds the acting party
        filed_under=org,
        filed_as=subject_in(auth, org),
    )
    with query_step_tag("assistant.turn_key.claim"):
        return await _claimed(owner, run_id)


async def _claimed(owner: idempotency.Scope, run_id: str) -> TurnClaim:
    """Read the marker beside the lease's take, then once more after a take that found
    none: an answer that completed between the two wrote its marker before it released."""
    first = asyncio.ensure_future(_marker(owner))
    try:
        lease = await _taken(owner, run_id, first)
    except AnswerAlreadyStartedError:
        raise
    except asyncio.CancelledError:
        first.cancel()
        raise
    except Exception as e:  # noqa: BLE001 — an unanswering lease store runs the answer unchecked
        marker, _ = await first
        if marker is not None:
            _refuse("completed", marker.get("run_id"))
        log.warning("assistant turn key unchecked: %s", error_summary(e))
        metrics.record_turn_key_unchecked()
        return TurnClaim(checked=False, owner=owner)
    try:
        marker, read = await first
        if marker is None:
            marker, read = await _marker(owner)
    except BaseException:
        await shielded.finish_cleanup(lease.release(), name="assistant.turn_key.release")
        raise
    if marker is not None:
        await shielded.to_its_end(lease.release(), name="assistant.turn_key.release")
        _refuse("completed", marker.get("run_id"))
    if not read:
        metrics.record_turn_key_unchecked()
        return TurnClaim(checked=False, lease=lease, owner=owner)
    return TurnClaim(checked=True, lease=lease, owner=owner)


async def _taken(
    owner: idempotency.Scope,
    run_id: str,
    first: asyncio.Future[tuple[dict[str, Any] | None, bool]],
    *,
    again: bool = True,
) -> leases.Lease:
    """The key's lease, or ANSWER_ALREADY_STARTED naming the answer that holds it. A held
    key's marker is read again when `first` found none, since its holder may have
    completed after that read. A holder that released between the take's insert and its
    read is named by none, and the key is taken `again`, once."""
    try:
        lease = await leases.take(
            f"assistant-turn:{owner.key}",
            ttl_s=LEASE_TTL_S,
            renew=True,
            expect_free=True,
            raise_busy=True,
            holder=f"{leases.default_holder()}#{run_id}",
        )
    except leases.LeaseBusy as busy:
        marker, _ = await first
        if marker is None:
            marker, _ = await _marker(owner)
        if marker is not None:
            _refuse("completed", marker.get("run_id"))
        if busy.holder is None and again:
            return await _taken(owner, run_id, first, again=False)
        _refuse("running", busy.holder)
    assert lease is not None  # raise_busy raises LeaseBusy instead
    return lease


async def _marker(owner: idempotency.Scope) -> tuple[dict[str, Any] | None, bool]:
    """The key's marker, and whether the store answered."""
    try:
        return await idempotency.read_marker(owner), True
    except Exception as e:  # noqa: BLE001 — an unread marker runs the answer unchecked
        log.warning("assistant turn key marker unread: %s", error_summary(e))
        return None, False


def _run_of(value: object) -> str:
    """The run id a holder or a marker names, '' for anything else: a holder's host and
    process never reach a client."""
    text = str(value or "").rpartition("#")[2]
    return text if RUN_ID.fullmatch(text) else ""


def _refuse(reason: Literal["running", "completed"], named: object) -> NoReturn:
    """Refuse a repeat of the key's answer. Its ledger row keeps no argument
    (`request_work.note_repeat_unknown`): the answer it repeats may have read a labelled
    row, and the marker does not record whether it did."""
    metrics.record_duplicate_turn(reason)
    request_work.note_repeat_unknown()
    raise AnswerAlreadyStartedError(reason=reason, run_id=_run_of(named))


async def settle(claim: TurnClaim, *, completed: bool, run_id: str) -> None:
    """End `claim`: a completed answer's marker first, then the lease's release, so a
    request with the key always meets one of them. Once per claim, run to its end under a
    cancel; a marker that cannot be written is logged, and a repeat then runs again."""
    if claim.settled or claim.owner is None:
        return
    claim.settled = True
    await shielded.to_its_end(
        _settle(claim, claim.owner, completed=completed, run_id=run_id),
        name="assistant.turn_key.settle",
    )


async def complete(
    claim: TurnClaim, *, run_id: str, then: Callable[[], None] | None = None
) -> bool:
    """End `claim` for an answer that passed its checks. With no `then` (a streamed
    answer) its marker is written now, before the answer's end goes out. A whole answer
    reaches its client only once its response passed the request's required steps, so
    with `then` its end is left to the response (`request_tail.after_response`): the
    marker is written once the response was delivered, the key released with none when
    the response was withheld or failed, and `then` called after either.

    True when the response took the claim over. False when the claim ended now (no
    `then`, or no response's tail is open) or held nothing; `then` is not called."""
    owner = claim.owner
    if claim.settled or owner is None:
        return False
    if then is not None:

        async def ended(delivered: bool) -> None:
            try:
                await _settle(claim, owner, completed=delivered, run_id=run_id)
            finally:
                then()

        if request_tail.after_response(ended):
            claim.settled = True  # the response ends it: `settle` now does nothing
            return True
    await settle(claim, completed=True, run_id=run_id)
    return False


async def _settle(
    claim: TurnClaim, owner: idempotency.Scope, *, completed: bool, run_id: str
) -> None:
    from server.assistant.app.runtime import ASSISTANT_OP

    with query_step_tag("assistant.turn_key.settle"):
        try:
            if completed:
                try:
                    # An answer may complete past the request's write deadline
                    # (failure-and-recovery.md, "The write deadline").
                    with write_deadline.lifted():
                        await idempotency.record_marker(
                            owner,
                            {"run_id": run_id, "state": "completed"},
                            operation=ASSISTANT_OP,
                            status_code=_MARKER_STATUS,
                            ttl_s=int(settings.assistant_turn_key_window_s),
                        )
                except Exception as e:  # noqa: BLE001 — never fails a delivered answer
                    log.warning("assistant turn key marker not written: %s", error_summary(e))
        finally:
            if claim.lease is not None:
                await claim.lease.release()  # never raises: an unreleased lease expires


__all__ = ["LEASE_TTL_S", "TurnClaim", "TurnState", "claim", "complete", "settle"]

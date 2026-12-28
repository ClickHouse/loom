"""The sending side of the writer listener (docs/architecture/content-writers.md#forwarding):
a process forwards a write to the holder of its bucket's lease, and an operation asks a
holder to hand its lease over. Postgres mode only. `writer_listener` serves both requests;
this module imports neither it nor the writer (`content_writer`), which calls it.

Every request carries the listener's own secret (`content_writer_secret`). A forward's
(org, namespace) are the sending process's caller's, from its token.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any, Final

import httpx

from server.core import rmt_carry
from server.core.errors import (
    BackendUnavailableError,
    ErasureRunningError,
    HoldsUnreadableError,
    LegalHoldError,
    LoomServerError,
    NotFoundError,
)
from server.core.leases import RowLease
from server.knowledge.domain.content_batch import Entry, Refusal, entry_to_wire
from server.settings import settings

# The leases this module takes (the fault gate's census reads it): none. It asks a holder
# to hand a writer lease to an operation.
LEASE_KINDS: tuple[str, ...] = ()

WRITE_PATH: Final = "/content-writer/write"
HAND_OVER_PATH: Final = "/content-writer/hand-over"
NOT_HOLDER: Final = "NOT_HOLDER"
# Not a setting: a listener on the pods' private network accepts a connection within
# milliseconds, or its pod is gone and the request was never sent.
CONNECT_S: Final = 2.0
# The errors a holder's answer names that a forward raises as they are; any other is
# raised as BackendUnavailableError with its message.
_ERRORS: Final = {
    c.code: c for c in (ErasureRunningError, HoldsUnreadableError, LegalHoldError, NotFoundError)
}


class WriterStarting(BackendUnavailableError):
    """503 `writer_starting`: the bucket's writer is starting, or an operation holds its
    lease; nothing was written. Retry after `retry_after_s`."""

    def __init__(self, wait_s: float) -> None:
        super().__init__(
            "this namespace's writer is starting: retry shortly",
            operation="content_writer",
            reason="writer_starting",
            retry_after_s=max(1, math.ceil(wait_s)),
        )


class NotHeld(WriterStarting):
    """409 `NOT_HOLDER`: the process a forward went to holds no lease on the bucket, as
    when it let the lease go after the sender read the row. The sender reads the row once
    more (`content_writer`); raised again, it answers `writer_starting`."""

    def __init__(self) -> None:
        super().__init__(1)


class OutcomeUnknown(BackendUnavailableError):
    """503 `outcome_unknown`: the write may or may not have landed (the writer lost its
    lease during the batch, or its holder failed or did not answer). Read the documents
    back before sending them again."""

    def __init__(self) -> None:
        super().__init__(
            "this namespace's writer could not confirm the write, which may or may not have "
            "landed: read the documents back before sending them again",
            operation="content_writer",
            reason="outcome_unknown",
            outcome_unknown=True,
            retry_after_s=None,
        )


def headers() -> dict[str, str]:
    return {"authorization": f"Bearer {settings.content_writer_secret}"}


def _timeout(total_s: float) -> httpx.Timeout:
    return httpx.Timeout(total_s, connect=CONNECT_S)


def error(status: int, detail: Any) -> LoomServerError:
    """The error a holder answered, as the forward raises it. A server error (500) is an
    outcome the sender cannot know: the holder may have inserted rows before it failed."""
    detail = detail if isinstance(detail, dict) else {}
    code, message = str(detail.get("code", "")), str(detail.get("message", ""))
    reason = detail.get("reason")
    if code == NOT_HOLDER:
        return NotHeld()
    if reason == "writer_starting":
        return WriterStarting(float(detail.get("retry_after_s") or 1))
    if reason == "outcome_unknown" or status == 500:
        return OutcomeUnknown()
    if code in _ERRORS:
        return _ERRORS[code](message)
    retry = detail.get("retry_after_s")
    return BackendUnavailableError(
        message or f"the namespace's writer answered {status}",
        operation="content_writer",
        reason=str(reason or ""),
        retry_after_s=int(retry) if retry is not None else 1,
    )


def _body(answer: httpx.Response) -> dict[str, Any]:
    """A holder's answer as JSON. One that is not, such as a plain-text server error, is
    an outcome the sender cannot know."""
    try:
        body = answer.json()
    except ValueError:
        raise OutcomeUnknown() from None
    if not isinstance(body, dict):
        raise OutcomeUnknown()
    return body


def _timeout_s() -> float:
    """A forwarded batch's bound: its writer's start wait and the longest its inserts run."""
    return float(settings.content_writer_start_wait_seconds) + 2 * rmt_carry.send_bound_s()


async def forward(
    address: str, org: str, namespace: str, bucket: int, entries: Sequence[Entry], *, sync: bool
) -> list[Refusal | None]:
    """`entries` written by the holder at `address`: each one's refusal, or None for
    written. A holder that cannot be reached answers WriterStarting, since nothing was sent
    and its lease expires for the next write to take; one that no longer holds the bucket,
    NotHeld; one that took the request and did not answer, or failed, OutcomeUnknown."""
    body = {
        "org": org,
        "namespace": namespace,
        "bucket": bucket,
        "sync": sync,
        "entries": [entry_to_wire(e) for e in entries],
    }
    try:
        async with httpx.AsyncClient(timeout=_timeout(_timeout_s())) as client:
            answer = await client.post(
                f"http://{address}{WRITE_PATH}", json=body, headers=headers()
            )
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.UnsupportedProtocol):
        raise WriterStarting(settings.content_writer_lease_ttl_seconds) from None
    except httpx.HTTPError:
        raise OutcomeUnknown() from None
    found = _body(answer)
    if answer.status_code != 200:
        raise error(answer.status_code, found.get("detail"))
    return [None if r is None else Refusal(r) for r in found["results"]]


async def ask_hand_over(address: str, lease: RowLease, own_address: str) -> int | None:
    """Ask the holder at `address` to hand its lease to `lease`: the token it drew, None
    when it did not answer within the TTL or no longer holds it."""
    body = {
        "name": lease.name,
        "holder": lease.holder,
        "nonce": str(lease.nonce),
        "pod_address": own_address,
    }
    try:
        async with httpx.AsyncClient(timeout=_timeout(float(lease.ttl_s))) as client:
            answer = await client.post(
                f"http://{address}{HAND_OVER_PATH}", json=body, headers=headers()
            )
        token = answer.json().get("token") if answer.status_code == 200 else None
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    return None if token is None else int(token)

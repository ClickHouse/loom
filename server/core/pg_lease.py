"""The lease a Postgres-authority commit holds while it is published to ClickHouse.

Its publisher (for memory a publication lane, or a writer that sends rows of its own; for
knowledge the writer) sends nothing once the lease is about to end, and every insert it
sends starts within the transit allowance of that end (`rmt_carry.under_lease`): an
erasure that removed the delivery waits out the lease (`pg.wait_out`) and then finds
every copy the publisher could land.
Past it, another holder publishes the committed rows, and a write still waiting for
them answers PUBLICATION_PENDING (the memory writes that answer at their commit:
docs/architecture/storage-authority.md, "Publication"). Shared by the memory and
knowledge authorities.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from server.core import pg, rmt_carry
from server.core.error_summary import error_summary
from server.core.errors import LoomServerError
from server.settings import settings

log = logging.getLogger(__name__)

# The `last_error` of a knowledge delivery `loom reconcile` holds parked until the erasures
# it predates ran again.
HELD_BY_RECONCILE = "held by loom reconcile"


class PublicationPending(LoomServerError):
    """503: the write is committed and its rows follow; do not repeat it, but for each bulk
    entry in `refused_entries`: it is not stored, or, if `outcome_unknown`, may be: read its
    key first. Each has an `index`, a `key` and a `reason` (`naming`). Which ops answer it:
    storage-authority.md, "The write path" (memory) and "Knowledge documents"."""

    code = "PUBLICATION_PENDING"
    status_code = 503
    # What the function that raised this would have returned, for a caller in the process
    # that has steps of its own to run before it answers; None when it is not known. Never
    # sent (`to_detail`).
    answer: Any = None
    # What else failed after that commit and a repeat of the call does, for the same caller
    # to raise in this refusal's place. Never sent.
    unapplied: Exception | None = None

    def __init__(self, **extra: Any) -> None:
        super().__init__(
            "the write is committed; do not repeat it. Its ClickHouse rows follow shortly",
            committed=True,
            retry_after_s=1,
            **extra,
        )

    @classmethod
    def after(cls, cause: BaseException, **extra: Any) -> PublicationPending:
        """The answer to a committed write whose publication failed, the cause logged;
        `extra` names what the write made (a record write's `record_id`)."""
        log.warning(
            "a committed write's publication is left to the delivery worker: %s",
            error_summary(cause),
        )
        return cls(**extra)

    def naming(self, refused: Iterable[tuple[int, str, str]]) -> PublicationPending:
        """This refusal with the entries of the call that were refused, each as its place in
        the request, its key or address as the caller sent it, and one word for why: a
        caller told not to repeat the call sends those again alone. Never a refusal's
        message, which may name what another writer stored."""
        self.extra["refused_entries"] = [
            {"index": index, "key": key, "reason": reason} for index, key, reason in refused
        ]
        return self


def answered[T](answer: T, unpublished: PublicationPending | None) -> T:
    """`answer`, or, for a write not yet published, its refusal raised with the answer."""
    if unpublished is None:
        return answer
    unpublished.answer = answer
    raise unpublished


def lease_deadline(lease_seconds: float, started: float) -> float:
    return started + lease_seconds - settings.pg_lease_margin_seconds


def check_lease(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise PublicationPending()


def check_lease_after_durable_read(deadline: float) -> None:
    """`check_lease` after a durable read (`pg.durable_transaction`), for a lease that was
    live before it: one the read ended (its standby wait) is a Postgres outage, which a
    pass releases uncounted, not a late send counted as the delivery's attempt."""
    if time.monotonic() >= deadline:
        raise pg.PostgresUnavailableError("the durable read outlasted the lease")


@contextlib.contextmanager
def leased(deadline: float | Callable[[], float] | None) -> Iterator[None]:
    """ClickHouse writes made under the lease ending at `deadline` (None: under none; a
    callable, read at each send, for a lease its holder renews): refused once the lease is
    about to end, and every insert they send starts within the transit allowance of that
    end however long it waits (`rmt_carry.under_lease`), which an erasure waits out."""
    if deadline is None:
        yield
        return
    check_lease(deadline() if callable(deadline) else deadline)
    with rmt_carry.under_lease(deadline):
        yield

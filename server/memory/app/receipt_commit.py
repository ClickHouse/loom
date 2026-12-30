"""Read receipts committed before the reply: the reads `audit_reads_required` covers.

Under `bots` a bot's read, or a read a bot makes for a person (`agents.bot_of`), waits
until its receipts are stored; under `all` every read with a caller's token does. Each
such read sends each store's share of its rows as one waited async insert under a
majority quorum (`store.insert_committed`): ClickHouse's async-insert buffer on each
server groups every process's covered reads into one part per table within
`audit_receipt_commit_ms`, so the part rate does not grow with the read rate or the
process count. A read whose receipts cannot be committed is refused with 503
`read_receipts_unavailable` and serves nothing; nothing sends its rows again, and none
join the read batch. Every other read queues its receipts on the read batch after the
answer (`read_batch`).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Final

from server.auth import agents
from server.auth.jwt import AuthInfo
from server.core import request_work
from server.core.ch_errors import error_code
from server.core.error_summary import error_summary
from server.core.errors import BackendUnavailableError
from server.memory.app import read_batch
from server.memory.store import read_receipts as store
from server.observability import metrics
from server.settings import settings

log = logging.getLogger(__name__)

# Why a read's receipts were not stored, in words a caller can act on.
UNCONFIRMED: Final = "the receipt store did not confirm them"
NO_QUORUM: Final = "a majority of the receipt table's replicas did not confirm them"
TOO_MANY: Final = "too many receipts are waiting to be stored"
BEHIND: Final = "not every live replica is known to be able to erase them yet"
UNBUILT: Final = "they could not be built"
# not a setting: a replica restart outlasts one second, and a caller backs off this long
_RETRY_AFTER_S: Final = 5
# The errors of a quorum the replicas could not form: 285 TOO_FEW_LIVE_REPLICAS, and 319
# UNKNOWN_STATUS_OF_INSERT for a quorum wait that timed out. A 159 TIMEOUT_EXCEEDED is a
# statement's own timeout.
_NO_QUORUM_CODES: Final = frozenset({285, 319})

# Rows of this process's commits waiting on their insert, by table.
_in_flight: dict[str, int] = {}

metrics.start_receipt_commit_series(store.TABLE, store.PRIVATE_TABLE)


class ReceiptsUnavailable(BackendUnavailableError):
    """503 `read_receipts_unavailable`: a read that must store its receipts before it
    answers could not store them, so nothing was served. Resend the read."""

    def __init__(self, cause: str) -> None:
        super().__init__(
            "This read must store its read receipts before it answers, and they could not "
            f"be stored ({cause}), so nothing was served; try again in a few seconds.",
            reason="read_receipts_unavailable",
            retry_after_s=_RETRY_AFTER_S,
        )


def receipt_required(auth: AuthInfo | None) -> bool:
    """Whether a read by `auth` commits its receipts before the reply: under
    `audit_reads_required` `all` any caller's, under `bots` a call with a bot behind it
    (its own token, a delegation or a trusted caller acting for a person on its behalf).
    A read without a verified token (a worker's, a command line's, or one on a
    deployment with authentication off that presents no bearer) never does."""
    required = settings.audit_reads_required
    if auth is None or required == "off":
        return False
    return required == "all" or bool(agents.bot_of(auth))


def refused(queue: read_batch.Table, cause: str) -> ReceiptsUnavailable:
    """The refusal of a read whose receipts for `queue`'s table were not committed for
    `cause`, counted on the table."""
    metrics.record_receipt_commit(queue.name, None, refused=True)
    return ReceiptsUnavailable(cause)


async def commit_receipts(queue: read_batch.Table, rows: list[dict[str, Any]]) -> None:
    """Wait until `rows` are stored in `queue`'s table, acknowledged by a majority of its
    replicas; ReceiptsUnavailable otherwise. The insert runs in the request's own context,
    so its statement counts in the request's ledger row and carries the op's query tag.
    A read whose rows would bring this process's rows waiting on their insert into the
    table past the read batch's bound is refused at once. A failed insert is logged at
    most once a minute for each table, through the table's queue. Its refusal names a
    quorum only for the errors ClickHouse answers a quorum the replicas could not form
    with (`_NO_QUORUM_CODES`)."""
    table = queue.name
    held = _in_flight.get(table, 0)
    if held + len(rows) > read_batch.MAX_QUEUED_ROWS:
        raise refused(queue, TOO_MANY)
    _in_flight[table] = held + len(rows)
    started = time.perf_counter()
    try:
        await store.insert_committed(table, rows)
    except Exception as e:  # any failed insert refuses the read, which serves nothing
        metrics.record_receipt_commit(table, request_work.ms_since(started), refused=True)
        if queue.log_due("commit"):
            log.warning("read receipts not committed to %s: %s", table, error_summary(e))
        quorum = error_code(e) in _NO_QUORUM_CODES
        raise ReceiptsUnavailable(NO_QUORUM if quorum else UNCONFIRMED) from e
    finally:
        _in_flight[table] -= len(rows)
    metrics.record_receipt_commit(table, request_work.ms_since(started), refused=False)


def _reset_for_tests() -> None:
    """Forget the rows in flight (test seam)."""
    _in_flight.clear()

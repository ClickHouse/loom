"""The publish loop of the Postgres delivery pass: the rows of a Postgres head that a
`publish` job names, sent to the head's ClickHouse projection, for every publish kind
(docs/architecture/storage-layout.md, "Deliveries").

A `Publisher` is a job kind and the read of the rows its jobs name, each page of them
naming the projection it fills; the loop owns the rest. Each round takes every publisher
in turn: it claims up to `pg_delivery_batch_rows` of the kind's due jobs across orgs
(`jobs.claim_spread`), sends their rows under the earliest claimed lease in committed
inserts of at most `pg_publish_insert_rows` rows, and completes the round's jobs in one
statement (`jobs.complete_many`). Rounds repeat until none claimed a job or the pass's
budget ends: half of `pg_delivery_lease_seconds` from the pass's start, which the audit
outbox before the loop spends too.

A projection row is never given up: a resend leaves the highest version, so a failed send
retries its round's jobs with no attempts cap. When ClickHouse refused nothing (it is down,
or answered with a state that clears by itself) the publishers stop for the rest of the pass
and the round's jobs are due again after `pg_delivery_interval_seconds`; any other failure
retries them after a backoff doubling from that interval up to 300 s, and the loop goes on
with the next publisher. A batch refused for a value of its rows (`ch_errors.refused_a_row`)
is first sent again in halves, each halved again while so refused, so the rows of one job
ClickHouse cannot store hold back only that job. A job whose token moved (an erasure's fence
cancelled it) is left as it is by both the completion and the retry.

Each kind's backlog gauge (`backlog`) and retention sweep of its finished jobs (`sweep`)
come from its `Publisher` too.
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core import ch, ch_errors, jobs, org_registry, pg_lease
from server.core.error_summary import error_summary
from server.observability import pg_pipeline
from server.settings import settings
from server.workers import pass_context, pg_sweep

log = logging.getLogger(__name__)

# Seam for the tests: the budget's clock.
_clock = time.monotonic

# not a setting: the ceiling of a refused round's backoff, as long as a slow delivery waits
_MAX_BACKOFF_S = 300.0

# The finished jobs a kind's retention sweep deletes: delivered, or cancelled by an
# erasure; never a failed one, which has not delivered.
_SWEPT = ("done", "cancelled")

# The last org each kind's claims walked, kept across passes so that successive claims
# reach every org with due jobs, not only the first ones of each pass.
_after: dict[str, str] = {}


@dataclass(frozen=True)
class Publisher:
    # The job kind it claims.
    kind: str
    # (jobs, page) -> pages of at most `page` rows of one ClickHouse projection, each page
    # with the projection's name; a kind that fills several yields them in the order they
    # land. A head's rows are at its version, and an id with no head gives no row.
    rows: Callable[[Sequence[jobs.Job], int], AsyncIterator[tuple[str, list[dict[str, Any]]]]]

    @property
    def source(self) -> str:
        """The kind's `loom.pg.backlog` source, its kind less `.publish`."""
        return self.kind.removesuffix(".publish")


@dataclass
class PublishRun:
    claimed: int = 0
    completed: int = 0
    # Jobs released for a retry.
    retried: int = 0


def budget_end() -> float:
    """When a delivery pass that starts now starts no more rounds: half a delivery lease
    on, on `_clock`."""
    return _clock() + settings.pg_delivery_lease_seconds / 2


async def run(publishers: Sequence[Publisher], *, until: float) -> PublishRun:
    """Rounds over `publishers` until none claims a job, ClickHouse refuses nothing, or the
    clock passes `until`. Nothing is claimed while the cell gate is shut, nor from an org
    `org_registry.work_refused` leaves out."""
    result = PublishRun()
    if not publishers:
        return result
    refused = await org_registry.work_refused()
    if refused is None:
        return result
    while _clock() < until:
        pass_context.check_stop()
        claimed = 0
        for publisher in publishers:
            if _clock() >= until:
                break
            batch = await _claim(publisher, refused)
            if not batch:
                continue
            claimed += len(batch)
            result.claimed += len(batch)
            if await _publish(publisher, batch, result) is not None:
                return result
        if not claimed:
            break
    return result


async def _claim(publisher: Publisher, refused: Sequence[str]) -> list[jobs.Job]:
    """Up to a batch of the kind's due jobs, claimed again from the last org walked while
    the batch has room and the last claim took a job."""
    limit = settings.pg_delivery_batch_rows
    batch: list[jobs.Job] = []
    while len(batch) < limit:
        org, taken = await jobs.claim_spread(
            publisher.kind,
            limit=limit - len(batch),
            lease_s=settings.pg_delivery_lease_seconds,
            after=_after.get(publisher.kind),
            refused=refused,
        )
        if org is not None:
            _after[publisher.kind] = org
        if not taken:
            break
        batch += taken
    return batch


async def _publish(publisher: Publisher, batch: list[jobs.Job], result: PublishRun) -> str | None:
    """Send the batch's rows and end its jobs. Returns the error of a send ClickHouse
    refused nothing, which stops the pass, and None otherwise."""
    pages = publisher.rows(batch, settings.pg_publish_insert_rows)
    try:
        await pg_lease.send(pages, min(job.deadline for job in batch))
    except Exception as e:  # noqa: BLE001 — a failed send retries its jobs, never drops them
        error = error_summary(e)
        stops = await _refused_nothing(e)
        if not stops and len(batch) > 1 and ch_errors.refused_a_row(e):
            return await _halves(publisher, batch, result)
        if stops:
            delays = [float(settings.pg_delivery_interval_seconds)] * len(batch)
        else:
            delays = [_backoff(job.attempts) for job in batch]
        log.warning("pg_delivery: %d %s jobs not sent: %s", len(batch), publisher.kind, error)
        result.retried += await jobs.fail_many(batch, error, delays)
        return error if stops else None
    result.completed += await jobs.complete_many(batch)
    return None


async def _halves(publisher: Publisher, batch: list[jobs.Job], result: PublishRun) -> str | None:
    """A batch refused for a value of its rows sent again as two halves; once ClickHouse
    refuses nothing, the half not sent is due again after the interval, as the first is,
    with the error that stopped the pass."""
    half = len(batch) // 2
    stopped = await _publish(publisher, batch[:half], result)
    if stopped is None:
        return await _publish(publisher, batch[half:], result)
    rest = batch[half:]
    delays = [float(settings.pg_delivery_interval_seconds)] * len(rest)
    result.retried += await jobs.fail_many(rest, stopped, delays)
    return stopped


async def _refused_nothing(e: BaseException) -> bool:
    """ClickHouse refused nothing, or the send ran out of its lease before it reached
    ClickHouse: the same rows land later."""
    if isinstance(e, pg_lease.PublicationPending | ch.LateSendError):
        return True
    return await ch_errors.refused_nothing(e, probe=True)


def _backoff(attempts: int) -> float:
    """A refused job's wait: the delivery interval, doubled at each claim it has had."""
    return min(settings.pg_delivery_interval_seconds * 2.0 ** max(attempts - 1, 0), _MAX_BACKOFF_S)


async def backlog(publisher: Publisher, cap: int) -> pg_pipeline.Backlog:
    """The kind's jobs not yet delivered, for the pipeline gauges and health; none is ever
    parked."""
    pending, oldest = await jobs.backlog(publisher.kind, cap)
    return pg_pipeline.backlog_from({"pending": pending, "parked": 0, "oldest": oldest}, cap)


def sweep(publisher: Publisher) -> pg_sweep.Sweep:
    """The retention worker's sweep of the kind's finished jobs, each kept while a run of
    it may still send (`jobs.sweep`)."""

    async def delete(limit: int, after: datetime | None) -> tuple[int, datetime | None]:
        return await jobs.sweep(publisher.kind, 0, limit=limit, after=after, states=_SWEPT)

    async def due_age(after: datetime | None) -> float:
        return await jobs.finished_age(publisher.kind, 0, after=after, states=_SWEPT)

    return pg_sweep.Sweep(f"swept_{publisher.source}_jobs", "jobs", delete, due_age)

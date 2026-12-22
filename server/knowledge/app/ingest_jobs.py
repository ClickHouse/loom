"""Where a knowledge ingestion job is kept: loom.knowledge_jobs under the Postgres
authority (`pg_jobs`), loom.knowledge_ingestions otherwise.

Under Postgres every job is Postgres's: its status, its cancel and the worker's queue read
and write there alone, and loom.knowledge_ingestions holds the projection reports and
`knowledge.inspect` read. Only an ended job Postgres does not hold is read from the
projection: one that ended before the deployment moved from the ClickHouse authority. A job
ClickHouse alone holds open is never offered, run or answered: Postgres holds every job a
Postgres-mode build accepted, and the authority move switches only once no ClickHouse job is
unfinished (`authority_mover.check_ingestions_drained`), so such a row is one an erasure
removed from Postgres, which the erasure's ClickHouse step deletes next, or one the expiry
deleted, which ClickHouse's TTL drops at a later merge.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from server.core import leases, org_registry, pg
from server.core.ch import sequential_reads
from server.core.datetimes import to_naive_utc, utc_now
from server.knowledge.app import dependency_holds
from server.knowledge.domain.ingest_states import OPEN_STATES
from server.knowledge.store import ingestions, pg_documents, pg_jobs
from server.knowledge.store.ingestions import Lane
from server.workers import pass_context

# The open jobs, and the newest-saved non-pending ones, `unprojected` compares at most, each.
UNPROJECTED_PAGE = 1_000  # not a setting: a report's bound, said when reached
# The org whose jobs Postgres's queue of each lane last offered this process: the lane's
# next pass reads the first org past it (`pg_jobs.due`), so the orgs take turns.
_last_org: dict[Lane, str] = {}
# The jobs of each lane this process passed over for their held route (`pass_over`), by
# id, with their org, namespace and the URL of the service they wait for.
_passed: dict[Lane, dict[str, tuple[str, str, str]]] = {lane: {} for lane in Lane}


async def get(org: str, namespace: str, ingestion_id: str) -> dict[str, Any] | None:
    """The job as it is now; None when no store holds it. Under Postgres the projection is
    read only for a job Postgres does not hold, and answers only once that job ended."""
    if not pg.enabled():
        return await ingestions.get_ingestion(org, namespace, ingestion_id)
    held = await pg_jobs.get(org, namespace, ingestion_id)
    if held is not None:
        return held
    projected = await ingestions.get_ingestion(org, namespace, ingestion_id)
    if projected is None or projected["state"] in OPEN_STATES:
        return None
    return projected


async def open_for_source(org: str, namespace: str, source_uri: str) -> bool:
    """Whether a job of the source is still to run or running."""
    if pg.enabled():
        return await pg_jobs.open_for_source(org, namespace, source_uri)
    return bool(await ingestions.open_for_source(org, namespace, source_uri, limit=1))


async def upload_ended(org: str, namespace: str, upload_id: str) -> bool:
    """Whether a job of the upload has ended, from the store whose jobs the originals sweep
    reads: that end released an audio or video upload's file."""
    if pg.enabled():
        return await pg_jobs.upload_ended(org, namespace, upload_id)
    return await ingestions.upload_ended(org, namespace, upload_id)


async def unprojected(org: str, namespace: str) -> tuple[int, bool]:
    """Under Postgres, of the namespace's open jobs and most recently saved non-pending
    ones (at most `UNPROJECTED_PAGE` each), how many ClickHouse holds at an older
    version or not at all, and whether the namespace holds more than were compared. A
    version whose projection did not land stays behind until the job's next save; once
    the job ended, until it expires (`pg_jobs.TTL`)."""
    held, more = await pg_jobs.versions(org, namespace, UNPROJECTED_PAGE)
    # Default consistency, as the job sections read: on one replica a lag overcounts only.
    projected = await ingestions.versions(org, namespace, list(held))
    behind = sum(1 for job, version in held.items() if projected.get(job, -1) < version)
    return behind, more


async def submit(row: dict[str, Any]) -> None:
    """Queue a new job. Under Postgres a key Postgres cannot store (a NUL character or a
    lone surrogate in its org, namespace, source URI or user id) is refused (422) before
    anything is written."""
    if pg.enabled():
        pg_documents.refuse_unstorable_keys(row)
        await pg_jobs.insert(row)
    else:
        await ingestions.insert_ingestion(row)


def lease_name(ingestion_id: str) -> str:
    """The deployment-wide lease a job is run, or queued again, under when ClickHouse
    alone holds the jobs."""
    return f"knowledge-ingest:{ingestion_id}"


# How long a reopen holds the job's lease: a read and one insert.
_REOPEN_LEASE_S = 30.0  # not a setting: released at once; it bounds a dead holder


async def reopen(job: dict[str, Any]) -> bool:
    """Queue a failed job again from its stored upload: pending now, with no attempt
    spent and its error and failure class cleared, under the identity, `actor` and
    `source_class` it was submitted with. False, writing nothing, when it no longer reads
    failed (another call queued it again) or, under ClickHouse alone, another holder has
    its lease (a run of it)."""
    fields: dict[str, Any] = {
        "state": "pending",
        "stage": "",
        "attempts": 0,
        "next_attempt_at": to_naive_utc(utc_now()),
        "error_code": "",
        "error_message": "",
        "failure_class": "",
    }
    if pg.enabled():
        return await pg_jobs.reopen(ingestions.ingestion_row(job, **fields))
    lease = await leases.take(lease_name(job["ingestion_id"]), ttl_s=_REOPEN_LEASE_S)
    if lease is None:
        return False
    try:
        # Read again under the lease: a call that queued it again may have just written.
        with sequential_reads():
            current = await ingestions.get_ingestion(
                job["org"], job["namespace"], job["ingestion_id"]
            )
        if current is None or current["state"] != "failed":
            return False
        await ingestions.insert_ingestion(ingestions.ingestion_row(current, **fields))
        return True
    finally:
        await lease.release()


async def request_cancel(
    org: str, namespace: str, ingestion_id: str, author: dict[str, str]
) -> None:
    """Record a cancel of the job, apart from its versions: under Postgres the job's
    `cancel_requested_at`, otherwise a loom.knowledge_ingest_cancels row naming who asked."""
    if pg.enabled():
        await pg_jobs.request_cancel(org, namespace, ingestion_id)
    else:
        await ingestions.insert_cancel(org, namespace, ingestion_id, author)


async def cancel_requested(org: str, namespace: str, ingestion_id: str) -> bool:
    if pg.enabled():
        return await pg_jobs.cancel_requested(org, namespace, ingestion_id)
    return await ingestions.cancel_requested(org, namespace, ingestion_id)


async def due(
    limit: int, *, stale_after_s: float, refused: Sequence[str], lane: Lane = Lane.INGEST
) -> list[dict[str, Any]]:
    """The `lane`'s queue (`ingestions.due`); under Postgres, Postgres's queue for the org
    in turn (`pg_jobs.due`). Neither offers a job of the `refused` orgs
    (`org_registry.work_refused`), nor one this process passed over while its route's hold
    runs (`pass_over`): its namespace offers its next job in its place, and each namespace
    holding such a job widens `limit` by one, so a namespace already passed over takes no
    place of another's. A namespace whose held jobs no read offered yet still takes one:
    `offered` reads again at once while a read offers no other job."""
    passed = _still_passed(lane)
    skip = list(passed)
    limit += len({(org, namespace) for org, namespace, _ in passed.values()})
    if not pg.enabled():
        return await ingestions.due(
            limit, stale_after_s=stale_after_s, refused=refused, lane=lane, skip=skip
        )
    held = await pg_jobs.due(
        limit,
        stale_after_s=stale_after_s,
        refused=refused,
        after=_last_org.get(lane, ""),
        lane=lane,
        skip=skip,
    )
    if held:
        _last_org[lane] = held[0]["org"]
    return held


@dataclass(frozen=True)
class Offered:
    jobs: list[dict[str, Any]]  # the candidates whose route is not held, in the queue's order
    passed: Counter[str]  # the jobs passed over for their held route, by the route's URL


async def offered(
    limit: int,
    *,
    stale_after_s: float,
    refused: Sequence[str],
    lane: Lane,
    route_of: Callable[[dict[str, Any]], str],
) -> Offered:
    """`due`'s candidates whose route, `route_of` a job, is not held; the others are passed
    over (`pass_over`). A read that offers only jobs passed over is followed at once by
    another, which leaves them out; one that offered as many namespaces new to the call as
    it asked for doubles the next one's. So however many namespaces hold jobs waiting for
    a held route, the pass reaches another namespace's job, after a number of reads that
    grows with the logarithm of theirs. The reads end at a job not passed over, at an empty
    queue, or at a read that offers no namespace new to the call. Under Postgres, whose
    queue reads one org a statement, they go on through the orgs' turns until the turn
    comes round to an org that offered none, with no read since that did."""
    seen: set[tuple[str, str]] = set()
    quiet: set[str] = set()  # the orgs read since the last read that offered a new namespace
    passed: Counter[str] = Counter()
    fresh = limit
    while True:
        pass_context.check_stop()
        jobs = await due(fresh, stale_after_s=stale_after_s, refused=refused, lane=lane)
        new = {(str(j["org"]), str(j["namespace"])) for j in jobs} - seen
        seen |= new
        kept = []
        for job in jobs:
            route = route_of(job)
            if pass_over(job, route, lane):
                passed[route] += 1
            else:
                kept.append(job)
        if kept or not jobs:
            return Offered(kept, passed)
        if new:
            quiet.clear()
            if len(new) >= fresh:
                fresh *= 2
            continue
        if not pg.enabled() or jobs[0]["org"] in quiet:
            return Offered(kept, passed)
        quiet.add(str(jobs[0]["org"]))


def pass_over(job: dict[str, Any], route: str, lane: Lane) -> bool:
    """Pass over `job`, a candidate `due` offered, when the extractor service at `route`,
    the one its next run calls, is held (`dependency_holds.service_held`), and say whether
    it did. A job passed over is neither leased, read nor written: it stays as it is, and
    `due` offers it no more until the hold ends, when its next run asks the service
    again."""
    if not route or dependency_holds.service_held(route) is None:
        return False
    _passed[lane][str(job["ingestion_id"])] = (str(job["org"]), str(job["namespace"]), route)
    return True


def held_outcome(passed: Counter[str]) -> dict[str, int | str]:
    """What a pass's outcome says of the jobs it passed over: how many, and the host of
    each held route they wait for (its URL's credentials left out)."""
    hosts = sorted({urlsplit(url).netloc.rpartition("@")[2] for url in passed})
    return {"passed_over": sum(passed.values()), "held_route": ",".join(hosts)}


def _still_passed(lane: Lane) -> dict[str, tuple[str, str, str]]:
    """The jobs of `lane` passed over whose route's hold still runs; the others are
    forgotten, to be offered again."""
    passed = _passed[lane]
    for job_id, (_, _, route) in list(passed.items()):
        if dependency_holds.service_held(route) is None:
            del passed[job_id]
    return passed


async def running_in_lane(
    org: str, namespace: str, *, lane: Lane, stale_after_s: float, other_than: str
) -> int:
    """How many of the namespace's jobs of `lane`, other than `other_than`, a live run
    holds (processing, saved within `stale_after_s`), from the store that holds the jobs."""
    if pg.enabled():
        return await pg_jobs.running_in_lane(
            org, namespace, lane=lane, stale_after_s=stale_after_s, other_than=other_than
        )
    return await ingestions.running_in_lane(
        org, namespace, lane=lane, stale_after_s=stale_after_s, other_than=other_than
    )


async def open_transcriptions(org: str, namespaces: Sequence[str]) -> int:
    """How many of the namespaces' audio and video jobs wait for or run their transcription
    (the transcribe lane's open jobs), from the store that holds the jobs."""
    if pg.enabled():
        return await pg_jobs.open_in_lane(org, namespaces, lane=Lane.TRANSCRIBE)
    return await ingestions.open_in_lane(org, namespaces, lane=Lane.TRANSCRIBE)


async def oldest_open(lane: Lane, *, refused: Sequence[str]) -> dict[str, datetime]:
    """When the oldest open job of `lane` of each format that a run could take was queued
    (naive UTC; a format with none absent), from the store that holds the jobs: mirrors, a
    job its namespace's quota or spend share holds back while that wait lasts, and the jobs
    of an org a pass takes no work of (`org_registry.takes_work` over `refused`, as the
    fill asks: suspended, being deleted or deleted) are left out."""
    if pg.enabled():
        by_org = await pg_jobs.oldest_open(lane, refused=refused)
    else:
        by_org = await ingestions.oldest_open(lane)
    oldest: dict[str, datetime] = {}
    for (fmt, org), at in by_org.items():
        if org_registry.takes_work(org, refused) and (fmt not in oldest or at < oldest[fmt]):
            oldest[fmt] = at
    return oldest

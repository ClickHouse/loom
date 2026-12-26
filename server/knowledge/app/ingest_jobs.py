"""Where a knowledge ingestion job is kept: loom.knowledge_jobs under the Postgres
authority (`pg_jobs`), loom.knowledge_ingestions otherwise.

Under Postgres every job is Postgres's: its status, its cancel and the worker's queue read
and write there alone, and loom.knowledge_ingestions holds the projection reports and
`knowledge.inspect` read. Only an ended job Postgres does not hold is read from the
projection: one that ended before the deployment moved from the ClickHouse authority. A job
ClickHouse alone holds open is never offered, run or answered: Postgres holds every job a
Postgres-mode build accepted, and the authority move switches only once no ClickHouse job is
unfinished (`authority_mover.check_ingestions_drained`), so such a row is one an erasure
or a privacy purge of every version of its address removed from Postgres, which the same
erasure's or purge's ClickHouse step deletes next, or one the expiry deleted, which
ClickHouse's TTL drops at a later merge.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from server.core import leases, org_registry, pg
from server.core.ch import sequential_reads
from server.core.datetimes import to_naive_utc, utc_now
from server.core.document_formats import KNOWN_FORMATS, MEDIA_FORMATS
from server.knowledge.app import dependency_holds
from server.knowledge.domain import job_routes, media
from server.knowledge.domain.ingest_states import OPEN_STATES
from server.knowledge.store import ingestions, pg_documents, pg_jobs
from server.knowledge.store.ingestions import Lane
from server.settings import settings

# The open jobs, and the newest-saved non-pending ones, `unprojected` compares at most, each.
UNPROJECTED_PAGE = 1_000  # not a setting: a report's bound, said when reached
# The org whose jobs Postgres's queue of each lane last offered this process: the lane's
# next pass reads the first org past it (`pg_jobs.due`), so the orgs take turns.
_last_org: dict[Lane, str] = {}
# The formats each lane's jobs are routed by: a document's to an extractor, audio and video
# to a transcriber.
_LANE_FORMATS: dict[Lane, tuple[str, ...]] = {
    Lane.INGEST: KNOWN_FORMATS,
    Lane.TRANSCRIBE: MEDIA_FORMATS,
}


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


# The open jobs of one address read at most: one, or two while a newer put's job waits
# for the one it asked to stop.
_OPEN_AT_ADDRESS = 4  # not a setting: bounds a read of one address's open jobs


async def open_at(org: str, namespace: str, source_uris: Sequence[str]) -> list[dict[str, str]]:
    """The jobs still to run or running at any of `source_uris`, each its `ingestion_id`
    and `sha256`, at most four an address: one read, from the store that holds the open
    jobs, however many addresses."""
    if not source_uris:
        return []
    limit = _OPEN_AT_ADDRESS * len(source_uris)
    if pg.enabled():
        return await pg_jobs.open_at(org, namespace, source_uris, limit=limit)
    return await ingestions.open_at(org, namespace, source_uris, limit=limit)


async def latest_for_uri(org: str, namespace: str, source_uri: str) -> dict[str, Any] | None:
    """The latest job (the last one queued) of the media job URI `source_uri`, with the
    keys `latest_media_jobs` answers; None for none. One read of one URI."""
    if pg.enabled():
        jobs = await pg_jobs.latest_media_jobs(org, namespace, source_uri, limit=1)
    else:
        jobs = await ingestions.latest_media_jobs(org, namespace, source_uri, limit=1)
    return jobs.get(source_uri)


async def latest_media_jobs(
    org: str, namespace: str, source_id: str, *, after: str = "", limit: int
) -> tuple[dict[str, dict[str, Any]], bool]:
    """The latest job (the last one queued) of each of the source's media items held in
    the namespace (or mirror), by job URI (`media.job_uri`): its `state`, `error_code`,
    `media`, `created_at` and `updated_at` (naive UTC) and `sha256`; those of the lowest
    `limit` job URIs past `after`, from either store, and whether the read held every one
    left, so a cut read holds every job URI from `after` up to its last. One read."""
    prefix = media.job_uri_prefix(source_id)
    if pg.enabled():
        jobs = await pg_jobs.latest_media_jobs(org, namespace, prefix, after=after, limit=limit + 1)
    else:
        jobs = await ingestions.latest_media_jobs(
            org, namespace, prefix, after=after, limit=limit + 1
        )
    if len(jobs) <= limit:
        return jobs, True
    return dict(sorted(jobs.items())[:limit]), False


async def open_media_items(org: str, namespace: str, source_id: str, *, besides: str = "") -> int:
    """How many of the source's media items held in the namespace (or mirror) have a job
    still to run or running, from either store, leaving out the job URI `besides`: one
    count, with no job read."""
    prefix = media.job_uri_prefix(source_id)
    if pg.enabled():
        return await pg_jobs.open_media_items(org, namespace, prefix, besides=besides)
    return await ingestions.open_media_items(org, namespace, prefix, besides=besides)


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
    """Queue a new job, with the format its route is read by (`job_routes.route_format`),
    which the queue read leaves out by while that route is held. Under Postgres a key
    Postgres cannot store (a NUL character or a lone surrogate in its org, namespace,
    source URI or user id) is refused (422) before anything is written."""
    row["route_format"] = job_routes.route_format(row)
    if pg.enabled():
        pg_documents.refuse_unstorable_keys(row)
        await pg_jobs.insert(row)
    else:
        await ingestions.insert_ingestion(row)


def lease_name(ingestion_id: str) -> str:
    """The deployment-wide lease a job is run, or queued again, under when ClickHouse
    alone holds the jobs."""
    return f"knowledge-ingest:{ingestion_id}"


# How long a reopen, or a route format's fill, holds the job's lease: a read and one insert.
_REOPEN_LEASE_S = 30.0  # not a setting: released at once; it bounds a dead holder


async def reopen(job: dict[str, Any]) -> bool:
    """Queue a failed job again from its stored upload: pending now, with no attempt
    spent and its error and failure class cleared, under the identity, `actor` and
    `source_class` it was submitted with, and with the format its route is read by
    (`job_routes.route_format`), as `submit` queues one. False, writing nothing, when it
    no longer reads failed (another call queued it again) or, under ClickHouse alone,
    another holder has its lease (a run of it)."""
    fields: dict[str, Any] = {
        "route_format": job_routes.route_format(job),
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


async def fill_route_format(job: dict[str, Any]) -> None:
    """Write the format its route is read by (`job_routes.route_format`) on an open job an
    earlier build queued with none, which the queue read cannot leave out by its route
    (`ingestions.held_sql`, `pg_jobs._up`): the next read leaves it out while that route
    is held, so its namespace offers its next job. Nothing else of the job changes, its
    `updated_at` included, so its turn in the queue, its namespace's last service and its
    expiry stay as they were. A job a run holds is left to that run, whose saves write it
    (`ingest_run._save`)."""
    route_format = job_routes.route_format(job)
    if not route_format:
        return
    key = (job["org"], job["namespace"], job["ingestion_id"])
    if pg.enabled():
        await pg_jobs.fill_route_format(*key, route_format)
        return
    lease = await leases.take(lease_name(job["ingestion_id"]), ttl_s=_REOPEN_LEASE_S)
    if lease is None:
        return
    try:
        # Read again under the lease: a run that held it may have just saved it.
        with sequential_reads():
            current = await ingestions.get_ingestion(*key)
        if current is None or current["state"] not in OPEN_STATES or current["route_format"]:
            return
        row = ingestions.ingestion_row(current, route_format=route_format)
        await ingestions.insert_ingestion({**row, "updated_at": current["updated_at"]})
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
    limit: int,
    *,
    stale_after_s: float,
    refused: Sequence[str],
    lane: Lane = Lane.INGEST,
    probing: Collection[str] = (),
) -> list[dict[str, Any]]:
    """The `lane`'s queue (`ingestions.due`); under Postgres, Postgres's queue for the org
    in turn (`pg_jobs.due`). One statement either way. Neither offers a job of the
    `refused` orgs (`org_registry.work_refused`), nor one routed to an extractor service
    whose hold runs in this process (`held_routes`), nor while a run asks it whether it is
    back one whose hold ran out (`probing`, the routes of the runs in flight): such a job is
    left out by the format its route is read by and its media type, after its source's
    pick, so its namespace offers its next job on a route that is up. Once the hold ends the
    read offers that route's jobs again, and the first one run asks the service whether it
    is back. A job an earlier build queued has no route format stored and is not left out:
    the worker checks each job's route before it leases it (`offered`)."""
    held = held_routes(lane, asking={r for r in probing if dependency_holds.service_released(r)})
    if not pg.enabled():
        return await ingestions.due(
            limit, stale_after_s=stale_after_s, refused=refused, lane=lane, held=held
        )
    jobs = await pg_jobs.due(
        limit,
        stale_after_s=stale_after_s,
        refused=refused,
        after=_last_org.get(lane, ""),
        lane=lane,
        held=held,
    )
    if jobs:
        _last_org[lane] = jobs[0]["org"]
    return jobs


def held_routes(lane: Lane, *, asking: Collection[str] = ()) -> job_routes.HeldRoutes:
    """The formats and media types of `lane` routed to the extractor services whose hold
    runs in this process (`dependency_holds.held_services`), or that a run in flight asks
    whether they are back (`asking`), as the deployment's routes send them."""
    return job_routes.held_routes(
        dependency_holds.held_services() | frozenset(asking),
        settings.document_extractor_routes(),
        settings.document_extractor_url,
        _LANE_FORMATS[lane],
    )


@dataclass(frozen=True)
class Offered:
    jobs: list[dict[str, Any]]  # the candidates a run may take, in the queue's order
    passed: Counter[str]  # the candidates passed over, by the URL of the route they wait for


async def offered(
    limit: int,
    *,
    stale_after_s: float,
    refused: Sequence[str],
    lane: Lane,
    route_of: Callable[[dict[str, Any]], str],
    probing: set[str],
) -> Offered:
    """`due`'s candidates, one queue statement, less those passed over with no run: a job
    whose route (`route_of`) is held, which the read could not leave out (an earlier build
    queued it, or the hold began after the read), and a job of a route whose hold ran out
    with no answer since (`dependency_holds.service_released`) past the first one the read
    offered. `probing` holds the routes of the runs in flight, whose jobs the read leaves
    out while such a run asks the service whether it is back, and gains the route of each
    such first job kept. So a hold's end lets one job ask the service, and the rest wait
    for its answer or its renewed hold. A job passed over is not leased, read or written,
    except one with no value in the column the read leaves a route out by (an earlier
    build queued it): its route format is written (`fill_route_format`), so the next read
    leaves it out and its namespace offers its next job. A job of an org the pass takes no
    work of (`org_registry.takes_work` over `refused`), which the read could not leave
    out, is left out first: it is neither kept, passed over nor written, and probes no
    route."""
    jobs = await due(
        limit, stale_after_s=stale_after_s, refused=refused, lane=lane, probing=probing
    )
    kept: list[dict[str, Any]] = []
    passed: Counter[str] = Counter()
    # The read misses a deleted org's job under ClickHouse, and on a cell an org with no row.
    for job in org_registry.taken(jobs, refused, lambda j: j["org"]):
        route = route_of(job)
        released = bool(route) and dependency_holds.service_released(route)
        if released and route not in probing:
            probing.add(route)
        elif route and (released or dependency_holds.service_held(route) is not None):
            passed[route] += 1
            if not job.get(ingestions.route_column(lane)):
                await fill_route_format(job)
            continue
        kept.append(job)
    return Offered(kept, passed)


def held_outcome(passed: Counter[str]) -> dict[str, int | str]:
    """What a pass's outcome says of the candidates it passed over: how many, and the host
    of each route they wait for (its URL's credentials left out)."""
    hosts = sorted({urlsplit(url).netloc.rpartition("@")[2] for url in passed})
    return {"passed_over": sum(passed.values()), "held_route": ",".join(hosts)}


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
    job its namespace's quota or spend share or its source holds back while that wait lasts
    (`source_busy`, in the transcribe lane a source paused or held by its environment tier,
    or a credential checkout that did not answer), and the jobs of an org a pass takes no
    work of (`org_registry.takes_work` over `refused`, as the fill asks: suspended, being
    deleted or deleted) are left out."""
    if pg.enabled():
        by_org = await pg_jobs.oldest_open(lane, refused=refused)
    else:
        by_org = await ingestions.oldest_open(lane)
    oldest: dict[str, datetime] = {}
    for (fmt, org), at in by_org.items():
        if org_registry.takes_work(org, refused) and (fmt not in oldest or at < oldest[fmt]):
            oldest[fmt] = at
    return oldest

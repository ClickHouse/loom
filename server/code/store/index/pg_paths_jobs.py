"""Shipped indexes kept as Postgres jobs, under the Postgres authority: one job of kind
`code_paths` a `code.paths_ingest` batch (`loom.jobs`, `server/core/jobs.py`), its id
derived from the batch id, the kind and the namespace (`scip_jobs.job_id`), with a hash row
per recorded part (`loom.job_part_hashes`) and the shipment's header written once in
`loom.job_headers`. The payload is small and of fixed size: the batch's fields, where its
parts are stored (`parts_in`, with the bucket prefix `parts_at`), how many it has recorded
(`received`), their bytes and when it last recorded one (`touched`), and the apply's
`cursor` once a run has taken the batch: the start writes no cursor key, so
`payload ? 'cursor'` means taken. The parts' bytes go where the upload placed the job when
it created it, as a `code_scip` job's do (`pg_scip_jobs`): the job's own prefix in the
document bucket (`scip_objects`), or ClickHouse `loom.code_paths_parts`.

A statement that finds a job names the kind, so a row of another kind under the id is
neither read nor written; the writes to a job its row lock holds scope by (org, id). A
namespace's jobs are started one at a time under a transaction-scoped advisory lock, each
created at `clock_timestamp()`, so (created_at, id) orders them as they were started. A job
is `ready` and not due until it has recorded every part; it is then due at its
`created_at`, and the apply's claim takes a namespace's oldest created due job first (its
serial key). The apply saves its cursor and the paths it applied in the payload under its
claim's token (`JobBatches`), and a run that stops without settling the batch hands the job
back (`hand_back`). An upload records a part under a lease of its own, kept in
`fenced_until`, which an erasure's fence reports in every state. A start is held to what a
namespace and an org may hold of the jobs that wait to be applied (`Limits`, `Room`), and
ends the namespace's jobs their senders left (`_END_LEFT`); a started job is refused no part
for room."""

from __future__ import annotations

import contextlib
import dataclasses
from bisect import bisect_left
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import datetime
from typing import Any, NamedTuple, cast
from uuid import UUID

from server.code.domain.index.path_snapshot import PathsHeader
from server.code.domain.index.paths_jobs import KIND, RETENTION_DAYS
from server.code.domain.index.scip_jobs import job_id
from server.code.store.index import pg_scip_jobs, scip_objects, upload_jobs
from server.code.store.index.paths_staging import PathsBatch, PathsPart
from server.code.store.index.repo import CodeRepo
from server.core import governance_journal, jobs, org_registry, pg, rmt_carry
from server.core.ch import get_client

_KEEP_S = RETENTION_DAYS * 86400.0

# The job as an upload finds it, locked: its state, payload and age.
_LOCK = """
SELECT state, payload, extract(epoch FROM clock_timestamp() - created_at) AS age_s
FROM loom.jobs WHERE org = $1 AND id = $2 AND kind = $3 AND namespace = $4
FOR UPDATE
"""
# This part's recorded hash and, for part 0, the stored header. A statement of its own
# after the lock: one that waits for a row lock re-reads only the locked row and keeps its
# first snapshot of every other table, which misses what the lock's holder recorded.
_RECORDED = """
SELECT coalesce((SELECT payload_hash FROM loom.job_part_hashes
        WHERE org = $1 AND job_id = $2 AND seq = $3), '') AS recorded,
    coalesce((SELECT header FROM loom.job_headers
        WHERE org = $1 AND job_id = $2 AND $3 = 0), '') AS header
"""
# Held to the transaction's end: a namespace's starts run one at a time, so each one's
# `created_at` is later than every job of the namespace already committed, and each counts
# the waiting jobs the ones before it created and ends the left ones.
_START_LOCK = (
    "SELECT pg_advisory_xact_lock(hashtextextended("
    "'loom.code_paths/' || $1::text || '/' || $2::text, 0))"
)
# A job not applied yet: ready or running, and the apply has not taken it (no cursor).
_UNAPPLIED = "state IN ('ready', 'running') AND NOT payload ? 'cursor'"
# An unapplied job waits, as `paths_staging._WAITING` has a batch wait, while it was started
# less than $3 seconds ago, and either every part of it is recorded or it was started or
# recorded a part less than $4 seconds ago: one that lacks a part and took none since then
# was left by its sender.
_WAITS = """
created_at > clock_timestamp() - make_interval(secs => $3)
  AND ((payload->>'received')::int >= (payload->>'total_parts')::int
    OR coalesce((payload->>'touched')::timestamptz, created_at)
      > clock_timestamp() - make_interval(secs => $4))
"""
# The batch ids of the namespace's first $6 waiting jobs.
_WAITING = f"""
SELECT payload->>'batch_id' AS batch_id FROM loom.jobs
WHERE org = $1 AND kind = $2 AND namespace = $5 AND {_UNAPPLIED} AND {_WAITS}
ORDER BY created_at, id LIMIT $6
"""
# The bytes the recorded parts of the org's waiting jobs hold.
_ORG_WAITING = f"""
SELECT coalesce(sum((payload->>'bytes')::bigint), 0) FROM loom.jobs
WHERE org = $1 AND kind = $2 AND {_UNAPPLIED} AND {_WAITS}
"""
# The namespace's jobs their senders left, failed with the error $6: ready, not taken, short
# of a part and no longer waiting. A claim takes a job only once it is complete, so it never
# took one of these. Each start ends them all, so a namespace holds few.
_END_LEFT = f"""
UPDATE loom.jobs SET state = 'failed', token = token + 1, last_error = $6,
    lease_until = clock_timestamp(), finished_at = clock_timestamp(),
    updated_at = clock_timestamp()
WHERE org = $1 AND kind = $2 AND namespace = $5 AND state = 'ready' AND NOT payload ? 'cursor'
  AND (payload->>'received')::int < (payload->>'total_parts')::int AND NOT ({_WAITS})
RETURNING payload
"""
# A new job, ready and not due, with its header row; nothing when the id is taken.
_START = """
WITH job AS (
    INSERT INTO loom.jobs (org, id, kind, namespace, fair_key, serial_key, payload,
        lease_until, created_at)
    VALUES ($1, $2, $3, $4, $4, $4, $5::jsonb, 'infinity', clock_timestamp())
    ON CONFLICT (org, id) DO NOTHING
    RETURNING org, id
)
INSERT INTO loom.job_headers (org, job_id, header) SELECT org, id, $6 FROM job
RETURNING 1
"""
_LEASE = """
UPDATE loom.jobs SET updated_at = clock_timestamp(),
    fenced_until = GREATEST(fenced_until, clock_timestamp() + make_interval(secs => $3))
WHERE org = $1 AND id = $2
RETURNING fenced_until
"""
# The job an upload created, deleted when the upload was refused before it stored its part:
# only while it holds no recorded part and no later upload has leased it.
_DROP = """
DELETE FROM loom.jobs j
WHERE j.org = $1 AND j.id = $2 AND j.kind = $3 AND j.fenced_until = $4
  AND NOT EXISTS (SELECT 1 FROM loom.job_part_hashes h WHERE h.org = j.org AND h.job_id = j.id)
"""
_RECORD = """
INSERT INTO loom.job_part_hashes (org, job_id, seq, payload_hash, bytes, put_id)
VALUES ($1, $2, $3, $4, $5, $6)
"""
# The counts with the time of this part, and the job due at its creation once complete, so a
# claim keeps the order the batches were started in.
_SAVE = """
UPDATE loom.jobs SET updated_at = clock_timestamp(),
    payload = $3::jsonb || jsonb_build_object('touched', clock_timestamp()),
    lease_until = CASE WHEN $4 THEN LEAST(lease_until, created_at) ELSE lease_until END
WHERE org = $1 AND id = $2
"""
_STATUS = """
SELECT j.id, j.state, j.payload, j.last_error, j.finished_at, coalesce(hd.header, '') AS header
FROM loom.jobs j
LEFT JOIN loom.job_headers hd ON hd.org = j.org AND hd.job_id = j.id
WHERE j.org = $1 AND j.id = $2 AND j.kind = $3 AND j.namespace = $4 AND j.state <> 'cancelled'
"""
# The job the namespace started last.
_NEWEST = """
SELECT j.id, j.state, j.payload, j.last_error, j.finished_at, coalesce(hd.header, '') AS header
FROM loom.jobs j
LEFT JOIN loom.job_headers hd ON hd.org = j.org AND hd.job_id = j.id
WHERE j.org = $1 AND j.kind = $2 AND j.namespace = $3 AND j.state <> 'cancelled'
ORDER BY j.created_at DESC, j.id DESC
LIMIT 1
"""
_MISSING = """
SELECT s AS seq FROM generate_series(0, $3::int - 1) AS s
WHERE NOT EXISTS (SELECT 1 FROM loom.job_part_hashes h
    WHERE h.org = $1 AND h.job_id = $2 AND h.seq = s)
ORDER BY s LIMIT $4
"""
# The job's creation and its header, which the apply reads as a batch row's.
_BATCH = """
SELECT j.created_at, coalesce(hd.header, '') AS header FROM loom.jobs j
LEFT JOIN loom.job_headers hd ON hd.org = j.org AND hd.job_id = j.id
WHERE j.org = $1 AND j.id = $2 AND j.kind = $3
"""
# Whether a job the namespace started later than the job $2 has been taken: its cursor stays
# in its payload through done and failed.
_OVERTAKEN = """
SELECT EXISTS (
    SELECT 1 FROM loom.jobs o JOIN loom.jobs j ON j.org = o.org AND j.id = $2
    WHERE o.org = $1 AND o.kind = $3 AND o.namespace = $4 AND o.payload ? 'cursor'
      AND (o.created_at, o.id) > (j.created_at, j.id))
"""
# The oldest job the namespace started before the job $2 that is ready to apply (complete,
# or begun and handed back), and the seconds until it is due.
_OLDER_READY = """
SELECT o.created_at, greatest(extract(epoch FROM o.lease_until - now()), 0) AS due_in_s
FROM loom.jobs o JOIN loom.jobs j ON j.org = o.org AND j.id = $2
WHERE o.org = $1 AND o.kind = $3 AND o.namespace = $4 AND o.state = 'ready'
  AND o.lease_until <> 'infinity' AND (o.created_at, o.id) < (j.created_at, j.id)
ORDER BY o.created_at, o.id LIMIT 1
"""
# A run that stops without settling its batch: ready again $5 seconds from now at the cursor
# its saves left, `handed_back` raised so the claim's attempt does not count toward the
# cap. Its sends started before now, so an erasure waits them out (`fenced_until`), as
# `jobs.fail`'s retry does.
_HAND_BACK = """
UPDATE loom.jobs j SET state = 'ready', last_error = $4,
    fenced_until = GREATEST(j.fenced_until, LEAST(j.lease_until, clock_timestamp())),
    lease_until = clock_timestamp() + make_interval(secs => $5),
    payload = jsonb_set(j.payload, '{handed_back}',
        to_jsonb(coalesce((j.payload->>'handed_back')::int, 0) + 1)),
    updated_at = clock_timestamp()
WHERE j.org = $1 AND j.id = $2 AND j.token = $3 AND j.state = 'running'
RETURNING 1
"""
# A job ready to apply: ready or running once every part is recorded (a start leaves its
# job not due, at 'infinity', until then), of an org not listed in $3 and not deleted. A
# job its sender left never counts.
_READY_JOB = f"""j.kind = $1 AND j.state IN ('ready', 'running') AND j.lease_until <> 'infinity'
  AND {org_registry.pg_refused_sql("j.org", 3)}"""
# The jobs ready to apply, every namespace's, counted up to $2, and the seconds since the
# last part of the oldest of them was recorded.
_BACKLOG = f"""
SELECT (SELECT count(*) FROM (SELECT 1 FROM loom.jobs j WHERE {_READY_JOB} LIMIT $2) c)
        AS pending,
    (SELECT extract(epoch FROM clock_timestamp()
            - min(coalesce((j.payload->>'touched')::timestamptz, j.created_at)))
     FROM loom.jobs j WHERE {_READY_JOB}) AS oldest
"""


@dataclasses.dataclass(frozen=True)
class Found:
    """A job as an upload finds it under its row lock: its state and payload, whether a
    run has taken it, how long ago it was started, its part count, this part's recorded
    hash ('' for none) and, for part 0, its stored header."""

    state: str
    payload: dict[str, Any]
    taken: bool
    age_s: float
    total_parts: int
    recorded: str
    header: str


# Refuses a part the job does not take (raises), or says whether its content is recorded.
Check = Callable[[Found], bool]
# Refuses a start (raises), given the batch ids of the namespace's first waiting jobs and
# the bytes the org's waiting jobs hold.
Room = Callable[[list[str], int], None]


@dataclasses.dataclass(frozen=True)
class Limits:
    """What a start reads: up to `waiting` of the namespace's waiting jobs. A job waits
    (`_WAITS`) while started in the last `window_s` seconds, and complete or started or
    given a part in the last `idle_s`."""

    waiting: int
    window_s: float
    idle_s: float


@dataclasses.dataclass(frozen=True)
class Left:
    """A job a start ended: its batch and where its parts are stored."""

    batch_id: str
    parts_in: str
    parts_at: str


@dataclasses.dataclass(frozen=True)
class Begun:
    """A job taking a part: its id and state, whether this upload created it, whether the
    part is recorded with this content already (nothing to store), where its parts go
    (`bucket` under the prefix `parts_at`, or `clickhouse`), its counts, the end of the
    upload lease taken on it (None when none was taken), and the left jobs its start ended."""

    job: UUID
    state: str
    created: bool
    stored: bool
    parts_in: str
    parts_at: str
    received: int
    total_parts: int
    lease_end: datetime | None
    left: list[Left]


@dataclasses.dataclass(frozen=True)
class Status:
    batch_id: str
    state: str
    payload: dict[str, Any]
    error: str
    finished_at: datetime | None
    header: str
    missing: list[int]


class Older(NamedTuple):
    """An older batch of a namespace that is ready to apply: when it was started, and the
    seconds until a claim may take it."""

    created_at: datetime
    due_in_s: float


def _id(batch_id: str, namespace: str) -> UUID:
    return job_id(KIND, batch_id, namespace)


async def _locked(conn: Any, org: str, job: UUID, namespace: str, seq: int) -> Found | None:
    """The job under its row lock with this part's recorded hash; None when there is none."""
    row = await conn.fetchrow(_LOCK, org, job, KIND, namespace)
    if row is None:
        return None
    part = await conn.fetchrow(_RECORDED, org, job, seq)
    payload = dict(row["payload"])
    return Found(
        state=str(row["state"]),
        payload=payload,
        taken="cursor" in payload,
        age_s=float(row["age_s"]),
        total_parts=int(payload["total_parts"]),
        recorded=str(part["recorded"]),
        header=str(part["header"]),
    )


def _new_payload(batch_id: str, header: PathsHeader, parts_at: str | None) -> dict[str, Any]:
    placed = (
        {"parts_in": "bucket", "parts_at": parts_at} if parts_at else {"parts_in": "clickhouse"}
    )
    return {
        "batch_id": str(UUID(batch_id)),
        "commit_sha": header.commit_sha,
        "base_sha": header.base_sha,
        "complete": header.complete,
        "total_parts": header.total_parts,
        **placed,
        "received": 0,
        "bytes": 0,
    }


async def begin_part(
    org: str,
    namespace: str,
    batch_id: str,
    seq: int,
    header: PathsHeader | None,
    check: Check,
    *,
    room: Room,
    limits: Limits,
    left_error: str,
    parts_at: str | None,
) -> Begun | None:
    """The batch's job under an upload lease of `UPLOAD_LEASE_S` from now (`upload_jobs`),
    in one transaction under its row lock, held to `check`. A missing job is started with
    `header` (part 0's) when `room` lets it, and its start fails the namespace's left jobs
    with `left_error`; None when there is no job and no `header`. A cancelled job (an
    erasure fenced it) and a part `check` finds recorded with this content take no lease. A
    job created here keeps its parts under the bucket prefix `parts_at`, or in ClickHouse
    for None."""
    job = _id(batch_id, namespace)
    bounds = (org, KIND, float(limits.window_s), float(limits.idle_s))
    left: list[Left] = []
    async with pg.transaction() as conn:
        found = await _locked(conn, org, job, namespace, seq)
        created = False
        if found is None and header is not None:
            await conn.execute(_START_LOCK, org, namespace)
            # A start of this batch that held the lock before this one may have made the job.
            found = await _locked(conn, org, job, namespace, seq)
            if found is None:
                args = (*bounds, namespace, int(limits.waiting))
                waiting = [str(r["batch_id"]) for r in await conn.fetch(_WAITING, *args)]
                room(waiting, int(await conn.fetchval(_ORG_WAITING, *bounds)))
                ended = await conn.fetch(_END_LEFT, *bounds, namespace, left_error)
                left = [_left(dict(r["payload"])) for r in ended]
                new = _new_payload(batch_id, header, parts_at)
                start = (org, job, KIND, namespace, new, header.canonical())
                created = await conn.fetchval(_START, *start) is not None
                found = await _locked(conn, org, job, namespace, seq)
        if found is None:
            return None
        begun = Begun(
            job=job,
            state=found.state,
            created=created,
            stored=False,
            parts_in=str(found.payload["parts_in"]),
            parts_at=str(found.payload.get("parts_at") or ""),
            received=int(found.payload["received"]),
            total_parts=found.total_parts,
            lease_end=None,
            left=left,
        )
        if begun.state == "cancelled":
            return begun
        if check(found):
            return dataclasses.replace(begun, stored=True)
        lease_end = await conn.fetchval(_LEASE, org, job, float(upload_jobs.UPLOAD_LEASE_S))
    return dataclasses.replace(begun, lease_end=lease_end)


def _left(payload: dict[str, Any]) -> Left:
    return Left(
        batch_id=str(payload["batch_id"]),
        parts_in=str(payload["parts_in"]),
        parts_at=str(payload.get("parts_at") or ""),
    )


async def drop_unrecorded(org: str, begun: Begun) -> None:
    """Delete the job an upload created and was refused for before it stored its part,
    so that an erasure that finished in between keeps no row of it. A job that has
    recorded a part, or that a later upload has leased since, is kept."""
    if begun.created and begun.lease_end is not None:
        with governance_journal.not_journalled("store.settled"):  # staged, never used
            await pg.execute(_DROP, org, begun.job, KIND, begun.lease_end)


async def record_part(
    org: str,
    namespace: str,
    batch_id: str,
    seq: int,
    payload_hash: str,
    size: int,
    check: Check,
    *,
    put_id: UUID | None,
) -> tuple[int, int] | None:
    """Record a part whose bytes have landed, under the job's row lock, once `check`
    passes: its hash row with the put that stored it in the bucket (None for ClickHouse),
    and the job's counts, due at its creation once complete. A part `check` finds recorded
    with this content is not recorded again. Returns the parts received and the batch's
    part count; None when the job is gone or cancelled."""
    job = _id(batch_id, namespace)
    async with pg.transaction() as conn:
        found = await _locked(conn, org, job, namespace, seq)
        if found is None or found.state == "cancelled":
            return None
        payload = dict(found.payload)
        total = found.total_parts
        if not check(found):
            await conn.execute(_RECORD, org, job, seq, payload_hash, size, put_id)
            payload["received"] = int(payload["received"]) + 1
            payload["bytes"] = int(payload["bytes"]) + size
            await conn.execute(_SAVE, org, job, payload, payload["received"] >= total)
    return int(payload["received"]), total


async def status(org: str, namespace: str, batch_id: str, *, missing_shown: int) -> Status | None:
    """The batch's job, or with `batch_id` '' the job the namespace started last, with its
    header and up to `missing_shown` of the part numbers it has not recorded; None when
    there is none or an erasure cancelled it."""
    if batch_id:
        row = await pg.fetchrow(_STATUS, org, _id(batch_id, namespace), KIND, namespace)
    else:
        row = await pg.fetchrow(_NEWEST, org, KIND, namespace)
    if row is None:
        return None
    payload = dict(row["payload"])
    total = int(payload["total_parts"])
    missing = await pg.fetch(_MISSING, org, row["id"], total, int(missing_shown))
    return Status(
        batch_id=str(payload["batch_id"]),
        state=str(row["state"]),
        payload=payload,
        error=str(row["last_error"]),
        finished_at=row["finished_at"],
        header=str(row["header"]),
        missing=[int(r["seq"]) for r in missing],
    )


async def overtaken(job: jobs.Job) -> bool:
    """Whether a run has taken a batch the job's namespace started after this one."""
    return bool(await pg.fetchval(_OVERTAKEN, job.org, job.id, KIND, job.namespace))


async def older_ready(job: jobs.Job) -> Older | None:
    """The oldest batch the job's namespace started before this one that is ready to
    apply, None for none."""
    row = await pg.fetchrow(_OLDER_READY, job.org, job.id, KIND, job.namespace)
    return None if row is None else Older(row["created_at"], float(row["due_in_s"]))


async def hand_back(job: jobs.Job, reason: str, *, delay_s: float) -> None:
    """End the run without settling the batch: ready again `delay_s` from now at its
    saved cursor, `handed_back` raised. JobLost when the run no longer holds the job."""
    args = (job.org, job.id, job.token, reason, float(delay_s))
    if await pg.fetchval(_HAND_BACK, *args) is None:
        raise jobs.JobLost(f"job {job.id} is no longer held under token {job.token}")


async def backlog(cap: int, left_out: Sequence[str]) -> tuple[int, float | None]:
    """The jobs ready to apply (`_BACKLOG`) of every org but the `left_out` ones and the
    deleted ones, counted up to `cap` + 1 so that more than `cap` says the count stopped,
    and how many seconds the oldest of them has waited since its last part was recorded
    (None for none)."""
    row = await pg.fetchrow(_BACKLOG, KIND, int(cap) + 1, list(left_out))
    oldest = row["oldest"]
    return int(row["pending"]), None if oldest is None else max(float(oldest), 0.0)


async def sweep(limit: int, after: datetime | None) -> tuple[int, datetime | None]:
    """Delete the jobs enqueued more than the retention ago (`upload_jobs.sweep`), a job
    counting itself, its header row and its hash rows."""
    return await upload_jobs.sweep(KIND, _KEEP_S, limit, after, own_rows=2)


async def due_age(after: datetime | None) -> float:
    """Seconds since the first job `sweep` would delete from `after` passed the
    retention; 0 for none."""
    return await jobs.enqueued_due_age(KIND, _KEEP_S, after)


class _LeasedWrites:
    """The ClickHouse client methods the code store calls, its inserts and statements sent
    under `leased` and its reads the client's own. It serves no other method, so a store
    method that would write some other way fails rather than write past the lease."""

    def __init__(
        self, ch: Any, leased: Callable[[], contextlib.AbstractAsyncContextManager[None]]
    ) -> None:
        self._ch, self._leased = ch, leased

    async def query_one(self, *args: Any, **kwargs: Any) -> Any:
        return await self._ch.query_one(*args, **kwargs)

    async def query_all(self, *args: Any, **kwargs: Any) -> Any:
        return await self._ch.query_all(*args, **kwargs)

    async def insert(self, *args: Any, **kwargs: Any) -> None:
        async with self._leased():
            await self._ch.insert(*args, **kwargs)

    async def execute(self, *args: Any, **kwargs: Any) -> None:
        async with self._leased():
            await self._ch.execute(*args, **kwargs)


def _index_store(leased: Callable[[], contextlib.AbstractAsyncContextManager[None]]) -> CodeRepo:
    """The code store whose every ClickHouse insert and statement is sent under `leased`."""
    return CodeRepo(cast(Any, _LeasedWrites(get_client(), leased)))


class JobBatches:
    """A claimed `code_paths` job as the apply reads and settles its batch
    (`paths_apply.Batches`): its parts are the ones it recorded, read by the hash each
    recorded, and its cursor and paths applied are saved in the job under its token; the
    outcome the apply settles is kept in `ended` for the worker, which ends the job.
    `index` is the code store the apply writes the index through, every ClickHouse write
    sent under the run's lease, renewed right before it (`leased`)."""

    def __init__(self, held: jobs.Held, lease_s: float) -> None:
        self._held, self._lease_s = held, lease_s
        self.index = _index_store(self.leased)
        self._parts: dict[int, pg_scip_jobs.Recorded] | None = None
        self._seqs: list[int] = []
        self.ended: tuple[str, str] | None = None

    @contextlib.asynccontextmanager
    async def leased(self) -> AsyncIterator[None]:
        """One write under the run's lease, renewed for it (`jobs.renew`, which raises
        JobLost once a fence or another claim has raised the token), so an erasure that
        fences the job waits for its last insert. Each write takes a lease of its own:
        `rmt_carry.under_lease` keeps the earliest end of nested leases, so one taken
        around a whole round would refuse the round's late inserts."""
        self._held.job = await jobs.renew(self._held.job, self._lease_s)
        with rmt_carry.under_lease(self._held.job.deadline):
            yield

    async def batch(self) -> PathsBatch:
        """The job's batch as the apply reads a batch row."""
        job = self._held.job
        row = await pg.fetchrow(_BATCH, job.org, job.id, KIND)
        p = job.payload
        return PathsBatch(
            org=job.org,
            namespace=job.namespace,
            batch_id=UUID(str(p["batch_id"])),
            commit_sha=str(p["commit_sha"]),
            base_sha=str(p["base_sha"]),
            complete=bool(p["complete"]),
            total_parts=int(p["total_parts"]),
            header=str(row["header"]),
            status="pending",
            error="",
            cursor=str(p.get("cursor", "")),
            paths_applied=int(p.get("paths_applied") or 0),
            applied_at=None,
            created_at=row["created_at"],
            version=0,
        )

    async def write_paths_batch(self, row: PathsBatch, **changes: Any) -> PathsBatch:
        """The apply's cursor and paths applied, saved in the job under its token; an
        outcome (`status`) is kept for the worker."""
        if "status" in changes:
            self.ended = (str(changes["status"]), str(changes.get("error") or ""))
        else:
            saved = {k: changes[k] for k in ("cursor", "paths_applied") if k in changes}
            self._held.job = await jobs.save(self._held.job, self._held.job.payload | saved)
        return cast(PathsBatch, {**row, **changes})

    async def paths_parts(
        self, org: str, ns: str, batch_id: str, first_seq: int, limit: int
    ) -> list[PathsPart]:
        """Up to `limit` of the job's recorded parts from part `first_seq` on, in order, as
        their store still holds them: the object of the put each names in the bucket, or
        the `code_paths_parts` row of its hash. Under this authority no part lease guards
        an upload, so ClickHouse may hold two rows of one part; the recorded hash names
        the one the job took."""
        job = self._held.job
        if self._parts is None:
            self._parts = await pg_scip_jobs.recorded_parts(job)
            self._seqs = sorted(self._parts)
        first = bisect_left(self._seqs, first_seq)
        wanted = {s: self._parts[s] for s in self._seqs[first : first + limit]}
        if job.payload.get("parts_in") == "bucket":
            puts = {s: p.put_id for s, p in wanted.items() if p.put_id is not None}
            found = await scip_objects.read(str(job.payload["parts_at"]), puts)
            return [
                {"seq": s, "payload": payload, "payload_hash": wanted[s].payload_hash}
                for s, payload in sorted(found.items())
            ]
        named = {s: p.payload_hash for s, p in wanted.items()}
        return await self.index.paths_parts_named(org, ns, batch_id, named)

    async def older_paths_batch_ready(self, org: str, ns: str, created_at: datetime) -> bool:
        """Whether the namespace started a batch before this job's (`created_at`) that is
        ready to apply (`older_ready`)."""
        if (org, ns) != (self._held.job.org, self._held.job.namespace):
            raise ValueError("the apply of a job reads its own namespace's batches")
        return await older_ready(self._held.job) is not None

"""Compiler-tier uploads kept as Postgres jobs, under the Postgres authority: one job of kind
`code_scip` a batch (`loom.jobs`, `server/core/jobs.py`), its id derived from the batch id,
the kind and the namespace (`scip_jobs.job_id`), with a hash row per recorded part
(`loom.job_part_hashes`). Its payload is small: the batch's fields, where its parts are
stored (`parts_in`, with the bucket prefix `parts_at`), how many it has recorded
(`received`, its hash rows) and their bytes, how often an upload recorded one (`sent`), the
parts a failed one's run found no longer stored (`gone`), and the runs the apply's cap does
not count (`handed_back`): those handed back at a pass's end or held for its tier's rows or
fence, and every one before an upload last replaced a part. The parts' bytes go where the
upload placed the job when it created it: the job's own prefix in the document bucket
(`scip_objects`), each hash row naming the put that landed, or ClickHouse
`loom.code_scip_parts`, as under the ClickHouse authority.

Every statement names the kind, so a row of another kind under the id is neither read nor
written. A job is `ready` and not due (`lease_until` 'infinity') until it has recorded
every part; it is then due at its `created_at`, so the claim takes a namespace's batches in
the order they were created. The apply worker claims it by the jobs table's claim and ends
it under its token; the upload records parts under a lease of its own, kept in
`fenced_until`, which an erasure's fence reports in every state."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID

from server.code.domain.index.compiler_tiers import watermark_key_for
from server.code.domain.index.scip_jobs import KIND, RETENTION_DAYS, job_id
from server.code.store.index import scip_objects, upload_jobs
from server.core import jobs, pg

_KEEP_S = RETENTION_DAYS * 86400.0

# The job created if missing, not due, or the upload lease set on it in whatever state, and
# its payload; a cancelled one (an erasure fenced it) or a row of another kind returns
# nothing.
_BEGIN = """
INSERT INTO loom.jobs AS j (org, id, kind, namespace, fair_key, serial_key, payload,
    lease_until, fenced_until)
VALUES ($1, $2, $3, $4, $4, $4, $5::jsonb, 'infinity',
    clock_timestamp() + make_interval(secs => $6))
ON CONFLICT (org, id) DO UPDATE SET updated_at = clock_timestamp(),
    fenced_until = GREATEST(j.fenced_until, EXCLUDED.fenced_until)
WHERE j.kind = $3 AND j.namespace = $4 AND j.state <> 'cancelled'
RETURNING j.state, j.payload
"""
_LOCK = (
    "SELECT state, attempts, payload FROM loom.jobs WHERE org = $1 AND id = $2 AND kind = $3 "
    "AND namespace = $4 FOR UPDATE"
)
_RECORDED = (
    "SELECT payload_hash, bytes FROM loom.job_part_hashes "
    "WHERE org = $1 AND job_id = $2 AND seq = $3"
)
_RECORD = """
INSERT INTO loom.job_part_hashes (org, job_id, seq, payload_hash, bytes, put_id)
VALUES ($1, $2, $3, $4, $5, $6)
ON CONFLICT (org, job_id, seq) DO UPDATE
    SET payload_hash = EXCLUDED.payload_hash, bytes = EXCLUDED.bytes, put_id = EXCLUDED.put_id
"""
# The parts a smaller `total_parts` leaves out of the batch.
_DROP_FROM = """
WITH gone AS (
    DELETE FROM loom.job_part_hashes WHERE org = $1 AND job_id = $2 AND seq >= $3
    RETURNING bytes)
SELECT count(*) AS parts, coalesce(sum(bytes), 0) AS bytes FROM gone
"""
# The counts, and for a ready job its due time: at its creation once complete, so the
# claim keeps the order the batches were created in, else never. A running job's
# `lease_until` is its run's lease, and a finished one's when it ended: both stay.
_SAVE = """
UPDATE loom.jobs SET payload = $3::jsonb, updated_at = clock_timestamp(),
    lease_until = CASE WHEN state <> 'ready' THEN lease_until
        WHEN $4 THEN LEAST(lease_until, created_at) ELSE 'infinity' END
WHERE org = $1 AND id = $2
"""
_STATUS = (
    "SELECT state, payload, last_error, finished_at FROM loom.jobs "
    "WHERE org = $1 AND id = $2 AND kind = $3 AND namespace = $4 AND state <> 'cancelled'"
)
# A finished job ready again, due once complete; the runs it counts start again. A run's
# insert that timed out on the client may still run on the server, so an erasure waits out
# the later of the insert bound from when the job ended and an upload's lease
# (`fenced_until`).
_RETRY = """
UPDATE loom.jobs j SET state = 'ready', attempts = 0, finished_at = NULL, last_error = '',
    payload = jsonb_set(j.payload, '{handed_back}', '0'),
    fenced_until = GREATEST(j.fenced_until, LEAST(j.lease_until, clock_timestamp())),
    lease_until = CASE WHEN (j.payload->>'received')::int >= (j.payload->>'total_parts')::int
        THEN j.created_at ELSE 'infinity' END,
    updated_at = clock_timestamp()
WHERE j.org = $1 AND j.id = $2 AND j.kind = $3 AND j.namespace = $4
  AND j.state IN ('done', 'failed')
"""
_FOUND = (
    "SELECT 1 FROM loom.jobs WHERE org = $1 AND id = $2 AND kind = $3 AND namespace = $4 "
    "AND state <> 'cancelled'"
)
_PARTS = (
    "SELECT seq, payload_hash, bytes, put_id FROM loom.job_part_hashes "
    "WHERE org = $1 AND job_id = $2 AND seq < $3 ORDER BY seq"
)
# A run handed back at its pass's end: ready at once and first among its org's due jobs, so
# the next pass that serves the org takes it before the rest; `handed_back` counts it unless
# the run had a whole pass ($5 is 0). Its sends started before now, so an erasure waits out
# the later of the insert bound from now and an upload's lease (`fenced_until`).
_HAND_BACK = """
UPDATE loom.jobs j SET state = 'ready', last_error = $4, lease_until = '-infinity',
    fenced_until = GREATEST(j.fenced_until, LEAST(j.lease_until, clock_timestamp())),
    payload = jsonb_set(j.payload, '{handed_back}',
        to_jsonb(LEAST(j.attempts, coalesce((j.payload->>'handed_back')::int, 0) + $5::int))),
    updated_at = clock_timestamp()
WHERE j.org = $1 AND j.id = $2 AND j.token = $3 AND j.state = 'running'
RETURNING 1
"""

# A run whose batch waits for its tier's rows or its fence (`scip_apply._apply_held`): still
# running, so its namespace's later batches stay behind it, and taken again in place once
# its lease passes, `$5` seconds from now. `handed_back` counts the run, so the wait does
# not count toward the apply's cap.
_HOLD = """
UPDATE loom.jobs j SET last_error = $4,
    lease_until = clock_timestamp() + make_interval(secs => $5),
    payload = jsonb_set(j.payload, '{handed_back}',
        to_jsonb(LEAST(j.attempts, coalesce((j.payload->>'handed_back')::int, 0) + 1))),
    updated_at = clock_timestamp()
WHERE j.org = $1 AND j.id = $2 AND j.token = $3 AND j.state = 'running'
RETURNING 1
"""
# The producers of the namespace's batches no run has ended that hold every part, read
# through `jobs_due`.
_WAITING_PRODUCERS = """
SELECT DISTINCT payload->>'producer' AS producer FROM loom.jobs
WHERE kind = $1 AND org = $2 AND state IN ('ready', 'running') AND namespace = $3
  AND (payload->>'received')::int >= (payload->>'total_parts')::int
"""


# The jobs of batches a ClickHouse-only build staged, as they were (`scip_boot`): a ready
# one due at its creation once complete, a failed one ended now. A job already there is
# kept as it is; the hash rows are written for the new ones only.
_CARRY = """
INSERT INTO loom.jobs (org, id, kind, namespace, fair_key, serial_key, state, payload,
    lease_until, last_error, created_at, finished_at)
SELECT c.org, c.id, $1, c.namespace, c.namespace, c.namespace, c.state, c.payload,
    CASE WHEN c.state = 'failed' THEN clock_timestamp()
        WHEN (c.payload->>'received')::int >= (c.payload->>'total_parts')::int
        THEN c.created_at ELSE 'infinity' END,
    c.last_error, c.created_at,
    CASE WHEN c.state = 'failed' THEN clock_timestamp() END
FROM unnest($2::text[], $3::uuid[], $4::text[], $5::text[], $6::jsonb[], $7::text[],
    $8::timestamptz[]) AS c(org, id, namespace, state, payload, last_error, created_at)
ON CONFLICT (org, id) DO NOTHING
RETURNING org, id
"""
_CARRY_HASHES = """
INSERT INTO loom.job_part_hashes (org, job_id, seq, payload_hash)
SELECT * FROM unnest($1::text[], $2::uuid[], $3::int[], $4::text[])
"""


@dataclasses.dataclass(frozen=True)
class Batch:
    """An upload's batch fields, as its part carries them."""

    batch_id: str
    commit_sha: str
    base_sha: str
    total_parts: int
    producer: str

    def fields(self) -> dict[str, Any]:
        return dataclasses.asdict(self) | {"batch_id": str(UUID(self.batch_id))}


@dataclasses.dataclass(frozen=True)
class Status:
    state: str
    payload: dict[str, Any]
    error: str
    finished_at: datetime | None


@dataclasses.dataclass(frozen=True)
class Carried:
    """A batch a ClickHouse-only build staged, as its job takes it: `ready` (it was
    pending) or `failed`, and the content hash of each part it holds, by seq."""

    org: str
    namespace: str
    state: str
    batch: Batch
    error: str
    created_at: datetime
    parts: dict[int, str]


class Recorded(NamedTuple):
    """A recorded part: its content hash, its size, which a part the boot carried lacks,
    and the put that stored it in the bucket (None for a part in `code_scip_parts`)."""

    payload_hash: str
    bytes: int | None
    put_id: UUID | None


class OverCap(Exception):
    """The part would take its batch past `code_scip_max_batch_bytes`."""


class BatchRuns(Exception):
    """The part is of an upload of another commit or part count than the one the job's run
    applies now."""


class OtherTier(Exception):
    """The part's producer names another tier than its job's, `producer`."""

    def __init__(self, producer: str) -> None:
        super().__init__(producer)
        self.producer = producer


def _id(batch_id: str, namespace: str) -> UUID:
    return job_id(KIND, batch_id, namespace)


async def begin_part(
    org: str, namespace: str, batch: Batch, *, parts_at: str | None
) -> dict[str, Any] | None:
    """Take a part for the batch's job under an upload lease of `UPLOAD_LEASE_S` from now
    (`upload_jobs`), and return the job's payload; None when an erasure has cancelled it
    (or another kind holds its id). A job created here keeps its parts under the bucket
    prefix `parts_at`, or in ClickHouse for None, and every later part of it goes there.
    BatchRuns, before the part is stored, while a run applies the job as another commit or
    part count."""
    placed = (
        {"parts_in": "bucket", "parts_at": parts_at} if parts_at else {"parts_in": "clickhouse"}
    )
    new = batch.fields() | placed | {"received": 0, "bytes": 0, "handed_back": 0}
    lease_s = float(upload_jobs.UPLOAD_LEASE_S)
    args = (org, _id(batch.batch_id, namespace), KIND, namespace, new, lease_s)
    job = await pg.fetchrow(_BEGIN, *args)
    if job is None:
        return None
    payload = dict(job["payload"])
    if job["state"] == "running" and _sent_as(payload) != (batch.commit_sha, batch.total_parts):
        raise BatchRuns
    return payload


def _sent_as(payload: Mapping[str, Any]) -> tuple[str, int]:
    """The commit and the part count of the upload a job's payload names."""
    return payload["commit_sha"], int(payload["total_parts"])


async def record_part(
    org: str,
    namespace: str,
    batch: Batch,
    seq: int,
    payload_hash: str,
    size: int,
    *,
    put_id: UUID | None,
    cap: int,
) -> tuple[int, int] | None:
    """Record a part whose bytes have landed, under the job's row lock: its hash row with
    the put that stored it in the bucket (None for ClickHouse), and the job's counts.
    While the job is ready its batch fields follow the upload, as a pending batch's do
    under the ClickHouse authority, and it falls due once complete. An ended job is ready
    again for a part that replaces the one recorded, or is one of another commit or part
    count: its run applied, or failed on, another upload than the part's. Such a part of a
    job no run has ended starts its runs again: those the apply's cap counts read another
    upload. One that repeats the part recorded does neither, except that a job that failed
    for parts no longer stored (`gone`) is ready again with the last of them. Returns the
    parts received and the batch's part count; None when the job is gone or cancelled.
    BatchRuns while a run applies the job as another commit or part count, and OverCap when
    the part would take the batch past `cap` bytes."""
    job = _id(batch.batch_id, namespace)
    async with pg.transaction() as conn:
        found = await conn.fetchrow(_LOCK, org, job, KIND, namespace)
        if found is None or found["state"] == "cancelled":
            return None
        payload = dict(found["payload"])
        held = str(payload.get("producer") or "")
        if watermark_key_for(held) != watermark_key_for(batch.producer):
            raise OtherTier(held)  # its recorded parts are read as the job's tier
        state = found["state"]
        other = _sent_as(payload) != (batch.commit_sha, batch.total_parts)
        if state == "running" and other:
            raise BatchRuns
        recorded = await conn.fetchrow(_RECORDED, org, job, seq)
        replaces = recorded is not None and str(recorded["payload_hash"]) != payload_hash
        gone = payload.pop("gone", ())
        if left := [s for s in gone if s != seq]:
            payload["gone"] = left
        restored = state == "failed" and bool(gone) and not left
        if replaces or other or restored:
            if state in ("done", "failed"):
                await conn.execute(_RETRY, org, job, KIND, namespace)
                state, payload["handed_back"] = "ready", 0
            else:
                payload["handed_back"] = int(found["attempts"])
        payload["sent"] = int(payload.get("sent") or 0) + 1
        if state == "ready":
            if batch.total_parts < int(payload["total_parts"]):
                dropped = await conn.fetchrow(_DROP_FROM, org, job, batch.total_parts)
                payload["received"] -= int(dropped["parts"])
                payload["bytes"] -= int(dropped["bytes"])
            payload |= batch.fields()
        total = int(payload["total_parts"])
        if seq < total:
            before = 0 if recorded is None else int(recorded["bytes"] or 0)
            size_now = int(payload["bytes"]) - before + size
            if size_now > cap:
                raise OverCap
            await conn.execute(_RECORD, org, job, seq, payload_hash, size, put_id)
            payload["bytes"] = size_now
            if recorded is None:
                payload["received"] += 1
        complete = int(payload["received"]) >= total
        await conn.execute(_SAVE, org, job, payload, complete)
    return int(payload["received"]), total


async def status(org: str, namespace: str, batch_id: str) -> Status | None:
    """The batch's job, or None when there is none or an erasure cancelled it."""
    row = await pg.fetchrow(_STATUS, org, _id(batch_id, namespace), KIND, namespace)
    if row is None:
        return None
    return Status(row["state"], dict(row["payload"]), row["last_error"], row["finished_at"])


async def retry(org: str, namespace: str, batch_id: str) -> bool:
    """Make a failed or applied batch's job ready again; False when there is no job. A
    ready or running job is left as it is."""
    job = _id(batch_id, namespace)
    async with pg.transaction() as conn:
        await conn.execute(_RETRY, org, job, KIND, namespace)
        return await conn.fetchval(_FOUND, org, job, KIND, namespace) is not None


async def recorded_parts(job: jobs.Job) -> dict[int, Recorded]:
    """What each part of a claimed job's batch recorded, by seq."""
    total = int(job.payload["total_parts"])
    rows = await pg.fetch(_PARTS, job.org, job.id, total)
    return {int(r["seq"]): Recorded(str(r["payload_hash"]), r["bytes"], r["put_id"]) for r in rows}


async def complete(job: jobs.Job, digests: dict[int, str]) -> bool:
    """End the job done where its batch still holds the parts its run applied, whose hashes
    `digests` gives by seq; False, the job left running, where an upload has replaced one
    since. Read under the row lock a part is recorded under (`record_part`). JobLost when
    the run no longer holds the job."""
    async with pg.transaction() as conn:
        await conn.fetchrow(_LOCK, job.org, job.id, KIND, job.namespace)
        if await _hashes(conn, job) != digests:
            return False
        await jobs.complete(job, conn=conn)
    return True


async def fail(
    job: jobs.Job, error: str, digests: dict[int, str] | None = None, *, gone: Sequence[int] = ()
) -> bool:
    """End the job failed with `error`; False, the job left running, where an upload has
    sent a part since the run's claim, the bytes recorded or others, or the batch holds
    other parts than those the run read, whose hashes `digests` gives by seq (an upload
    through a replica of a build that does not count them, `sent`). Read under the row lock,
    as `complete` reads them. `gone` names the parts the run found no longer stored: the job
    is ready again once each is sent (`record_part`). JobLost when the run no longer holds
    the job."""
    async with pg.transaction() as conn:
        found = await conn.fetchrow(_LOCK, job.org, job.id, KIND, job.namespace)
        payload = dict(found["payload"]) if found is not None else {}
        if found is not None and payload.get("sent") != job.payload.get("sent"):
            return False
        if digests is not None and await _hashes(conn, job) != digests:
            return False
        await jobs.fail(job, error, conn=conn)
        if gone or "gone" in payload:
            await conn.execute(_SAVE, job.org, job.id, payload | {"gone": list(gone)}, False)
    return True


async def _hashes(conn: Any, job: jobs.Job) -> dict[int, str]:
    """The hash of each part the job's batch has recorded, by seq."""
    rows = await conn.fetch(_PARTS, job.org, job.id, int(job.payload["total_parts"]))
    return {int(r["seq"]): str(r["payload_hash"]) for r in rows}


async def parts_kept(org: str, namespace: str, batch_id: str, payload: dict[str, Any]) -> int:
    """How many of the parts a job placed in the bucket recorded, of its batch's
    `total_parts`, the bucket still holds (`scip_objects.kept`), as `scip_parts_received`
    counts those `code_scip_parts` holds."""
    rows = await pg.fetch(_PARTS, org, _id(batch_id, namespace), int(payload["total_parts"]))
    puts = {int(r["seq"]): r["put_id"] for r in rows if r["put_id"] is not None}
    return len(await scip_objects.kept(str(payload["parts_at"]), puts))


async def carry(conn: Any, batches: list[Carried]) -> int:
    """Insert on `conn`'s transaction the jobs of `batches`, with a hash row per part and
    no sizes, keeping each batch's creation; a job already there is left as it is. How
    many jobs were new."""
    if not batches:
        return 0
    by_id = {(b.org, _id(b.batch.batch_id, b.namespace)): b for b in batches}
    rows = [
        (org, job, b.namespace, b.state, _carried_payload(b), b.error, b.created_at)
        for (org, job), b in by_id.items()
    ]
    new = await conn.fetch(_CARRY, KIND, *(list(c) for c in zip(*rows, strict=True)))
    hashes = [
        (r["org"], r["id"], seq, digest)
        for r in new
        for seq, digest in sorted(by_id[(r["org"], r["id"])].parts.items())
    ]
    if hashes:
        await conn.execute(_CARRY_HASHES, *(list(c) for c in zip(*hashes, strict=True)))
    return len(new)


def _carried_payload(b: Carried) -> dict[str, Any]:
    counts = {"parts_in": "clickhouse", "received": len(b.parts), "bytes": 0, "handed_back": 0}
    return b.batch.fields() | counts


async def hand_back(job: jobs.Job, reason: str, *, spared: bool) -> None:
    """End the run without settling the batch: ready again at once and first in its org.
    `spared` raises `handed_back`, so the claim's attempt does not count toward the
    apply's cap. JobLost when the run no longer holds the job."""
    args = (job.org, job.id, job.token, reason, int(spared))
    if await pg.fetchval(_HAND_BACK, *args) is None:
        raise jobs.JobLost(f"job {job.id} is no longer held under token {job.token}")


async def hold(job: jobs.Job, reason: str, lease_s: float) -> None:
    """Keep the run's job running under a lease of `lease_s` from now, its namespace's
    later batches behind it, without counting the run toward the apply's cap. JobLost when
    the run no longer holds the job."""
    if await pg.fetchval(_HOLD, job.org, job.id, job.token, reason, float(lease_s)) is None:
        raise jobs.JobLost(f"job {job.id} is no longer held under token {job.token}")


async def waiting_producers(org: str, namespace: str) -> set[str]:
    """The producers of the namespace's batches ready or running with every part recorded:
    each may have applied its delta already and wait for its move (`scip_apply._publish`),
    as `pending_scip_producers` reads them under the ClickHouse authority, but from the
    parts the job recorded, not the parts stored: one whose parts expired reads waiting
    until its run fails it."""
    rows = await pg.fetch(_WAITING_PRODUCERS, KIND, org, namespace)
    return {str(r["producer"] or "") for r in rows}


async def sweep(limit: int, after: datetime | None) -> tuple[int, datetime | None]:
    """Delete the jobs enqueued more than the retention ago, oldest first from `after`,
    with their hash rows by the cascade (`upload_jobs.sweep`): a job counts itself and its
    hash rows."""
    return await upload_jobs.sweep(KIND, _KEEP_S, limit, after, own_rows=1)  # the job


async def due_age(after: datetime | None) -> float:
    """Seconds since the first job `sweep` would delete from `after` passed the
    retention; 0 for none."""
    return await jobs.enqueued_due_age(KIND, _KEEP_S, after)

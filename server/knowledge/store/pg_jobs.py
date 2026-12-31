"""loom.knowledge_jobs: the knowledge ingestion jobs under the Postgres authority.

A job is one row, revised in place: `row` holds every column of
loom.knowledge_ingestions, and the queue's columns sit beside it. Once a version is
committed here it is also inserted into loom.knowledge_ingestions, which reports and
`knowledge.inspect` read. That projection is best effort: each version carries the whole
row, so the next save repairs a version that did not land, and an ended job's last version
that did not land stays behind until the job expires. A reader that must not miss a job
(the originals sweep, a user erasure, `ingest_jobs`) reads this table.

A run holds the job by its row alone (`JobLease`): a take claims it only once its
`lease_until` has passed, raises its `lease_token` and leases it, on the Postgres clock, and
the run renews the lease while it runs. The run reads and saves the job only under that
token: once another run has taken the job, the run saves nothing more and acts on no further
read of it. No KeeperMap lease is taken on the job's id.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from server.core import election_fence, org_registry, pg
from server.core.datetimes import to_naive_utc
from server.core.leases import Lease
from server.core.naming import NOT_RESERVED_PG
from server.knowledge.domain.job_routes import NONE_HELD, HeldRoutes
from server.knowledge.domain.owed_originals import ENDED_JOB, OPEN_JOB
from server.knowledge.store import ingestions
from server.knowledge.store.ingestions import TIME_COLUMNS, Lane

log = logging.getLogger(__name__)

# The leases this module takes (the fault gate's census reads it): none. A run holds its job
# by the job's own row (`JobLease`), which takes no cluster lease.
LEASE_KINDS: tuple[str, ...] = ()

_KEY = "org = $1 AND namespace = $2 AND ingestion_id = $3"
# A job no run has saved for this long is expired, as loom.knowledge_ingestions' TTL
# drops it: `expire` deletes it, and until then no read offers or waits on it.
TTL = timedelta(days=30)  # not a setting: the ClickHouse table's TTL
_LIVE = f"updated_at >= now() - make_interval(days => {TTL.days})"
_EXPIRED = f"updated_at < now() - make_interval(days => {TTL.days})"
_UNFENCED = org_registry.pg_unfenced_sql("knowledge_jobs.org")
# The queue's columns, from the row.
_COLUMNS = (
    "org, namespace, ingestion_id, source_uri, state, next_attempt_at, created_at,"
    " updated_at, user_id, version, row"
)
_VALUES = "$1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb"
_INSERT = f"INSERT INTO loom.knowledge_jobs ({_COLUMNS}) VALUES ({_VALUES})"
_SAVE = (
    "UPDATE loom.knowledge_jobs SET state = $4, next_attempt_at = $5, updated_at = $6,"
    f" version = $7, row = $8::jsonb WHERE {_KEY} AND lease_token = $9 RETURNING 1"
)
# A take claims a job only once its lease has passed: it raises the token and leases the
# job for $4 seconds. A job another transaction holds (an erasure or a purge deleting
# it, or another take) is skipped, not waited for.
_TAKE = (
    "UPDATE loom.knowledge_jobs j SET lease_token = j.lease_token + 1,"
    " lease_until = now() + make_interval(secs => $4)"
    f" FROM (SELECT org, namespace, ingestion_id FROM loom.knowledge_jobs WHERE {_KEY}"
    " AND lease_until < now() FOR UPDATE SKIP LOCKED) t"
    " WHERE (j.org, j.namespace, j.ingestion_id) = (t.org, t.namespace, t.ingestion_id)"
    " RETURNING j.lease_token, j.row"
)
# A failed job queued again (`knowledge.ingest_retry`): only while it reads failed, and
# with a new token, so a run that still holds an old one saves nothing over it.
_REOPEN = (
    "UPDATE loom.knowledge_jobs SET state = $4, next_attempt_at = $5, updated_at = $6,"
    f" version = $7, lease_token = lease_token + 1, row = $8::jsonb WHERE {_KEY}"
    " AND state = 'failed' RETURNING lease_token"
)
# The route format of an open job an earlier build queued with none, written once no run
# holds it, and nothing else of the row (`fill_route_format`). A job another transaction
# holds is skipped, not waited for, as a take skips it.
_FILL_ROUTE = (
    "UPDATE loom.knowledge_jobs j SET row = jsonb_set(j.row, '{route_format}', to_jsonb($4::text))"
    f" FROM (SELECT org, namespace, ingestion_id FROM loom.knowledge_jobs WHERE {_KEY}"
    f" AND {OPEN_JOB} AND lease_until < now() AND coalesce(row->>'route_format', '') = ''"
    " FOR UPDATE SKIP LOCKED) t"
    " WHERE (j.org, j.namespace, j.ingestion_id) = (t.org, t.namespace, t.ingestion_id)"
)
_RENEW = (
    "UPDATE loom.knowledge_jobs SET lease_until = now() + make_interval(secs => $5)"
    f" WHERE {_KEY} AND lease_token = $4 RETURNING 1"
)
_RELEASE = (
    f"UPDATE loom.knowledge_jobs SET lease_until = '-infinity' WHERE {_KEY} AND lease_token = $4"
)


def _lane_sql(lane: Lane, row: str = "row") -> str:
    """Whether the job whose row is `row` is of `lane`; the two split every row. A row with
    no `transcript_sha256` (an older build's save drops the key) is read as one with none
    stored, as ClickHouse reads its column's default and `media.in_transcribe_lane` reads
    it. The transcribe lane's is the text of `knowledge_jobs_transcribe_open`'s predicate,
    whose declaration holds no comma (`pg_online_index`): `IS NULL` stands for `coalesce`."""
    if lane is Lane.TRANSCRIBE:
        return (
            f"(({row}->>'format') = 'audio' OR ({row}->>'format') = 'video')"
            f" AND (({row}->>'transcript_sha256') = '' OR ({row}->>'transcript_sha256') IS NULL)"
        )
    return (
        f"NOT (coalesce({row}->>'format', '') IN ('audio', 'video')"
        f" AND coalesce({row}->>'transcript_sha256', '') = '')"
    )


# The transcribe lane's open jobs: `knowledge_jobs_transcribe_open`'s predicate, so the
# planner proves that index holds them.
TRANSCRIBE_LANE_SQL = (
    f"(state = 'pending' OR state = 'processing') AND {_lane_sql(Lane.TRANSCRIBE)}"
)


def _lane_open(lane: Lane) -> str:
    """The open jobs of `lane`, over the unqualified columns of the statement's row; the
    ingest lane's are nearly every open job, which `knowledge_jobs_open` holds."""
    if lane is Lane.TRANSCRIBE:
        return TRANSCRIBE_LANE_SQL
    return f"{OPEN_JOB} AND {_lane_sql(lane)}"


def _offered(lane: Lane) -> str:
    """A job `lane` offers: its source's oldest open job of either lane, not leased, and
    pending and due, or left processing by a run that has not saved it for $1 seconds (a
    pass cut off at its deadline releases the lease, and its job waits that long, as under
    ClickHouse); not of an org `work_refused` lists ($3) or a deleted one, and not one
    routed to a held service ($5 to $8, `_up`)."""
    return (
        f"{_lane_open(lane)} AND {_LIVE} AND lease_until < now() AND {_up(lane)}"
        " AND ((state = 'pending' AND next_attempt_at <= now())"
        " OR (state = 'processing' AND updated_at <= now() - make_interval(secs => $1)))"
        # The earlier job is probed for each job the terms above let through: as NOT EXISTS
        # the planner may make it an anti join, which reads the index from the first org.
        # Unqualified names inside resolve to the earlier job `e`, of either lane.
        " AND (SELECT 1 FROM loom.knowledge_jobs e WHERE e.org = j.org"
        f" AND e.namespace = j.namespace AND e.source_uri = j.source_uri AND {OPEN_JOB}"
        f" AND {_LIVE} AND (created_at, ingestion_id) < (j.created_at, j.ingestion_id)"
        " LIMIT 1) IS NULL"
        f" AND {org_registry.pg_refused_sql('j.org', 3)}"
    )


def _up(lane: Lane) -> str:
    """Not a job of `lane` routed to a held service, as `ingestions.held_sql` reads it:
    its route's format (`ingestions.route_column`) not among the held routes' own ($5),
    nor among the formats sent to a held default ($6) unless the route of its media type
    takes it ($8), and its "format media-type" pair not a held media type route's ($7)."""
    fmt = f"coalesce(j.row->>'{ingestions.route_column(lane)}', '')"
    # The media type as `routing_media_type` reads it: no parameters, spaces and tabs
    # trimmed, ASCII letters lowercased whatever the database's locale.
    media = (
        "translate(btrim(split_part(coalesce(j.row->>'content_type', ''), ';', 1), ' ' || chr(9)),"
        " 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')"
    )
    pair = f"({fmt} || ' ' || {media})"
    return (
        f"NOT ({fmt} = ANY($5::text[]) OR {pair} = ANY($7::text[])"
        f" OR ({fmt} = ANY($6::text[]) AND {pair} <> ALL($8::text[])))"
    )


_MEDIA = "coalesce(j.row->>'format', '') IN ('audio', 'video')"
# The times of a due namespace's jobs saved within a day that are of `{served}`.
_SAVED = (
    "SELECT j.updated_at FROM loom.knowledge_jobs j"
    " WHERE j.org = (SELECT org FROM pick) AND j.namespace = d.namespace"
    " AND j.updated_at > now() - interval '1 day' AND {served}"
)


def _served_sql(lane: Lane) -> str:
    """The times of the jobs `lane` took, as `ingestions.served_sql` names them, of a due
    namespace. Its jobs past pending are read on `knowledge_jobs_served`; the audio and
    video jobs the transcribe lane handed on, pending in the ingest queue with their
    transcript, on `knowledge_jobs_open` among the namespace's open jobs."""
    if lane is Lane.INGEST:
        return _SAVED.format(served=f"j.state <> 'pending' AND {_lane_sql(lane, 'j.row')}")
    handed = "coalesce(j.row->>'transcript_sha256', '') <> ''"
    return (
        _SAVED.format(served=f"j.state <> 'pending' AND {_MEDIA}")
        + " UNION ALL "
        + _SAVED.format(served=f"j.state = 'pending' AND {_MEDIA} AND {handed}")
    )


def _due_sql(lane: Lane) -> str:
    """One org a statement: the first org past $4 with a job of `lane` to offer, wrapping to
    the first. The orgs are read in order from $4, so the read ends at the first job it
    offers (`pg_jobs.due` gives the cost). Its namespaces take turns, the one the lane
    served longest ago first (`_served_sql`), each offering one job, a stale run before a
    pending one (`ingestions.due` describes the rules)."""
    offered = _offered(lane)
    return f"""
WITH pick AS (
    SELECT coalesce(
        (SELECT org FROM loom.knowledge_jobs j WHERE {offered} AND org > $4
         ORDER BY org LIMIT 1),
        (SELECT org FROM loom.knowledge_jobs j WHERE {offered} AND org <= $4
         ORDER BY org LIMIT 1)) AS org
), due AS (
    SELECT DISTINCT ON (namespace) namespace, next_attempt_at, row
    FROM loom.knowledge_jobs j WHERE org = (SELECT org FROM pick) AND {offered}
    ORDER BY namespace, state = 'processing' DESC, next_attempt_at
)
SELECT d.row FROM due d LEFT JOIN LATERAL (
    SELECT max(updated_at) AS last_served FROM ({_served_sql(lane)}) saved
) s ON true
ORDER BY s.last_served NULLS FIRST, d.next_attempt_at
LIMIT $2
"""


_DUE_SQL: dict[Lane, str] = {lane: _due_sql(lane) for lane in Lane}
# As loom.knowledge_ingestions' TTL: a job no run has saved for 30 days, oldest first
# from the retention worker's cursor ($2), on `knowledge_jobs_by_update`.
# Leader-only (`LEADER_WRITES`): fenced by the workers election's term.
_EXPIRE = (
    "WITH gone AS (DELETE FROM loom.knowledge_jobs WHERE ctid IN ("
    f"SELECT ctid FROM loom.knowledge_jobs WHERE {_EXPIRED}"
    f" AND updated_at >= coalesce($2::timestamptz, '-infinity') AND {_UNFENCED}"
    f" AND {election_fence.fence(3, 4)}"
    " ORDER BY updated_at LIMIT $1 FOR UPDATE SKIP LOCKED) RETURNING updated_at)"
    " SELECT count(*), max(updated_at) FROM gone"
)
_TOKEN_OF = f"SELECT lease_token FROM loom.knowledge_jobs WHERE {_KEY}"


def _encode(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v.isoformat() if k in TIME_COLUMNS else pg.keep_text(v) for k, v in row.items()}


def _decode(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        k: datetime.fromisoformat(v) if k in TIME_COLUMNS else pg.restore_text(v)
        for k, v in raw.items()
    }


def _at(row: dict[str, Any], column: str) -> datetime:
    at: datetime = row[column]
    return at.replace(tzinfo=UTC)  # a job's times are naive UTC


def _args(row: dict[str, Any]) -> list[Any]:
    return [
        row["org"],
        row["namespace"],
        row["ingestion_id"],
        row["source_uri"],
        row["state"],
        _at(row, "next_attempt_at"),
        _at(row, "created_at"),
        _at(row, "updated_at"),
        row["user_id"],
        int(row["version"]),
        _encode(row),
    ]


def _storable(org: str, namespace: str) -> bool:
    """Whether Postgres can hold a job of (org, namespace): a key it cannot store holds none."""
    return not pg.unstorable([org, namespace])


async def project(row: dict[str, Any]) -> None:
    """The committed version into loom.knowledge_ingestions."""
    try:
        await ingestions.insert_ingestion(row)
    except Exception as e:  # noqa: BLE001 — the version is committed; the next one repairs it
        log.warning(
            "knowledge_jobs: job %s version %s not projected: %s",
            row["ingestion_id"],
            row["version"],
            type(e).__name__,
        )


# Every write below commits in a transaction, acknowledged as durably as the standby
# allows (`server.core.pg`): an accepted job, a version, a take's token, a lease or a
# cancel that a failover lost would let a stale run's save through, let another run take
# the job early or drop the job. Except `expire`, one autocommit delete whose lost answer
# costs nothing: the next batch deletes what is still there.


async def _write(sql: str, *args: Any) -> Any:
    async with pg.transaction() as conn:
        return await conn.fetchrow(sql, *args)


async def insert(row: dict[str, Any]) -> None:
    """A new job, then its projection."""
    await _write(_INSERT, *_args(row))
    await project(row)


async def get(org: str, namespace: str, ingestion_id: str) -> dict[str, Any] | None:
    """The job as Postgres holds it."""
    if not _storable(org, namespace):
        return None
    raw = await pg.fetchval(
        f"SELECT row FROM loom.knowledge_jobs WHERE {_KEY}", org, namespace, ingestion_id
    )
    return None if raw is None else _decode(raw)


async def read(
    org: str, namespace: str, ingestion_id: str, token: int
) -> dict[str, Any] | Literal["taken", "gone"]:
    """The job as a run holding `token` reads it: `taken` when another run took it
    since, `gone` when an erasure, a privacy purge of every version of its address or the
    expiry deleted it."""
    got = await pg.fetchrow(
        f"SELECT lease_token, row FROM loom.knowledge_jobs WHERE {_KEY}",
        org,
        namespace,
        ingestion_id,
    )
    if got is None:
        return "gone"
    return _decode(got["row"]) if int(got["lease_token"]) == token else "taken"


class JobLease(Lease):
    """A run's hold on a job: the job row's `lease_token` and `lease_until`, judged on the
    Postgres clock, with `Lease`'s renewal and release timing. A take claims the job only
    once its `lease_until` has passed, raises the token and leases it for the TTL; a renewal
    and a release name the token, so once another run has taken the job they find nothing.
    A take whose answer was lost leaves the job leased until its TTL passes."""

    def __init__(self, org: str, namespace: str, ingestion_id: str, *, ttl_s: float) -> None:
        super().__init__(f"knowledge-ingest:{ingestion_id}", ttl_s=ttl_s)
        # The lease is the job's row, not a KeeperMap key: its renewals stay on the event loop.
        self._on_thread = False
        self.key = (org, namespace, ingestion_id)
        self.row: dict[str, Any] = {}  # the job as the take read it

    async def _try_take(self) -> bool:
        got = await _write(_TAKE, *self.key, self.ttl_s)
        if got is None:
            return False
        self._sent = True
        self.token = int(got["lease_token"])
        self.row = _decode(got["row"])
        return True

    async def _try_renew(self) -> bool:
        return await _write(_RENEW, *self.key, self.token, self.ttl_s) is not None

    async def _delete(self) -> None:
        await _write(_RELEASE, *self.key, self.token)


async def take(org: str, namespace: str, ingestion_id: str, *, ttl_s: float) -> JobLease | None:
    """The job taken for a run, leased for `ttl_s` seconds: its token, which the run's saves
    carry, and the job as it is now (`JobLease.row`). None while another run's lease on it
    has not passed, when no job of this id is held, or when another transaction holds its
    row (an erasure or a purge deleting it): the pass moves on. The caller found the job
    held (`get`)."""
    lease = JobLease(org, namespace, ingestion_id, ttl_s=ttl_s)
    return lease if await lease.attempt() else None


async def save(row: dict[str, Any], token: int) -> Literal["saved", "taken", "gone"]:
    """A new version of the job under the run's `token`, then its projection: `taken`
    when another run took the job since, `gone` when an erasure, a privacy purge of every
    version of its address or the expiry deleted it."""
    key = (row["org"], row["namespace"], row["ingestion_id"])
    saved = await _write(
        _SAVE,
        *key,
        row["state"],
        _at(row, "next_attempt_at"),
        _at(row, "updated_at"),
        int(row["version"]),
        _encode(row),
        token,
    )
    if saved is None:
        return "gone" if await pg.fetchval(_TOKEN_OF, *key) is None else "taken"
    await project(row)
    return "saved"


async def reopen(row: dict[str, Any]) -> bool:
    """The failed job as `row` (pending, its attempts and error cleared), then its
    projection; False, writing nothing, when the job no longer reads failed."""
    key = (row["org"], row["namespace"], row["ingestion_id"])
    reopened = await _write(
        _REOPEN,
        *key,
        row["state"],
        _at(row, "next_attempt_at"),
        _at(row, "updated_at"),
        int(row["version"]),
        _encode(row),
    )
    if reopened is None:
        return False
    await project(row)
    return True


async def fill_route_format(org: str, namespace: str, ingestion_id: str, route_format: str) -> None:
    """`route_format` written on the open job an earlier build queued with none, unless a
    run holds it. Nothing else of the row changes, its version and save time included:
    the projection, which no queue reads, keeps the one it had."""
    await _write(_FILL_ROUTE, org, namespace, ingestion_id, route_format)


async def earlier_open(row: dict[str, Any]) -> bool:
    """Whether an open job of `row`'s source held here was created before it. A key
    Postgres cannot store holds no job here."""
    if pg.unstorable([row["org"], row["namespace"], row["source_uri"]]):
        return False
    hit = await pg.fetchval(
        "SELECT 1 FROM loom.knowledge_jobs WHERE org = $1 AND namespace = $2"
        f" AND source_uri = $3 AND {OPEN_JOB} AND {_LIVE}"
        " AND (created_at, ingestion_id) < ($4, $5) LIMIT 1",
        row["org"],
        row["namespace"],
        row["source_uri"],
        _at(row, "created_at"),
        row["ingestion_id"],
    )
    return hit is not None


async def open_at(
    org: str, namespace: str, source_uris: Sequence[str], *, limit: int
) -> list[dict[str, str]]:
    """The `ingestion_id` and `sha256` of at most `limit` jobs held here still to run or
    running at any of `source_uris`: one read over the open jobs' index
    `knowledge_jobs_open`, as `ingestions.open_at` reads them. An address Postgres cannot
    store holds no job."""
    uris = [uri for uri in source_uris if not pg.unstorable(uri)]
    if pg.unstorable([org, namespace]) or not uris:
        return []
    rows = await pg.fetch(
        "SELECT ingestion_id, coalesce(row->>'sha256', '') AS sha256 FROM loom.knowledge_jobs"
        " WHERE org = $1 AND namespace = $2 AND source_uri = ANY($3::text[])"
        f" AND {OPEN_JOB} AND {_LIVE} LIMIT $4",
        org,
        namespace,
        uris,
        limit,
    )
    return [{"ingestion_id": str(r["ingestion_id"]), "sha256": str(r["sha256"])} for r in rows]


async def latest_media_jobs(
    org: str, namespace: str, prefix: str, *, after: str = "", limit: int
) -> dict[str, dict[str, Any]]:
    """The latest live job (the last one queued) of each `source_uri` under `prefix` (one
    source's media jobs), by URI: its `state`, `error_code`, `media`, `created_at`,
    `updated_at` and `sha256`; the lowest `limit` URIs past `after`, as
    `ingestions.latest_media_jobs` reads them. One read over the index
    `knowledge_jobs_by_source`, the prefix as a range of the column's C order and each
    URI's newest job first."""
    if pg.unstorable([org, namespace, prefix, after]) or not prefix:
        return {}
    rows = await pg.fetch(
        "SELECT DISTINCT ON (source_uri) row FROM loom.knowledge_jobs"
        " WHERE org = $1 AND namespace = $2 AND source_uri >= $3 AND source_uri < $4"
        f" AND source_uri > $5 AND {_LIVE} ORDER BY source_uri, created_at DESC LIMIT $6",
        org,
        namespace,
        prefix,
        _past(prefix),
        after,
        limit,
    )
    keys = ("state", "error_code", "media", "created_at", "updated_at", "sha256")
    jobs = (_decode(r["row"]) for r in rows)
    return {str(job["source_uri"]): {k: job[k] for k in keys} for job in jobs}


async def open_media_items(org: str, namespace: str, prefix: str, *, besides: str = "") -> int:
    """How many `source_uri` under `prefix` (one source's media items) but `besides` have
    a live job still to run or running: a count over the open jobs' index
    `knowledge_jobs_open`, with no job's row read. A `besides` Postgres cannot store holds
    no job, so it leaves out none."""
    if pg.unstorable([org, namespace, prefix]) or not prefix:
        return 0
    found = await pg.fetchval(
        "SELECT count(DISTINCT source_uri) FROM loom.knowledge_jobs"
        " WHERE org = $1 AND namespace = $2 AND source_uri >= $3 AND source_uri < $4"
        f" AND source_uri <> $5 AND {OPEN_JOB} AND {_LIVE}",
        org,
        namespace,
        prefix,
        _past(prefix),
        "" if pg.unstorable(besides) else besides,
    )
    return int(found or 0)


def _past(prefix: str) -> str:
    """The first string past every one that starts with `prefix`, in C order."""
    return prefix[:-1] + chr(ord(prefix[-1]) + 1)


async def versions(org: str, namespace: str, limit: int) -> tuple[dict[str, int], bool]:
    """The versions of the namespace's live jobs a report compares: up to `limit` open
    ones and the `limit` most recently saved non-pending ones; and whether either read
    found more."""
    if not _storable(org, namespace):
        return {}, False
    # Each read takes its partial index's predicate and order (knowledge_jobs_open,
    # knowledge_jobs_served), so the index serves its LIMIT within the namespace; on the
    # open index `_LIVE` filters fetched rows, which the 30-day expiry bounds. A
    # processing job may come from both.
    out: dict[str, int] = {}
    more = False
    for sql in (
        "SELECT ingestion_id, version FROM loom.knowledge_jobs WHERE org = $1"
        f" AND namespace = $2 AND {OPEN_JOB} AND {_LIVE}"
        " ORDER BY source_uri, created_at, ingestion_id LIMIT $3",
        "SELECT ingestion_id, version FROM loom.knowledge_jobs WHERE org = $1"
        f" AND namespace = $2 AND state <> 'pending' AND {_LIVE}"
        " ORDER BY updated_at DESC LIMIT $3",
    ):
        rows = await pg.fetch(sql, org, namespace, limit + 1)
        more = more or len(rows) > limit
        out.update((str(r["ingestion_id"]), int(r["version"])) for r in rows[:limit])
    return out, more


async def request_cancel(org: str, namespace: str, ingestion_id: str) -> None:
    if _storable(org, namespace):
        await _write(
            "UPDATE loom.knowledge_jobs SET cancel_requested_at ="
            f" COALESCE(cancel_requested_at, now()) WHERE {_KEY}",
            org,
            namespace,
            ingestion_id,
        )


async def cancelled_open(org: str, namespace: str, limit: int) -> tuple[list[str], bool]:
    """The ids of up to `limit` of the namespace's live open jobs with a cancel, and
    whether it holds more. The read takes `knowledge_jobs_cancelled_open`'s predicate and
    order: that index holds only the open jobs with a cancel, so the LIMIT stops the read
    however many jobs are open."""
    if not _storable(org, namespace):
        return [], False
    rows = await pg.fetch(
        "SELECT ingestion_id FROM loom.knowledge_jobs WHERE org = $1 AND namespace = $2"
        f" AND {OPEN_JOB} AND {_LIVE} AND cancel_requested_at IS NOT NULL"
        " ORDER BY source_uri, created_at, ingestion_id LIMIT $3",
        org,
        namespace,
        limit + 1,
    )
    return [str(r["ingestion_id"]) for r in rows[:limit]], len(rows) > limit


async def cancel_requested(org: str, namespace: str, ingestion_id: str) -> bool:
    if not _storable(org, namespace):
        return False
    asked = await pg.fetchval(
        f"SELECT cancel_requested_at IS NOT NULL FROM loom.knowledge_jobs WHERE {_KEY}",
        org,
        namespace,
        ingestion_id,
    )
    return bool(asked)


async def due(
    limit: int,
    *,
    stale_after_s: float,
    refused: Sequence[str],
    after: str = "",
    lane: Lane = Lane.INGEST,
    held: HeldRoutes = NONE_HELD,
) -> list[dict[str, Any]]:
    """The `lane`'s queue of one org: the first org past `after` with a job to offer,
    wrapping to the first, and up to `limit` of its jobs as `ingestions.due` orders
    them. A leased job is not offered, nor one routed to a `held` service, which is left
    out after its source's pick as there; neither are the `refused` orgs' jobs or a
    deleted org's (`org_registry.work_refused`). The read covers the lane's open jobs of
    the orgs from `after` to the org it picks (the transcribe lane's through
    `knowledge_jobs_transcribe_open`), and probes each due one for an earlier open job
    of its source, and the picked org's due jobs again: when one org or none has a job
    to offer, it reads every open job of the lane, and each probe of a due job waiting
    behind its source's oldest (leased or waiting out a retry) reads that oldest job's
    row too. Each due namespace's last service reads its jobs saved within a day past
    pending, and in the transcribe lane its open jobs too (`_served_sql`)."""
    rows = await pg.fetch(
        _DUE_SQL[lane],
        float(stale_after_s),
        int(limit),
        list(refused),
        after,
        list(held.own),
        list(held.by_default),
        list(held.by_media),
        list(held.kept),
    )
    return [_decode(r["row"]) for r in rows]


async def upload_ended(org: str, namespace: str, upload_id: str) -> bool:
    """Whether a job of the upload held here has ended, which releases an audio or video
    upload's file (`pg_uploads.held_among`): a read of the namespace's ended jobs up to
    the first of the upload."""
    if not _storable(org, namespace):
        return False
    hit = await pg.fetchval(
        "SELECT 1 FROM loom.knowledge_jobs WHERE org = $1 AND namespace = $2"
        f" AND {ENDED_JOB} AND row->>'upload_id' = $3 LIMIT 1",
        org,
        namespace,
        upload_id,
    )
    return hit is not None


async def running_in_lane(
    org: str, namespace: str, *, lane: Lane, stale_after_s: float, other_than: str
) -> int:
    """How many of the namespace's jobs of `lane`, other than `other_than`, a live run
    holds: processing and saved within `stale_after_s` seconds."""
    if not _storable(org, namespace):
        return 0
    n = await pg.fetchval(
        "SELECT count(*) FROM loom.knowledge_jobs WHERE org = $1 AND namespace = $2"
        f" AND {_lane_open(lane)} AND state = 'processing'"
        " AND updated_at > now() - make_interval(secs => $3) AND ingestion_id <> $4",
        org,
        namespace,
        float(stale_after_s),
        other_than,
    )
    return int(n or 0)


async def open_in_lane(org: str, namespaces: Sequence[str], *, lane: Lane) -> int:
    """How many of the namespaces' unexpired jobs of `lane` are open; the transcribe lane's
    are read on `knowledge_jobs_transcribe_open`."""
    names = [n for n in namespaces if _storable(org, n)]
    if not names:
        return 0  # no row holds what Postgres cannot store
    n = await pg.fetchval(
        "SELECT count(*) FROM loom.knowledge_jobs WHERE org = $1 AND namespace = ANY($2::text[])"
        f" AND {_lane_open(lane)} AND {_LIVE}",
        org,
        names,
    )
    return int(n or 0)


async def oldest_open(
    lane: Lane, *, refused: Sequence[str], orgs: Collection[str] | None = None
) -> dict[tuple[str, str], datetime]:
    """When the oldest unexpired open job of `lane` of each format and org was queued (naive
    UTC), by (format, org); a pair with none is absent. Left out as `ingestions.oldest_open`
    leaves them (mirrors, a job its namespace's quota or spend share, or its source, holds
    back while that wait lasts), and the jobs of the `refused` orgs and of deleted ones,
    which `due` never offers; with `orgs`, those of every other org. The transcribe lane's
    are read on `knowledge_jobs_transcribe_open`."""
    among = "" if orgs is None else " AND j.org = ANY($2::text[])"
    rows = await pg.fetch(
        "SELECT coalesce(row->>'format', '') AS format, j.org, min(created_at) AS oldest"
        f" FROM loom.knowledge_jobs j WHERE {_lane_open(lane)} AND {_LIVE} AND {NOT_RESERVED_PG}"
        f" AND NOT (coalesce(row->>'error_code', '') IN {ingestions.AGE_EXEMPT_WAITS_SQL}"
        " AND next_attempt_at > now())"
        f" AND {org_registry.pg_refused_sql('j.org', 1)}{among} GROUP BY 1, 2",
        list(refused),
        *([] if orgs is None else [sorted(orgs)]),
    )
    return {(str(r["format"]), str(r["org"])): to_naive_utc(r["oldest"]) for r in rows}


async def expire(limit: int, after: datetime | None = None) -> tuple[int, datetime | None]:
    """Delete up to `limit` jobs no run has saved for 30 days, oldest first from `after`
    (the retention worker's cursor). Returns how many, and the latest save deleted."""
    row = await pg.fetchrow(_EXPIRE, int(limit), after, *election_fence.fence_args())
    return int(row[0]), row[1]


async def expired_age(after: datetime | None = None) -> float:
    """Seconds since the first job `expire` would delete from `after` expired; 0 for none."""
    age = await pg.fetchval(
        f"SELECT extract(epoch FROM now() - updated_at - make_interval(days => {TTL.days})) "
        f"FROM loom.knowledge_jobs WHERE {_EXPIRED} AND {_UNFENCED} "
        "AND updated_at >= coalesce($1::timestamptz, '-infinity') ORDER BY updated_at LIMIT 1",
        after,
    )
    return float(age or 0)

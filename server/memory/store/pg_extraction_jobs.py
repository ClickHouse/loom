"""Deferred extraction requests under the Postgres authority: jobs of kind `extraction` in
`loom.jobs` (`server/core/jobs.py`), one a request, its id the queue id its caller holds
(`UUID.hex`). The request is the payload's `users[user_id]` until a run that completes the
job clears it; the status a read shows is the job's state, its `last_error` and its summary
(`message_count`, `content_chars`, `written`, `spent`, the attempts counted against the
limit, and `enqueued_by`), so no status read decompresses a transcript. A held job is
`ready` with a `held: ` error, due when its hold ends. A job whose turn came in its run's
pass holds that run's token in its summary's `turn`, which a session's erasure reads.

The kind's own statements are here: status reads, an owner's retry, the drops of requests
that waited too long, a hold's deferral of its identity's other jobs, the pending count and
a job's turn. The claims and a run's end are the jobs core's, and a session's erasure is
`steps_pg.delete_pg_cell_jobs_by_session`."""

from __future__ import annotations

import dataclasses
import json
import time
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from server.core import jobs, pg, pg_lease
from server.core.hashing import as_valid_unicode
from server.identity.domain.read_scope import ReadFilters, pg_scope_and
from server.knowledge.domain.session_reach import Reach, pg_reach_sql
from server.memory.domain.probation import HELD_TURN_CLASS

KIND = "extraction"

# What a status read selects: the columns and the summary, never the payload.
_STATUS = (
    "j.id, j.agent, j.user_id, j.session_id, j.state, j.last_error, j.summary, "
    "j.created_at, j.updated_at"
)
_HELD = "starts_with(j.last_error, 'held: ')"
# A status read leaves out a job an erasure cancelled: it is deleted once its run is quiet.
_SHOWN = "j.kind = 'extraction' AND j.state <> 'cancelled'"
# The open jobs of an identity, the pending count's (`jobs_open_identity`).
_OPEN = "j.kind = 'extraction' AND j.state IN ('ready', 'running')"
# Whom a waiting request's turns belong to, as its replay stamps them: the session owner
# its enqueue stamped beside the request, else its enqueuer; '' for a job with neither.
_OWNER = "COALESCE(NULLIF(j.payload->>'session_owner', ''), j.summary->>'enqueued_by', '')"
# The waiting requests memory.ask's probation keeps: those that did not declare the class
# it holds. A request is stored under its job's user, and one that declared no class
# compares as NULL, which is kept.
_UNHELD = (
    "(j.payload #>> ARRAY['users', j.user_id, 'source_class'])"
    f" IS DISTINCT FROM '{HELD_TURN_CLASS}'"
)
# A run's own write to its job, under the token its claim took.
_RUN_HOLDS = "j.org = $1 AND j.id = $2 AND j.token = $3 AND j.state = 'running'"

# The caller's failed jobs among the ids, ready again at once with one attempt left
# ($5 spent): the token raised, and an erasure still waits out what their last run sent.
# The retrying token's claims ($6, null for none) replace those the request kept: the
# request is `users[user_id]` (`extraction_queue._job_payload`), and a failed job keeps it.
_RETRY = """
UPDATE loom.jobs j SET state = 'ready', token = j.token + 1,
    fenced_until = LEAST(j.lease_until, clock_timestamp()), lease_until = clock_timestamp(),
    finished_at = NULL, summary = jsonb_set(j.summary, '{spent}', to_jsonb($5::integer)),
    payload = jsonb_set(j.payload, ARRAY['users', j.user_id, 'enqueuer_claims'],
        coalesce($6::jsonb, 'null'::jsonb)),
    updated_at = clock_timestamp()
WHERE j.org = $1 AND j.kind = 'extraction' AND j.id = ANY($2::uuid[]) AND j.namespace = $3
  AND j.state = 'failed' AND j.summary->>'enqueued_by' = $4
RETURNING j.id
"""
# A hold's deferral: the identity's open jobs (its fairness key, $2), the held one ($4)
# among them, locked in id order as an erasure's fence locks them, and the ready ones but
# the held one due no sooner than the hold's end; one probe of `jobs_due_by_key`.
_DEFER = """
WITH locked AS (
    SELECT j.id FROM loom.jobs j
    WHERE j.org = $1 AND j.kind = 'extraction' AND j.fair_key = $2
      AND j.state IN ('ready', 'running')
    ORDER BY j.id FOR UPDATE OF j
)
UPDATE loom.jobs j SET token = j.token + 1, updated_at = clock_timestamp(),
    lease_until = GREATEST(j.lease_until, clock_timestamp() + make_interval(secs => $3))
FROM locked WHERE j.org = $1 AND j.id = locked.id AND j.state = 'ready' AND j.id <> $4
"""
# A failed run's attempt counted in the summary alone, so the transcript is not written
# again.
_SPENT = (
    "UPDATE loom.jobs j SET summary = jsonb_set(j.summary, '{spent}', to_jsonb($4::integer)) "
    f"WHERE {_RUN_HOLDS} RETURNING 1"
)
# A job's turn in its pass: its lease renewed and its run's token stamped as `turn`.
_TURN = (
    "UPDATE loom.jobs j SET lease_until = clock_timestamp() + make_interval(secs => $4), "
    "summary = jsonb_set(j.summary, '{turn}', to_jsonb(j.token)), "
    f"updated_at = clock_timestamp() WHERE {_RUN_HOLDS} RETURNING 1"
)
# Up to $5 waiting requests enqueued over $1 days ago, of the orgs $2 when given (all when
# NULL), oldest first, locked; a job another transaction holds is left to the next pass.
# Waiting is ready, held included, or running past its lease, whose run is gone. The test
# scoping ($3, $4) is NULL in production.
_DROPPABLE = """
SELECT j.org, j.namespace, j.id, j.last_error FROM loom.jobs j
WHERE j.kind = 'extraction' AND j.state IN ('ready', 'running')
  AND (j.state = 'ready' OR j.lease_until < now())
  AND j.created_at < now() - make_interval(days => $1)
  AND ($2::text[] IS NULL OR j.org = ANY($2::text[]))
  AND ($3::text IS NULL OR j.org = $3) AND ($4::text IS NULL OR j.namespace = $4)
ORDER BY j.created_at LIMIT $5 FOR UPDATE SKIP LOCKED
"""
# The locked requests failed with their reasons. The request stays, so its owner can retry
# one dropped while model calls were off.
_DROP = """
UPDATE loom.jobs j SET state = 'failed', token = j.token + 1, last_error = d.error,
    lease_until = clock_timestamp(), finished_at = clock_timestamp(),
    updated_at = clock_timestamp()
FROM unnest($1::text[], $2::uuid[], $3::text[]) AS d(org, id, error)
WHERE j.org = d.org AND j.id = d.id AND j.kind = 'extraction'
"""


def fair_key(namespace: str, user_id: str, enqueuer: str) -> str:
    """The fairness key of a request: its namespace, user and enqueuer, the identity a hold
    defers."""
    return json.dumps([namespace, user_id, enqueuer], separators=(",", ":"))


def job_id(queue_id: str) -> UUID | None:
    """The job id of a queue id as its caller spells it, 32 lowercase hex digits; None for
    any other text, which names no request."""
    try:
        parsed = UUID(queue_id)
    except (ValueError, TypeError, AttributeError):
        return None
    return parsed if parsed.hex == queue_id else None


def error_text(error: str) -> str:
    """An error as a job keeps it: its first 2,000 characters. `jobs.fail` and `jobs.copy`
    store it with `?` for each NUL and lone surrogate, which Postgres cannot store."""
    return str(error)[:2000]


class _Where:
    """A statement's predicates on the jobs table, aliased `j`, and their arguments,
    numbered as they are added."""

    def __init__(self, *fixed: str, args: Sequence[Any] = ()) -> None:
        self.parts = list(fixed)
        self.args = list(args)

    def bind(self, value: Any) -> str:
        self.args.append(value)
        return f"${len(self.args)}"

    def eq(self, column: str, value: Any) -> None:
        if value is not None:
            self.parts.append(f"j.{column} = {self.bind(value)}")

    def sql(self) -> str:
        return " AND ".join(self.parts)


async def status_page(
    org: str,
    namespace: str,
    *,
    agent: str | None,
    user_id: str | None,
    session_id: str | None,
    queue_id: UUID | None,
    state: str | None,
    held: bool | None,
    scope_user: str | None,
    scope_session: str | None,
    limit: int,
) -> list[Any]:
    """`memory.extraction_status`'s page, newest first: the namespace's jobs by
    `jobs_by_namespace_kind`, a session's by `jobs_by_session`. A name Postgres cannot
    store names no job."""
    named = (org, namespace, agent, user_id, session_id, scope_user, scope_session)
    if pg.unstorable(named):
        return []
    where = _Where("j.org = $1", "j.namespace = $2", _SHOWN, args=(org, namespace))
    where.eq("agent", agent)
    where.eq("user_id", user_id)
    where.eq("session_id", session_id)
    where.eq("id", queue_id)
    where.eq("state", state)
    if held is not None:
        where.parts.append(_HELD if held else f"NOT {_HELD}")
    where.eq("user_id", scope_user)
    where.eq("session_id", scope_session)
    lim = where.bind(int(limit))
    return await pg.fetch(
        f"SELECT {_STATUS} FROM loom.jobs j WHERE {where.sql()} "
        f"ORDER BY j.created_at DESC LIMIT {lim}",
        *where.args,
    )


async def own_status(
    org: str,
    namespace: str,
    ids: Sequence[UUID],
    *,
    enqueued_by: str,
    scope_user: str | None,
    scope_session: str | None,
    last_day: int,
) -> list[Any]:
    """The jobs among `ids` that `enqueued_by` queued in the namespace, inside the read
    scope, newest first, each with whether it was enqueued over `last_day` days ago."""
    if pg.unstorable((org, namespace, enqueued_by, scope_user, scope_session)):
        return []
    where = _Where(
        "j.org = $1",
        "j.id = ANY($2::uuid[])",
        "j.namespace = $3",
        "j.summary->>'enqueued_by' = $4",
        _SHOWN,
        args=(org, list(ids), namespace, enqueued_by),
    )
    where.eq("user_id", scope_user)
    where.eq("session_id", scope_session)
    days = where.bind(int(last_day))
    return await pg.fetch(
        f"SELECT {_STATUS}, j.created_at < now() - make_interval(days => {days}) "
        f"AS past_last_day FROM loom.jobs j WHERE {where.sql()} ORDER BY j.created_at DESC",
        *where.args,
    )


async def retry_own(
    org: str,
    namespace: str,
    ids: Sequence[UUID],
    *,
    enqueued_by: str,
    spent: int,
    claims: dict[str, Any] | None,
) -> list[UUID]:
    """The caller's failed jobs among `ids` ready again at once, `spent` attempts counted
    and `claims` (`deferred_reader.kept` of the retrying token) in their requests; returns
    those it made ready."""
    rows = await pg.fetch(_RETRY, org, list(ids), namespace, enqueued_by, int(spent), claims)
    return [r["id"] for r in rows]


def _identity(org: str, namespace: str, agent: str | None, user_id: str | None) -> _Where:
    where = _Where("j.org = $1", "j.namespace = $2", _OPEN, args=(org, namespace))
    where.eq("agent", agent)
    where.eq("user_id", user_id)
    return where


async def pending_count(org: str, namespace: str, *, agent: str | None, user_id: str | None) -> int:
    """The identity's jobs not yet ended (ready, held or running), by
    `jobs_open_identity`."""
    if pg.unstorable((org, namespace, agent, user_id)):
        return 0
    where = _identity(org, namespace, agent, user_id)
    sql = f"SELECT count(*) FROM loom.jobs j WHERE {where.sql()}"
    return int(await pg.fetchval(sql, *where.args) or 0)


async def session_open(
    org: str, namespace: str, agent: str, user_id: str, session_id: str, *, enqueued_by: str
) -> bool:
    """Whether `enqueued_by` queued a job of this identity's session not yet ended (ready,
    held or running), by `jobs_open_identity`."""
    if pg.unstorable((org, namespace, agent, user_id, session_id, enqueued_by)):
        return False
    where = _identity(org, namespace, agent, user_id)
    where.eq("session_id", session_id)
    where.parts.append(f"j.summary->>'enqueued_by' = {where.bind(enqueued_by)}")
    sql = f"SELECT EXISTS (SELECT 1 FROM loom.jobs j WHERE {where.sql()})"
    return bool(await pg.fetchval(sql, *where.args))


async def pending_requests(
    org: str,
    namespace: str,
    *,
    agent: str | None,
    user_id: str | None,
    session_id: str | None,
    session_ids: Sequence[str],
    scope: ReadFilters,
    reach: Reach,
    held_out: bool,
    limit: int,
) -> list[Any]:
    """The newest open jobs of the identity that the caller may read, with their
    requests: the jobs inside the read `scope` whose session `reach` reads, a job's
    writer being `_OWNER`, less a job enqueued before its namespace's retention window
    and, when `held_out` (the ask's pool holds probationary rows out), less a job whose
    request declared `external` (`_UNHELD`). The jobs are chosen first, so a job left out
    is none of the `limit` chosen and only the chosen jobs' requests are handed back.
    Choosing compares what a job's payload holds, the owner stamped in it and the class
    its request declared: for a caller who reads only its own sessions in the namespace,
    and for every caller under the hold, that decompresses the payload of every open job
    of the identity it tests, not of the chosen ones alone. `session_id` and
    `session_ids` keep the jobs to a session and a set of sessions (None / empty = every
    session; both required). A name Postgres cannot store names no job, such a writer
    owns none, and a set none of whose sessions it can store names no job."""
    names = (org, namespace, agent, user_id, session_id, scope.user_id, scope.session_id)
    sessions = pg.storable(session_ids)
    if pg.unstorable(names) or (session_ids and not sessions):
        return []
    where = _identity(org, namespace, agent, user_id)
    where.eq("session_id", session_id)
    if sessions:
        where.parts.append(f"j.session_id = ANY({where.bind(sessions)}::text[])")
    in_scope = pg_scope_and(scope, where.args)
    in_reach = pg_reach_sql(
        dataclasses.replace(reach, mine=tuple(pg.storable(reach.mine))),
        where.args,
        namespace="j.namespace",
        writer=_OWNER,
        time_column="j.created_at",
    )
    unheld = f" AND {_UNHELD}" if held_out else ""
    lim = where.bind(int(limit))
    return await pg.fetch(
        "SELECT o.id, o.session_id, o.payload #> ARRAY['users', o.user_id] AS request, "
        "o.created_at FROM loom.jobs o JOIN (SELECT j.org, j.id FROM loom.jobs j "
        f"WHERE {where.sql()}{in_scope} AND {in_reach}{unheld} ORDER BY j.created_at DESC "
        f"LIMIT {lim}) p ON o.org = p.org AND o.id = p.id ORDER BY o.created_at DESC",
        *where.args,
    )


async def take_turn(job: jobs.Job, lease_s: float) -> jobs.Job:
    """The claimed job at its turn in its pass: leased for `lease_s` from now, with its
    run's token as its `turn`, so a session's erasure waits out its lease. JobLost when a
    fence or another claim took it while it waited."""
    started = time.monotonic()
    if await pg.fetchval(_TURN, job.org, job.id, job.token, float(lease_s)) is None:
        raise jobs.JobLost(f"job {job.id} is no longer held under token {job.token}")
    return dataclasses.replace(job, deadline=pg_lease.lease_deadline(lease_s, started))


async def count_attempt(conn: Any, job: jobs.Job, spent: int) -> None:
    """In the failed run's transaction: `spent` attempts counted in the job's summary."""
    if await conn.fetchval(_SPENT, job.org, job.id, job.token, int(spent)) is None:
        raise jobs.JobLost(f"job {job.id} is no longer held under token {job.token}")


async def defer_identity(conn: Any, org: str, key: str, seconds: float, held: UUID) -> None:
    """In the held run's transaction, before the held job is written: the identity's other
    ready jobs due no sooner than the hold's end, `seconds` from now."""
    await conn.execute(_DEFER, org, key, float(seconds), held)


async def droppable(
    conn: Any,
    *,
    days: int,
    orgs: Sequence[str] | None,
    org_filter: str | None,
    namespace_filter: str | None,
    limit: int,
) -> list[Any]:
    """Up to `limit` waiting requests enqueued over `days` days ago (of `orgs` when
    given), oldest first, locked in `conn`'s transaction for `drop`."""
    picked = None if orgs is None else sorted(orgs)
    rows: list[Any] = await conn.fetch(
        _DROPPABLE, int(days), picked, org_filter, namespace_filter, int(limit)
    )
    return rows


async def drop(conn: Any, rows: Sequence[Any], errors: Sequence[str]) -> None:
    """The locked requests failed, each with its error, stored as `jobs.fail` stores one."""
    texts = [as_valid_unicode(error_text(e)).replace("\x00", "?") for e in errors]
    await conn.execute(_DROP, [r["org"] for r in rows], [r["id"] for r in rows], texts)

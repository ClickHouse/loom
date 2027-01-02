"""loom.erasure_requests: the saga ledger the recovery worker, `erasure.status`
and the re-verify CLI read, and the checkpoint every step appends."""

from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import datetime
from typing import Any, NamedTuple, cast

from server.core import org_registry
from server.core.ch import decision_reads, sequential_reads
from server.core.ch_params import chunks
from server.core.datetimes import as_aware_utc
from server.core.naming import reserved_name_sql
from server.core.repo_base import _CHClient, _default_client
from server.erasure.domain.failure_reason import (
    ABANDONED_REASON_PREFIX,
    REPLAY_PENDING_REASON,
    SPEAKER_HANDED_OFF,
)
from server.erasure.domain.ledger_sql import (
    FENCE_SCOPE_VALUE,
    LIVE_LEDGER_DAYS,
    LIVE_SESSION_ROWS,
    NOT_ABANDONED,
    UNFINISHED_REACHING,
    UNFINISHED_SINCE,
    unfinished_reaching_params,
)
from server.erasure.domain.receipts import receipt_version
from server.erasure.domain.scopes import (
    SPEAKER_SCOPE_HELD,
    SPEAKER_SCOPE_IDENTIFIERS,
    SPEAKER_SCOPE_NAMESPACES,
    census_scope_type,
)
from server.erasure.store.rows import (
    CheckpointRow,
    FailedRow,
    LedgerRow,
    RequestStatusRow,
    ResumeRow,
)
from server.memory.domain.provenance import cli_actor

# `loom restore-carry apply` writes a record's ledger rows as this and the record's export
# time: a second apply of the same record trusts them, and a resumer that finishes one
# writes it on.
APPLY_ACTOR_PREFIX = cli_actor("restore-carry") + "/"

# The ledger rows a read may act on: the table's TTL drops a saga's rows part by part 90
# days after `requested_at` (a session saga's after 7), which every checkpoint of the saga
# repeats, so near the end an older checkpoint can outlive the terminal row and read as the
# saga's state. The fences (`unfinished_since`, `unfinished_reaching`) do not apply it: a
# stale unfinished row keeps fencing, which fails closed. `open_namespace_erasures` does, as
# the recovery worker's `still_open` does: a saga that will never resume again must not
# refuse source adds. Its session bound keeps the recovery worker from resuming a straggler
# `in_progress` checkpoint of a completed session saga, which would purge turns written to
# the session after the delete.
LIVE_LEDGER = f"requested_at > now() - INTERVAL {LIVE_LEDGER_DAYS} DAY AND {LIVE_SESSION_ROWS}"

# A saga that will still run: queued, in progress, or failed and awaiting the recovery
# worker (not abandoned, not waiting for a replay). Takes `abandoned` and `pending`.
WILL_RUN = (
    "(status IN ('queued', 'in_progress') OR (status = 'failed' "
    "AND NOT startsWith(failure_reason, {abandoned:String}) "
    "AND failure_reason != {pending:String}))"
)


async def list_stuck_in_progress(
    *,
    stale_threshold_seconds: int,
    max_attempts: int,
    batch_size: int,
    ch: _CHClient | None = None,
) -> list[ResumeRow]:
    """Find erasure sagas that need replaying — stuck `in_progress` (a crash
    mid-saga) OR `failed` (a step fail-closed on the last attempt) — past the
    heartbeat threshold and within the attempts budget. Every saga step is
    idempotent, so a `failed` saga re-runs only its incomplete steps next pass;
    one that exhausts the budget is filtered out here by `attempts < max_attempts`. A
    speaker saga whose run handed off before its budget ran out is returned at once, at
    any age: its claim and heartbeat keep a live run's row fresh."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT id, org, scope_type, scope_value, requester, actor, urgency, purge, mirror_marked,
               reference, detail,
               attempts, steps_completed, requested_at, failure_reason, residue, completed_at
        FROM loom.erasure_requests FINAL
        WHERE status IN ('in_progress', 'failed') AND """
        + LIVE_LEDGER
        + """
          AND (last_checkpoint_at < now() - INTERVAL {st:UInt32} SECOND
               OR (status = 'in_progress' AND scope_type = 'speaker'
                   AND failure_reason = {handed_off:String}))
          AND attempts < {ma:UInt16}
          AND failure_reason != {pending:String}
        ORDER BY requested_at
        LIMIT {bs:UInt32}
        """,
        params={
            "st": int(stale_threshold_seconds),
            "ma": int(max_attempts),
            "bs": int(batch_size),
            "pending": REPLAY_PENDING_REASON,
            "handed_off": SPEAKER_HANDED_OFF,
        },
    )
    return cast("list[ResumeRow]", rows)


class SagaState(NamedTuple):
    """How many live sagas of a scope type are in a state, and the oldest one's request."""

    scope_type: str
    state: str  # failed | in_progress
    sagas: int
    oldest: datetime  # UTC


async def saga_states(*, ch: _CHClient | None = None) -> list[SagaState]:
    """The live sagas failed or in progress, by scope type and state: one statement,
    whose answer has a row per pair. A saga whose held documents wait for a hold's
    release has completed, so none of these waits on a hold."""
    rows = await (ch or _default_client()).query_all(
        "SELECT scope_type, toString(status) AS state, count() AS n, "
        "min(requested_at) AS oldest FROM loom.erasure_requests FINAL "
        f"WHERE status IN ('failed', 'in_progress') AND {LIVE_LEDGER} "
        "GROUP BY scope_type, state"
    )
    return [
        SagaState(str(r["scope_type"]), str(r["state"]), int(r["n"]), as_aware_utc(r["oldest"]))
        for r in rows
    ]


async def list_unabandoned_exhausted(
    *,
    stale_threshold_seconds: int,
    max_attempts: int,
    batch_size: int,
    ch: _CHClient | None = None,
) -> list[LedgerRow]:
    """Sagas that spent their attempts budget but whose abandonment never
    landed: still `in_progress` / `failed`, `attempts >= max_attempts`, and a
    failure_reason that is not the terminal row's. `list_stuck_in_progress`
    stops at the budget, so without this read such a saga would sit
    unresolved with no `erasure.abandoned` for an operator to act on."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        """
        SELECT id, org, scope_type, scope_value, requester, actor, urgency, purge, mirror_marked,
               reference, detail,
               attempts, steps_completed, requested_at, failure_reason, completed_at,
               residue_count, residue, verified_at, census
        FROM loom.erasure_requests FINAL
        WHERE status IN ('in_progress', 'failed') AND """
        + LIVE_LEDGER
        + """
          AND last_checkpoint_at < now() - INTERVAL {st:UInt32} SECOND
          AND attempts >= {ma:UInt16}
          AND NOT startsWith(failure_reason, {pfx:String})
          AND failure_reason != {pending:String}
        ORDER BY requested_at
        LIMIT {bs:UInt32}
        """,
        params={
            "st": int(stale_threshold_seconds),
            "ma": int(max_attempts),
            "bs": int(batch_size),
            "pfx": ABANDONED_REASON_PREFIX,
            "pending": REPLAY_PENDING_REASON,
        },
    )
    return cast("list[LedgerRow]", rows)


async def list_failed_requests(
    *,
    org: str | None = None,
    ch: _CHClient | None = None,
) -> list[FailedRow]:
    """Every saga the ledger holds as `failed`, attempts budget spent or not,
    with its last reason, verify columns and checkpoint time — what `loom
    erasure-re-verify` reads. The recovery worker stops at `max_attempts`; an
    operator does not."""
    ch = ch or _default_client()
    where = "status = 'failed' AND " + LIVE_LEDGER
    params: dict[str, Any] = {}
    if org:
        where += " AND org = {org:String}"
        params["org"] = org
    rows = await ch.query_all(
        f"""
        SELECT id, org, scope_type, scope_value, requester, actor, urgency, purge, mirror_marked,
               reference, detail,
               attempts, steps_completed, requested_at, failure_reason, completed_at,
               residue_count, residue, verified_at, census, last_checkpoint_at
        FROM loom.erasure_requests FINAL
        WHERE {where}
        ORDER BY requested_at
        """,
        params=params,
    )
    return cast("list[FailedRow]", rows)


async def list_completed_requests(
    *,
    since: datetime,
    org: str | None = None,
    ch: _CHClient | None = None,
) -> list[LedgerRow]:
    """Sagas the ledger holds as `completed` whose census ran at or after `since`
    (naive UTC). `loom erasure-re-verify --completed-since` looks in their scope for the
    orphan row links a build before N's tables left, and for the read receipts that landed
    after their census."""
    ch = ch or _default_client()
    where = "status = 'completed' AND verified_at >= {since:DateTime} AND " + LIVE_LEDGER
    params: dict[str, Any] = {"since": since}
    if org:
        where += " AND org = {org:String}"
        params["org"] = org
    rows = await ch.query_all(
        f"""
        SELECT id, org, scope_type, scope_value, requester, actor, urgency, purge, mirror_marked,
               reference, detail,
               attempts, steps_completed, requested_at, failure_reason, completed_at,
               residue_count, residue, verified_at, census
        FROM loom.erasure_requests FINAL
        WHERE {where}
        ORDER BY requested_at
        """,
        params=params,
    )
    return cast("list[LedgerRow]", rows)


async def fetch_request_status(
    erasure_id: str,
    *,
    ch: _CHClient | None = None,
) -> RequestStatusRow | None:
    """Fetch the latest state of one erasure request. FINAL collapses
    the per-step checkpoint rows so the caller sees the current status,
    current_step, failure_reason, etc."""
    ch = ch or _default_client()
    rows = await ch.query_one(
        """
        SELECT id, org, scope_type, scope_value, requester, status,
               current_step, failure_reason, requested_at, completed_at,
               residue_count, verified_at, residue, census, purge, mirror_marked,
               storage_clear_at, reference, detail, steps_completed
        FROM loom.erasure_requests FINAL
        WHERE id = {id:UUID} AND """
        + LIVE_LEDGER
        + """
        LIMIT 1
        """,
        params={"id": erasure_id},
    )
    return cast("RequestStatusRow | None", rows)


async def insert_request_checkpoint(
    row: CheckpointRow,
    *,
    ch: _CHClient | None = None,
) -> None:
    """Append one row to loom.erasure_requests. Called after every Saga
    step + at terminal states; ReplacingMergeTree(version) collapses on
    `id` so the latest state always wins on FINAL reads."""
    ch = ch or _default_client()
    await ch.insert("loom.erasure_requests", [dict(row)])


# The namespaces a namespace-list scope names: the ledger holds a list scope as
# `{"namespaces": [...], ...}`. `only_reserved` also reads the bare-array form, which the
# ledger never holds: `begin_erasure` stores every list as an object. A speaker scope's are
# `SPEAKER_SCOPE_NAMESPACES`.
LIST_NAMESPACES = "JSONExtract(scope_value, 'namespaces', 'Array(String)')"
# The namespaces past its scope where a speaker saga erased or scrubbed a decision or
# derived row, as its `detail` holds them.
REACHED_NAMESPACES = "JSONExtract(detail, 'reached', 'Array(String)')"
# Leaves out the sagas whose scope names mirrors and code stores only (`scopes.only_reserved`),
# Loom's own, which no caller's list shows.
NOT_ONLY_RESERVED = (
    f" AND NOT (scope_type = 'namespace' AND {reserved_name_sql('scope_value')})"
    f" AND NOT (scope_type = 'namespace_list' AND notEmpty({LIST_NAMESPACES})"
    f" AND arrayAll(x -> {reserved_name_sql('x')}, {LIST_NAMESPACES}))"
)


async def speaker_requesters(
    org: str, erasure_ids: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, tuple[str, tuple[str, ...], tuple[str, ...], tuple[str, ...]]]:
    """Per speaker saga of `erasure_ids` still in the ledger, its requester as stored, the
    namespaces its scope names, none for a scope the parser refuses
    (`SPEAKER_SCOPE_NAMESPACES`), those its `namespaces` key holds (`SPEAKER_SCOPE_HELD`),
    and those past them it reached (`REACHED_NAMESPACES`). A saga past the ledger's 90 days
    is absent."""
    if not erasure_ids:
        return {}
    rows = await (ch or _default_client()).query_all(
        "SELECT toString(id) AS erasure_id, requester,"
        f" {SPEAKER_SCOPE_NAMESPACES} AS namespaces, {SPEAKER_SCOPE_HELD} AS held,"
        f" {REACHED_NAMESPACES} AS reached"
        " FROM loom.erasure_requests FINAL"
        " WHERE id IN {ids:Array(UUID)} AND org = {org:String} AND scope_type = 'speaker'"
        f" AND {LIVE_LEDGER}"
        " LIMIT {n:UInt32}",
        params={"ids": list(erasure_ids), "org": org, "n": len(erasure_ids)},
    )
    return {
        str(r["erasure_id"]): (
            str(r["requester"]),
            tuple(str(n) for n in r["namespaces"]),
            tuple(str(n) for n in r["held"]),
            tuple(str(n) for n in r["reached"]),
        )
        for r in rows
    }


async def list_requests(
    org: str,
    *,
    status: str | None,
    limit: int,
    scope_where: str,
    scope_params: dict[str, Any],
    after: tuple[datetime, str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The org's sagas newest first, each with its reversal count and the JSON of the
    count state its `detail` holds ('' for none, `count_readers.COUNT_STATE`), narrowed by
    `status` and by `scope_where` (bare-column AND fragments over
    erasure_requests, bound by `scope_params`), from just past `after` (the
    `requested_at` and id of the last one read)."""
    ch = ch or _default_client()
    where = (
        "org = {org:String} AND "
        + LIVE_LEDGER
        + (" AND status = {st:String}" if status else "")
        + scope_where
    )
    params: dict[str, Any] = {**scope_params, "org": org, "lim": int(limit)}
    if status:
        params["st"] = status
    if after is not None:
        where += " AND (toUnixTimestamp(requested_at), id) < ({at:Int64}, {id:UUID})"
        params["at"] = int(as_aware_utc(after[0]).timestamp())
        params["id"] = after[1]
    # CH 26.5's analyzer mishandles a WHERE on a FINAL table that is also a JOIN
    # side (it evaluates the whole AND predicate as a column against an empty
    # FINAL block → NOT_FOUND_COLUMN_IN_BLOCK). Filter + FINAL in an isolated
    # subquery, THEN LEFT JOIN the reversal counts.
    return await ch.query_all(
        f"""
        WITH reversals AS (
            SELECT erasure_id, count() AS n
            FROM loom.erasure_reversals FINAL
            WHERE org = {{org:String}}
            GROUP BY erasure_id
        )
        SELECT e.id AS id, e.scope_type AS scope_type,
               e.fence_value AS scope_value, e.requester AS requester,
               e.status AS status, e.requested_at AS requested_at,
               e.completed_at AS completed_at,
               e.failure_reason AS failure_reason,
               length(e.steps_completed) AS steps_completed_count,
               e.steps_completed AS steps_completed,
               coalesce(r.n, 0) AS reversals_count,
               e.residue_count AS residue_count, e.verified_at AS verified_at,
               e.mirror_marked AS mirror_marked, e.reference AS reference,
               JSONExtract(e.detail, 'counts', 'Map(String, UInt64)') AS speaker_counts,
               JSONExtractRaw(e.detail, 'count_state') AS count_state,
               e.speaker_namespaces AS speaker_namespaces, e.n_emails AS n_emails,
               e.n_slack AS n_slack, e.n_names AS n_names, e.n_upstream AS n_upstream
        FROM (
            -- A speaker scope is read as its fence form and identifier counts: a page
            -- never carries a selection map. One the parser refuses names no namespace.
            -- Its namespaces and identifiers come from one parse of the scope.
            SELECT id, scope_type, {FENCE_SCOPE_VALUE} AS fence_value, requester, status,
                   requested_at, completed_at, failure_reason, steps_completed,
                   residue_count, verified_at, mirror_marked, reference, detail,
                   {SPEAKER_SCOPE_NAMESPACES} AS speaker_namespaces,
                   JSONLength({SPEAKER_SCOPE_IDENTIFIERS}, 'emails') AS n_emails,
                   JSONLength({SPEAKER_SCOPE_IDENTIFIERS}, 'slack_user_ids') AS n_slack,
                   JSONLength({SPEAKER_SCOPE_IDENTIFIERS}, 'speaker_names') AS n_names,
                   JSONLength({SPEAKER_SCOPE_IDENTIFIERS}, 'upstream_ids') AS n_upstream
            FROM loom.erasure_requests FINAL
            WHERE {where}
            ORDER BY requested_at DESC, id DESC
            LIMIT {{lim:UInt32}}
        ) AS e
        LEFT JOIN reversals AS r ON e.id = r.erasure_id
        ORDER BY e.requested_at DESC, e.id DESC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


async def unfinished_since(
    org: str,
    since_s: int,
    margin_s: int,
    *,
    limit: int | None = None,
    skip_abandoned: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The org's erasures that had not finished by `since_s` (ClickHouse clock, seconds):
    in progress, failed, or completed after `since_s - margin_s`, at most `limit` of
    them; never a session saga, which deletes only raw turns that no caller (the answer
    cache, originals, the answer record, the close of an answer report) reads.
    `skip_abandoned` leaves out a saga the recovery worker gave up on; resumed, it is
    `in_progress` again. Each row has `erasure_id`, `scope_type`, `scope_value` and
    `state`. A decision statement, read with sequential consistency: a fence on it must
    see an erasure another replica just registered."""
    ch = ch or _default_client()
    limit_clause = f"LIMIT {int(limit)}" if limit is not None else ""
    with sequential_reads(), decision_reads():
        return await ch.query_all(
            f"""
            SELECT toString(id) AS erasure_id, scope_type, {FENCE_SCOPE_VALUE} AS scope_value,
                   toString(status) AS state
            FROM loom.erasure_requests FINAL
            WHERE org = {{org:String}} AND {UNFINISHED_SINCE} AND {NOT_ABANDONED}
              AND scope_type != 'session'
            {limit_clause}
            """,
            params={
                "org": org,
                "since": int(since_s),
                "margin": int(margin_s),
                "skip_abandoned": skip_abandoned,
                "abandoned": ABANDONED_REASON_PREFIX,
            },
        )


async def unfinished_reaching(
    org: str,
    namespace: str,
    user_id: str | None,
    since_s: int,
    margin_s: int,
    *,
    skip_abandoned: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The erasures unfinished since `since_s` that may reach a row of `namespace`: its own,
    the user scopes of `user_id` (of every user when None), and every other scope, which
    the caller parses (namespace lists). `skip_abandoned` leaves out a saga the recovery
    worker gave up on; resumed, it is `in_progress` again. Each row has `erasure_id`,
    `scope_type` and `scope_value`. A decision statement, read with sequential
    consistency: a fence on it must see an erasure another replica just registered."""
    ch = ch or _default_client()
    with sequential_reads(), decision_reads():
        return await ch.query_all(
            f"""
            SELECT toString(id) AS erasure_id, scope_type, {FENCE_SCOPE_VALUE} AS scope_value
            FROM loom.erasure_requests FINAL
            WHERE {UNFINISHED_REACHING}
            """,
            params=unfinished_reaching_params(
                org, namespace, user_id, since_s, margin_s, skip_abandoned=skip_abandoned
            ),
        )


async def open_namespace_erasures(org: str, *, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """The org's namespace and namespace-list erasures that will still run: queued, in
    progress, or failed and awaiting the recovery worker (not abandoned, not waiting for a
    replay). Each row has `scope_type` and `scope_value`. A decision statement, read with
    sequential consistency: a fence on it must see an erasure another replica just
    registered."""
    ch = ch or _default_client()
    with sequential_reads(), decision_reads():
        return await ch.query_all(
            "SELECT scope_type, scope_value FROM loom.erasure_requests FINAL "
            "WHERE org = {org:String} AND " + LIVE_LEDGER + " "
            "AND scope_type IN ('namespace', 'namespace_list') AND " + WILL_RUN,
            params={
                "org": org,
                "abandoned": ABANDONED_REASON_PREFIX,
                "pending": REPLAY_PENDING_REASON,
            },
        )


async def open_user_erasures(org: str, *, ch: _CHClient | None = None) -> list[str]:
    """The users of the org whose erasure will still run (`WILL_RUN`). A decision
    statement, read with sequential consistency: a step that judges what another user's
    rows hold must see an erasure another replica just registered."""
    ch = ch or _default_client()
    with sequential_reads(), decision_reads():
        rows = await ch.query_all(
            "SELECT DISTINCT scope_value AS user_id FROM loom.erasure_requests FINAL "
            "WHERE org = {org:String} AND " + LIVE_LEDGER + " "
            "AND scope_type = 'user_id' AND " + WILL_RUN,
            params={
                "org": org,
                "abandoned": ABANDONED_REASON_PREFIX,
                "pending": REPLAY_PENDING_REASON,
            },
        )
    return [str(r["user_id"]) for r in rows]


async def speaker_erasures(org: str, *, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """The org's speaker erasures, each with its id (`eid`), whether it completed (`done`)
    and when it was requested (`requested_s`, Unix seconds), a row past the ledger's live
    days left out as every ledger read but the fences leaves it. What it answers decides
    what the lineage worker purges, so it is a decision read."""
    ch = ch or _default_client()
    with decision_reads():
        return await ch.query_all(
            "SELECT toString(id) AS eid, status = 'completed' AS done, "
            "toUnixTimestamp(requested_at) AS requested_s FROM loom.erasure_requests FINAL "
            "WHERE org = {org:String} AND scope_type = 'speaker' AND " + LIVE_LEDGER,
            params={"org": org},
        )


async def decisions_started(
    org: str, erasure_ids: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """erasure id -> when its decisions step started (Unix milliseconds), for each of the
    org's speaker erasures of `erasure_ids` whose row's `detail` records it
    (`decisions_started_at`, naive UTC or with an ISO offset), a form field's worth of ids
    a statement, a row past the ledger's live days left out as every ledger read but the
    fences leaves it. The ids bind the table's sort key, so only their rows' `detail` is
    read. What it answers decides what the lineage worker purges, so it is a decision
    read."""
    client = ch or _default_client()
    out: dict[str, int] = {}
    with decision_reads():
        for part in chunks(sorted(set(erasure_ids))):
            rows = await client.query_all(
                "SELECT toString(id) AS eid, toUnixTimestamp64Milli("
                "parseDateTime64BestEffortOrZero(JSONExtractString(detail, "
                "'decisions_started_at'), 3, 'UTC')) AS started_ms "
                "FROM loom.erasure_requests FINAL "
                "WHERE id IN {ids:Array(UUID)} AND org = {org:String} AND scope_type = 'speaker' "
                f"AND {LIVE_LEDGER}",
                params={"org": org, "ids": part},
            )
            out |= {str(r["eid"]): int(r["started_ms"]) for r in rows if int(r["started_ms"]) > 0}
    return out


async def open_session_sagas(
    org: str, namespace: str, session_id: str, *, requester: str, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The org's session sagas that will still run (queued, in progress, or failed and not
    abandoned) of this session or of `requester`, at most 4: enough to see one of the
    session and 3 of the requester's. The session's come first, `requester`'s own before
    another's, so the limit never cuts that one. Each row has `erasure_id`, `requester`, `state`,
    `namespace` and `session_id`. A session row older than 6 days is a straggler the TTL
    left (`LIVE_LEDGER`). A decision statement, read with sequential consistency: the
    dedup must see a saga another replica just registered, and it decides whether a delete
    of the session opens a saga of its own. Left out: an `in_progress` row under
    `APPLY_ACTOR_PREFIX` that names every session step of the ClickHouse authority, which
    the apply runs under, whichever authority reads it since. `saga.complete_session_carried`
    writes one for a saga the apply completes with no step run, whose run from it deletes
    nothing, and an apply's run of the saga leaves one between its last step and its
    census. A delete of the session beside either opens a saga of its own."""
    from server.erasure.store.census import step_owners  # census imports this module

    ch = ch or _default_client()
    with sequential_reads(), decision_reads():
        return await ch.query_all(
            "SELECT toString(id) AS erasure_id, requester, toString(status) AS state, "
            "JSONExtractString(scope_value, 'namespace') AS namespace, "
            "JSONExtractString(scope_value, 'session_id') AS session_id "
            "FROM loom.erasure_requests FINAL "
            "WHERE org = {org:String} AND scope_type = 'session' AND " + LIVE_LEDGER + " "
            "AND status IN ('queued', 'in_progress', 'failed') "
            "AND NOT startsWith(failure_reason, {abandoned:String}) "
            "AND NOT (status = 'in_progress' AND startsWith(actor, {applier:String}) "
            "AND hasAll(steps_completed, {steps:Array(String)})) "
            "AND (requester = {req:String} "
            "OR (JSONExtractString(scope_value, 'namespace') = {ns:String} "
            "AND JSONExtractString(scope_value, 'session_id') = {sid:String})) "
            "ORDER BY (namespace = {ns:String} AND session_id = {sid:String}) DESC, "
            "requester = {req:String} DESC LIMIT 4",
            params={
                "org": org,
                "ns": namespace,
                "sid": session_id,
                "req": requester,
                "abandoned": ABANDONED_REASON_PREFIX,
                "applier": APPLY_ACTOR_PREFIX,
                "steps": sorted(step_owners("session", clickhouse=True)),
            },
        )


# The saga's latest ledger row, its times as text (a census time '' for none).
_HEAD_ROW = (
    "SELECT toString(status) AS status, actor, toString(requested_at, 'UTC') AS requested_at, "
    "ifNull(toString(verified_at, 'UTC'), '') AS verified_at "
    "FROM loom.erasure_requests WHERE org = {org:String} AND id = {id:UUID} "
    "ORDER BY version DESC LIMIT 1"
)


class CarriedHead(NamedTuple):
    """A session saga's latest ledger row `loom restore-carry apply` wrote: its census
    time, actor and request time, and whether it is the completed row."""

    verified_at: datetime
    actor: str
    requested_at: datetime
    completed: bool


async def carried_head(
    org: str, erasure_id: str, *, ch: _CHClient | None = None
) -> CarriedHead | None:
    """The saga's latest ledger row, under `APPLY_ACTOR_PREFIX`: the `in_progress`
    checkpoint `loom restore-carry apply` writes for a session saga it completes with no
    step run (`saga.complete_session_carried`), with a `verified_at` no run of a saga
    writes before its terminal row, or any completed row of an apply, which a run listed
    before it reads. None otherwise, a failed row too. Read with sequential consistency:
    the apply may have written it through another replica. A decision statement: it
    decides whether a session's steps run again."""
    ch = ch or _default_client()
    with sequential_reads(), decision_reads():
        row = await ch.query_one(_HEAD_ROW, params={"org": org, "id": erasure_id})
    if (
        row is None
        or row["status"] not in ("in_progress", "completed")
        or not str(row["actor"]).startswith(APPLY_ACTOR_PREFIX)
        or not row["verified_at"]
    ):
        return None
    return CarriedHead(
        verified_at=datetime.fromisoformat(str(row["verified_at"])),
        actor=str(row["actor"]),
        requested_at=datetime.fromisoformat(str(row["requested_at"])),
        completed=row["status"] == "completed",
    )


_LEDGER_ROW = (
    "SELECT id, org, scope_type, scope_value, requester, urgency, purge, mirror_marked, "
    "requested_at, reference, detail, "
    "completed_at, steps_completed, attempts FROM loom.erasure_requests FINAL "
)


async def mirror_mark(org: str, erasure_id: str, *, ch: _CHClient | None = None) -> bool:
    """Privacy is independent of which checkpoint a restore trusts for deletion."""
    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT max(mirror_marked) AS marked FROM loom.erasure_requests "
        "WHERE org = {org:String} AND id = {id:UUID} AND " + LIVE_LEDGER,
        params={"org": org, "id": erasure_id},
    )
    return bool(row and row["marked"])


async def promote_mirror_mark(org: str, erasure_id: str, *, ch: _CHClient | None = None) -> None:
    """Promote privacy while preserving a restore's fence and the receipt it protects."""
    ch = ch or _default_client()
    await ch.execute(
        "INSERT INTO loom.erasure_requests "
        "SELECT * REPLACE (true AS mirror_marked, {version:UInt64} AS version) FROM ("
        "SELECT * FROM loom.erasure_requests FINAL "
        "WHERE org = {org:String} AND id = {id:UUID} AND NOT mirror_marked AND "
        + LIVE_LEDGER
        + ")",
        params={
            "org": org,
            "id": erasure_id,
            "version": receipt_version(time.time_ns(), mirror_marked=True),
        },
    )


async def unstamped_completed(
    *,
    before: datetime,
    refused: list[str],
    after: str | None,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """A page of up to `limit` completed sagas with no `storage_clear_at` whose terminal row
    was written before `before` (naive UTC), of no org in `refused`, by id from past
    `after`: what the compaction pass that started then may stamp, each with that write's
    Unix second (`written`). A replay after a restore keeps the first run's `completed_at`
    and deletes again, so the write's own time is read. It keeps whole seconds, so a row
    written in `before`'s second waits for the next pass."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"before": before.replace(microsecond=0), "limit": limit}
    since = ""
    if after is not None:
        params["after"] = after
        since = "AND id > {after:UUID} "
    rows = await ch.query_all(
        "SELECT id, org, scope_type, purge, census, "
        "toUnixTimestamp(last_checkpoint_at) AS written "
        "FROM loom.erasure_requests FINAL "
        "WHERE status = 'completed' AND storage_clear_at IS NULL "
        "AND last_checkpoint_at < {before:DateTime} "
        + since
        + "AND "
        + LIVE_LEDGER
        + org_registry.ch_refused_sql("org", refused, params)
        + " ORDER BY id LIMIT {limit:UInt32}",
        params=params,
    )
    return [dict(r) for r in rows]


async def stamp_storage_clear(
    ids: list[str], at: datetime, *, before: datetime, ch: _CHClient | None = None
) -> None:
    """Record `at` as the `storage_clear_at` of the sagas `ids` whose terminal row was
    written before `before`, as `unstamped_completed` read them: a run of the saga that
    completed since keeps its row. The row's version goes up by one, so a checkpoint a run
    of the saga writes later, which a later clock stamps, still wins and clears it."""
    if not ids:
        return
    ch = ch or _default_client()
    await ch.execute(
        "INSERT INTO loom.erasure_requests "
        "SELECT * REPLACE ({at:DateTime} AS storage_clear_at, version + 1 AS version) FROM ("
        "SELECT * FROM loom.erasure_requests FINAL WHERE id IN {ids:Array(UUID)} "
        "AND status = 'completed' AND storage_clear_at IS NULL "
        "AND last_checkpoint_at < {before:DateTime} AND " + LIVE_LEDGER + ")",
        params={
            "ids": ids,
            "at": at.replace(microsecond=0),
            "before": before.replace(microsecond=0),
        },
    )


async def leave_to_reconcile(
    sagas: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> None:
    """Write the row of each saga of `sagas`, an org and an id, that would still run
    (`WILL_RUN`) as waiting for `loom reconcile`: `failed` with REPLAY_PENDING_REASON,
    which no read that resumes or requeues returns. The row of an id is written only
    under the org handed with it. Every other column is the stored one: `trusted_row`
    trusts a row by its checkpoint time and its actor, and a later replay skips the steps
    it names. The row's version goes up by one, so the checkpoint a later replay or
    requeue writes, which a later clock stamps, wins. A session saga's row is left as it
    is: its steps delete no document and read no hold, and a delete of its session
    returns a saga that waits. A decision statement, read with sequential consistency: it
    decides whether an erasure runs, over a row written on any replica."""
    ch = ch or _default_client()
    for part in chunks(list(sagas)):
        with sequential_reads(), decision_reads():
            await ch.execute(
                "INSERT INTO loom.erasure_requests "
                "SELECT * REPLACE ('failed' AS status, {pending:String} AS failure_reason, "
                "version + 1 AS version) FROM ("
                "SELECT * FROM loom.erasure_requests FINAL "
                "WHERE (org, id) IN {pairs:Array(Tuple(String, UUID))} "
                "AND scope_type != 'session' AND " + LIVE_LEDGER + " AND " + WILL_RUN + ")",
                params={
                    "pairs": part,
                    "abandoned": ABANDONED_REASON_PREFIX,
                    "pending": REPLAY_PENDING_REASON,
                },
            )


async def live_rows(
    sagas: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> set[tuple[str, str]]:
    """The sagas of `sagas`, an org and an id, that the ledger holds a row of, whatever
    its state, inside the days a ledger read acts on (`LIVE_LEDGER`). An id is matched
    only under the org handed with it. No FINAL: any version of a row counts, and the
    columns `LIVE_LEDGER` reads are the same on every version of an id. A decision
    statement, read with sequential consistency: it decides whether a waiting row is
    written for an erasure, over a row written on any replica."""
    ch = ch or _default_client()
    found: set[tuple[str, str]] = set()
    for part in chunks(list(sagas)):
        with sequential_reads(), decision_reads():
            # Not `toString(id) AS id`: the WHERE's pairs read the column of that name.
            rows = await ch.query_all(
                "SELECT DISTINCT org, id FROM loom.erasure_requests "
                "WHERE (org, id) IN {pairs:Array(Tuple(String, UUID))} AND " + LIVE_LEDGER,
                params={"pairs": part},
            )
        found.update((str(row["org"]), str(row["id"])) for row in rows)
    return found


# not a setting: the waiting erasures of one scope that one read answers and one later
# erasure of the scope ends; a row past it keeps waiting, which refuses and never admits
WAITING_ROWS = 100


async def waiting(
    org: str,
    scope_type: str,
    scope_value: str,
    *,
    until: datetime,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The org's erasures of exactly the stored scope `scope_type` and `scope_value` whose
    row waits for `loom reconcile` (`failed` with REPLAY_PENDING_REASON), requested at or
    before `until`, oldest request first, `WAITING_ROWS` at most: the `id`, `requester`
    and `detail` of each. The scope is compared as the stored text, so a namespace list
    spelled another way, or with another `external` flag, is another scope. Every version
    of an id carries the same org and scope, so those go in PREWHERE and FINAL collapses
    that scope's rows only. A decision statement, read with sequential consistency: it
    decides which erasures a completing one ends, over rows written on any replica."""
    ch = ch or _default_client()
    with sequential_reads(), decision_reads():
        return await ch.query_all(
            "SELECT toString(id) AS id, requester, detail FROM loom.erasure_requests FINAL "
            "PREWHERE org = {org:String} AND scope_type = {scope_type:String} "
            "AND scope_value = {scope_value:String} "
            "WHERE status = 'failed' AND failure_reason = {pending:String} "
            "AND requested_at <= {until:DateTime} AND " + LIVE_LEDGER + " "
            f"ORDER BY requested_at, id LIMIT {WAITING_ROWS}",
            params={
                "org": org,
                "scope_type": scope_type,
                "scope_value": scope_value,
                # Marked UTC: the driver binds a naive time as the host's local time.
                "until": as_aware_utc(until).replace(microsecond=0),
                "pending": REPLAY_PENDING_REASON,
            },
        )


async def end_waits(
    sagas: Sequence[tuple[str, str]], completed_at: datetime, *, ch: _CHClient | None = None
) -> list[str]:
    """Write the row of each saga of `sagas`, an org and an id, that still waits for
    `loom reconcile` (`failed` with REPLAY_PENDING_REASON) as completed at `completed_at`:
    the terminal row of a run that counted nothing, as a replay writes it, with no
    residue, no census and no `storage_clear_at`. The row of an id is written only under
    the org handed with it, and a row that no longer waits is not written, so a second
    call writes nothing. Every other column is the stored one: the steps the row names,
    its actor, by which `trusted_row` trusts it, and its `detail`. `last_checkpoint_at`
    is the write's own time, which `unstamped_completed` reads as the time the terminal
    row was written. The row's version goes up by one, so a checkpoint a later run of the
    saga writes, which a later clock stamps, wins. Answers the ids of `sagas` whose row
    reads completed at `completed_at` after the write: the rows it wrote, and a row
    another erasure of the scope ended in the same second. A row that stopped waiting
    before the write and reads anything else is not answered. Decision statements, read
    with sequential consistency: they decide whether an erasure still refuses intake, over
    a row written on any replica."""
    ch = ch or _default_client()
    at = as_aware_utc(completed_at).replace(microsecond=0)
    ended: list[str] = []
    for part in chunks(list(sagas)):
        with sequential_reads(), decision_reads():
            await ch.execute(
                "INSERT INTO loom.erasure_requests "
                "SELECT * REPLACE ('completed' AS status, '' AS failure_reason, "
                "toUInt8(99) AS current_step, {at:DateTime} AS completed_at, "
                "now() AS last_checkpoint_at, toUInt32(0) AS residue_count, '' AS residue, "
                "CAST(NULL AS Nullable(DateTime)) AS verified_at, '' AS census, "
                "CAST(NULL AS Nullable(DateTime)) AS storage_clear_at, "
                "version + 1 AS version) FROM ("
                "SELECT * FROM loom.erasure_requests FINAL "
                "WHERE (org, id) IN {pairs:Array(Tuple(String, UUID))} "
                "AND status = 'failed' AND failure_reason = {pending:String} AND "
                + LIVE_LEDGER
                + ")",
                params={"pairs": part, "at": at, "pending": REPLAY_PENDING_REASON},
            )
            # Not `toString(id) AS id`: the WHERE's pairs read the column of that name.
            rows = await ch.query_all(
                "SELECT id FROM loom.erasure_requests FINAL "
                "WHERE (org, id) IN {pairs:Array(Tuple(String, UUID))} "
                "AND status = 'completed' AND completed_at = {at:DateTime} AND " + LIVE_LEDGER,
                params={"pairs": part, "at": at},
            )
        ended += [str(row["id"]) for row in rows]
    return ended


async def completed_detail_with(
    needles: Sequence[str],
    *,
    after: tuple[datetime, str] | None,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """id, org, detail and completed_at of the completed sagas whose `detail` holds one of
    `needles`, by completion time and id from the first past `after`, (completed_at, id)
    of the last one an earlier page read, or from the first of all; `limit` at most."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"needles": list(needles), "limit": limit}
    past = ""
    if after is not None:
        past = " AND (completed_at, id) > ({at:DateTime}, {last:UUID})"
        params["at"], params["last"] = after
    return await ch.query_all(
        "SELECT id, org, detail, completed_at FROM loom.erasure_requests FINAL "
        "WHERE status = 'completed' AND multiSearchAny(detail, {needles:Array(String)}) AND "
        + LIVE_LEDGER
        + past
        + " ORDER BY completed_at, id LIMIT {limit:UInt32}",
        params=params,
    )


async def rewrite_detail(
    erasure_id: str, *, was: str, detail: str, ch: _CHClient | None = None
) -> bool:
    """Set the `detail` of the completed saga `erasure_id` to `detail` while it still reads
    `was`, every other column kept; whether the row reads `detail` after, which it does not
    once a run of the saga, or another recovery pass, wrote since. The row's version goes up
    by one, so a checkpoint a later run of the saga writes, which a later clock stamps,
    still wins. Both statements read with sequential consistency: the row was written on
    any replica."""
    ch = ch or _default_client()
    with sequential_reads():
        await ch.execute(
            "INSERT INTO loom.erasure_requests "
            "SELECT * REPLACE ({detail:String} AS detail, version + 1 AS version) FROM ("
            "SELECT * FROM loom.erasure_requests FINAL WHERE id = {id:UUID} "
            "AND status = 'completed' AND detail = {was:String} AND " + LIVE_LEDGER + ")",
            params={"id": erasure_id, "was": was, "detail": detail},
        )
        rows = await ch.query_all(
            "SELECT detail FROM loom.erasure_requests FINAL WHERE id = {id:UUID} AND "
            + LIVE_LEDGER
            + " LIMIT 1",
            params={"id": erasure_id},
        )
    return bool(rows) and rows[0]["detail"] == detail


async def completed_since(point: datetime, *, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """The erasures that completed after `point`, requested within the live ledger's 89
    days (`LIVE_LEDGER`), oldest first: those a Postgres restore to `point` undid
    (`erasure.app.replay`). From the point's whole second, as `completed_at` keeps whole
    seconds: running again one that completed just before the point changes nothing its
    steps did not."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        _LEDGER_ROW
        + "WHERE status = 'completed' AND completed_at >= {point:DateTime} AND "
        + LIVE_LEDGER
        + " "
        "ORDER BY requested_at, org, id",
        params={"point": point.replace(microsecond=0)},
    )
    return [dict(r) for r in rows]


async def stopped_since(point: datetime, *, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """The erasures a Postgres restore's reconcile neither runs again nor requeues whose
    captures may have recorded refusals after `point`: those abandoned (out of attempts)
    since the point, and every one a replay left pending (REPLAY_PENDING_REASON), whose
    row is written before the steps it runs. Oldest first."""
    ch = ch or _default_client()
    stopped = (
        "status = 'failed' AND (failure_reason = {pending:String} OR "
        "(startsWith(failure_reason, {abandoned:String}) "
        "AND last_checkpoint_at >= {point:DateTime}))"
    )
    rows = await ch.query_all(
        f"{_LEDGER_ROW}WHERE {stopped} AND {LIVE_LEDGER} ORDER BY requested_at, org, id",
        params={
            "point": point.replace(microsecond=0),
            "abandoned": ABANDONED_REASON_PREFIX,
            "pending": REPLAY_PENDING_REASON,
        },
    )
    return [dict(r) for r in rows]


async def abandoned_since(point: datetime, *, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """The erasures abandoned (out of attempts) since `point`, by `stopped_since`'s rule
    for an abandoned row, from the point's whole second, oldest request first: those a
    Postgres restore's reconcile lists for the operator to run again."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        _LEDGER_ROW + "WHERE status = 'failed' AND startsWith(failure_reason, {abandoned:String}) "
        "AND last_checkpoint_at >= {point:DateTime} AND " + LIVE_LEDGER + " "
        "ORDER BY requested_at, org, id",
        params={"point": point.replace(microsecond=0), "abandoned": ABANDONED_REASON_PREFIX},
    )
    return [dict(r) for r in rows]


async def trusted_row(
    org: str,
    erasure_id: str,
    *,
    before: datetime,
    actor: str,
    ch: _CHClient | None = None,
) -> dict[str, Any] | None:
    """The latest row of saga `erasure_id` a restore to `before` can be trusted with: one
    checkpointed before it, or one `actor` (the reconcile) wrote. A `BACKUP` copies its
    tables one after another from its start, so a step checkpointed after it may be in
    the restored ledger without its deletes in a table copied earlier. Its status
    ("completed", "abandoned" for the recovery worker's terminal row, else the stored
    one), `completed_at`, and `done`: the steps it names less those whose tables its last
    census found rows in (`census.steps_to_reopen`). None for no such row, which a
    merge that kept only a later version also leaves: every step then runs again, but
    for a session saga whose census is before the point, which a copy that holds a row
    of the session does not carry (`restore_carry._ledger_unproven`)."""
    from server.erasure.store.census import steps_to_reopen

    ch = ch or _default_client()
    row = await ch.query_one(
        "SELECT argMax(toString(status), version) AS status, "
        "argMax(completed_at, version) AS completed_at, "
        "argMax(failure_reason, version) AS failure_reason, "
        "argMax(steps_completed, version) AS steps_completed, "
        # Not aliased `scope_type`: LIVE_LEDGER's WHERE reads the column of that name.
        "argMax(residue, version) AS residue, any(scope_type) AS saga_scope, "
        "max(mirror_marked) AS mirror_marked, "
        "argMax(reference, version) AS reference, argMax(detail, version) AS detail "
        "FROM loom.erasure_requests WHERE id = {id:UUID} AND org = {org:String} "
        "AND (last_checkpoint_at < {before:DateTime} OR actor = {actor:String}) AND "
        + LIVE_LEDGER
        + " "
        "HAVING count() > 0",
        params={
            "id": erasure_id,
            "org": org,
            "before": before.replace(microsecond=0),
            "actor": actor,
        },
    )
    if not row:
        return None
    status = str(row["status"])
    if status == "failed" and str(row["failure_reason"]).startswith(ABANDONED_REASON_PREFIX):
        status = "abandoned"
    scope = census_scope_type(str(row["saga_scope"]))
    done = set(row["steps_completed"]) - steps_to_reopen(row["residue"], scope)
    return {
        "status": status,
        "completed_at": row["completed_at"],
        "done": done,
        "mirror_marked": bool(row.get("mirror_marked")),
        "reference": str(row.get("reference") or ""),
        "detail": str(row.get("detail") or ""),
    }


async def still_open(*, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """The erasures not completed and not abandoned: running, or awaiting the recovery
    worker, which resumes them."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        _LEDGER_ROW
        + "WHERE "
        + LIVE_LEDGER
        + " AND "
        + WILL_RUN
        + " ORDER BY requested_at, org, id",
        params={"abandoned": ABANDONED_REASON_PREFIX, "pending": REPLAY_PENDING_REASON},
    )
    return [dict(r) for r in rows]

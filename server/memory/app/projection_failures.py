"""Durable logging for best-effort memory projection failures.

Under the Postgres authority a failure is a job of kind `projection_repair` in `loom.jobs`
(`server/memory/store/pg_projection_repairs.py`, `server/core/jobs.py`), its id the failure
id, and nothing here reads or writes the ClickHouse table: the first boot copied its active
and abandoned failures and then deleted its rows but those of an unfinished erasure
(`server/memory/app/projection_repair_boot.py`). A batch is recorded in one statement. An
intent falls due 20 s later (`2 * intent_marks.FLUSH_S`), and a follow or owed-facts intent
`OWED_GRACE_S` (600 s) later, so its writer's flush withdraws it before a claim takes it
(`intent_marks`). A repair runs one claimed job at a time while the job is held, and ends it
by its outcome: done once repaired, failed once given up on, else due again a pass later.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from server.core import (
    governance_journal,
    jobs,
    label_scope,
    org_registry,
    pg,
    pg_lease,
    request_work,
)
from server.core.ch import decision_reads, get_client, sequential_reads
from server.core.ch_writes import async_insert_settings
from server.core.datetimes import (
    as_aware_utc,
    naive_utc_now,
    naive_utc_now_seconds,
    parse_iso_dt,
    to_naive_utc,
)
from server.core.errors import caller_text
from server.core.hashing import hash_text
from server.core.key_range import after_key_params, after_key_sql
from server.core.naming import target_of
from server.identity.domain.read_scope import (
    READ_SCOPE_KEY,
    WHOLE_NAMESPACE,
    RefusedReadScope,
    read_filters_bound,
    replayed_read_scope,
)
from server.llm import customer
from server.llm.identity import IdentityUnread, reads_writer
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry, _BulkSetResult
from server.memory.app import intent_marks
from server.memory.app.projection_errors import (
    EDGES_LINKED_PAIRS,
    LANDED_ENTRIES,
    LANDED_RESULTS,
    TRIPLES_ARRIVED_AT,
    TRIPLES_INSERTED_AT,
    TRIPLES_REPAIR,
    TRIPLES_REPAIRS,
    TRIPLES_RESTORE_ID,
    ProjectionScope,
    TriplesRepairFailed,
    repair_failure_payload,
    restated_repair_payload,
)
from server.memory.domain import probation
from server.memory.domain.graph_quality import IntervalRepair
from server.memory.domain.labels import LabelIds, stands_for
from server.memory.domain.link_rows import TIE_TO_TOMBSTONE
from server.memory.domain.trust import subject_of
from server.memory.store import apart_turns
from server.memory.store import pg_projection_repairs as pg_repairs
from server.memory.store.rows import IdentityKey, MemoryRow, as_uuid
from server.observability import degradations
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.context import OrgScopeFilter

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProjectionFailureRow:
    failure_id: str
    org: str
    namespace: str
    agent: str
    projection: str
    source_operation: str
    source_resource_id: str
    memory_keys: list[str]
    error_type: str
    error_message: str
    payload: dict[str, Any] = field(default_factory=dict)
    status: str = "active"
    created_at: datetime | None = None
    resolved_at: datetime | None = None
    # Under the Postgres authority, the claimed job a run holds: its writes name its token.
    job: jobs.Job | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class ProjectionFailureRetryResult:
    failure_id: str
    projection: str
    retried: bool
    resolved: bool
    reason: str = ""
    # Given up on: no retry can do the work (`reason` says why).
    abandoned: bool = False
    error: str = ""


# The projections whose failures name supersession work rather than a derived table:
# the triple follow of retired rows, and the mirror of a retirement the re-read after
# the write could not confirm.
FOLLOW_ROWS = "triples_follow_rows"
# A follow owed before its retirement commits (the conflict resolver's): replayed as
# FOLLOW_ROWS. Its own name, since an older build replays FOLLOW_ROWS without checking
# that the loser is still retired, and leaves a name it does not know active.
FOLLOW_OWED = "triples_follow_owed"
# Triples a follow closed but could not re-check for a live row holding them.
TRIPLES_REOPEN = "triples_reopen"
# The facts of rows a revision or an Undo changed, not yet reconciled with them.
TRIPLES_RECONCILE = "triples_reconcile"
# The edges a revision or a late projection (memory.set, memory.bulk_set, the by-id
# updates) wrote for a value the row no longer holds, whose cleanup failed: payload
# memory_id, the entities the edges paired and, for a row that is not 'high',
# content_sha256 and (when it was read) ended_at. A 'high' row's names no value: the
# repair closes each of the row's values it no longer holds.
EDGES_CLOSE = "entity_edges_close"
# Rows a write made 'high' (or whose declared entities it narrowed) whose links to
# undeclared pairs are not dropped yet: payload versions (memory_id -> the version of
# that write, which dates the edges' end); the drop reads the row's current entities.
EDGES_DROP_UNDECLARED = "entity_edges_drop_undeclared"
# A drop whose restore of the links a write landing since it read them holds failed:
# payload links (memory_id, content_sha256, entity_a, entity_b, whether the DELETE took
# it), close_ids, and kept and named (memory_id -> the entities of the DELETE's two lists
# for the row), the arguments of the restore. Its own name: a replay of the drop skips a
# row no longer 'high', and that is the row whose links went.
EDGES_RESTORE = "entity_edges_restore"
# The facts of a row the sensitivity sweep relabels 'high', owed right before its commit
# (`facts_owed_payload`). Closed once ClickHouse, which the graph is judged from, holds
# the relabel; nothing is owed when it settled without it.
SENSITIVITY_FACTS = "sensitivity_facts_owed"
# A search mirror that failed after its memory rows landed: the expiry sweep's,
# memory.touch's, or one of `apply.mirror` (the clean-up's expiry, a run's retention,
# memory.apply's label and demote). Payload items, each [identity key, the memory row's
# version, the `on_expire` action] (`replay_mirror`). A touch's or an `apply.mirror`
# item is a demote, whose replay copies the live head's expiry, confidence and tags.
EXPIRY_MIRROR = "memory_expiry_mirror"
# The evidence links of rows a capture stored apart for their label, under the derived
# shadow they are stored in: payload evidence_ids, memory_ids, the rows to link (aligned
# with memory_keys), and versions, each row's id to the version the capture stored and,
# when it read them back, that version's label_set_id and reach_removed, which decide
# whether a later version still stands for it (`_retry_apart_links`). Its own name: an
# older build replays `memory_belief_sources` by linking every live row of the failure's
# keys, another user's row of the same key included.
BELIEF_SOURCES_APART = "memory_belief_sources_apart"
# A write's second retirement of its rows' links in the derived shadow to turns stored
# there, run once its write was sent under labels admitting more readers, that failed or ran
# before rows not confirmed in (`labels.retire_landed_rows`), one per identity of its rows:
# payload memory_ids, aligned with memory_keys, and through, the writer's clock when it
# recorded the failure. The retry waits until `LINKS_RETIRE_MARGIN_S` past it, then retires
# the links each row holds that were written by then (`apart_turns.retire_links_of`).
LINKS_RETIRE = "memory_belief_sources_retire"
# How far past a links retirement's `through` its repair reaches, and how long after it the
# repair waits: a link's time is stamped by the capture's replica, whose clock may run ahead
# of the writer's, and a row sent and not confirmed in may land a little after its writer
# recorded the failure. A capture's link written within it, of a version that stands, is
# retired too, and that row loses the evidence.
LINKS_RETIRE_MARGIN_S = 60  # not a setting: protocol timing between writer and repair
# The raw-turn chunks of a capture that stores its turns apart for their label, under the
# derived shadow and the user its evidence rows are stored under: payload the label columns
# the chunks carry (`label_scope.DEPENDENT_COLUMNS`) and the call's evidence ids, the only
# turns of the session the retry chunks. Its own name: an older build replays
# `memory_chunks` with no label, which in the shadow no read serves.
CHUNKS_APART = "memory_chunks_apart"
# The failures replayed by writing a capture's raw-turn chunks again.
_CHUNKS = ("memory_chunks", CHUNKS_APART)
# Intents written (a waited async insert) right before the commit their writer then
# settles itself: the repair leaves one this long, so the two never settle it side by side.
_GRACED = (FOLLOW_OWED, SENSITIVITY_FACTS)
OWED_GRACE_S = 600  # not a setting: protocol timing between writer and repair


def facts_owed_payload(key: Sequence[str], memory_id: str, version: int) -> dict[str, Any]:
    """A SENSITIVITY_FACTS payload: the identity key, the row and the relabel's version."""
    return {"key": list(key), "memory_id": memory_id, "version": version}


# The `error_type` of a failure recorded with Loom-written text, not an exception.
TEXT_REASON = "-"
# Why a retry gives up a failure whose session its source name does not tell apart.
UNREAD_SESSION = "unread_session"
# Why a retry gives up a belief-source failure that names no row it can link
# (`_retry_belief_sources`).
NO_ROWS_NAMED = "no_rows_named"
# Why a retry gives up a failed chunk write of turns stored apart whose label an erasure
# replaced since, or whose label set its shadow holds no more: no reader holds the chunks
# (`labels.set_erased_since`).
LABEL_ERASED = "label_erased"


def projection_failure_row(
    *,
    org: str,
    namespace: str,
    agent: str = "",
    projection: str,
    source_operation: str = "",
    source_resource_id: str = "",
    memory_keys: list[str] | None = None,
    error: BaseException | str,
    payload: dict[str, Any] | None = None,
    user_id: str = "",
) -> dict[str, Any]:
    """One active projection failure row, a fresh failure_id. `user_id`: the writer's,
    kept in the payload so a user erasure finds the row."""
    payload = dict(payload or {})
    if user_id and not payload.get("user_id"):
        payload["user_id"] = user_id
    # "-" for a reason Loom wrote as text: no exception class has that name.
    error_type = type(error).__name__ if isinstance(error, BaseException) else TEXT_REASON
    return {
        "failure_id": str(uuid.uuid4()),
        "org": org,
        "namespace": namespace,
        "agent": agent,
        "projection": projection,
        "source_operation": source_operation,
        "source_resource_id": source_resource_id,
        "memory_keys": list(memory_keys or []),
        "error_type": error_type,
        "error_message": str(error)[:4000],
        "payload": json.dumps(payload, sort_keys=True, default=str),
        "status": "active",
        "created_at": naive_utc_now(),
        "resolved_at": None,
    }


# Under the Postgres authority: a run's lease, renewed while it lasts, as an instance
# transfer's is.
_LEASE_S = 120  # not a setting: renewed while a run lasts
# What abandoning a failure appends to its stored message, before the reason.
ABANDONED_SEP = "; abandoned: "


def named_users(raw: object) -> set[str]:
    """The users a recorded payload names, as a user's ClickHouse erasure finds the row
    (`PAYLOAD_UID`): its writer ('-' for none) and the user of each row a retirement
    names."""
    payload = _decode_payload(raw)
    retired = payload.get("retired")
    entries = retired if isinstance(retired, list) else []
    return {str(payload.get("user_id") or "-")} | {
        str(e.get("user_id") or "-") for e in entries if isinstance(e, Mapping)
    }


def _by_user(payload: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The recorded payload under each user it names, the job's `users`, so that a user's
    erasure takes out what names them as the ClickHouse one deletes the row: a retirement's
    entries, each with its pair as the writers record them (`auto_resolution`,
    `conflict_resolver`), under the user of the row it retired, and any other payload whole
    under its writer."""
    writer = str(payload.get("user_id") or "-")
    pairs, retired = payload.get("pairs"), payload.get("retired")
    if not (
        isinstance(pairs, list)
        and isinstance(retired, list)
        and 0 < len(retired) == len(pairs)
        and all(isinstance(e, Mapping) for e in retired)
    ):
        return {writer: dict(payload)}
    shared = {k: v for k, v in payload.items() if k not in ("user_id", "pairs", "retired")}
    # The writer's name only in its own part, which its erasure takes out.
    parts: dict[str, dict[str, Any]] = {} if writer == "-" else {writer: {"user_id": writer}}
    for pair, entry in zip(pairs, retired, strict=True):
        part = parts.setdefault(str(entry.get("user_id") or writer), {})
        if "retired" not in part:
            part.update(shared, pairs=[], retired=[])
        part["pairs"].append(pair)
        part["retired"].append(entry)
    return parts


def _joined(users: Mapping[str, Any]) -> dict[str, Any]:
    """The recorded payload from the parts `_by_user` made, those an erasure left: a
    retirement's entries and pairs of each part in turn."""
    joined: dict[str, Any] = {}
    for part in users.values():
        for key, value in (part or {}).items():
            if key in ("pairs", "retired") and key in joined:
                joined[key] = [*joined[key], *value]
            else:
                joined.setdefault(key, value)
    return joined


def _new_job(row: Mapping[str, Any], *, intent: bool) -> jobs.NewJob:
    """A `projection_failure_row` as its job: the recorded payload under each user it names
    (`_by_user`), due now, a links retirement once its margin passed
    (`LINKS_RETIRE_MARGIN_S`), or for an intent its writer settles once its writer's flush
    has had its turn (`OWED_GRACE_S` for those the repair leaves that long)."""
    payload = _decode_payload(row["payload"])
    writer = str(payload.get("user_id") or "-")
    projection = str(row["projection"])
    delay = 0.0
    if projection in _GRACED:
        delay = OWED_GRACE_S
    elif projection == LINKS_RETIRE:
        delay = LINKS_RETIRE_MARGIN_S
    elif intent:
        delay = 2 * intent_marks.FLUSH_S
    return jobs.NewJob(
        org=str(row["org"]),
        id=uuid.UUID(str(row["failure_id"])),
        kind=pg_repairs.KIND,
        payload={
            "users": _by_user(payload),
            "memory_keys": [str(k) for k in row["memory_keys"]],
            "source_resource_id": str(row["source_resource_id"]),
            "error_message": str(row["error_message"]),
        },
        namespace=str(row["namespace"]),
        agent=str(row["agent"]),
        user_id=writer,
        session_id=str(payload.get("session_id") or "-"),
        summary={
            "projection": projection,
            "error_type": str(row["error_type"]),
            "source_operation": str(row["source_operation"]),
        },
        delay_s=delay,
    )


async def insert_projection_failures(
    rows: list[dict[str, Any]], *, ch: Any | None = None, intent: bool = False
) -> None:
    """Append `projection_failure_row`s in one waited async insert, or under the Postgres
    authority one statement; `intent` for rows their writer settles itself once its work
    lands. Callers wrap this helper in their own fail-open guard."""
    if not rows:
        return
    if pg.enabled():
        await jobs.enqueue_many([_new_job(row, intent=intent) for row in rows])
        return
    await (ch or get_client()).insert(
        "loom.memory_projection_failures",
        rows,
        # Waited for: the row is the only record of the lost projection, and a
        # fire-and-forget buffer dies with the replica that holds it.
        settings=async_insert_settings(),
    )


async def record_projection_failure(
    *,
    org: str,
    namespace: str,
    agent: str = "",
    projection: str,
    source_operation: str = "",
    source_resource_id: str = "",
    memory_keys: list[str] | None = None,
    error: BaseException | str,
    payload: dict[str, Any] | None = None,
    ch: Any | None = None,
    user_id: str = "",
    intent: bool = False,
) -> str:
    """Append one projection failure row (`projection_failure_row`); returns its
    failure_id. `intent`: a row its writer settles once its work lands
    (`intent_marks.resolve_soon`). Callers wrap this helper in their own fail-open
    guard."""
    row = projection_failure_row(
        org=org,
        namespace=namespace,
        agent=agent,
        projection=projection,
        source_operation=source_operation,
        source_resource_id=source_resource_id,
        memory_keys=memory_keys,
        error=error,
        payload=payload,
        user_id=user_id,
    )
    await insert_projection_failures([row], ch=ch, intent=intent)
    return str(row["failure_id"])


def _decode_payload(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if raw is None:
        return {}
    try:
        obj = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _row_from_ch(row: dict[str, Any]) -> ProjectionFailureRow:
    return ProjectionFailureRow(
        failure_id=str(row.get("failure_id") or ""),
        org=str(row.get("org") or ""),
        namespace=str(row.get("namespace") or ""),
        agent=str(row.get("agent") or ""),
        projection=str(row.get("projection") or ""),
        source_operation=str(row.get("source_operation") or ""),
        source_resource_id=str(row.get("source_resource_id") or ""),
        memory_keys=[str(k) for k in list(row.get("memory_keys") or []) if str(k)],
        error_type=str(row.get("error_type") or ""),
        error_message=str(row.get("error_message") or ""),
        payload=_decode_payload(row.get("payload")),
        status=str(row.get("status") or "active"),
        created_at=(c if isinstance(c := row.get("created_at"), datetime) else None),
        resolved_at=(r if isinstance(r := row.get("resolved_at"), datetime) else None),
    )


# A job's state as the failure's status.
_STATUS = {"ready": "active", "running": "active", "done": "resolved", "failed": "abandoned"}


def _active(
    failure_id: uuid.UUID,
    org: str,
    namespace: str,
    agent: str,
    payload: Mapping[str, Any],
    summary: Mapping[str, Any],
) -> ProjectionFailureRow:
    """The active failure a `projection_repair` job's payload and summary hold."""
    return ProjectionFailureRow(
        failure_id=str(failure_id),
        org=org,
        namespace=namespace,
        agent=agent,
        projection=str(summary.get("projection") or ""),
        source_operation=str(summary.get("source_operation") or ""),
        source_resource_id=str(payload.get("source_resource_id") or ""),
        memory_keys=[str(k) for k in payload.get("memory_keys") or []],
        error_type=str(summary.get("error_type") or ""),
        error_message=str(payload.get("error_message") or ""),
        payload=_joined(payload.get("users", {})),
    )


def _failure_of(row: Mapping[str, Any]) -> ProjectionFailureRow:
    """A listed `projection_repair` job as the failure it holds: an abandoned one's reason
    appended to its message, as the ClickHouse row's is."""
    base = _active(
        row["id"],
        org=str(row["org"]),
        namespace=str(row["namespace"]),
        agent=str(row["agent"]),
        payload=row["payload"],
        summary=row["summary"],
    )
    state = str(row["state"])
    message = base.error_message
    if state == "failed":
        message += ABANDONED_SEP + str(row["last_error"] or "")
    finished = row["finished_at"]
    return replace(
        base,
        status=_STATUS[state],
        created_at=to_naive_utc(row["created_at"]),
        resolved_at=to_naive_utc(finished) if state == "done" and finished else None,
        error_message=message,
    )


def _claimed(job: jobs.Job) -> ProjectionFailureRow:
    """A claimed job as the active failure its run retries, the job on it, created when
    the job was enqueued."""
    base = _active(
        job.id,
        org=job.org,
        namespace=job.namespace,
        agent=job.agent,
        payload=job.payload,
        summary=job.summary,
    )
    return replace(base, created_at=to_naive_utc(job.created_at), job=job)


def _failure_id(text: str) -> uuid.UUID | None:
    """The job id of a failure id as the list spells it; None for any other text, which
    names no failure."""
    try:
        parsed = uuid.UUID(text)
    except (ValueError, TypeError, AttributeError):
        return None
    return parsed if str(parsed) == text else None


async def list_projection_failures(
    *,
    org: str,
    namespace: str | None = None,
    projection: str = "",
    status: str = "active",
    limit: int = 100,
    scope: OrgScopeFilter | None = None,
    ch: Any | None = None,
) -> list[ProjectionFailureRow]:
    """List durable projection failures newest-first, within the caller's namespaces
    (`resolve_org_scope`) when `scope` is given."""

    if pg.enabled():
        rows = await pg_repairs.page(
            org,
            namespace=namespace,
            projection=projection,
            status=status,
            limit=limit,
            scope=scope,
        )
        return [_failure_of(r) for r in rows]
    ch = ch or get_client()
    scope_where = scope.where if scope is not None else ""
    where = ["org = {org:String}"]
    params: dict[str, Any] = {
        **(scope.params if scope is not None else {}),
        "org": org,
        "lim": int(limit),
    }
    if namespace:
        where.append("namespace = {ns:String}")
        params["ns"] = namespace
    if projection:
        where.append("projection = {projection:String}")
        params["projection"] = projection
    if status:
        where.append("status = {status:String}")
        params["status"] = status
    rows = await ch.query_all(
        f"""
        SELECT
            toString(failure_id) AS failure_id,
            org,
            namespace,
            agent,
            projection,
            source_operation,
            source_resource_id,
            memory_keys,
            error_type,
            error_message,
            payload,
            status,
            created_at,
            resolved_at
        FROM loom.memory_projection_failures
        WHERE {" AND ".join(where)}{scope_where}
        ORDER BY created_at DESC, failure_id DESC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return [_row_from_ch(dict(row)) for row in rows]


async def held_link_turns(org: str, shadow: str) -> dict[str, frozenset[str] | None]:
    """The turns the evidence links held for retry name in the derived shadow `shadow` and
    its target, each with the memories the retry links it to, whose retry writes once no
    erasure runs in the org (`_retry`): for the active failures of the links of rows a
    capture stored apart (`BELIEF_SOURCES_APART`, recorded under the shadow), which the
    retry links alone, a row deleted since given up, the ids of the rows whose recorded
    links name the turn, and of every row a failure records no links for, which the retry
    links to every turn the failure names (`_link_stored`); None for a turn an active
    failure of the capture's own and adopted rows names (`memory_belief_sources`, under
    the target), whose retry links whatever live row each of its keys then holds. Every
    one, in one read: under the Postgres authority of their jobs (`pg_repairs.held_turns`),
    else of the ClickHouse table (`apart_turns.held_turns`), where a failure resolved since
    may still read as active, which keeps its turns."""
    held = [(shadow, BELIEF_SOURCES_APART), (target_of(shadow), "memory_belief_sources")]
    if pg.enabled():
        rows = await pg_repairs.held_turns(org, held)
    else:
        rows = await apart_turns.held_turns(org, held)
    out: dict[str, frozenset[str] | None] = {}
    for r in rows:
        eid, ids = str(r["eid"]), out.get(str(r["eid"]), frozenset())
        if ids is not None:
            apart = r["projection"] == BELIEF_SOURCES_APART
            out[eid] = ids | _linking(eid, r["ids"], r["links"]) if apart else None
    return out


def _linking(eid: str, ids: Any, links: Any) -> set[str]:
    """Of the memory `ids` a `BELIEF_SOURCES_APART` failure names, as UUIDs, those its
    retry links to the turn `eid`: a row whose recorded `links` (a mapping, or its raw JSON
    as ClickHouse reads it) name the turn, and a row they name nothing for, which the retry
    links to every turn of the failure (`_stored_links`)."""
    if isinstance(links, str):
        try:
            links = json.loads(links) if links else None
        except ValueError:
            links = None
    recorded = _stored_links({"links": links})
    named: set[str] = set()
    for i in ids or ():
        u, entry = as_uuid(str(i)), recorded.get(str(i))
        if u is not None and (entry is None or any(ref[0] == eid for ref in entry[1])):
            named.add(str(u))
    return named


async def mark_projection_failures_resolved(
    *,
    org: str | Sequence[str],
    failure_ids: list[str],
    scope: OrgScopeFilter | None = None,
    ch: Any | None = None,
) -> int:
    """Mark failures resolved with one ALTER UPDATE, narrow by UUID, in `org` (one, or
    several for a batch of them). Within `scope`, as `list_projection_failures` takes it,
    the active failures inside it are read first and the mutation names their ids: a
    mutation's parameters travel in the request line and its text is kept in
    `system.mutations`, so the scope's names stay out of both. With no such failure no
    mutation is sent. The answer counts the ids asked either way.
    Callers batch the ids (`MARK_CHUNK`): every point write that retires rows leaves an
    intent here, so a mutation per id would be one per write. Resolved rows leave by the
    table's TTL. Under the Postgres authority one statement an org; a run under way
    writes nothing more."""

    ids = [fid for fid in failure_ids if fid]
    if not ids:
        return 0
    orgs = [org] if isinstance(org, str) else sorted(set(org))
    if pg.enabled():
        parsed = [i for fid in ids if (i := _failure_id(fid)) is not None]
        for one in orgs if parsed else []:
            await pg_repairs.resolve(one, parsed, scope=scope)
        return len(ids)
    ch = ch or get_client()
    marked = ids if scope is None else await _active_in_scope(orgs, ids, scope, ch=ch)
    if marked:
        await ch.execute(
            """
            ALTER TABLE loom.memory_projection_failures
            UPDATE status = 'resolved', resolved_at = {at:DateTime}
            WHERE org IN {orgs:Array(String)}
              AND toString(failure_id) IN {failure_ids:Array(String)}
              AND status = 'active'
            """,
            # bound: a replicated table refuses now() in a mutation
            params={"orgs": orgs, "failure_ids": marked, "at": naive_utc_now_seconds()},
        )
    return len(ids)


async def _active_in_scope(
    orgs: list[str], ids: list[str], scope: OrgScopeFilter, *, ch: Any
) -> list[str]:
    """Those of the failures `ids` of `orgs` that are active and inside `scope`, read
    sequentially: one another replica recorded a moment ago counts."""
    with sequential_reads():
        rows = await ch.query_all(
            f"""
            SELECT toString(failure_id) AS failure_id
            FROM loom.memory_projection_failures
            WHERE org IN {{orgs:Array(String)}}
              AND toString(failure_id) IN {{failure_ids:Array(String)}}
              AND status = 'active'{scope.where}
            """,
            params={**scope.params, "orgs": orgs, "failure_ids": ids},
        )
    return [str(row["failure_id"]) for row in rows]


async def mark_projection_failures_abandoned(
    *, org: str, failure_ids: list[str], reason: str, ch: Any | None = None
) -> None:
    """Take failures no retry can repair out of the active queue as `abandoned`,
    their `reason` added to what the write recorded, for an operator to look at."""
    ch = ch or get_client()
    await ch.execute(
        """
        ALTER TABLE loom.memory_projection_failures
        UPDATE status = 'abandoned',
               error_message = concat(error_message, {sep:String}, {reason:String})
        WHERE org = {org:String}
          AND toString(failure_id) IN {failure_ids:Array(String)}
          AND status = 'active'
        """,
        params={"org": org, "failure_ids": failure_ids, "sep": ABANDONED_SEP, "reason": reason},
    )


# A failure and the result of its retry.
Retried = tuple[ProjectionFailureRow, ProjectionFailureRetryResult]
# Failure ids per mark: the ids travel as one HTTP parameter, which ClickHouse caps at
# 128 KiB (about 3,400 UUIDs).
MARK_CHUNK = 1000


async def retry_failures(
    failures: list[ProjectionFailureRow], *, ch: Any | None = None
) -> list[ProjectionFailureRetryResult]:
    """Retry each failure, then mark what it repaired or gave up on (`mark_retried`). A
    retry cut short leaves the rest active, and every kind is safe to replay. Under the
    Postgres authority the ready ones are made due, and each is claimed by id right before
    its retry, which ends its job, so the repair worker never runs it at the same time; one
    a run holds is left `pending`."""
    ch = ch or get_client()
    if pg.enabled():
        by_org: dict[str, list[uuid.UUID]] = {}
        for failure in failures:
            by_org.setdefault(failure.org, []).append(uuid.UUID(failure.failure_id))
        for org, ids in sorted(by_org.items()):
            await pg_repairs.due_now(org, ids, graced=_GRACED, grace_s=OWED_GRACE_S)
        return [await _retry_listed(failure, ch=ch) for failure in failures]
    done: list[Retried] = []
    try:
        for failure in failures:
            done.append((failure, await _retry_as_writer(failure, ch=ch)))
    finally:
        await mark_retried(done, ch=ch)
    return [r for _, r in done]


async def _retry_as_writer(
    failure: ProjectionFailureRow, *, ch: Any
) -> ProjectionFailureRetryResult:
    """One failure's retry (`_retry`), its model calls billed to its org and writer."""
    try:
        with customer.for_org(
            failure.org,
            namespace=failure.namespace,
            subject=(
                "" if failure.projection == "entity_vectors" else await _writer(failure, ch=ch)
            ),
            user_id=str(failure.payload.get("user_id") or ""),
        ):
            return await _retry(failure, ch=ch)
    except customer.GROUP_HOLDS:
        return _held(failure)


# The org the last claim of this process served: the next claim starts past it, so the
# orgs holding due failures are served in turn.
_served_last: str | None = None


async def repair_due(
    limit: int, *, refused: Sequence[str], ch: Any | None = None
) -> list[ProjectionFailureRetryResult]:
    """Under the Postgres authority, a pass of the projection repair: up to `limit` due
    failures, one claimed a statement from the org served last and retried at once (the
    `refused` orgs left out)."""
    global _served_last
    ch = ch or get_client()
    results: list[ProjectionFailureRetryResult] = []
    for _ in range(limit):
        org, taken = await jobs.claim(
            pg_repairs.KIND, limit=1, lease_s=_LEASE_S, after=_served_last, refused=refused
        )
        if org is None:
            break
        _served_last = org
        for job in taken:
            results.append(await _run_job(job, ch=ch))
    return results


async def _run_job(job: jobs.Job, *, ch: Any) -> ProjectionFailureRetryResult:
    """A claimed failure retried while its job is held, its ClickHouse writes stopping
    before the lease an erasure waits out ends, then ended by its outcome. A job an
    erasure, a resolve or another claim took meanwhile is left to it: a retry cut short
    reports `pending`."""
    failure = _claimed(job)
    retry = _pending(failure)
    try:
        async with jobs.renewed(job, _LEASE_S) as held:
            # Read at each send: each renewal moves the lease's end. A fenced job's
            # renewal fails, so its end stays at or before the lease the erasure waits out.
            with pg_lease.leased(lambda: held.job.deadline):
                retry = await _retry_as_writer(failure, ch=ch)
            held.stop()
            await _end(held.job, retry)
    except jobs.JobLost as e:
        log.info("projection failure %s left to whoever took it: %s", failure.failure_id, e)
    return retry


async def _end(job: jobs.Job, retry: ProjectionFailureRetryResult) -> None:
    """Done once repaired, failed with the reason once given up on, else due again a
    pass later with what stopped it."""
    if retry.resolved:
        await jobs.complete(job)
    elif retry.abandoned:
        await jobs.fail(job, retry.reason)
    else:
        why = (retry.error or retry.reason)[:2000]
        await jobs.fail(job, why, retry_after_s=settings.projection_repair_interval_seconds)


async def withdraw_intents(by_org: Mapping[str, Collection[str]]) -> None:
    """Under the Postgres authority, the intents their writers settled: deleted while no
    repair started them, otherwise cancelled, one statement an org (`jobs.withdraw`)."""
    for org, ids in sorted(by_org.items()):
        parsed = [i for fid in sorted(ids) if (i := _failure_id(fid)) is not None]
        if parsed:
            await jobs.withdraw(org, pg_repairs.KIND, parsed)


# A resolved failure's job is kept as long as the table's TTL keeps a resolved row.
_KEEP_RESOLVED_S = 30 * 86400  # not a setting: follows the table's TTL (schemas/schema.sql)
_SWEEP_PER_PASS = 1000  # not a setting: the rest are deleted on the next passes


async def sweep_repairs() -> int:
    """Under the Postgres authority, the jobs no reader needs: resolved ones 30 days after
    they were resolved, and withdrawn or cancelled ones once no run can still send under
    them. Abandoned ones stay until an erasure of their scope deletes them, as the
    ClickHouse rows do. Returns how many."""
    resolved, _ = await jobs.sweep(
        pg_repairs.KIND, _KEEP_RESOLVED_S, limit=_SWEEP_PER_PASS, states=("done",)
    )
    cancelled, _ = await jobs.sweep(
        pg_repairs.KIND, 0, limit=_SWEEP_PER_PASS, states=("cancelled",)
    )
    return resolved + cancelled


async def _writer(failure: ProjectionFailureRow, *, ch: Any | None = None) -> str:
    """The principal whose memories a model-bearing projection replays."""
    if (
        failure.projection not in {*_CHUNKS, "entity_vectors"}
        or not failure.memory_keys
        or not reads_writer()
    ):
        return ""
    import server.memory.store as memory_repo

    wanted = {c: str(failure.payload.get(c) or "-") for c in ("user_id", "session_id")}
    if failure.projection in _CHUNKS:
        session = _failure_session(failure)
        if session is None:
            return ""  # no head read: the retry gives the failure up before any call
        wanted["session_id"] = session
        wanted.pop("user_id")
    keys = [(failure.namespace, str(k)) for k in failure.memory_keys]
    found = await memory_repo.actors_by_key(failure.org, keys, scope=WHOLE_NAMESPACE, ch=ch)
    subjects = set()
    for key in keys:
        for head in found.get(key, []):
            if head["agent"] != failure.agent:
                continue
            if any(head[c] != value for c, value in wanted.items()):
                continue
            if subject := subject_of(head["actor"]):
                subjects.add(subject)
    if len(subjects) > 1:
        raise IdentityUnread("the projection's memories name more than one principal")
    return next(iter(subjects), "")


def _held(failure: ProjectionFailureRow) -> ProjectionFailureRetryResult:
    return ProjectionFailureRetryResult(
        failure_id=failure.failure_id,
        projection=failure.projection,
        retried=False,
        resolved=False,
        reason="model_calls_held",
    )


async def mark_retried(done: list[Retried], *, ch: Any | None = None) -> None:
    """Mark the repaired failures of `done` per org and the abandoned ones per org and
    reason, `MARK_CHUNK` ids to a mutation."""
    ch = ch or get_client()
    by_org_reason: dict[tuple[str, str], list[str]] = {}
    for failure, r in done:
        if r.resolved or r.abandoned:
            by_org_reason.setdefault((failure.org, r.reason), []).append(r.failure_id)
    for (org, reason), ids in by_org_reason.items():
        if not reason:
            await mark_resolved(org, ids, ch=ch)
            continue
        for start in range(0, len(ids), MARK_CHUNK):
            chunk = ids[start : start + MARK_CHUNK]
            await mark_projection_failures_abandoned(
                org=org, failure_ids=chunk, reason=reason, ch=ch
            )


async def mark_resolved(org: str | Sequence[str], ids: list[str], *, ch: Any | None = None) -> None:
    """`mark_projection_failures_resolved`, `MARK_CHUNK` ids to a mutation."""
    for start in range(0, len(ids), MARK_CHUNK):
        chunk = ids[start : start + MARK_CHUNK]
        await mark_projection_failures_resolved(org=org, failure_ids=chunk, ch=ch)


def _pending(failure: ProjectionFailureRow) -> ProjectionFailureRetryResult:
    """Not retried yet: the failure stays active for a later pass."""
    return ProjectionFailureRetryResult(
        failure_id=failure.failure_id,
        projection=failure.projection,
        retried=False,
        resolved=False,
        reason="pending",
    )


async def _retry(failure: ProjectionFailureRow, *, ch: Any) -> ProjectionFailureRetryResult:
    """One failure's retry, unmarked. Every kind writes in the failure's org: under an
    erasure it waits (`pending`), and once the saga ends its replay finds an erased row
    gone."""
    from server.memory.store.conflict_resolver import under_erasure

    reason = ""
    try:
        if failure.projection in _GRACED and _younger_than(failure, OWED_GRACE_S):
            return _pending(failure)
        # Read for each failure, right before its write: an erasure can be requested
        # mid-batch. A failed read raises below and leaves the row active.
        if await under_erasure(failure.org, ch=ch):
            return _pending(failure)
        if failure.projection in ("memory_belief_sources", BELIEF_SOURCES_APART):
            reason = await _retry_belief_sources(failure, ch=ch)
        elif failure.projection == LINKS_RETIRE:
            retired = await _retry_links_retire(failure, ch=ch)
            if retired is None:
                return _pending(failure)
            reason = retired
        elif failure.projection in _CHUNKS:
            reason = await _retry_memory_chunks(failure, ch=ch)
        elif failure.projection == "memory_chunk_sources":
            reason = await _retry_memory_chunk_sources(failure, ch=ch)
        elif failure.projection in {
            "entity_vectors",
            "entity_edges",
            "entity_triples",
            TRIPLES_REPAIR,
        }:
            reason = await _retry_graph_projection(failure, ch=ch)
        elif failure.projection in (FOLLOW_ROWS, FOLLOW_OWED):
            reason = await _retry_follow_rows(failure, ch=ch)
        elif failure.projection == TRIPLES_REOPEN:
            reason = await _retry_triples_reopen(failure, ch=ch)
        elif failure.projection == TRIPLES_RECONCILE:
            reason = await _retry_triples_reconcile(failure, ch=ch)
        elif failure.projection == EDGES_CLOSE:
            reason = await _retry_edges_close(failure, ch=ch)
        elif failure.projection == EDGES_DROP_UNDECLARED:
            reason = await _retry_edges_drop(failure, ch=ch)
        elif failure.projection == EDGES_RESTORE:
            reason = await _retry_edges_restore(failure, ch=ch)
        elif failure.projection == EXPIRY_MIRROR:
            reason = await _retry_expiry_mirror(failure, ch=ch)
        elif failure.projection == SENSITIVITY_FACTS:
            outcome = await _retry_sensitivity_facts(failure, ch=ch)
            if outcome is None:
                return _pending(failure)
            reason = outcome
        else:
            return ProjectionFailureRetryResult(
                failure_id=failure.failure_id,
                projection=failure.projection,
                retried=False,
                resolved=False,
                reason="unsupported_projection",
            )
        return ProjectionFailureRetryResult(
            failure_id=failure.failure_id,
            projection=failure.projection,
            retried=True,
            resolved=not reason,
            reason=reason,
            abandoned=bool(reason),
        )
    except customer.HOLDS:
        # Held by the model-call switch: no attempt, no error; the row stays open.
        return _held(failure)
    except jobs.JobLost:
        raise  # a payload save found the job taken: the run reports it `pending`
    except Exception as e:  # noqa: BLE001 — reported on the result; the row stays open
        # `ops.projection_failures.retry` returns the error: its kind; the text is logged.
        degradations.partial("ops.projection_failures", "retry_failed", e)
        log.warning(
            "projection failure %s: the retry failed: %s: %s",
            failure.failure_id,
            type(e).__name__,
            e,
        )
        return ProjectionFailureRetryResult(
            failure_id=failure.failure_id,
            projection=failure.projection,
            retried=True,
            resolved=False,
            error=caller_text(e),
        )


async def retry_projection_failures(
    *,
    org: str,
    namespace: str | None = None,
    projection: str = "",
    limit: int = 50,
    scope: OrgScopeFilter | None = None,
    ch: Any | None = None,
) -> list[ProjectionFailureRetryResult]:
    """Retry active failures in newest-first order, within `scope` as
    `list_projection_failures` takes it."""

    ch = ch or get_client()
    rows = await list_projection_failures(
        org=org,
        namespace=namespace,
        projection=projection,
        status="active",
        limit=limit,
        scope=scope,
        ch=ch,
    )
    return await retry_failures(rows, ch=ch)


async def _retry_listed(failure: ProjectionFailureRow, *, ch: Any) -> ProjectionFailureRetryResult:
    taken = await jobs.claim_ids(
        failure.org, pg_repairs.KIND, [uuid.UUID(failure.failure_id)], lease_s=_LEASE_S
    )
    return await _run_job(taken[0], ch=ch) if taken else _pending(failure)


async def scan_active_projection_failures(
    *,
    limit: int = 50,
    exclude_orgs: Collection[str],
    after: tuple[datetime, str] | None = None,
    ch: Any | None = None,
) -> list[ProjectionFailureRow]:
    """Return active failures across orgs for the repair worker, oldest first. Failures
    a retry would only answer `pending` for are left out, so they hold no place ahead of
    the rest: those of an org under erasure, follow and owed-facts intents within their
    grace, and those of `exclude_orgs` (orgs whose model calls are switched off, and
    those `org_registry.work_refused` lists), which wait."""
    from server.memory.store.conflict_resolver import ERASING_ORGS_SQL

    ch = ch or get_client()
    params: dict[str, Any] = {
        "lim": int(limit),
        "graced": list(_GRACED),
        "grace": OWED_GRACE_S,
    }
    waiting = org_registry.ch_refused_sql("org", sorted(exclude_orgs), params, "off")
    cursor_sql = ""
    if after is not None:
        cursor_sql = "AND (f.created_at, f.failure_id) > ({after_at:DateTime}, {after_id:UUID})"
        params.update(after_at=as_aware_utc(after[0]), after_id=after[1])
    rows = await ch.query_all(
        f"""
        SELECT
            toString(f.failure_id) AS failure_id,
            org,
            namespace,
            agent,
            projection,
            source_operation,
            source_resource_id,
            memory_keys,
            error_type,
            error_message,
            payload,
            status,
            created_at,
            resolved_at
        FROM loom.memory_projection_failures AS f
        WHERE status = 'active'
          AND org NOT IN ({ERASING_ORGS_SQL}){waiting}
          {cursor_sql}
          AND NOT (projection IN {{graced:Array(String)}}
                   AND created_at > now() - INTERVAL {{grace:UInt32}} SECOND)
        ORDER BY f.created_at ASC, f.failure_id ASC
        LIMIT {{lim:UInt32}}
        SETTINGS select_sequential_consistency = 1
        """,
        params=params,
    )
    return [_row_from_ch(dict(row)) for row in rows]


class _Stored(NamedTuple):
    """What a capture stored of a row it stored apart: the version, and that version's
    `(label_set_id, reach_removed)` when the capture read them back, else None."""

    version: int
    label: LabelIds | None


def _stored_rows(payload: Mapping[str, Any]) -> dict[str, _Stored]:
    """Each row's id to what its capture stored, as `BELIEF_SOURCES_APART` records it;
    empty for a payload that names none, as an older build records it, or that names one
    unreadably."""
    raw = payload.get("versions")
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, _Stored] = {}
    try:
        for mid, entry in raw.items():
            if not isinstance(entry, Mapping):
                return {}
            label = None
            if "label_set_id" in entry:
                removed = tuple(sorted({str(r) for r in entry.get("reach_removed") or ()}))
                label = (int(entry["label_set_id"]), removed)
            out[str(mid)] = _Stored(int(entry["version"]), label)
    except (KeyError, TypeError, ValueError):
        return {}
    return out


def _named_rows(failure: ProjectionFailureRow) -> list[tuple[str, str]]:
    """The `(memory_id, memory_key)` of each row a failure names, its payload's ids aligned
    with its keys. Raises for ids not aligned with the keys, which no retry can read
    whole: the failure stays open, where an operator finds it."""
    ids = [str(m) for m in failure.payload.get("memory_ids") or ()]
    if len(ids) != len(failure.memory_keys):
        raise ValueError("a failure's memory ids are not aligned with its keys")
    return list(zip(ids, failure.memory_keys, strict=True))


# A capture's rows under its user: those of its session, and the rows it adopted by id. With
# `adopted` empty the second term folds away, and the read keeps `session_id` in its key
# range (`EXPLAIN indexes = 1`).
_CAPTURE_ROWS = (
    "AND user_id = {uid:String}"
    " AND (session_id = {sid:String} OR toString(memory_id) IN {adopted:Array(String)})"
)


async def _retry_belief_sources(
    failure: ProjectionFailureRow,
    *,
    ch: Any,
) -> str:
    """Link the rows a capture's failed link insert left unlinked to every one of its
    turns (`evidence_ids`, no span); the reason that gives the failure up, or ''. A
    `memory_belief_sources` failure's rows are those its capture linked: the live rows of
    its keys under the capture's agent, user and session, one a key, as
    `extract.evidence._written_links` read them, and the rows it adopted, which keep
    their own sessions, by the key and id it names (`adopted`) under that agent and user;
    with no session read (`_failure_session`) it links nothing. So no row the capture did
    not link takes its turns: the table keeps one link per key and turn, so a second row
    of a key would replace the capture's link under FINAL. Rows stored apart
    (`BELIEF_SOURCES_APART`) are linked as `_retry_apart_links` links them.

    A failure that names no key and no adopted row (a capture that only adopted, recorded
    by a build that names no adopted row) is given up before any read (`NO_ROWS_NAMED`):
    no pass can tell which rows to link.

    The rows found are linked. It fails while a row it names that `loom.memory` does not
    show is a live head (`_unpublished`), so a later pass links that one; one deleted
    since is waited for no longer, whether named by id or by key alone. A delete leaves a
    row's links in place, so a `memory.restore` or `namespace.rollback` that brings the
    row back under its id once the failure is done brings it back without the capture's
    turns as its evidence."""
    evidence_ids = [str(eid) for eid in list(failure.payload.get("evidence_ids") or []) if str(eid)]
    if not evidence_ids:
        raise ValueError("memory_belief_sources retry requires evidence_ids")
    if failure.projection == BELIEF_SOURCES_APART:
        return await _retry_apart_links(failure, evidence_ids, ch=ch)
    # The capture's own rows it linked by id since ClickHouse did not hold them yet
    # (`_link_retry`).
    named = {str(mid) for mid in failure.payload.get("memory_ids") or ()}
    # The rows a capture adopted, (memory_key, memory_id); none from an older build.
    adopted = {(str(k), str(mid)) for k, mid in failure.payload.get("adopted") or ()}
    if not (failure.memory_keys or adopted):
        return NO_ROWS_NAMED
    params: dict[str, Any] = {
        "org": failure.org,
        "ns": failure.namespace,
        "agent": failure.agent,
        "keys": sorted({*failure.memory_keys, *(key for key, _ in adopted)}),
    }
    session = _failure_session(failure)
    if session is None:
        return UNREAD_SESSION
    owner = str(failure.payload.get("user_id") or "-"), session
    params["uid"], params["sid"] = owner
    params["adopted"] = sorted(mid for _, mid in adopted)
    # The rows are read whatever the caller is served, and the keys `_unpublished` reads
    # next are those this read did not find: the org decides the request's store figures
    # before either reads.
    await request_work.withhold_store_parts_in(failure.org)
    # Read as `_written_links` reads them: a replica that has not seen a row answers none.
    with sequential_reads():
        rows = await ch.query_all(
            f"""
            SELECT memory_key, toString(memory_id) AS memory_id, session_id
            FROM loom.memory FINAL
            WHERE org = {{org:String}}
              AND namespace = {{ns:String}}
              AND agent = {{agent:String}}
              {_CAPTURE_ROWS}
              AND memory_key IN {{keys:Array(String)}}
              AND tombstoned_at IS NULL
            """,
            params=params,
        )
    own = set(failure.memory_keys)
    links: list[tuple[str, str]] = []
    found_keys: set[str] = set()  # the keys of the capture's session found live
    for row in rows:
        key, mid = str(row["memory_key"]), str(row.get("memory_id") or "")
        if not mid:
            continue
        mine = key in own and row["session_id"] == session
        if mine:
            found_keys.add(key)
        if mine or (key, mid) in adopted:
            links.append((key, mid))
    if links:
        from server.memory.app.evidence import link_belief_sources

        await link_belief_sources(
            org=failure.org,
            namespace=failure.namespace,
            memory_links=links,
            evidence_ids=evidence_ids,
            support_type="extracted_from",
            ch=ch,
        )
    # Read once the links are written, for the rows named that `loom.memory` did not show:
    # the pass that finds the rest writes the links again in place.
    waiting = await _unpublished(
        failure,
        named - {mid for _, mid in links},
        adopted=adopted - set(links),
        keys=own - found_keys,
        owner=owner,
        ch=ch,
    )
    if waiting:
        raise ValueError("a memory of the belief-source retry is not in ClickHouse yet")
    return ""  # each row not found was deleted since


async def _retry_apart_links(
    failure: ProjectionFailureRow, evidence_ids: list[str], *, ch: Any
) -> str:
    """The links of rows a capture stored apart, by the ids their failure names, since
    another user's row of the same key in that namespace is not theirs to link (one that
    names no id is given up before any read, `NO_ROWS_NAMED`), and only while each head
    stands for the version the capture stored (`labels.stands_for`): the turns were
    stored under that version's label, and a later version under another label may admit
    readers it did not, as a declassification's does. The heads are read from the
    authority (`heads_by_ids_for_write`: Postgres's under its authority, else ClickHouse
    with sequential consistency and the decision settings), and once the links are in,
    each row is read again and the links of one that no longer stands are retired
    (`evidence.unlink_moved`). A failure that names no version links nothing
    (`version_unrecorded`). A row that no longer stands, or has left the shadow (deleted,
    moved to the target, superseded), has this failure's links retired, in case an earlier
    attempt or the capture wrote some, under the key the failure recorded for it, and
    links nothing; with no row left standing the failure is given up (`version_changed`).
    A row read behind its version raises, and so do ids not aligned with the failure's
    keys: the failure stays open. Under the Postgres authority a standing row is linked
    only once ClickHouse holds its head (`behind_clickhouse`), and the retry raises while
    one is not, once it linked the rest, as the belief-source retry waits for a row
    ClickHouse does not show yet (`_unpublished`): a row whose delivery is parked keeps the
    failure open until an operator retries the delivery, a later write of its key is
    published or the row is deleted. A row is linked to the turns and spans its capture
    recorded for it (`_stored_links`), else, for a failure that records none, to every turn
    of the failure under `extracted_from` with no span."""
    import server.memory.store as memory_repo
    from server.memory.app.evidence import unlink_moved
    from server.memory.store import apart_turns

    if not failure.payload.get("memory_ids"):
        return NO_ROWS_NAMED
    stored = _stored_rows(failure.payload)
    if not stored:
        return "version_unrecorded"
    # The key each id was stored under, for a row that left the shadow: no head names it.
    recorded = dict(_named_rows(failure))
    with sequential_reads(), decision_reads():
        heads = await memory_repo.heads_by_ids_for_write(
            failure.org, failure.namespace, sorted(stored), ch=ch, strong=True
        )
    if any(int(head.version) < stored[mid].version for mid, head in heads.items()):
        raise ValueError("a row stored apart is not read at the version its capture stored")
    at: dict[str, tuple[str, int, LabelIds | None]] = {}
    for mid, kept in sorted(stored.items()):
        head = heads.get(mid)
        if head is not None and stands_for(head, kept.version, kept.label):
            at[mid] = (str(head.memory_key), kept.version, kept.label)
            continue
        key = str(head.memory_key) if head is not None else recorded.get(mid, "")
        if key:
            await apart_turns.retire_links(
                failure.org, failure.namespace, key, mid, only=evidence_ids, ch=ch
            )
    if not at:
        return "version_changed"
    waiting = await behind_clickhouse(
        {
            mid: (
                (failure.org, failure.namespace, h.agent, h.user_id, h.session_id, h.memory_key),
                int(h.version),
            )
            for mid, h in heads.items()
            if mid in at
        },
        ch=ch,
    )
    ready = {mid: row for mid, row in at.items() if mid not in waiting}
    if ready:
        await _link_stored(failure, ready, evidence_ids, ch=ch)
        await unlink_moved(failure.org, failure.namespace, ready, evidence_ids, ch=ch)
    if waiting:
        raise ValueError("a row stored apart is not in ClickHouse at its head's version yet")
    return ""


async def behind_clickhouse(
    versions: Mapping[str, tuple[IdentityKey, int]], *, ch: Any
) -> set[str]:
    """The ids among `versions`, rows stored apart each by its identity key and a version
    the authority holds, whose key's head in ClickHouse is behind that version or absent
    (`clickhouse_head_versions`, with the decision settings), read before a capture or its
    repair links them. `memory.evidence`, the deep pass and source passages judge a link by
    ClickHouse's copy (`named_memories`), and its older version, under the same id, may
    admit readers the stored one does not. A key ClickHouse holds no row for is behind too:
    a kept version can share its id with a version at another identity, which the readers
    would judge the links by. An empty set under the ClickHouse authority, where the rows
    are ClickHouse's own."""
    if not pg.enabled() or not versions:
        return set()
    import server.memory.store as memory_repo

    keys = sorted({key for key, _ in versions.values()})
    with decision_reads():
        published = await memory_repo.clickhouse_head_versions(keys, ch=ch)
    return {mid for mid, (key, v) in versions.items() if published.get(key, -1) < v}


async def _link_stored(
    failure: ProjectionFailureRow,
    rows: Mapping[str, tuple[str, int, LabelIds | None]],
    evidence_ids: list[str],
    *,
    ch: Any,
) -> None:
    """The links of `rows` (id to key and the version stored), each to the turns and
    spans under the support type its capture recorded (`_stored_links`), one insert for
    each, else to every turn of `evidence_ids` under `extracted_from` with no span."""
    from server.memory.app.evidence import link_belief_sources

    recorded = _stored_links(failure.payload)
    window = tuple((eid, 0, 0) for eid in evidence_ids)
    groups: dict[tuple[str, tuple[tuple[str, int, int], ...]], list[tuple[str, str]]] = {}
    for mid, (key, *_) in sorted(rows.items()):
        support, refs = recorded.get(mid) or ("extracted_from", window)
        groups.setdefault((support, refs), []).append((key, mid))
    for (support, refs), links in groups.items():
        await link_belief_sources(
            org=failure.org,
            namespace=failure.namespace,
            memory_links=links,
            evidence_ids=[eid for eid, _, _ in refs],
            evidence_spans_by_memory_key={key: list(refs) for key, _ in links},
            support_type=support,
            ch=ch,
        )


def _stored_links(
    payload: Mapping[str, Any],
) -> dict[str, tuple[str, tuple[tuple[str, int, int], ...]]]:
    """Each row's id to the support type and the `(evidence_id, char_start, char_end)` refs
    its capture would have linked it to, as `BELIEF_SOURCES_APART` records them (`links`);
    empty for a payload that records none, as an older build records it, or that records
    them unreadably."""
    raw = payload.get("links")
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, tuple[str, tuple[tuple[str, int, int], ...]]] = {}
    try:
        for mid, entry in raw.items():
            refs = tuple((str(e), int(a), int(b)) for e, a, b in entry["refs"])
            if refs:
                out[str(mid)] = (str(entry["support_type"]), refs)
    except (KeyError, TypeError, ValueError):
        return {}
    return out


async def _retry_links_retire(failure: ProjectionFailureRow, *, ch: Any) -> str | None:
    """A `LINKS_RETIRE` failure: the links of each row it names in the shadow to turns
    stored there, retired again, those written by the time its writer recorded it
    (`through`) plus `LINKS_RETIRE_MARGIN_S`: a link a capture wrote later, of a version
    that stands, is not the failed retirement's to take. None (pending) until this clock is
    past that bound, so a row sent and not confirmed in has had its time to land. The bound
    rides the payload, which a claimed job carries whole (`_claimed`), not the time the
    failure or its job was created. One with no bound is given up with nothing retired
    (`malformed_payload`): every build that records this projection records one. One that
    names no row, or not a key for each, raises and stays open."""
    from server.memory.store import apart_turns

    rows = _named_rows(failure)
    if not rows:
        raise ValueError("a links retirement names no memory")
    try:
        through = to_naive_utc(datetime.fromisoformat(failure.payload["through"]))
    except (KeyError, TypeError, ValueError):
        return "malformed_payload"
    bound = through + timedelta(seconds=LINKS_RETIRE_MARGIN_S)
    if naive_utc_now() <= bound:
        return None
    await apart_turns.retire_links_of(
        failure.org, failure.namespace, [(key, mid) for mid, key in rows], through=bound, ch=ch
    )
    return ""


async def _unpublished(
    failure: ProjectionFailureRow,
    memory_ids: set[str],
    *,
    adopted: set[tuple[str, str]],
    keys: set[str],
    owner: tuple[str, str],
    ch: Any,
) -> bool:
    """Whether a row of a belief-source failure that a read of ClickHouse did not find is a
    live head: one of `memory_ids` under one of the failure's keys and of the capture's
    `owner`, its user and session; one of the `adopted` (key, id) of the capture's user;
    and, under the Postgres memory authority, the capture's row of one of `keys` under its
    session. The retry links no other, so it waits for none. Such a row is committed and not
    yet published, or a deleted row whose restore or rollback is not published yet, or
    ClickHouse was restored from a backup before `loom reconcile` publishes the head again.
    A row whose delivery is parked is waited for until an operator retries it, a later write
    of its key is published (which keeps the id, so the retry links it) or the memory is
    deleted: ending sooner would lose its link. A failed read raises, and the failure stays."""
    by_id = memory_ids | {mid for _, mid in adopted}
    heads: dict[str, MemoryRow] = {}
    if by_id:
        from server.memory.store import heads_by_ids_for_write

        heads = await heads_by_ids_for_write(
            failure.org, failure.namespace, sorted(by_id), ch=ch, strong=True
        )
    live = [(mid, h) for mid, h in heads.items() if h.agent == failure.agent]
    named_heads = [
        h for mid, h in live if mid in memory_ids and h.memory_key in failure.memory_keys
    ]
    uid, session = owner
    if any((h.user_id, h.session_id) == owner for h in named_heads) or any(
        (h.memory_key, mid) in adopted and h.user_id == uid for mid, h in live
    ):
        return True
    if not keys or not pg.enabled():
        # ClickHouse's read of the capture's keys was the store's own.
        return False
    from server.memory.store.reads import live_ids_by_identity_keys

    own = [(failure.org, failure.namespace, failure.agent, uid, session, k) for k in sorted(keys)]
    return bool(await live_ids_by_identity_keys(own))


async def _retry_follow_rows(failure: ProjectionFailureRow, *, ch: Any) -> str:
    """Follow the supersession pairs a write left for later, reading each chain to
    its end. A pair still unread is a cycle or a chain past `REPAIR_CHAIN_HOPS`,
    which no retry reads: the reason returned abandons the failure, as it does for
    a payload no retry can read."""

    from server.memory.app.triple_follow import REPAIR_CHAIN_HOPS, follow_row_supersessions

    try:
        pairs = [(str(o), str(n)) for o, n in failure.payload["pairs"]]
        if not pairs:
            raise ValueError("no pairs")
    except (KeyError, TypeError, ValueError):
        return "malformed_payload"
    scope = _failure_scope(failure)
    async with _recording_restated_repair(failure, ch=ch):
        await _finish_restated_repair(failure, scope, ch=ch)
        outcome = await follow_row_supersessions(scope, pairs, ch=ch, hops=REPAIR_CHAIN_HOPS)
    if failure.projection == FOLLOW_OWED:
        await _record_owed_retirements(failure, ch=ch)
    if not outcome.unfollowed:
        return ""
    log.warning(
        "projection repair: %d supersession pair(s) left unfollowed in %s/%s",
        len(outcome.unfollowed),
        failure.org,
        failure.namespace,
    )
    return f"unfollowable_chain: {len(outcome.unfollowed)} pair(s)"


def _younger_than(failure: ProjectionFailureRow, seconds: float) -> bool:
    created = failure.created_at
    return created is not None and (
        (naive_utc_now() - to_naive_utc(created)).total_seconds() <= seconds
    )


async def _record_owed_retirements(failure: ProjectionFailureRow, *, ch: Any) -> None:
    """Write the missing record of each retirement in the intent still in place, and clear
    the winner's flag against its loser: the writer stopped before doing so. A failed
    emit raises, so the intent stays for the next replay."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.app.auto_resolution import (
        EVENT_TYPE,
        record_auto_supersessions,
    )
    from server.memory.app.conflict_resolver import clear_retired_flag
    from server.memory.store import get_by_id

    for entry in failure.payload.get("retired") or []:
        loser, winner = str(entry["memory_id"]), str(entry["superseded_by"])
        head = await get_by_id(
            loser,
            org=failure.org,
            namespace=failure.namespace,
            ch=ch,
            scope=WHOLE_NAMESPACE,
            strong=True,
        )
        if head is None or head.status != "superseded" or str(head.superseded_by) != winner:
            continue
        await clear_retired_flag(failure.org, failure.namespace, winner, loser)
        found = await ch.query_one(
            "SELECT count() AS n FROM loom.audit_log"
            " WHERE org = {org:String} AND namespace = {ns:String} AND event_type = {e:String}"
            # The record names its intent (request_id): an earlier, undone retirement
            # of the same pair has another.
            " AND request_id = {intent:String} AND position(subject, {loser:String}) > 0"
            " SETTINGS select_sequential_consistency = 1",
            params={
                "org": failure.org,
                "ns": failure.namespace,
                "e": EVENT_TYPE,
                "intent": failure.failure_id,
                "loser": loser,
            },
        )
        if found and int(found["n"]):
            continue
        if not await record_auto_supersessions(
            org=failure.org,
            namespace=failure.namespace,
            retired=[entry],
            reason=str(failure.payload["reason"]),
            request_id=failure.failure_id,
        ):
            raise RuntimeError("the retirement's record was not written")


async def _retry_triples_reopen(failure: ProjectionFailureRow, *, ch: Any) -> str:
    """Undo a follow's close for the triples a live row holds, as the follow would
    have. A payload no retry can read returns the reason that abandons it."""
    from server.memory.app.triple_projections import reopen_held

    try:
        closes = [
            (str(s), str(r), str(o), datetime.fromisoformat(at))
            for s, r, o, at in failure.payload["closes"]
        ]
        closed_at = datetime.fromisoformat(failure.payload["closed_at"])
    except (KeyError, TypeError, ValueError):
        return "malformed_payload"
    held = await reopen_held(
        org=failure.org, namespace=failure.namespace, closes=closes, closed_at=closed_at, ch=ch
    )
    if held:
        log.info(
            "projection repair: opened again %d triple(s) a live row holds in %s/%s",
            len(held),
            failure.org,
            failure.namespace,
        )
    return ""


async def _retry_edges_close(failure: ProjectionFailureRow, *, ch: Any) -> str:
    """Run the failed cleanup of a late projection again. A payload no retry can
    read returns the reason that abandons it."""
    from server.memory.app.edge_repair import close_late_edges, close_overtaken_values

    memory_id = str(failure.payload.get("memory_id") or "")
    content_sha256 = str(failure.payload.get("content_sha256") or "")
    if not memory_id:
        return "malformed_payload"
    if not content_sha256:
        # A high row's close names no value: each one it no longer holds closes.
        await close_overtaken_values(failure.org, failure.namespace, memory_id, ch=ch)
        return ""
    # When the revision ended the value; a payload recorded before it was known has none.
    ended = failure.payload.get("ended_at")
    try:
        ended_at = datetime.fromisoformat(ended) if ended else None
    except (TypeError, ValueError):
        return "malformed_payload"
    entities = [str(e) for e in failure.payload.get("entities") or []]
    await close_late_edges(
        failure.org,
        failure.namespace,
        memory_id,
        content_sha256,
        ended_at=ended_at,
        entities=entities,
        ch=ch,
    )
    return ""


def _failure_scope(failure: ProjectionFailureRow) -> ProjectionScope:
    """The scope a replay runs as: the failure's own, with the user its payload names."""
    return ProjectionScope(
        org=failure.org,
        namespace=failure.namespace,
        agent=failure.agent,
        user_id=str(failure.payload.get("user_id") or ""),
    )


async def _retry_edges_drop(failure: ProjectionFailureRow, *, ch: Any) -> str:
    """Drop again the undeclared edge links of the rows a write made 'high'; a failure
    raises and leaves the row active."""

    from server.memory.app.edge_links import drop_undeclared_links

    # The version of the write that owes the drop, per row, dates the edges' end.
    versions = failure.payload.get("versions")
    if not isinstance(versions, dict) or not versions:
        return "malformed_payload"
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in versions.values()):
        return "malformed_payload"
    scope = _failure_scope(failure)
    await drop_undeclared_links(
        scope,
        {str(mid): int(v) for mid, v in versions.items()},
        ch=ch,
        op=failure.source_operation,
    )
    return ""


async def _retry_edges_restore(failure: ProjectionFailureRow, *, ch: Any) -> str:
    """Write back the links a drop deleted that their row holds now; a failure raises and
    leaves the row active."""
    from server.memory.app.edge_links import restore_kept_links

    links = failure.payload.get("links")
    if not isinstance(failure.payload.get("close_ids"), list) or not isinstance(links, list):
        return "malformed_payload"
    if not all(isinstance(link, list) and len(link) == 5 for link in links):
        return "malformed_payload"
    for key in ("kept", "named"):  # absent in the record of a build whose DELETE names links
        lists = failure.payload.get(key, {})
        if not isinstance(lists, dict) or not all(isinstance(v, list) for v in lists.values()):
            return "malformed_payload"
    await restore_kept_links(
        failure.payload, _failure_scope(failure), ch=ch, op=failure.source_operation
    )
    return ""


async def _retry_expiry_mirror(failure: ProjectionFailureRow, *, ch: Any) -> str:
    """Replay a recorded search mirror, the expiry sweep's, a touch's or an `apply.mirror`
    caller's (`replay_mirror`). It fails while a delivery still owes ClickHouse the vector
    to copy onto, so a later pass copies onto it. That ends: the delivery is sent, or parked,
    and a parked one is not waited for."""
    from server.memory.app.expiry import ACTIONS, replay_mirror
    from server.memory.store import pg_memory

    items = failure.payload.get("items")
    if not isinstance(items, list) or not items:
        return "malformed_payload"
    recorded = []
    for item in items:
        if not isinstance(item, list) or len(item) != 3:
            return "malformed_payload"
        key, version, action = item
        if (
            not isinstance(key, list)
            or len(key) != 6
            or not all(isinstance(c, str) for c in key)
            or not isinstance(version, int)
            or isinstance(version, bool)
            or action not in ACTIONS
        ):
            return "malformed_payload"
        recorded.append((cast(IdentityKey, tuple(key)), version, action))
    # Read before the copy: a vector sent between the two is copied onto by the next pass.
    keys = [key for key, _version, action in recorded if action != "tombstone"]
    owed = await pg_memory.keys_owed_document(keys) if pg.enabled() else set()
    await replay_mirror(recorded, ch=ch)
    if owed:
        raise ValueError("a vector of the search mirror is not in ClickHouse yet")
    return ""


async def _retry_sensitivity_facts(failure: ProjectionFailureRow, *, ch: Any) -> str | None:
    """Close the facts of a row relabelled 'high' (`close_owed_facts`). Returns "" once
    nothing is owed, None while ClickHouse lacks the relabel (pending), and
    "malformed_payload" for a payload no retry can read; a failed close raises."""
    from server.memory.app.sensitivity_sweep import close_owed_facts

    key, memory_id, version = (failure.payload.get(k) for k in ("key", "memory_id", "version"))
    if not (isinstance(key, list) and len(key) == 6 and all(isinstance(k, str) for k in key)):
        return "malformed_payload"
    if not isinstance(memory_id, str) or not isinstance(version, int) or isinstance(version, bool):
        return "malformed_payload"
    if not await close_owed_facts(cast(IdentityKey, tuple(key)), memory_id, version, ch=ch):
        return None
    return ""


def _recorded_repairs(payload: dict[str, Any]) -> list[IntervalRepair]:
    """The closes a failed interval repair had made, as `repair_failure_payload` stored them."""
    return [
        IntervalRepair(
            subject=r["subject"],
            relation=r["relation"],
            old_object=r["old_object"],
            new_object=r["new_object"],
            valid_to=datetime.fromisoformat(r["valid_to"]),
            valid_from=parse_iso_dt(r["valid_from"]),
            invalid_at=parse_iso_dt(r["invalid_at"]),
            new_valid_from=parse_iso_dt(r["new_valid_from"]),
            new_seen_at=parse_iso_dt(r["new_seen_at"]),
        )
        for r in payload.get(TRIPLES_REPAIRS) or []
    ]


@asynccontextmanager
async def _recording_restated_repair(
    failure: ProjectionFailureRow, *, ch: Any
) -> AsyncIterator[None]:
    """A replay whose repair of an Undo's or a fallback's markers fails records them and
    the closes it made, as the write did, so the next replay finishes that repair. Without
    them it would find the markers stated and the relation looking settled, and repair
    nothing."""
    try:
        yield
    except TriplesRepairFailed as e:
        await _record_changes(failure, restated_repair_payload(e), ch=ch)
        raise


async def _finish_restated_repair(failure: ProjectionFailureRow, scope: Any, *, ch: Any) -> None:
    """First finish the repair of an Undo's or a fallback's markers that the failure
    recorded, with the closes it had made: the relation may look settled since, and the
    rest of the replay would then repair nothing."""
    restore_id = str(failure.payload.get(TRIPLES_RESTORE_ID) or "")
    restored_at = parse_iso_dt(failure.payload.get(TRIPLES_INSERTED_AT) or "")
    if not restore_id or restored_at is None:
        return
    from server.memory.app.graph_undo import finish_restated_repair

    await finish_restated_repair(
        scope,
        restore_id,
        restored_at=restored_at,
        repaired=_recorded_repairs(failure.payload),
        ch=ch,
    )


async def _retry_triples_reconcile(failure: ProjectionFailureRow, *, ch: Any) -> str:
    """Reconcile the facts of the rows a revision or an Undo changed, as it would have."""

    from server.memory.app.graph_undo import reopen_held_facts
    from server.memory.app.triple_projections import close_dropped_facts

    ids = [str(i) for i in failure.payload.get("memory_ids") or []]
    if not ids:
        return "malformed_payload"
    scope = _failure_scope(failure)
    async with _recording_restated_repair(failure, ch=ch):
        await _finish_restated_repair(failure, scope, ch=ch)
        if failure.payload.get("reopen"):
            # As of the Undo, by its id: a value stated since stays the newer one, and ''
            # is every other row's id.
            restored_at = parse_iso_dt(failure.payload.get("restored_at") or "")
            restore_id = str(failure.payload.get("restore_id") or "")
            if restored_at is None or not restore_id:
                return "malformed_payload"
            # A row revised since the Undo is its revision's to reconcile, not the Undo's.
            hashes = failure.payload.get("content_sha256") or {}
            await reopen_held_facts(
                scope, ids, ch=ch, restored_at=restored_at, restore_id=restore_id, hashes=hashes
            )
        else:
            await close_dropped_facts(scope, ids, ch=ch)
    return ""


async def _retry_memory_chunks(
    failure: ProjectionFailureRow,
    *,
    ch: Any,
) -> str:
    """Cut the source's live turns into chunks again, from their evidence rows, with the
    links that name each turn a chunk copies; the reason that gives the failure up, or ''.
    The chunks store the class of those turns (`probation.class_of_turns`): `external`
    when one of them stores it, so a source whose requests declared different classes is
    held whole by its chunks' rows. The turns are read, and the chunks stored, under the
    capture's session. With no session read (`_failure_session`) nothing is read or
    written: under a session guessed from part of the source name (`proj` for `proj:42`)
    the read finds none of the capture's turns, or another capture's. Chunks stored apart
    whose label an erasure replaced since the failed write, or whose label set the shadow
    holds no more, are given up as `LABEL_ERASED`, nothing stored."""
    session_id = _failure_session(failure)
    if session_id is None:
        return UNREAD_SESSION
    # The turns of the source under the capture's session: another capture's source name can
    # spell the same (session `a`, run `b:c` and session `a:b`, run `c`).
    params: dict[str, Any] = {
        "org": failure.org,
        "ns": failure.namespace,
        "agent": failure.agent,
        "sid": session_id,
        "source": failure.source_resource_id,
    }
    # Chunks stored apart: the shadow holds every attributed capture's turns of the session,
    # each capture's under its own label, so the retry reads the failed call's turns alone.
    apart = failure.projection == CHUNKS_APART
    if apart:
        params["ids"] = [str(i) for i in failure.payload.get("evidence_ids") or ()]
        if not params["ids"]:
            raise ValueError("memory_chunks_apart retry requires the call's evidence ids")
    rows = await ch.query_all(
        f"""
        SELECT role, content, user_id, toString(evidence_id) AS evidence_id, source_class
        FROM (
            SELECT role, content, user_id, observed_at, evidence_id, tombstoned_at,
                   source_class
            FROM loom.memory_evidence
            WHERE org = {{org:String}}
              AND namespace = {{ns:String}}
              AND agent = {{agent:String}}
              AND session_id = {{sid:String}}
              AND source_resource_id = {{source:String}}
              {"AND evidence_id IN {ids:Array(UUID)}" if apart else ""}
            ORDER BY evidence_id, {TIE_TO_TOMBSTONE} DESC
            LIMIT 1 BY evidence_id
        )
        WHERE tombstoned_at IS NULL
        ORDER BY observed_at ASC, evidence_id ASC
        """,
        params=params,
    )
    turns = [row for row in rows if str(row.get("content") or "").strip()]
    if not turns:
        raise ValueError("memory_chunks retry requires source evidence rows")
    msgs = [
        {"role": str(row.get("role") or "user"), "content": str(row.get("content") or "")}
        for row in turns
    ]
    # The chunks belong to the end user the source turns were written under, for chunks
    # stored apart the one the failure names; turns of one source under several users leave
    # the sentinel (a user-bounded read then excludes the chunks rather than guess).
    if apart:
        user_id = str(failure.payload.get("user_id") or "-")
    else:
        users = {str(row.get("user_id") or "-") for row in rows}
        user_id = users.pop() if len(users) == 1 else "-"

    from server.memory.app import labels
    from server.memory.app.chunk_projection import write_memory_chunks

    retry_input = type(
        "_ProjectionRetryInput",
        (),
        {
            "org": failure.org,
            "namespace": failure.namespace,
            "agent": failure.agent,
            "user_id": user_id,
            "session_id": session_id,
        },
    )()
    # Chunks stored apart carry the label their failure names, stored before them.
    label = label_scope.carried(failure.payload, label_scope.DEPENDENT_COLUMNS) if apart else None
    with customer.attributed(replace(customer.attribution(), user_id=user_id)):
        # Each message's evidence row, so the links name the turns a chunk copies, as the
        # first write's do. Chunks stored apart are checked against their label set's
        # entries right before their insert.
        try:
            await write_memory_chunks(
                retry_input,
                msgs,
                parent_memory_keys=failure.memory_keys,
                evidence_ids=[str(row.get("evidence_id") or "") for row in turns],
                label=label,
                source_class=probation.class_of_turns(
                    *(str(row.get("source_class") or "") for row in turns)
                ),
            )
        except labels.LabelErased:
            return LABEL_ERASED
    return ""


async def _retry_memory_chunk_sources(
    failure: ProjectionFailureRow,
    *,
    ch: Any,
) -> str:
    """Write again the links a request's failed link insert lost: its live chunks, each
    under the failure's memory keys and the live turns it copies. The failure names the
    request's chunks and the lines each of its turns holds in them (`chunks`,
    `evidence_refs`), as `write_memory_chunks` recorded them: every request of a session
    numbers its chunks and their lines from its own first message, so lines counted over
    every turn of the source would name another request's turns. A failure that names
    neither (a build that recorded none wrote it) links every live chunk of the session
    to the memory keys and to no turn. With no session read (`_failure_session`) it reads
    and links nothing; the reason returned gives the failure up ('' once linked)."""
    session_id = _failure_session(failure)
    if session_id is None:
        return UNREAD_SESSION
    chunk_rows = await ch.query_all(
        """
        SELECT
            chunk_index,
            content_sha256,
            line_start,
            line_end
        FROM loom.memory_chunks FINAL
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND agent = {agent:String}
          AND session_id = {sid:String}
          AND tombstoned_at IS NULL
        ORDER BY chunk_index ASC, content_sha256 ASC
        """,
        params={
            "org": failure.org,
            "ns": failure.namespace,
            "agent": failure.agent,
            "sid": session_id,
        },
    )
    spans = _failed_spans(failure, chunk_rows)
    if not spans:
        raise ValueError("memory_chunk_sources retry requires chunk rows")
    # The same builder as the write path.
    from server.memory.app.chunk_links import SOURCES_TABLE
    from server.memory.app.chunk_links import provenance_rows as _provenance_rows

    rows = _provenance_rows(
        org=failure.org,
        namespace=failure.namespace,
        agent=failure.agent,
        session_id=session_id,
        chunks=spans,
        parent_keys=list(failure.memory_keys or []),
        evidence_refs=await _live_refs(failure, ch=ch),
        now=naive_utc_now(),
    )
    if not rows:
        raise ValueError("memory_chunk_sources retry produced no rows")
    await ch.insert(
        SOURCES_TABLE,
        rows,
        settings={"async_insert": 1, "wait_for_async_insert": 0},
    )
    return ""


def _failed_spans(
    failure: ProjectionFailureRow, chunk_rows: Sequence[Mapping[str, Any]]
) -> list[tuple[int, str, int, int]]:
    """The live chunks a link failure names (`chunks`, each led by its index and content
    hash), as `chunk_rows` store them with their lines; every one of `chunk_rows` for a
    failure that names none."""
    named = failure.payload.get("chunks")
    own = (
        {(int(c[0]), str(c[1])) for c in named if isinstance(c, list) and len(c) >= 2}
        if isinstance(named, list)
        else None
    )
    spans = [
        (
            int(chunk.get("chunk_index") or 0),
            hash_text(chunk.get("content_sha256")),
            int(chunk.get("line_start") or 0),
            int(chunk.get("line_end") or 0),
        )
        for chunk in chunk_rows
    ]
    return [span for span in spans if own is None or span[:2] in own]


async def _live_refs(failure: ProjectionFailureRow, *, ch: Any) -> list[tuple[int, int, str]]:
    """The line ranges a link failure names for its request's turns (`evidence_refs`),
    less those of a turn whose evidence row is gone or tombstoned in its latest version;
    none, with no read, for a failure that names none. The turns are read by their ids:
    the failure of a retried chunk write names run `-`, not its capture's run."""
    named = failure.payload.get("evidence_refs")
    refs = [
        (int(r[0]), int(r[1]), str(r[2]))
        for r in (named if isinstance(named, list) else [])
        if isinstance(r, list) and len(r) == 3
    ]
    if not refs:
        return []
    live = await ch.query_all(
        f"""
        SELECT toString(evidence_id) AS evidence_id
        FROM (
            SELECT evidence_id, tombstoned_at
            FROM loom.memory_evidence
            WHERE org = {{org:String}}
              AND namespace = {{ns:String}}
              AND agent = {{agent:String}}
              AND evidence_id IN {{ids:Array(UUID)}}
            ORDER BY evidence_id, {TIE_TO_TOMBSTONE} DESC
            LIMIT 1 BY evidence_id
        )
        WHERE tombstoned_at IS NULL
        """,
        params={
            "org": failure.org,
            "ns": failure.namespace,
            "agent": failure.agent,
            "ids": sorted({evidence_id for _a, _b, evidence_id in refs}),
        },
    )
    kept = {str(row.get("evidence_id") or "") for row in live}
    return [ref for ref in refs if ref[2] in kept]


def _session_from_source_resource_id(source_resource_id: str) -> str | None:
    """The session a capture's source name (`messages_source_resource_id`,
    `memory.set_from_messages:<session>:<run>`) holds; None unless the name splits into
    exactly those three parts. A session or run id may hold `:`, and then no split tells
    the session apart: `memory.set_from_messages:proj:42:-` names neither `proj` nor
    `proj:42`."""
    parts = str(source_resource_id or "").split(":")
    if len(parts) == 3 and parts[0] == "memory.set_from_messages" and parts[1]:
        return parts[1]
    return None


def _failure_session(failure: ProjectionFailureRow) -> str | None:
    """The session of the capture a failure was recorded for: its payload's `session_id`,
    else the one its source name holds exactly (a failure an older build recorded); None
    when neither reads, and then a retry reads and writes nothing (`UNREAD_SESSION`)."""
    named = failure.payload.get("session_id")
    if named:
        return str(named)
    return _session_from_source_resource_id(failure.source_resource_id)


async def _retry_graph_projection(
    failure: ProjectionFailureRow,
    *,
    ch: Any,
) -> str:
    """Replay a bulk write's graph projection, for the entries whose row still holds
    the value they wrote. A triples replay runs within the writer's read scope; it
    returns the reason that abandons the failure when that scope was refused or
    incomplete."""
    # A replay that inserted the triples moved them out of the build before's reach.
    entries = failure.payload.get(LANDED_ENTRIES, failure.payload.get("entries"))
    results = failure.payload.get(LANDED_RESULTS, failure.payload.get("results"))
    if not isinstance(entries, list) or not isinstance(results, list):
        raise ValueError("graph projection retry requires entries/results payload")

    from server.embedding import get_embedder
    from server.memory.app.projections import (
        value_sha256,
        write_entity_edges,
        write_entity_vectors,
    )

    bulk_input = MemoryBulkSetInput(
        org=failure.org,
        namespace=failure.namespace,
        agent=failure.agent,
        user_id=str(failure.payload.get("user_id") or "-"),
        session_id=str(failure.payload.get("session_id") or "-"),
        run_id=str(failure.payload.get("run_id") or "-"),
        entries=[
            _BulkSetEntry(**entry)
            for entry in entries
            if isinstance(entry, dict) and entry.get("memory_key")
        ],
    )
    bulk_results = [
        _BulkSetResult(**result)
        for result in results
        if isinstance(result, dict) and result.get("memory_key")
    ]
    if not bulk_input.entries or not bulk_results:
        raise ValueError("graph projection retry has no valid entries/results")
    dedup_token = f"projection-repair:{failure.failure_id}"
    scope = WHOLE_NAMESPACE
    if failure.projection in ("entity_triples", TRIPLES_REPAIR):
        try:
            scope = replayed_read_scope(failure.payload.get(READ_SCOPE_KEY))
        except RefusedReadScope:
            return "refused_read_scope"
        except ValueError:
            return "incomplete_read_scope"
    # A replay that writes rows writes them only for rows that still hold the value:
    # one revised, retired or made 'high' since keeps what it holds now. A fact dated
    # in the past or a proposal is projected, as the write projected it. A repair of
    # triples that already landed is dated at their write and runs as it would have,
    # and so does a result recorded before results named their row: it has no id to check.
    kept: dict[str, Any] = {}
    if not failure.payload.get(TRIPLES_INSERTED_AT):
        from server.memory.app.graph_holders import HOLDS_VALUE, versions_held

        pairs = list(zip(bulk_input.entries, bulk_results, strict=True))
        # By value: one bulk can revise a row twice, and only its last value is held.
        held = await versions_held(
            failure.org,
            failure.namespace,
            [(r.memory_id, value_sha256(e)) for e, r in pairs if r.memory_id],
            ch=ch,
            holder=HOLDS_VALUE,
        )
        pairs = [
            (e, r) for e, r in pairs if not r.memory_id or (r.memory_id, value_sha256(e)) in held
        ]
        if not pairs:
            return ""
        bulk_input = bulk_input.model_copy(update={"entries": [e for e, _r in pairs]})
        bulk_results = [r for _e, r in pairs]
        kept = {
            "entries": [e.model_dump(mode="json") for e in bulk_input.entries],
            "results": [r.model_dump(mode="json") for r in bulk_results],
        }
    # Bound for the auth the replay runs under: the worker's none, or the admin's
    # token when the ops op retries it.
    from server.auth.context import current_auth

    with read_filters_bound(current_auth(), scope):
        if failure.projection == "entity_vectors":
            replay = replace(failure, memory_keys=[e.memory_key for e in bulk_input.entries])
            with customer.attributed(
                replace(customer.attribution(), subject=await _writer(replay, ch=ch))
            ):
                await write_entity_vectors(bulk_input, bulk_results, get_embedder(), ch=ch)
        # entity_edges / entity_triples are plain MergeTree, one row per
        # observation: a replay that inserted and then failed to resolve would
        # count its rows again next pass. The failure's id is the dedup token.
        elif failure.projection == "entity_edges":
            await write_entity_edges(
                bulk_input,
                bulk_results,
                ch=ch,
                dedup_token=dedup_token,
                linked={(a, b) for a, b in failure.payload.get(EDGES_LINKED_PAIRS) or ()},
            )
        else:
            await _replay_triples(
                failure, bulk_input, bulk_results, kept, dedup_token=dedup_token, ch=ch
            )
    return ""


async def _replay_triples(
    failure: ProjectionFailureRow,
    bulk_input: MemoryBulkSetInput,
    bulk_results: list[_BulkSetResult],
    kept: dict[str, Any],
    *,
    dedup_token: str,
    ch: Any,
) -> None:
    """Replay a triples failure: insert the triples unless they landed, then repair."""
    from server.memory.app.projections import write_entity_triples

    landed = bool(failure.payload.get(TRIPLES_INSERTED_AT))
    try:
        await write_entity_triples(
            bulk_input,
            bulk_results,
            ch=ch,
            dedup_token=dedup_token,
            arrived_at=parse_iso_dt(failure.payload.get(TRIPLES_ARRIVED_AT) or ""),
            inserted_at=parse_iso_dt(failure.payload.get(TRIPLES_INSERTED_AT) or ""),
            repaired=_recorded_repairs(failure.payload),
        )
    except TriplesRepairFailed as e:
        # The closes this replay made ride the failure, for the next to finish.
        changes = repair_failure_payload(e)
        if landed:
            await _record_changes(failure, changes, ch=ch)
            raise
        # This replay inserted the triples (the entries it kept). One mutation records
        # that in the failure before anything can replay it, so no replay inserts them
        # again. They move to keys the build before does not read: it would insert them.
        changes[LANDED_ENTRIES] = kept["entries"]
        changes[LANDED_RESULTS] = kept["results"]
        await _update_payload(failure, changes, drop=("entries", "results"), ch=ch)
        raise


async def _record_changes(
    failure: ProjectionFailureRow, changes: dict[str, Any], *, ch: Any
) -> None:
    """Write `changes` into the failure's payload when any differs from what it holds."""
    # Stored as JSON: compare them as the next retry reads them.
    changes = json.loads(json.dumps(changes))
    if any(changes[k] != failure.payload.get(k) for k in changes):
        await _update_payload(failure, changes, ch=ch)


async def _update_payload(
    failure: ProjectionFailureRow,
    changes: dict[str, Any],
    *,
    drop: tuple[str, ...] = (),
    ch: Any,
) -> None:
    """Write `changes` into the failure's payload, without the keys in `drop`."""
    payload = {k: v for k, v in failure.payload.items() if k not in drop}
    payload.update(changes)
    if pg.enabled():
        job = failure.job
        if job is None:
            raise RuntimeError(f"projection failure {failure.failure_id} is not held by a run")
        await jobs.save(job, {**job.payload, "users": _by_user(payload)})
        return
    # Synchronous: the next retry reads the payload this one leaves.
    await ch.execute(
        """
        ALTER TABLE loom.memory_projection_failures
        UPDATE payload = {payload:String}
        WHERE org = {org:String}
          AND toString(failure_id) = {failure_id:String}
          AND status = 'active'
        SETTINGS mutations_sync = 2
        """,
        params={
            "org": failure.org,
            "failure_id": failure.failure_id,
            "payload": json.dumps(payload, sort_keys=True, default=str),
        },
    )


# The table's sort key and its columns' types: the boot copy's page order.
KEY = ("org", "namespace", "projection", "created_at", "failure_id")
_KEY_TYPES = ("String", "String", "String", "DateTime", "UUID")


def _carried_range(after: Sequence[str] | None, limit: int) -> tuple[str, dict[str, Any]]:
    """The source, filter, order and limit of a read of up to `limit` active and abandoned
    failures past the key `after`, in the table's key order, with its parameters. The
    status is read first (PREWHERE), so no text of a resolved row is."""
    where = ""
    params: dict[str, Any] = {"lim": int(limit)}
    if after is not None:
        where = f"WHERE {after_key_sql(KEY, _KEY_TYPES)}"
        params.update(after_key_params(after))
    return (
        "FROM loom.memory_projection_failures PREWHERE status IN ('active', 'abandoned') "
        f"{where} ORDER BY {', '.join(KEY)} LIMIT {{lim:UInt32}}",
        params,
    )


async def carried_sizes(ch: Any, after: Sequence[str] | None, limit: int) -> list[int]:
    """The bytes of text of up to `limit` active and abandoned failures past the key
    `after`, in the table's key order: the first read of a page of the copy the first
    boot under the Postgres authority makes (`projection_repair_boot`), which reads the
    lengths alone."""
    source, params = _carried_range(after, limit)
    rows = await ch.query_all(
        "SELECT length(payload) + length(error_message) "
        f"+ arraySum(k -> length(k), memory_keys) AS bytes {source}",
        params=params,
    )
    return [int(r["bytes"]) for r in rows]


async def carried_failures(
    ch: Any, after: Sequence[str] | None, limit: int
) -> list[dict[str, Any]]:
    """Up to `limit` active and abandoned failures past the key `after`, in the table's key
    order, whole: the second read of a copy page, of the failures its first read found
    fit. The id is read as stored: an alias of its text would shadow the column in the
    key's bound and order."""
    source, params = _carried_range(after, limit)
    rows = await ch.query_all(
        f"""
        SELECT
            failure_id,
            org,
            namespace,
            agent,
            projection,
            source_operation,
            source_resource_id,
            memory_keys,
            error_type,
            error_message,
            payload,
            status,
            created_at
        {source}
        """,
        params=params,
    )
    return [dict(r) for r in rows]


def carried_key(row: Mapping[str, Any]) -> list[str]:
    """A copied row's key (`KEY`) as text, in the spelling the reads bind."""
    created = to_naive_utc(row["created_at"]).strftime("%Y-%m-%d %H:%M:%S")
    return [created if c == "created_at" else str(row[c]) for c in KEY]


def carried_job(row: Mapping[str, Any]) -> jobs.Carried:
    """An active or abandoned failure as the copy carries it, at its enqueue time: active
    due now, or for one the repair leaves `OWED_GRACE_S`, once that has passed since it
    was written; abandoned failed, its reason as the job's error."""
    message, reason = str(row["error_message"]), ""
    if row["status"] == "abandoned":
        head, sep, tail = message.rpartition(ABANDONED_SEP)
        if sep:
            message, reason = head, tail
    job = _new_job({**row, "error_message": message}, intent=False)
    created = as_aware_utc(row["created_at"])
    if row["status"] == "abandoned":
        return jobs.Carried(job, "failed", created_at=created, last_error=reason)
    due = created + timedelta(seconds=OWED_GRACE_S) if row["projection"] in _GRACED else None
    return jobs.Carried(job, "ready", due_at=due, created_at=created)


async def clear_failures(
    ch: Any, namespaces: Collection[tuple[str, str]], users: Collection[tuple[str, str]]
) -> None:
    """Submit the delete of every failure but those in the `namespaces` or naming the
    `users` (each with its org) of an erasure not completed, which its own step deletes:
    the users as that step reads them, its writer or the user of a row a retirement names
    (`PAYLOAD_UID`). Not waited for: under the Postgres authority no path reads the table
    once the first boot copied the active and abandoned ones."""
    with governance_journal.not_journalled("store.settled"):
        await ch.execute(
            "ALTER TABLE loom.memory_projection_failures DELETE WHERE NOT ("
            "(org, namespace) IN {ns:Array(Tuple(String, String))} "
            "OR (org, JSONExtractString(payload, 'user_id')) IN {uid:Array(Tuple(String, String))} "
            "OR arrayExists(e -> has({uid:Array(Tuple(String, String))}, "
            "(org, JSONExtractString(e, 'user_id'))), JSONExtractArrayRaw(payload, 'retired'))"
            ") SETTINGS mutations_sync = 0",
            params={"ns": sorted(namespaces), "uid": sorted(users)},
        )

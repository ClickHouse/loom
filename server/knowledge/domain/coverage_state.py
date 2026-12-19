"""How current a source's copy is, as a read's coverage names it. Pure: no I/O.

A source reads `paused` while its assignment is paused, `unknown` when it has no sync
state or the state cannot be read, and `not_syncing` when its last turn failed or it needs
a person. A source a worker syncs is otherwise judged as its copies are
(`source_worker_schedule.source_freshness`): `current` after a verified turn within
`SILENT_SECONDS`, `not_syncing` past it. One Loom syncs itself reads `behind` or `current`
by how long ago it last synced against twice its pass interval. A source with no stamp is
never `current`: a worker's source then reads `unknown`, and one Loom syncs reads `behind`
while its first import runs. A status this build does not know reads `unknown`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Final, get_args

from server.core.read_envelope import SourceState
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import AssignedSourceRefused, assigned_config
from server.knowledge.domain.mcp_worker_source import WorkerFailure
from server.knowledge.domain.sources import (
    PASSED_STATUSES,
    KnowledgeSource,
    is_assigned,
    sync_of_state,
)

# A source as a read's coverage lists it: its state, when it last synced, and how long
# it may go without a sync before it stops reading `current`.
Judged = tuple[SourceState, datetime | None, int | None]

# The statuses a turn leaves when the source stopped syncing: a failure, one only a
# person ends (a refused credential, a revoked grant, a governance block), a worker
# source's read that its worker refused (`WorkerFailure`), a credential that no longer
# opens, or a worker source's owner whose account lapsed. The sync turns pass some
# statuses as text (`TurnResult.fail`); a unit test finds each one in one of the sets.
NOT_SYNCING_STATUSES: Final = frozenset(
    {
        schedule.FAILED,
        *schedule.NEEDS_PERSON,
        *get_args(WorkerFailure),
        "credential_invalid",
        "owner_unavailable",
    }
)
# The statuses of a source that still syncs, judged by the time since its last sync: a
# turn that did not fail (`PASSED_STATUSES`: none yet, ok, a recording its provider
# removed, a budget store that did not answer), one that ended without an error or is
# still importing, and one that waits out a rate limit.
SYNCING_STATUSES: Final = frozenset({*PASSED_STATUSES, *schedule.HEALTHY, "rate_limited"})
# What a worker's source reads, by `schedule.source_freshness`.
_WORKER_STATES: Final[dict[str, SourceState]] = {
    "unchanged": "current",
    "not_syncing": "not_syncing",
    "unknown": "unknown",
}


def source_state(
    src: KnowledgeSource,
    detail: dict[str, Any] | None,
    *,
    now: datetime,
    sync_interval_s: int,
    full_interval_s: int,
) -> Judged:
    """`src`'s state at `now`, when it last synced and its lag bound: how long it may go
    without a sync before it stops reading `current`. From its stored sync state
    `detail` (None when it has none or it could not be read). The first rule that
    matches decides: a paused assignment, a missing state, a worker's source by its last
    verified turn (bound `SILENT_SECONDS`, past which it reads `not_syncing`), a stopped
    status, a status this build does not know, then the time since the last sync
    against twice `sync_interval_s` (the bound, past which it reads `behind`).

    Every caller passes the source's whole schedule, `full_interval_s` (the full listing
    interval) beside `sync_interval_s`. No rule here reads it: a worker's source is
    bounded by the silence its copies are judged by, so its bound agrees with its
    state."""
    if _paused(src):
        return "paused", None, None
    if detail is None:
        return "unknown", None, None
    if is_assigned(src):
        freshness = schedule.source_freshness(detail, worker_copy_digest=None, now=now)
        verified = schedule.parsed_time(schedule.turn_state(detail).verified_at)
        return _WORKER_STATES[freshness], verified, schedule.SILENT_SECONDS
    shown = sync_of_state(detail)
    at = schedule.parsed_time(shown.get("last_synced_at"))
    status = shown.get("status", "")
    if status in NOT_SYNCING_STATUSES:
        return "not_syncing", at, None
    if status not in SYNCING_STATUSES:
        return "unknown", at, None
    bound = 2 * sync_interval_s
    if at is None or (now - at).total_seconds() > bound:
        return "behind", at, bound
    return "current", at, bound


def _paused(src: KnowledgeSource) -> bool:
    """Whether `src` is an assignment its administrator paused; a row whose assignment
    does not decode is not paused, and its state decides."""
    if not is_assigned(src) or src.worker_history is None:
        return False
    try:
        return assigned_config(src.worker_history.config_json).paused
    except AssignedSourceRefused:
        return False

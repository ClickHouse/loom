"""How current a source's copy is, as a read's coverage names it. Pure: no I/O.

A source reads `paused` while its assignment is paused, `unknown` when its sync state
is missing or cannot be read, and `not_syncing` when its last turn failed or it needs a
person. A source a worker syncs is otherwise judged as its copies are
(`source_worker_schedule.source_freshness`): `current` after a verified turn within
`SILENT_SECONDS`. One Loom syncs itself reads `behind` or `current` by how long ago it last
synced against twice its pass interval. A source with no stamp is never `current`: a
worker's source then reads `unknown`, and one Loom syncs reads `behind` while its first
import runs. A status this build does not know reads `unknown`.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Final

from server.core.datetimes import as_aware_utc
from server.core.read_envelope import SourceCoverage, SourceState
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import AssignedSourceRefused, assigned_config
from server.knowledge.domain.sources import KnowledgeSource, is_assigned, sync_shown

# The statuses a turn leaves when the source stopped syncing: a failure, a refused or
# revoked credential, a governance block, or an owner whose access lapsed.
NOT_SYNCING_STATUSES: Final = frozenset(
    {
        schedule.FAILED,
        schedule.NEEDS_RECONNECT,
        schedule.REVOKED,
        schedule.BLOCKED,
        "credential_invalid",
        "denied",
        "owner_unavailable",
        "unavailable",
    }
)
# The statuses of a source that still syncs: none yet, a turn that ended without an
# error, an import still listing, or a turn that waits out a rate limit.
SYNCING_STATUSES: Final = frozenset({"", schedule.OK, schedule.IMPORTING, "rate_limited"})
# What a worker's source reads, by `schedule.source_freshness`.
_WORKER_STATES: Final[dict[str, SourceState]] = {
    "unchanged": "current",
    "not_syncing": "not_syncing",
    "unknown": "unknown",
}


def source_state(
    src: KnowledgeSource,
    detail: str | None,
    *,
    now: datetime,
    sync_interval_s: int,
) -> SourceCoverage:
    """`src` as a read's coverage lists it, from its stored sync state `detail` (None
    when it has no state row) at `now`. The first rule that matches decides: a paused
    assignment, a missing or unreadable state, a worker's source by its last verified
    turn, a stopped status, a status this build does not know, then the time since the
    last sync against twice `sync_interval_s`. `lag_bound_s` is how long the source may
    go without a sync before it reads `behind`, or for a worker's source `not_syncing`
    (`SILENT_SECONDS`)."""

    def listed(
        state: SourceState, at: datetime | None = None, bound: int | None = None
    ) -> SourceCoverage:
        return SourceCoverage(
            name=src.name, kind=src.kind, state=state, last_synced_at=at, lag_bound_s=bound
        )

    if _paused(src):
        return listed("paused")
    if detail is None or (state := _parsed(detail)) is None:
        return listed("unknown")
    if is_assigned(src):
        freshness = schedule.source_freshness(state, worker_copy_digest=None, now=now)
        verified = _time(schedule.turn_state(state).verified_at)
        return listed(_WORKER_STATES[freshness], verified, schedule.SILENT_SECONDS)
    shown = sync_shown(src, detail)
    at = _time(shown.get("last_synced_at"))
    status = shown.get("status", "")
    if status in NOT_SYNCING_STATUSES:
        return listed("not_syncing", at)
    if status not in SYNCING_STATUSES:
        return listed("unknown", at)
    bound = 2 * sync_interval_s
    if at is None or (now - at).total_seconds() > bound:
        return listed("behind", at, bound)
    return listed("current", at, bound)


def _paused(src: KnowledgeSource) -> bool:
    """Whether `src` is an assignment its administrator paused; a row whose assignment
    does not decode is not paused, and its state decides."""
    if not is_assigned(src) or src.worker_history is None:
        return False
    try:
        return assigned_config(src.worker_history.config_json).paused
    except AssignedSourceRefused:
        return False


def _parsed(detail: str) -> dict[str, Any] | None:
    """The stored state as an object; None for text that is no JSON object."""
    try:
        state = json.loads(detail)
    except (ValueError, RecursionError):
        return None
    return state if isinstance(state, dict) else None


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return as_aware_utc(datetime.fromisoformat(value))
    except ValueError:
        return None

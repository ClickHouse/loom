"""The automatic clean-up: once a day, in each namespace an admin turned it on for
(`clean_up_auto`), expire up to 50 of the memories the clean-up report lists as misleading,
or as misleading and as unused.

It takes only what a machine captured, never a memory a person wrote or changed, and no
memory twice: the version it writes carries a tag only the server sets, so a memory whose
expiry was undone stays. The audit row is written first and names every memory of the turn
with the report's reason, so nothing expires unrecorded. A memory that changed in between, or
whose write failed, is left as it is, and its entry keeps the next passes off it while the
entry counts.

A pass takes one page of namespaces after the one the last pass stopped at, each under its
lease, and holds until every live replica keeps the tag. One that leaves namespaces to the
next is followed by it after `memory_clean_up_behind_interval_s`, so each still has its turn
once a day. A namespace that removes memories by age is left alone. The expiry sweep deletes
what expired, and `memory.restore` brings it back for 14 days
(docs/features/memory/retention-and-erasure.md)."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import timedelta
from typing import Any, Final

import server.memory.store as memory_repo
from server.core import org_registry
from server.core.ch import get_client, sequential_reads
from server.core.datetimes import as_aware_utc, naive_utc_now, utc_now
from server.core.leases import LeaseBusy, cluster_lease
from server.core.shielded import finish_cleanup
from server.identity.app import restricted_access
from server.identity.domain.clean_up import CleanUpAuto, clean_up_auto_of
from server.insights.app.audit import namespace_events
from server.memory.app import apply, clean_up, curator_gates, past_time, private_notes
from server.memory.app.auto_resolution import (
    CLEAN_UP_MISLEADING,
    CLEAN_UP_UNUSED,
    EVENT_TYPE,
    record_auto_supersessions,
    retired_entry,
    retirements_in,
)
from server.memory.app.expiry import FailedMirrors
from server.memory.app.provenance import acting_as
from server.memory.domain.clean_up import Group, reason_of, takeable
from server.memory.domain.protection import MemoryProtectedError
from server.memory.domain.record_kinds import CLEAN_UP_TAKEN
from server.memory.store import pg_held_admission
from server.memory.store.clean_up import clean_up_namespaces
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.rows import MemoryRow
from server.workers import pass_context

log = logging.getLogger(__name__)

WORKER: Final = "memory_clean_up"
DAILY_MAX: Final = 50  # not a setting: the number the docs and the dashboard state
_NAMESPACES: Final = 500  # not a setting: a page; the next pass continues after it
_REPORT_S: Final = 30.0  # not a setting: a pass can wait for a statement a caller cannot
# The longest turn, the report's statements and fifty writes: no namespace is started with
# less of the pass left.
_TURN_S: Final = 150.0  # not a setting: a sixth of the pass deadline
# not a setting: how long an entry keeps its memory from being taken again
_ENTRY_DAYS: Final = 30
# Past what `DAILY_MAX` entries a day make in that time, one entry an audit row.
_ENTRY_ROWS: Final = (_ENTRY_DAYS + 2) * DAILY_MAX

_GROUPS: Final[Mapping[CleanUpAuto, tuple[Group, ...]]] = {
    "misleading": ("misleading",),
    "misleading_and_unused": ("misleading", "unused"),
}
_REASONS: Final[Mapping[Group, str]] = {
    "misleading": CLEAN_UP_MISLEADING,
    "unused": CLEAN_UP_UNUSED,
}


async def run() -> dict[str, int]:
    """One pass: the `namespaces` it took, the memories it `expired`, those that `moved`
    before their write, the namespaces with a retention window (`skipped_retention`) and
    the namespaces and memories that `failed`."""
    done = dict.fromkeys(("namespaces", "expired", "moved", "skipped_retention", "failed"), 0)
    if not await private_notes.ready():  # an older build drops the tag at its next write
        return done
    refused = await org_registry.work_refused()
    if refused is None:  # a shut cell gate: nothing may be taken
        return done
    after = pass_context.resume_pair() or ("", "")
    # One past the page tells whether another follows.
    page = await clean_up_namespaces(after, limit=_NAMESPACES + 1, refused=refused)
    more = len(page) > _NAMESPACES
    for org, namespace, stored in page[:_NAMESPACES]:
        pass_context.check_stop()
        if pass_context.time_left() < _TURN_S:
            more = True
            break
        groups = _GROUPS.get(clean_up_auto_of(stored))
        if groups and org_registry.takes_work(org, refused):
            try:
                async with cluster_lease(f"memory-clean-up/{org}/{namespace}", ttl_s=_TURN_S):
                    with acting_as(f"worker:{WORKER}"):
                        await _turn(org, namespace, groups, done)
            except LeaseBusy:
                pass  # another pass is in the namespace
            except Exception as e:  # noqa: BLE001 — one namespace must not stop the others
                done["failed"] += 1
                log.warning("memory_clean_up: %s/%s failed: %s", org, namespace, e)
                pass_context.note_failure(e, "namespace")
        pass_context.set_cursor(json.dumps([org, namespace]))
    if more:
        # A namespace that failed held back none after it.
        pass_context.mark_behind(despite_failures=True)
    else:
        pass_context.set_cursor(json.dumps(["", ""]))
        if after != ("", ""):
            # A round of several passes: a sooner retry would run all of it again without
            # backing off, since its clean passes reset the failure streak.
            pass_context.skip_partial_retry()
    return done


async def _turn(org: str, namespace: str, groups: tuple[Group, ...], done: dict[str, int]) -> None:
    """One namespace's turn, under its lease."""
    done["namespaces"] += 1
    if await past_time.window_days(org, namespace) is not None:
        done["skipped_retention"] += 1
        return
    served = await curator_gates.served(org, namespace)
    if not served:
        return
    if served == curator_gates.RESTRICTED:
        await restricted_access.note_worker_access(WORKER, org=org, namespace=namespace)
    entered, left = await _entered(org, namespace)
    if left <= 0:
        return
    found = await clean_up.report(org, namespace, groups, limit_s=_REPORT_S, only_takeable=True)
    for group in groups:
        if left <= 0:
            break
        rows = [r for r in found.rows[group] if r.memory_id not in entered]
        listed, _ = await clean_up.standing(org, namespace, group, rows, left, takes=takeable)
        taken = [(head, reason_of(group, row)) for row, head in listed]
        if not await record_auto_supersessions(
            org=org,
            namespace=namespace,
            retired=[retired_entry(head, detail=why) for head, why in taken],
            reason=_REASONS[group],
        ):
            raise RuntimeError("the audit row was not written, so nothing was expired")
        failed = FailedMirrors(f"worker.{WORKER}")
        try:
            for head, why in taken:
                try:
                    done["expired" if await _expire(head, why, failed) else "moved"] += 1
                except Exception as e:  # noqa: BLE001 — the rest of the recorded turn still expires
                    done["failed"] += 1
                    log.warning("memory_clean_up: %s was not expired: %s", head.memory_id, e)
                    pass_context.note_failure(e, "memory")
        finally:
            # Once for the group's expiries, to its end through a cancellation.
            await finish_cleanup(failed.record(), name=f"worker.{WORKER}.mirror_failures")
        left -= len(taken)
    if found.unread:
        raise RuntimeError(f"the report could not read {' and '.join(found.unread)}")


async def _entered(org: str, namespace: str) -> tuple[set[str], int]:
    """The memories the clean-up's audit rows of the last days name, and how many more it
    may take today (UTC)."""
    now = utc_now()
    with sequential_reads():
        records = await namespace_events(
            org,
            namespace,
            EVENT_TYPE,
            since=now - timedelta(days=_ENTRY_DAYS),
            cursor=None,
            limit=_ENTRY_ROWS,
            reasons=tuple(_REASONS.values()),
        )
    entries = [e for r in records for e in retirements_in(r.ts, r.subject)]
    today = sum(as_aware_utc(e.ts).date() == now.date() for e in entries)
    return {e.memory_id for e in entries}, DAILY_MAX - today


async def _expire(head: MemoryRow, why: str, failed: FailedMirrors) -> bool:
    """Expire `head` now with the tag that keeps later passes off it; False when it changed
    since it was read. A failed search mirror goes to `failed`."""
    version = memory_repo.version_over(head)
    change: dict[str, Any] = {"tags": [*head.tags, CLEAN_UP_TAKEN], "expires_at": naive_utc_now()}
    row = memory_repo.build_memory_version_row(
        head, version=version, on_expire="tombstone", expire_reason=why, **change
    )
    try:
        # The pass picks its heads by what they hold: had a write held over one committed
        # first, the pass would have left it, so the write keeps the expiry it kept.
        with pg_held_admission.applying_expiry():
            await memory_repo.insert_versions_over_heads([row], [head], ch=get_client(), exact=True)
    except (AdmissionContendedError, MemoryProtectedError):
        return False
    await apply.mirror(head, version=version, failed=failed, **change)
    return True

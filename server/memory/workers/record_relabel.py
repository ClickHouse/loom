"""The record relabel worker: under the Postgres authority, sends each record head again
once whose projection carries another label than its writer's row or than the label the
head stores (docs/architecture/labels.md). A head that stores no published label, which a
build before that column wrote, takes the label its projection shows at its version when
that is its writer's row's.

A version published before the build that labels record versions carries the defaults, and
one published before its writer's row took or lost a removal carries the label it had then;
the reads of the projection that do not check the head judge the record by them (labels.md,
"Every rewrite carries them"). The walk starts once no process below
`records_boot.RECORD_LABELS_MIGRATION` can still publish: the newest beat of one, which
`instances.read_below` keeps after the process is gone, is older than a live window and the
shutdown drain. A publisher below it would send a relabelled row again with the defaults,
and a job it enqueued carries none. The pass that starts it records the time on Postgres's
clock (`since`), and a later pass that finds a beat of such a process after that time
deletes the walk's record, so the walk starts again from the first head once no such
process can still publish; the pass that would mark the walk passed checks once more. Each
pass reads pages of heads in (org, namespace, record id) order from the cursor of the
walk's record in `loom.mode_step_passes` (`records_boot.RELABEL_STEP`), sends again each
head whose active version differs and stores the label of each that stores none whose
version does not (`records_boot.relabel_page`), and records the cursor after each page,
until too little of the pass is left for another. The heads of an org that takes no work,
or that holds a `record.publish` job enqueued before `since`, are skipped and the org kept
in the cursor; once the round has read its last head, each such org is walked alone once it
takes work and holds no such job, or dropped once it is deleting, deleted or holds no head
(`records_boot.next_round`). The pass that finds no org left marks the record passed, and
from then on a pass reads nothing. A restarted pass goes on from the recorded cursor, and a
page read twice sends only a head whose row still differs and stores only on a head that
still stores no label, so a page that fails in a way a retry may pass is read once more
while the pass has room. A shut cell gate holds the walk where it is.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import timedelta
from typing import Any, Final

from server.core import ch_errors, instances, mode_steps, org_registry
from server.core.ch import get_client, set_query_tag
from server.core.error_summary import error_summary
from server.memory.app import records_boot
from server.memory.store import records_copy
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "record_relabel"
# A page starts only with this much of the pass left: a Postgres read of its heads and one
# of their orgs' older jobs, then two more, a ClickHouse read and up to two transactions
# for each namespace of its `records_copy.RELABEL_PAGE` heads.
# not a setting: room for one page, which the page's size bounds
_PAGE_ROOM_S: Final = 60.0

# Whether this process found the walk passed: a passed walk stays passed, so its record is
# read once a process.
_passed = False


async def run_pass() -> dict[str, Any]:
    """One pass: nothing once the walk has passed; else the walk from its recorded cursor
    (`_walk`)."""
    global _passed
    if _passed:
        pass_context.mark_idle()
        return {}
    set_query_tag(f"worker.{WORKER}")
    recorded, passed_at = await mode_steps.recorded(records_boot.RELABEL_STEP)
    if passed_at is not None:
        _passed = True
        pass_context.mark_idle()
        return {}
    with record_pass(WORKER) as rec:
        rec.outcome = await _walk(recorded)
    return rec.outcome


async def _walk(recorded: dict[str, Any] | None) -> dict[str, Any]:
    """The walk from the cursor `recorded`, None before the pass that starts it (`_started`),
    while the cell gate is open (`_rounds`). It starts once no process below the record
    labels can still publish (`_older_build_margin_s` after its newest beat), and its
    record is deleted, so that it starts again, once such a process beat after it started."""
    if recorded is None:
        age_ms = await _below_age_ms()
        if age_ms / 1000 <= _older_build_margin_s():
            return {"waiting": "a process may publish record versions without their label"}
        cursor = await _started()
    else:
        cursor = records_boot.RelabelCursor(**recorded)
        if await _restarted(cursor):
            return {"restarted": 1}
    refused = await org_registry.work_refused()
    if refused is None:
        return {"waiting": "cell_gate"}
    return await _rounds(cursor, refused)


async def _below_age_ms() -> int:
    """The milliseconds since the newest beat of a process below the record labels, kept
    for good (`instances.read_below`)."""
    age_ms, _live = await instances.read_below(get_client(), records_boot.RECORD_LABELS_MIGRATION)
    return age_ms


async def _restarted(cursor: records_boot.RelabelCursor) -> bool:
    """Whether a process below the record labels beat after the walk of `cursor` started,
    its record then deleted so that the walk starts again from the first head. The beat is
    kept, so every later check, on any process, finds it too."""
    age_ms = await _below_age_ms()
    # The clock is read after the age, so the beat's time comes out late, never early.
    if await records_copy.clock() - timedelta(milliseconds=age_ms) <= cursor.started:
        return False
    await mode_steps.forget(records_boot.RELABEL_STEP)
    log.warning(
        "record relabel: a process below migration %d beat after the walk started; "
        "the walk starts again from the first head",
        records_boot.RECORD_LABELS_MIGRATION,
    )
    return True


def _older_build_margin_s() -> float:
    """How long after its last beat a process may still publish or enqueue: a live window
    while its beats fail, then the shutdown drain after its stop beat."""
    return instances.live_window_s() + instances.SHUTDOWN_DRAIN_BUDGET_S


async def _started() -> records_boot.RelabelCursor:
    """The walk's first cursor, recorded: before the first head, and stamped with the
    present time on Postgres's clock, which the jobs an older build enqueued are older
    than."""
    since = (await records_copy.clock()).isoformat()
    cursor = records_boot.RelabelCursor(since, list(records_copy.HEADS_START), [])
    await mode_steps.advance(records_boot.RELABEL_STEP, cursor._asdict())
    return cursor


async def _rounds(cursor: records_boot.RelabelCursor, refused: list[str]) -> dict[str, Any]:
    """The pages past `cursor` while the pass has room for one: the cursor recorded after
    each page that moved it, the next round taken once a round has read each of its heads
    (`records_boot.next_round`), and the walk marked passed once no org is left to walk.
    Counts the heads read, sent again, given a published label and skipped."""
    global _passed
    done: Counter[str] = Counter()
    while pass_context.time_left() > _PAGE_ROOM_S:
        pass_context.check_stop()
        if cursor.after is None:
            following = await records_boot.next_round(cursor, refused)
            if following is None:
                # A pass that started before such a beat, or a deposed leader's, would
                # otherwise mark passed a walk another pass restarted.
                if await _restarted(cursor):
                    return {**done, "restarted": 1}
                await mode_steps.mark_passed(records_boot.RELABEL_STEP)
                _passed = True
                log.info(
                    "record relabel: every head read; %d sent again and %d given a "
                    "published label this pass",
                    done["sent"],
                    done["stored"],
                )
                return {**done, "passed": 1}
            cursor = await _moved(cursor, following)
            if cursor.after is None:
                # No org left to walk takes work and holds no older job now: a later
                # pass asks again.
                return {**done, "pending_orgs": len(cursor.skipped)}
            continue
        page = await _page(cursor.after, refused, cursor)
        done.update(heads=page.read, sent=page.sent, stored=page.stored, skipped=page.skipped)
        cursor = await _moved(cursor, cursor.past(page))
        if page.held:
            return {**done, "held": 1}
    return dict(done)


async def _moved(
    cursor: records_boot.RelabelCursor, following: records_boot.RelabelCursor
) -> records_boot.RelabelCursor:
    """`following`, recorded when it differs from `cursor`."""
    if following != cursor:
        await mode_steps.advance(records_boot.RELABEL_STEP, following._asdict())
    return following


async def _page(
    after: list[str], refused: list[str], cursor: records_boot.RelabelCursor
) -> records_boot.RelabelPage:
    """`records_boot.relabel_page` past `after` in `cursor`'s round, read once more after a
    failure a retry may pass (`ch_errors.retry_may_pass`) while the pass has room for
    another page."""
    since, only = cursor.started, cursor.org
    try:
        return await records_boot.relabel_page(
            after, refused, since=since, ch=get_client(), only=only
        )
    except Exception as e:  # raised again unless a retry may pass it
        if not ch_errors.retry_may_pass(e) or pass_context.time_left() <= _PAGE_ROOM_S:
            raise
        log.warning("record relabel: a page failed, read once more: %s", error_summary(e))
    return await records_boot.relabel_page(after, refused, since=since, ch=get_client(), only=only)

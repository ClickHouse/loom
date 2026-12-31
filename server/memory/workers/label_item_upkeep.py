"""The label item upkeep worker: every 5 minutes, one pass that finds the per-item label sets
whose items left Loom, so the worklist lists the rows that carry them to the people who may
delete them (docs/architecture/labels.md, "When items leave").

Each pass walks the label sets that carry items, org by org and within an org in the key
order of the store that keeps them (`store.label_item_upkeep.carried_sets`), a page of
`store.PAGE` sets at a time, ending before the set whose items would pass
`store.PAGE_ITEMS` (a page keeps its first set). A page's sets are checked together
(`items_gone.check_sets`): a set an item of which left Loom (its mirror, document or
source removed, or an item lost to an erasure) is stored as gone, and one stored as gone
whose items each have a list again as back; a set whose state did not change writes
nothing, and neither does one of a shadow an erasure unfinished since the page was read
may reach. Once an org's walk reaches its last set, the sets stored as gone that are no
longer live are stored as back, a page of `store.STORED_MAX` at a time from the first
(`items_gone.clear_stale`). The pass's place, the org and the last set checked, is its
resume cursor: a pass cut short, or past its time, leaves the rest to the next pass, which
goes on from there, and a whole walk of every org starts again at the first. A pass whose
time runs out among the stale sets leaves its place at the org's last set, so the next
pass reads them again from the first.

The worker decides no read: the read check refuses a row whose items left whether or not
a pass has reached its set, and serves it again once the item is shared again. It stores
ids alone and changes no row. A page that cannot be read or checked is tried once more
while the pass has room for it, as a transient failure clears; an org whose page fails
twice is left for the next walk while the pass goes on with the next org, and its stale
sets wait for the same. An org that takes no work (`org_registry.takes_work`) is skipped,
and while the cell gate is shut nothing is checked. Nothing is checked either until every
live replica runs the migration that made `loom.label_items_gone`
(`store.GONE_MIGRATION`): an older build's namespace erasure has no step for the table, so
a row written meanwhile would outlive the namespace it names.
"""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any, Final

from server.auth import machines
from server.core import org_registry
from server.core.ch import get_client, set_query_tag
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.memory.app import items_gone
from server.memory.store import label_item_upkeep as store
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "label_item_upkeep"
# A page's reads: its item sets, the items' mirrors, sources and documents, the stored
# states and, when one changed, the erasure ledger, then one write; a page of stale sets
# reads the stored sets, their label sets and the ledger, then writes once. A page, or a
# second try of one, is started only with room for them.
# not a setting: room for one page's statements, which the pass's time bounds as a whole
_PAGE_ROOM_SECONDS: Final = 30.0
# Where a walk starts in an org: before its first set.
_START: Final = ("", 0)


async def run_pass() -> dict[str, Any]:
    """One pass; its outcome is what `_pass` counted. A pass that found no set is idle,
    and one that left sets to the next pass is behind."""
    with record_pass(WORKER) as rec:
        set_query_tag(WORKER)
        done = rec.outcome = await _pass()
        if not done.get("checked"):
            pass_context.mark_idle()
        elif done.get("left"):
            pass_context.mark_behind()
    return done


def resume_place() -> tuple[str, tuple[str, int]] | None:
    """The org and the last (shadow, label set id) checked that the last pass left as its
    cursor; None when it left none, or a cursor of another shape."""
    try:
        cursor = json.loads(pass_context.resume_cursor() or "null")
    except ValueError:
        return None
    if not isinstance(cursor, list) or len(cursor) != 3:
        return None
    org, shadow, set_id = cursor
    if not (isinstance(org, str) and isinstance(shadow, str) and isinstance(set_id, int)):
        return None
    return org, (shadow, set_id)


def _leave(org: str, after: tuple[str, int]) -> None:
    pass_context.set_cursor(json.dumps([org, after[0], after[1]], separators=(",", ":")))


async def _pass() -> dict[str, Any]:
    """Walk each org's sets from the cursor. `left` is 1 when the pass stopped before the
    walk's end; `stopped` counts the orgs whose page failed."""
    if not await machines.fleet_at(get_client(), store.GONE_MIGRATION):
        return {"idle": "rollout"}
    refused = await org_registry.work_refused()
    if refused is None:
        return {"idle": "cell_gate"}
    orgs = await store.orgs(refused=refused)
    place = resume_place()
    first, after = place if place is not None else ("", _START)
    todo = [o for o in orgs if o >= first]
    totals: Counter[str] = Counter()
    for org in todo:
        start = after if org == first else _START
        if not org_registry.takes_work(org, refused):
            if org_registry.gate_shut():
                _leave(org, start)  # the gate shut mid-walk: the next pass goes on from here
                totals["left"] = 1
                break
            continue
        if not await _walk(org, start, totals):
            totals["left"] = 1
            break
    else:
        # The walk reached the last org: the next pass starts a new one.
        pass_context.set_cursor("")
    if totals["gone"] or totals["back"]:
        log.info(
            "label item upkeep: %d sets checked, %d gone, %d back",
            totals["checked"],
            totals["gone"],
            totals["back"],
        )
    return {"orgs": len(todo), **dict.fromkeys(("checked", "gone", "back"), 0), **totals}


async def _walk(org: str, after: tuple[str, int], totals: Counter[str]) -> bool:
    """Check the org's sets after `after`, a page at a time, then clear its stale sets.
    False when the pass's time ran out first, its place left as the cursor; True when the
    org is done, or was left for the next walk after a read or check that failed twice. A
    stop asked for between pages raises `PassStopped`, its place left as the cursor."""
    while True:
        _leave(org, after)
        if not _room():
            return False
        checked = await _twice(org, "stopped at a page", partial(_check_page, org, after))
        if checked is None:
            totals["stopped"] += 1
            return True
        page, last, found = checked
        totals.update(found)
        if page:
            after = (page[-1].shadow, page[-1].label_set_id)
        if last:
            break
    # The stale sets, a page at a time from the first stored as gone. The cursor is the
    # org's last set, so a pass that runs out of time here reads them again.
    _leave(org, after)
    stored: tuple[str, int] | None = _START
    while stored is not None:
        if not _room():
            return False
        cleared = await _twice(org, "stale sets left", partial(items_gone.clear_stale, org, stored))
        if cleared is None:
            return True
        back, stored = cleared
        totals["back"] += back
    return True


async def _check_page(
    org: str, after: tuple[str, int]
) -> tuple[list[store.CarriedSet], bool, Counter[str]]:
    """The org's page of sets after `after` (`_within_items`), whether it holds the org's
    last set, and what its check counted."""
    since = int(time.time())
    read = await store.carried_sets(org, after, store.PAGE)
    page = _within_items(read)
    # A short read ends the org's walk, unless the cut left some of it unchecked.
    last = len(read) < store.PAGE and len(page) == len(read)
    return page, last, await items_gone.check_sets(org, page, since)


def _within_items(sets: list[store.CarriedSet]) -> list[store.CarriedSet]:
    """The first of `sets` whose items fit `store.PAGE_ITEMS` together, the first set
    whatever it counts: a page's item reads stay bounded however many items its sets
    carry."""
    total = 0
    for n, s in enumerate(sets):
        total += s.item_count
        if n and total > store.PAGE_ITEMS:
            return sets[:n]
    return sets


def _room() -> bool:
    """Whether the pass has room for one more page. A stop asked for raises `PassStopped`."""
    pass_context.check_stop()
    return pass_context.time_left() >= _PAGE_ROOM_SECONDS


async def _twice[T](org: str, what: str, step: Callable[[], Awaitable[T]]) -> T | None:
    """What `step` answers, tried once more when it fails and the pass has room for it, as a
    transient failure clears; None, logged under `what` and noted as a failed leg of the
    pass, when neither try answers. A stop asked for before the second raises
    `PassStopped`."""
    try:
        return await step()
    except Exception as e:  # noqa: BLE001 — tried once more below while the pass has room
        failed: Exception = e
    if _room():
        try:
            return await step()
        except Exception as e:  # noqa: BLE001 — one org's failure must not stop the others'
            failed = e
    log.warning("label item upkeep of org %s %s: %s", log_value(org), what, error_summary(failed))
    pass_context.note_failure(failed, "label item upkeep")
    return None

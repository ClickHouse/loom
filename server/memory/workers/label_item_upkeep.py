"""The label item upkeep worker: every 5 minutes, one pass that finds the per-item label sets
whose items left Loom, so the worklist lists the rows that carry them to the people who may
delete them (docs/architecture/labels.md, "When items leave").

Each pass walks the label sets that carry items, org by org and within an org in the key
order of the store that keeps them (`store.label_item_upkeep.carried_sets`), a page of
`store.PAGE` sets at a time. A page's sets are checked together (`items_gone.check_sets`):
a set an item of which left Loom (its mirror, document or source removed, or an item lost
to an erasure) is stored as gone, and one stored as gone whose items each have a list again
as back; a set whose state did not change writes nothing. Once an org's walk reaches its
last set, the sets stored as gone that are no longer live are stored as back
(`items_gone.clear_stale`). The pass's place, the org and the last set checked, is its
resume cursor: a pass cut short, or past its time, leaves the rest to the next pass, which
goes on from there, and a whole walk of every org starts again at the first.

The worker decides no read: the read check refuses a row whose items left whether or not
a pass has reached its set, and serves it again once the item is shared again. It stores
ids alone and changes no row. An org whose page cannot be read or checked is left for the
next pass while the pass goes on with the next org; an org that takes no work
(`org_registry.takes_work`) is skipped, and while the cell gate is shut nothing is checked.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from typing import Any, Final

from server.core import org_registry
from server.core.ch import set_query_tag
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.memory.app import items_gone
from server.memory.store import label_item_upkeep as store
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "label_item_upkeep"
# A page's reads: its item sets, the items' mirrors, sources and documents, the stored
# states, then one write; a page is started only with room for them.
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
    org is done, or was left for the next pass after a failed read or check. A stop asked
    for between pages raises `PassStopped`, its place left as the cursor."""
    while True:
        _leave(org, after)
        pass_context.check_stop()
        if pass_context.time_left() < _PAGE_ROOM_SECONDS:
            return False
        try:
            page = await store.carried_sets(org, after, store.PAGE)
            totals.update(await items_gone.check_sets(org, page))
        except Exception as e:  # noqa: BLE001 — one org's failure must not stop the others'
            log.warning(
                "label item upkeep of org %s stopped at a page: %s",
                log_value(org),
                error_summary(e),
            )
            pass_context.note_failure(e, "label item upkeep")
            totals["stopped"] += 1
            return True
        if page:
            after = (page[-1].shadow, page[-1].label_set_id)
        if len(page) < store.PAGE:
            break
    try:
        totals["back"] += await items_gone.clear_stale(org)
    except Exception as e:  # noqa: BLE001 — the stale sets wait for the org's next walk
        log.warning(
            "label item upkeep of org %s: stale sets left: %s", log_value(org), error_summary(e)
        )
        pass_context.note_failure(e, "label item upkeep")
    return True

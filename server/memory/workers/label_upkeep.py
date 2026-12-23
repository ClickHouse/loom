"""The label upkeep worker: every 5 minutes, one pass that recounts the label removal
summary (docs/architecture/labels.md).

A summary entry says the rows of a target carry `<namespace>#<incarnation>:<rule>` in
`reach_removed`. Its `est_rows` is a planning estimate and `cleared` says a count found no
row; neither decides a read, whose predicate applies every entry that lapsed, cleared or
not. Each pass takes, per org, the entries due a count (`label_removals.candidates`):
those no count has estimated yet, and those last counted a day ago or more. The rows of
each target that carry each of its entries are counted (`count_carriers`), and every
counted entry is written back whole: cleared at no row, live with its count otherwise. A
cleared entry that rows carry again is re-opened. Once a day per target, the entries its
rows carry and the summary lacks are added with their counts. Each re-opened or added
entry is counted in `loom.labels.summary_repaired`.

A count that fails or runs past its time leaves the target's entries as they were and
the pass goes on with the next target. A pass starts no target once too little of its
time is left; what is left is due at the next pass.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import timedelta
from typing import Any, Final, get_args

from server.core import org_registry
from server.core.ch import set_query_tag
from server.core.datetimes import naive_utc_now
from server.core.error_summary import error_summary
from server.core.label_scope import RemovalRule
from server.core.logging_config import log_value
from server.memory.store import label_removals as store
from server.memory.store.label_removals import SummaryEntry
from server.observability.metrics import record_label_summary_repaired
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER: Final = "label_upkeep"
# Who an entry the recount adds was written by: the worker, never a principal.
ACTOR: Final = "process:label-upkeep"
# A count reads up to one statement a table at two minutes each; a target is started
# only with this much of the pass left.
_TARGET_ROOM_SECONDS: Final = 240.0
_RULES: Final = frozenset(get_args(RemovalRule))
_DAY: Final = timedelta(days=1)


async def run_pass() -> dict[str, Any]:
    """One pass; its outcome is what `_pass` counted. A pass that counted nothing is idle."""
    set_query_tag("label_upkeep.recount")
    with record_pass(WORKER) as rec:
        done = rec.outcome = await _pass()
        if not done.get("entries"):
            pass_context.mark_idle()
        elif done.get("left"):
            pass_context.mark_behind()
    return done


async def _pass() -> dict[str, Any]:
    """Recount each org's due entries. `left` counts the orgs not reached and the orgs
    with more entries due than one pass counts."""
    refused = await org_registry.work_refused()
    if refused is None:
        return {"idle": "cell_gate"}
    totals: Counter[str] = Counter()
    orgs = await store.orgs(refused=refused)
    for i, org in enumerate(orgs):
        pass_context.check_stop()
        if pass_context.time_left() < _TARGET_ROOM_SECONDS:
            totals["left"] += len(orgs) - i
            break
        if not org_registry.takes_work(org, refused):
            continue
        totals.update(await recount_pass(org))
    if totals["entries"] or totals["stopped"]:
        log.info(
            "label summary recount: %d entries, %d cleared, %d repaired",
            totals["entries"],
            totals["cleared"],
            totals["repaired"],
        )
    return {"orgs": len(orgs), **dict.fromkeys(("entries", "cleared", "repaired"), 0), **totals}


async def recount_pass(org: str) -> Counter[str]:
    """Count and write back the org's entries due a count, target by target: `entries`
    written, `cleared` newly cleared, `repaired` re-opened or added, `stopped` targets
    whose count failed, `left` 1 when more entries are due than one pass counts."""
    set_query_tag("label_upkeep.recount")
    out: Counter[str] = Counter()
    due = await store.candidates(org)
    out["left"] = int(len(due) >= store.RECOUNT_ENTRIES_PER_PASS)
    by_target: dict[str, list[SummaryEntry]] = defaultdict(list)
    for e in due:
        by_target[e.target].append(e)
    day_ago = naive_utc_now() - _DAY
    for target, entries in sorted(by_target.items()):
        pass_context.check_stop()
        if pass_context.time_left() < _TARGET_ROOM_SECONDS:
            out["left"] = 1
            break
        try:
            # A target with an entry a day old is due its daily check for missing ones.
            held = None
            if any(e.counted_at < day_ago for e in entries):
                held = await store.target_entries(org, target, cap=store.CARRIED_MAX)
            out.update(await _recount(org, target, entries, held=held))
        except Exception as e:  # noqa: BLE001 — one target's count must not stop the others'
            out["stopped"] += 1
            log.warning(
                "label summary recount of %s stopped; entries left as they were: %s",
                log_value(target),
                error_summary(e),
            )
    return out


async def rebuild_target(org: str, target: str) -> Counter[str]:
    """Recount every entry the summary holds for `target` and every one its rows carry,
    with no bound on the entries. Raises when a count fails, with nothing written."""
    set_query_tag("label_upkeep.rebuild")
    held = await store.target_entries(org, target, cap=store.CARRIED_MAX)
    return await _recount(org, target, held, held=held)


async def _recount(
    org: str,
    target: str,
    entries: list[SummaryEntry],
    *,
    held: list[SummaryEntry] | None = None,
) -> Counter[str]:
    """Count `entries` of `target` and, given `held` (every entry the summary holds for
    it), the entries its rows carry that the summary lacks; then write each counted entry
    back."""
    missing: list[SummaryEntry] = []
    if held is not None:
        known = {e.entry for e in held} | {e.entry for e in entries}
        missing = list(_parsed(target, await store.distinct_carried(org, target) - known))
    counts = await store.count_carriers(org, target, [e.entry for e in [*entries, *missing]])
    now = naive_utc_now()
    out: Counter[str] = Counter()
    written: list[SummaryEntry] = []
    for e in entries:
        n = counts.get(e.entry, 0)
        written.append(store.counted(e, n, now=now))
        out["cleared"] += int(n == 0 and not e.cleared)
        out["repaired"] += int(n > 0 and e.cleared)
    for e in missing:
        n = counts.get(e.entry, 0)
        if n > 0:
            written.append(store.counted(e, n, now=now))
            out["repaired"] += 1
    await store.write_entries(org, written)
    out["entries"] += len(written)
    record_label_summary_repaired(out["repaired"])
    return out


def _parsed(target: str, entries: Iterable[str]) -> Iterable[SummaryEntry]:
    """Each of `entries` (`<namespace>#<incarnation>:<rule>`) as a new entry of `target`;
    text of another shape is no removal and is left out."""
    now = naive_utc_now()
    for text in sorted(entries):
        holder, _, rule = text.rpartition(":")
        namespace, _, incarnation = holder.rpartition("#")
        if namespace and incarnation.isdigit() and rule in _RULES:
            yield SummaryEntry(target, namespace, int(incarnation), rule, 0, False, now, ACTOR)

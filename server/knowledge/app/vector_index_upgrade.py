"""The upgrade's pin of each document namespace from before the staging build to the
scan it served, once per org.

A namespace with no `method` row follows the documents class default, a graph. One that
held chunks before the migration ledger recorded the staging table's migration
(`repo.staging_applied_at`) served a scan, so once every live server runs that migration
each such namespace that holds no `method` row gets one saying `codes_first`, its detail
naming the upgrade (`{"source": "upgrade"}`): it keeps its scan and begins no build, and
its status reads source `upgrade` and, past the graph minimum
(`knowledge_vector_index_min_chunks`), the `kept_by_upgrade` warning. A namespace whose
method was set keeps it: a graph keeps its graph, and a stored `brute_force` reads as the
scan. An admin who sets a method, or `default` to follow the class default, makes the
choice theirs. A namespace created since follows the class default. No memory row is
written: the memory index's rows stay as they are.

The org's marker, its org-level `upgrade/documents` row (`methods.UPGRADE_SLOT`), is
written last, with the count of the namespaces kept and of those past the minimum, and
an org that kept any gets an audit row with the counts (`KEPT_EVENT`). Every org that
holds a chunk gets a marker, so whatever acts on an org's namespaces after the upgrade
can wait for it. A pass that stopped before the marker runs again: the statement writes
no row a namespace holds, and the counts take the rows the upgrade wrote.

Each pass of the index worker first reads the markers and the orgs that hold a chunk and
lack one, and works through those that take work for `BUDGET_SECONDS`. Once none is
left, this process reads them again `IDLE_SECONDS` later: an org created since gets its
marker then.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections import Counter
from collections.abc import Callable
from typing import Final

from server.auth import machines
from server.core import org_registry
from server.core.ch import get_client, query_tag
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.vectors.index import domain as vi
from server.core.vectors.index import methods
from server.core.vectors.index import state as index_state
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_index as repo
from server.observability import audit
from server.settings import settings

log = logging.getLogger(__name__)

QUERY_TAG: Final = "worker.knowledge_vector_index.upgrade"
KEPT_EVENT: Final = "vector_index.upgrade_kept"
# What a kept namespace's `method` row says, and the marker's value.
KEPT_DETAIL: Final = json.dumps({vi.SOURCE: vi.UPGRADE})
MARKED: Final = "done"
# How long a pass works through orgs; the rest wait for the next.
# not a setting: a share of the index worker's pass budget, whose builds run after it
BUDGET_SECONDS: Final = 25.0
# The namespaces one statement writes or counts.
# not a setting: it bounds a statement's array parameter
BATCH: Final = 1000
# How long this process waits to read the orgs again once none lacks a marker.
# not a setting: it paces only the marker of an org created since
IDLE_SECONDS: Final = float(vi.AUDIT_SECONDS)

# When this process reads the orgs again (`time.monotonic()`).
_idle_until = -math.inf


def reset() -> None:
    """Tests only."""
    global _idle_until
    _idle_until = -math.inf


async def run_once(
    *,
    model: Callable[[], str],
    check_stop: Callable[[], None],
    note_failure: Callable[[BaseException, str], None],
) -> dict[str, int]:
    """One pass over the orgs that hold a chunk and no marker (`due`); `model` names the
    serving embedder's model, whose live chunks the minimum counts, read only for an
    org's turn. Its outcomes: the orgs marked (`upgrade.orgs`), the namespaces kept
    (`upgrade.kept`), and the orgs whose turn failed or the reads that could not be made
    (`upgrade.errors`), which the next pass tries again."""
    global _idle_until
    if time.monotonic() < _idle_until:
        return {}
    outcome: Counter[str] = Counter()
    with query_tag(QUERY_TAG):
        try:
            found = await due()
        except Exception as e:  # noqa: BLE001 — an unread upgrade must not cost the builds their pass
            note_failure(e, "vector index upgrade")
            log.warning("vector index upgrade: not read: %s", error_summary(e))
            return {"upgrade.errors": 1}
        if found is None:
            return {}
        cutoff, orgs = found
        if not orgs:
            _idle_until = time.monotonic() + IDLE_SECONDS
        started = time.monotonic()
        for org in orgs:
            if time.monotonic() - started >= BUDGET_SECONDS:
                break
            check_stop()
            try:
                outcome["upgrade.kept"] += await keep(org, cutoff, model=model())
                outcome["upgrade.orgs"] += 1
            except Exception as e:  # noqa: BLE001 — one org's failure must not cost the others their marker
                note_failure(e, "vector index upgrade")
                log.warning(
                    "vector index upgrade: org %s left for the next pass: %s",
                    log_value(org),
                    error_summary(e),
                )
                outcome["upgrade.errors"] += 1
    return dict(outcome)


async def due() -> tuple[int, list[str]] | None:
    """The time the ledger recorded the staging table's migration (epoch seconds) and the
    orgs that take work, hold a chunk and have no marker; None while a live server runs
    below that migration or its ledger row is not there."""
    spec = DOCUMENT_INDEX
    if not await machines.fleet_at(get_client(), spec.staging_migration):
        return None
    cutoff = await repo.staging_applied_at()
    if cutoff is None:
        return None
    marked = await index_state.read_slots(spec, [methods.UPGRADE_SLOT])
    orgs = await repo.unlisted_orgs(sorted({str(r["org"]) for r in marked if r["value"]}))
    if not orgs:
        return cutoff, []
    refused = await org_registry.work_refused()
    return cutoff, [org for org in orgs if org_registry.takes_work(org, refused)]


async def keep(org: str, cutoff: int, *, model: str) -> int:
    """Keep the org's namespaces with a chunk written before `cutoff` (epoch seconds) on
    their scan, then write its marker; how many namespaces it kept. Raises when the
    org's state cannot be read."""
    spec = DOCUMENT_INDEX
    kept: list[str] = []
    if before := await repo.namespaces_before(org, cutoff):
        values = await index_state.fresh_slot_values(spec, org)
        kept = [
            ns
            for ns in before
            if not values.get((ns, vi.METHOD)) or (ns, vi.METHOD) in values.by_upgrade
        ]
    past_min = 0
    try:
        for at in range(0, len(kept), BATCH):
            batch = kept[at : at + BATCH]
            await index_state.write_unset_methods(
                spec, org, batch, vi.CODES_FIRST, detail=KEPT_DETAIL, actor=spec.actor
            )
            past_min += await repo.count_past(
                org, batch, model=model, rows=settings.knowledge_vector_index_min_chunks
            )
        counts = {"kept": len(kept), "past_min": past_min}
        await index_state.write_slot(
            spec,
            org,
            methods.ORG_WIDE,
            methods.UPGRADE_SLOT,
            MARKED,
            detail=json.dumps(counts),
            actor=spec.actor,
        )
    finally:
        # Each row is live once written, a write that raised after another included.
        index_state.forget(spec, org)
    if kept:
        await audit.emit(KEPT_EVENT, org=org, namespace="-", actor=spec.actor, subject=counts)
        log.info(
            "vector index upgrade: org %s keeps %d namespaces on their scan, %d past the "
            "graph minimum",
            log_value(org),
            len(kept),
            past_min,
        )
    return len(kept)

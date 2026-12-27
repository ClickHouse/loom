"""Capture sweep: land the captures left in loom.capture_inbox.

Each pass also reports the inbox's depth and age, leaving out of the age the orgs it may not
take and those whose captures wait only for an erasure
(docs/architecture/memory-architecture.md#the-capture-inbox)."""

from __future__ import annotations

import time
from datetime import timedelta

from server.core import org_registry
from server.core.datetimes import naive_utc_now
from server.memory.app import capture_landing
from server.memory.store import capture_inbox
from server.observability import metrics_gauges
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

# not a setting: the entries one pass reads, and those of one org, so one org's backlog
# leaves room for the others'.
_PER_PASS = 400
_PER_ORG = 100
# The time a pass keeps for its count after its landings: the landings of entries spread
# over many namespaces, one write each, may not all fit in the pass's deadline.
_COUNT_S = 10.0  # not a setting: one read and the pass row


async def run_pass() -> dict[str, int]:
    """Land up to `_PER_PASS` aged entries; the counts it leaves on its pass row."""
    with record_pass("capture_sweep") as rec:
        counts = {
            "landed": 0,
            "refused": 0,
            "left": 0,
            "held": 0,
            "entries": 0,
            "behind_seconds": 0,
        }
        rec.outcome = counts
        refused_orgs = await org_registry.work_refused()
        held: set[str] = set()
        # None: this process may take no org (a shut cell gate, an unread org directory).
        if refused_orgs is not None:
            before = naive_utc_now() - timedelta(seconds=settings.capture_sweep_grace_seconds)
            aged = await capture_inbox.aged(
                before, limit=_PER_PASS, per_org=_PER_ORG, skip=refused_orgs
            )
            taken = [e for e in aged if org_registry.takes_work(e.org, refused_orgs)]
            held = set(refused_orgs) | ({e.org for e in aged} - {e.org for e in taken})
            until = time.monotonic() + pass_context.time_left() - _COUNT_S
            out = await capture_landing.land(taken, until=until)
            counts.update(landed=out.landed, refused=out.refused, left=out.left)
            # Captures waiting for an erasure land once it finishes; `LoomErasureBehind`
            # alerts on an erasure that does not. An org with a capture left by another
            # error stays in the age: that error may not pass by itself.
            held |= out.erasing - out.failing
        depth = await capture_inbox.depth(sorted(held))
        age = None
        if depth.oldest is not None:
            age = max(0.0, (naive_utc_now() - depth.oldest).total_seconds())
        counts.update(entries=depth.entries, held=depth.held, behind_seconds=int(age or 0))
        metrics_gauges.set_capture_inbox(depth.entries, age)
        return counts

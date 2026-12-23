"""Pulls each registered document source's changed files into its namespace's
documents (`server.knowledge.app.source_sync`)."""

from __future__ import annotations

import logging
from typing import Any

from server.core import pg
from server.knowledge.app.source_sync import WORKER, PassResult, run_sync
from server.knowledge.domain.sources import json_object
from server.knowledge.store import sources
from server.observability import metrics
from server.workers.status import log_pass_errors, record_pass

logger = logging.getLogger("loom.workers.knowledge_source_sync")


async def run_pass() -> PassResult:
    with record_pass(WORKER, trace_pass=False) as rec:
        result = await run_sync()
        if result.private_work:
            if result.errors:
                logger.warning("%s: SYNC_FAILED", WORKER)
        else:
            log_pass_errors(logger, WORKER, result.errors)
        rec.outcome = outcome(result)
    if result.held is None:
        # A pass a dependency held stopped before the extraction leg: the last count stands.
        metrics.set_mining_held(
            notice=result.mining_held_notice, no_entry=result.mining_held_no_entry
        )
    if pg.enabled():
        await _read_slack_follow()
        await _read_unshare()
    return result


async def _read_slack_follow() -> None:
    """The active Slack sources' follow times, and since when each one's oldest followed
    channel waits for its notice, for `loom.knowledge.slack_follow_lag_seconds`: under the
    Postgres authority they are in Postgres, which the probe's thread does not read, and the
    ClickHouse rows are the first boot's frozen copy."""
    from server.observability import otel_probes

    try:
        found = await sources.active_details("slack", limit=otel_probes.SLACK_FOLLOW_LIMIT)
        details = [json_object(d) for d in found]
    except Exception as e:  # noqa: BLE001 — a gauge reading must not fail the pass
        logger.warning("slack follow times unread: %s", e)
        return
    otel_probes.hold_slack_follow([_follow_times(d) for d in details])


async def _read_unshare() -> None:
    """When each active page store source passes its unshare bound, for
    `loom.knowledge.unshare_pass_overdue_seconds`, read from Postgres as the Slack follow
    times are (`_read_slack_follow`)."""
    from server.observability import otel_probes

    try:
        found = await sources.active_details("notion", limit=otel_probes.UNSHARE_LIMIT)
    except Exception as e:  # noqa: BLE001 — a gauge reading must not fail the pass
        logger.warning("unshare times unread: %s", e)
        return
    otel_probes.hold_unshare([_due_by(json_object(d)) for d in found])


def _due_by(detail: dict[str, Any]) -> str:
    """When a page store sync state's id pass says the source passes its bound; ''
    without one."""
    held = detail.get("unshare")
    return str((held if isinstance(held, dict) else {}).get("due_by") or "")


def _follow_times(detail: dict[str, Any]) -> tuple[str, str, str]:
    """A Slack sync state's times the gauge reads, '' for each it lacks: its last walk, its
    last check of recent replies, and since when its oldest followed channel waits for its
    notice."""
    oldest = detail.get("follow_pending_oldest")
    return (
        str(detail.get("slack_changes_reflected_at") or ""),
        str(detail.get("slack_reply_edits_reflected_at") or ""),
        str((oldest if isinstance(oldest, dict) else {}).get("since") or ""),
    )


def outcome(result: PassResult) -> dict[str, int | bool | str]:
    """The pass's counts as `loom.worker_status` reads them, beside `cut` which of the
    pass's bounds stopped it first, and the dependency whose outage held the pass with
    when the hold ends ('' for a pass none held)."""
    held = result.held or {}
    return {
        "items_planned": result.sources,
        "items_done": result.synced,
        "rows_written": result.changed + result.removed + result.retired,
        "changed": result.changed,
        "removed": result.removed + result.retired,
        "deferred": result.deferred,
        "unconverted": result.unconverted,
        "skipped": result.skipped,
        "failed": result.failed,
        "extracted": result.extracted,
        "flagged_pinned": result.flagged_pinned,
        "unextracted": result.unextracted,
        "extract_deferred": result.extract_deferred,
        "mining_held_notice": result.mining_held_notice,
        "mining_held_no_entry": result.mining_held_no_entry,
        "cut": result.cut,
        "cut_reason": result.cut_reason,
        "held": held.get("dependency", ""),
        "held_until": held.get("until", ""),
    }

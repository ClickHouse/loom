"""Destroying the governance journal's month data keys that no restorable backup needs.

The journal seals personal ids and person hashes under the data key of the month a record
was appended in (`governance_journal_store`). A reconcile replays a restored group from its
replay start (the backup's point, or the creation of the oldest mutation in flight while it
was taken) less the write margin, and opens only the records appended after its anchor,
the last record appended ANCHOR_SLACK before that. A month that ended before the oldest
replay start of every completed backup younger than `governance_journal_object_lock_days`,
less the margin and the slack, is never opened again, so its key is destroyed: the ids it
sealed become unreadable while the chain, signed over the sealed text, still verifies.
With no such backup nothing is destroyed. `loom backup run` calls this after its groups
completed (`server/cli/backup.py`).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from server.core import backup_points
from server.core.governance_journal_store import ANCHOR_SLACK, JournalStore
from server.core.repo_base import _CHClient
from server.settings import settings

log = logging.getLogger(__name__)


def _next_month(period: str) -> datetime:
    year, month = (int(part) for part in period.split("-"))
    return datetime(year + month // 12, month % 12 + 1, 1)


def retirable(periods: Iterable[str], oldest_start: datetime, margin: timedelta) -> list[str]:
    """The periods (YYYY-MM) that ended before `oldest_start` (naive UTC) less `margin`
    and ANCHOR_SLACK. The month holding that bound, and every later one, is kept."""
    bound = oldest_start - margin - ANCHOR_SLACK
    return sorted(p for p in periods if _next_month(p) <= bound)


async def retire_data_keys(
    store: JournalStore, *, ch: _CHClient, now: datetime, margin: timedelta
) -> list[str]:
    """Destroy the month keys no restorable backup needs; their periods."""
    oldest = await backup_points.oldest_replay_start(
        settings.governance_journal_object_lock_days, ch=ch
    )
    if oldest is None:
        return []
    now = now.astimezone(UTC).replace(tzinfo=None) if now.tzinfo else now
    periods = retirable(await store.data_key_periods(), min(oldest, now), margin)
    for period in periods:
        await store.destroy_data_key(period)
        log.info("governance journal: destroyed the data key of %s", period)
    return periods

"""The compaction bound of a content shard
(docs/architecture/content-shards.md#the-compaction-bound): how long its masked plaintext rows
may stay in its parts before the compaction pass rewrites them out.

An org's bound is the larger of `content_compaction_interval_hours` and its size in PB of
source divided by `content_compaction_pb_a_day` days, at most `CEILING_HOURS`, so no org
past that size rewrites more than that many PB of source a day. A shard takes the shortest
bound of the orgs placed on it. While a writer replica is down the rewrite may wait, but no
longer than one interval past the bound (`overdue`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Final

# Not a setting: the longest bound, which `content_compaction_interval_hours` cannot pass
# either.
CEILING_HOURS: Final = 720


def org_hours(interval_hours: int, stored_bytes: int, pb_bytes: int, pb_a_day: int) -> int:
    """The bound of an org that stores `stored_bytes` on its shards, `pb_bytes` of them a PB
    of source."""
    sized = -(-stored_bytes * 24 // (pb_bytes * pb_a_day))
    return max(interval_hours, min(sized, CEILING_HOURS))


def shard_hours(
    interval_hours: int,
    orgs: Iterable[int],
    stored: Mapping[int, int],
    pb_bytes: int,
    pb_a_day: int,
) -> int:
    """The bound of a shard that places `orgs`, each storing `stored[org]` bytes over all its
    shards (none: 0): the shortest of theirs, `interval_hours` for a shard with none."""
    return min(
        (org_hours(interval_hours, stored.get(o, 0), pb_bytes, pb_a_day) for o in orgs),
        default=interval_hours,
    )


def due(last: datetime, now: datetime, bound_hours: int, interval_hours: int) -> bool:
    """Whether a shard whose masked parts were last rewritten at `last` takes the rewrite at
    `now`: the pass runs every `interval_hours`, so one that waits past `bound_hours` less an
    interval would rewrite them only after the bound."""
    return now - last >= timedelta(hours=bound_hours - interval_hours)


def overdue(ends: datetime, now: datetime, interval_hours: int) -> bool:
    """Whether the rewrite of a shard whose bound ends at `ends` (its last rewrite plus its
    bound) runs at `now` even with a writer replica down: one interval past the bound. At
    the default interval most shards' bound is one interval, so a wait that ended at the
    bound would hold nothing."""
    return now - ends >= timedelta(hours=interval_hours)

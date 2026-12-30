"""A content shard's load, and the shard placement puts a new namespace on
(docs/architecture/content-directory.md#placement-at-creation).

Once an hour the metering worker records each shard's totals on its `loom.content_shards`
row (`content_directory.record_load`): the bytes on disk of every table's rows, the text
bytes its namespaces wrote in the hour before and the search CPU of the newest hour it
metered. A creation reads them there, so it reaches no shard but the one it picks.
ClickHouse-only and Loom Lite have no content shard.
"""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

# Draws the shard a placement takes.
_RANDOM = random.Random()

# Not a setting: the hour the worker meters by. A pass that has recorded one shard's hour
# may not yet have reached the next shard's.
_METERED_HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class Load:
    """A shard's totals as the metering worker read them in `hour`."""

    hour: datetime
    stored_bytes: int = 0
    written_bytes: int = 0
    search_cpu_us: int = 0


# A shard placement may take: (shard, target bytes, load, None while never metered).
type Candidate[S] = tuple[S, int, Load | None]


def current[S](candidates: Sequence[Candidate[S]]) -> list[Candidate[S]]:
    """`candidates` but those whose totals are more than an hour older than the newest:
    the worker records a shard's totals only when it reaches it, so a shard that stopped
    answering keeps its last record. A shard never metered stays."""
    newest = max((load.hour for _, _, load in candidates if load is not None), default=None)
    if newest is None:
        return list(candidates)
    return [c for c in candidates if c[2] is None or newest - c[2].hour <= _METERED_HOUR]


def room[S](candidates: Sequence[Candidate[S]]) -> list[Candidate[S]]:
    """The candidates under their target size; a shard never metered counts as under it."""
    return [c for c in candidates if c[2] is None or c[2].stored_bytes < c[1]]


def by_free_capacity[S](candidates: Sequence[Candidate[S]], rng: random.Random | None = None) -> S:
    """The shard of `candidates` that takes a new namespace: one drawn at random from the
    `room` of their `current` ones, or from all `current` ones when none has room, the less
    used the likelier.

    A shard's use is the largest of its shares of the current metered candidates' stored
    bytes, written bytes and search CPU, each over its share of their target bytes, so 1
    is its fair share of each; a shard never metered counts as 1. It is drawn with weight
    1 / (use + 0.1): the totals change once an hour, so a choice of the least used would
    send that hour's creations all to one shard, and the 0.1 keeps a shard whose use is 0
    from taking every one."""
    fresh = current(candidates)
    known = [(target, load) for _, target, load in fresh if load is not None]
    targets = sum(target for target, _ in known)
    stored = sum(load.stored_bytes for _, load in known)
    written = sum(load.written_bytes for _, load in known)
    cpu = sum(load.search_cpu_us for _, load in known)

    def use(candidate: Candidate[S]) -> float:
        _, target, load = candidate
        if load is None:
            return 1.0
        return max(
            load.stored_bytes / stored if stored else 0.0,
            load.written_bytes / written if written else 0.0,
            load.search_cpu_us / cpu if cpu else 0.0,
        ) / (target / targets)

    pool = room(fresh) or fresh
    drawn = (rng or _RANDOM).choices(pool, weights=[1 / (use(c) + 0.1) for c in pool])
    return drawn[0][0]

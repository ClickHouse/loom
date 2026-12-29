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
from datetime import datetime

# Draws the pair a placement compares.
_RANDOM = random.Random()


@dataclass(frozen=True)
class Load:
    """A shard's totals as the metering worker read them in `hour`."""

    hour: datetime
    stored_bytes: int = 0
    written_bytes: int = 0
    search_cpu_us: int = 0


def by_free_capacity[S](
    candidates: Sequence[tuple[S, int, Load | None]], rng: random.Random = _RANDOM
) -> S:
    """The shard of `candidates`, each (shard, target bytes, load, None while never
    metered) in the order they were registered, that takes a new namespace: the less used
    of two drawn at random from those under their target size, or from all when none is.

    A shard's use is the largest of its shares of the metered candidates' stored bytes,
    written bytes and search CPU, each over its share of their target bytes, so 1 is its
    fair share of each. A shard never metered counts as 1, and while none is metered,
    nothing tells them apart and the first takes it. Drawing two keeps an hour's creations
    from all going to the one shard its totals favour, and the more used of the two never
    takes it."""
    known = [(target, load) for _, target, load in candidates if load is not None]
    if not known:
        return candidates[0][0]
    targets = sum(target for target, _ in known)
    stored = sum(load.stored_bytes for _, load in known)
    written = sum(load.written_bytes for _, load in known)
    cpu = sum(load.search_cpu_us for _, load in known)

    def use(candidate: tuple[S, int, Load | None]) -> float:
        _, target, load = candidate
        if load is None:
            return 1.0
        return max(
            load.stored_bytes / stored if stored else 0.0,
            load.written_bytes / written if written else 0.0,
            load.search_cpu_us / cpu if cpu else 0.0,
        ) / (target / targets)

    room = [c for c in candidates if c[2] is None or c[2].stored_bytes < c[1]] or candidates
    pair = rng.sample(list(room), min(2, len(room)))
    return min(pair, key=use)[0]

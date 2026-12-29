"""The pause an org's backlog puts on the sync turns of its sources in content namespaces
(docs/architecture/content-shards.md#backpressure). Pure: no I/O.

The embedding backlog is in hours of the org's share of the drain: the rows the writer
queued for its namespaces that the drain can take (`judged`) over those the drain settled
per hour since its backlog began (`backlog_hours`); a switch's backfill under a new model is
not counted, nor is a row under a model this process cannot embed. The extraction backlog is
the age of its oldest open extraction job. A pause names the first bound its org's backlog
passed, or that its backlog could not be read (`Pause`), and the source's sync state keeps
it under PAUSE_KEY until a turn runs.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

# The sync state's record of the pause that kept a turn from starting.
PAUSE_KEY = "backpressure"
EMBEDDING = "embedding_backlog"
EXTRACTION = "extraction_backlog"
# The org's backlog could not be read: its turns wait as for one past its bound.
UNREAD = "backlog_unread"


@dataclass(frozen=True)
class Pause:
    """Why an org's sync turns do not start: which backlog, how many hours it holds
    (infinite while the drain settles none of the org's rows) and its bound."""

    reason: str
    hours: float
    bound: float

    def stored(self, since: str) -> dict[str, Any]:
        """The pause as the source's sync state records it, from `since` (ISO UTC)."""
        hours = None if math.isinf(self.hours) else round(self.hours, 2)
        return {
            "reason": self.reason,
            "backlog_hours": hours,
            "bound_hours": self.bound,
            "since": since,
        }


def judged(
    models: Sequence[str], retired: Collection[str], refusal: Callable[[str], str | None]
) -> tuple[str, str] | None:
    """Which queue rows of a content namespace whose row names `models` (the serving one
    first) and `retired` are its org's backlog: the model they are under, and the serving
    model each must have a row under at its queued time, or "" for none. Its rows under the
    serving model while this process embeds it (`refusal` says why it cannot); else, while
    the namespace switches to a model it embeds and is not deleting that model's old space,
    the rows the writer queued under that model, each beside one under the serving model;
    else None. A row under a model the drain cannot embed waits for the switch's flip, which
    no pause brings sooner, and a switch's backfill under the new model alone has serving
    vectors."""
    if not models:
        return None
    if refusal(models[0]) is None:
        return models[0], ""
    if len(models) < 2 or models[1] in retired or refusal(models[1]) is not None:
        return None
    return models[1], models[0]


def read_from(now: datetime) -> datetime:
    """The first minute a backlog read sums the drain's settled rows from: an hour back."""
    return (now - timedelta(hours=1)).replace(second=0, microsecond=0)


def counted_from(oldest: datetime, now: datetime) -> datetime:
    """The first minute whose settled rows count for a shard's backlog whose oldest row was
    queued at `oldest`: the first that began since then, `read_from` at the earliest."""
    start = max(oldest, read_from(now))
    minute = start.replace(second=0, microsecond=0)
    return minute if minute == start else minute + timedelta(minutes=1)


def backlog_hours(
    shards: Collection[tuple[int, int, datetime]], now: datetime, judged_after_s: float
) -> float:
    """Hours the drain takes for an org's queued rows at its share. Each of `shards` holds
    the org's backlog rows queued on a shard (`judged`), those of them the drain settled
    there from `counted_from` and when its oldest such row there was queued. Every such row
    is the writer's, which the drain takes newest first, so its rows there have waited since
    then, and rows settled before then belong to a backlog that had drained. A shard's rate
    is its settled rows over the time since `counted_from`; one read over less than
    `judged_after_s` is left out, as its rows may wait for the drain's next turn there. The
    queued rows over the rows settled per hour, summed over the shards; infinite when they
    settled none."""
    queued, per_s = 0, 0.0
    for rows, settled, oldest in shards:
        seconds = (now - counted_from(oldest, now)).total_seconds()
        if seconds < judged_after_s:
            continue
        queued += rows
        per_s += settled / seconds
    if queued <= 0:
        return 0.0
    return math.inf if per_s <= 0 else queued / per_s / 3600

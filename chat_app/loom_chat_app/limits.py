"""The protective limits: answer slots per replica, questions per person, the wait for a
slot, and the longest question.

A limit makes a turn wait, go back to wait again, or end with the app's own sentence;
none answers past it. The store holds what replicas share: `Store.per_person` counts a
person's questions under a lock, `Store.requeue_kept` returns a turn Loom had no room
for while keeping its wait, and `Store.expire_queued` takes the turns whose wait for a
slot ran out.
"""

from __future__ import annotations

from typing import Final, Literal

# The longest question the app asks, in characters.
MAX_MESSAGE_CHARS: Final = 20_000

# A question within the person's limit; the first one past it in the window, which
# gets the notice; or a later one, which is only marked.
PersonVerdict = Literal["ok", "notice", "mark"]


class Slots:
    """The answers one replica runs at once (`limits.inflight_per_replica`). Only the
    answer picker takes one, before it leases a turn, so a replica whose slots are all
    held leases nothing and the turn stays in the store for another replica."""

    def __init__(self, size: int) -> None:
        self.size = size
        self.in_use = 0

    @property
    def full(self) -> bool:
        return self.in_use >= self.size

    def take(self) -> None:
        if self.full:
            raise RuntimeError("every answer slot is held")
        self.in_use += 1

    def release(self) -> None:
        self.in_use -= 1

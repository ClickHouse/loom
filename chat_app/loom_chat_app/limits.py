"""The protective limits: answer slots per replica, questions per person, the wait for a
slot, the longest question, and the history a follow-up sends.

A limit makes a turn wait, go back to wait again, or end with the app's own sentence;
none answers past it. The store holds what replicas share: `Store.per_person` counts a
person's questions under a lock, `Store.requeue_kept` returns a turn Loom had no room
for while keeping its wait, and `Store.expire_queued` takes the turns whose wait for a
slot ran out.
"""

from __future__ import annotations

from typing import Final

# The longest question the app asks, and the longest message of its history, in
# characters: Loom's bound on one message.
MAX_MESSAGE_CHARS: Final = 20_000
# The most thread messages a follow-up sends before its question: Loom's history bound.
MAX_HISTORY: Final = 50
# A session's title: the first this many characters of its first question.
SESSION_TITLE_CHARS: Final = 60
# The characters of the question the delivery header quotes.
DM_HEADER_CHARS: Final = 300
# The most messages the late-reply line counts; past them it says there were more.
LATE_COUNT_LIMIT: Final = 100


class Slots:
    """The answers one replica runs at once (`limits.inflight_per_replica`). Only the
    answer picker takes one, once `full` is false and before it leases a turn, so a
    replica whose slots are all held leases nothing and the turn stays in the store for
    another replica."""

    def __init__(self, size: int) -> None:
        self.size = size
        self.in_use = 0

    @property
    def full(self) -> bool:
        return self.in_use >= self.size

    def take(self) -> None:
        self.in_use += 1

    def release(self) -> None:
        self.in_use -= 1

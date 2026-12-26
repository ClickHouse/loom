"""A warning that a busy path can meet on every call, logged at most once per interval with
the counts of what happened since its last line."""

from __future__ import annotations

import time
from collections import Counter


class LogEvery:
    """Counts events by kind and says when a line of them is due: the first at once, then
    at most one per `every_s` seconds."""

    __slots__ = ("_since", "every_s", "logged_at")

    def __init__(self, every_s: float) -> None:
        self.every_s = every_s
        self.logged_at: float | None = None
        self._since: Counter[str] = Counter()

    def count(self, kind: str = "") -> Counter[str] | None:
        """Count one event of `kind`; the counts since the last line when a line is due
        now, else None."""
        self._since[kind] += 1
        if self.logged_at is not None and time.monotonic() - self.logged_at < self.every_s:
            return None
        return self.flush()

    def flush(self) -> Counter[str]:
        """The counts since the last line, for a line written now whatever the interval:
        a caller that stops counting logs what is still held."""
        since, self._since, self.logged_at = self._since, Counter(), time.monotonic()
        return since

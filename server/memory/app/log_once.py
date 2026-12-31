"""A warning logged once per key, for a condition read again at every call.

The keys a process remembers stop growing at a cap: past it a condition
still holds, it is just not logged again. A warning logged once a day
passes its day: the first key of a later day drops the keys of the days
before it, so the cap bounds one day's keys, and a day whose keys fill it
logs no further key until the next day. Where diagnostics are not public
(under private work, or later in a request a mirror marked) a key is
neither logged nor kept: `public_log` would drop the line, and a kept key
would silence the line of the next public call that meets the condition.
"""

from __future__ import annotations

from collections.abc import Hashable
from datetime import date

from server.core.diagnostics import public_diagnostics

_CAP = 1000


class LogOnce:
    def __init__(self) -> None:
        self._keys: set[Hashable] = set()
        self._day: date | None = None

    def first(self, key: Hashable, day: date | None = None) -> bool:
        """Whether to log `key`: the first time a call where diagnostics are public meets
        it, while there is room. Given `day`, the first time on that day; a day before the
        latest one given is read as the latest, so only a later day drops keys."""
        if not public_diagnostics():
            return False
        if day is not None and (self._day is None or day > self._day):
            self._day, self._keys = day, set()
        if key in self._keys or len(self._keys) >= _CAP:
            return False
        self._keys.add(key)
        return True

"""A per-process cache whose entries end a fixed time after they were put.

The admission and identity checks keep what a platform or Loom lookup answered in one,
so a turn's second pass repeats its checks without new calls. Only a fact that let a
turn through is put: a refusal is never cached, so a fixed lookup is read again.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable, Hashable


class TtlCache[K: Hashable, V]:
    def __init__(
        self, ttl_s: float, maxsize: int, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.ttl_s = ttl_s
        self._maxsize = maxsize
        self._clock = clock
        # (put at, value) by key, the oldest put first.
        self._entries: OrderedDict[K, tuple[float, V]] = OrderedDict()

    def get(self, key: K) -> V | None:
        found = self._entries.get(key)
        if found is None or self._clock() - found[0] >= self.ttl_s:
            return None
        return found[1]

    def put(self, key: K, value: V) -> None:
        """Keep `value` for `ttl_s`, dropping the entries that ended and, past `maxsize`,
        the oldest ones."""
        now = self._clock()
        entries = self._entries
        entries.pop(key, None)
        while entries and (
            len(entries) >= self._maxsize or now - next(iter(entries.values()))[0] >= self.ttl_s
        ):
            entries.popitem(last=False)
        entries[key] = (now, value)

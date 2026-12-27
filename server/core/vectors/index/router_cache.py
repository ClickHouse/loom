"""The process's cache of the centroids `ivf` reads route by: each generation loaded once
per key, the key carrying the value of the `generation` row that names it, so a
generation numbered again after an erasure is another key. A generation is written whole
and never changed, so a loaded one stays right for as long as the row names it, and is
kept ROUTER_CACHE_SECONDS, so one no read routes by any more leaves the process. The
reads of a key that miss share one load (`SingleFlight`); a load that fails is
remembered as none for UNREAD_SECONDS, and a read with none reads its rows unrouted.

The coded copies of every class share one (`copy_routers`), and the derived shadows'
clusters keep one of their own (`server/knowledge/app/shadow_clusters.py`).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Hashable
from typing import Final

from server.core.error_summary import error_summary
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import MISS, TtlCache

log = logging.getLogger(__name__)

# How long a loaded generation is kept since its load.
# not a setting: a load reads one generation's rows, and the state row says which one
# serves.
ROUTER_CACHE_SECONDS: Final = 600.0
# How long a failed load is remembered.
# not a setting: it bounds how often a failing store is read again.
UNREAD_SECONDS: Final = 5.0


class RouterCache[K: Hashable, V]:
    """The routers of one kind of read, by key, up to `maxweight` bytes as `weigh` counts
    a loaded one."""

    def __init__(self, name: str, *, maxsize: int, maxweight: int, weigh: Callable[[V], int]):
        self._held: TtlCache[K, V | None] = TtlCache(
            ROUTER_CACHE_SECONDS,
            name=name,
            maxsize=maxsize,
            weigh=lambda v: 0 if v is None else weigh(v),
            maxweight=maxweight,
        )
        self._loads: SingleFlight[K, V | None] = SingleFlight()

    def clear(self) -> None:
        """Tests only."""
        self._held.clear()

    async def get(
        self, key: K, load: Callable[[], Awaitable[V | None]], *, unread: str
    ) -> V | None:
        """The routers of `key`, from the cache, else from `load`, kept; none when `load`
        fails, logged with `unread`, what a read takes then."""
        held = self._held.get(key, MISS)
        if held is not MISS:
            return held
        return await self._loads.run(key, lambda: self._load(key, load, unread))

    async def _load(self, key: K, load: Callable[[], Awaitable[V | None]], unread: str) -> V | None:
        started_at = self._held.generation
        try:
            found = await load()
        except Exception as e:  # noqa: BLE001 — unread centroids route no read: it reads its rows unrouted
            log.warning("%s: %s", unread, error_summary(e))
            self._held.put(key, None, ttl_s=UNREAD_SECONDS, generation=started_at)
            return None
        self._held.put(key, found, generation=started_at)
        return found

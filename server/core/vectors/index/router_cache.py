"""The process's cache of the centroids `ivf` reads route by: each generation loaded once
per key, the key carrying the value of the `generation` row that names it, so a
generation numbered again after an erasure is another key. A generation is written whole
and never changed, so a loaded one stays right for as long as the row names it, and is
kept ROUTER_CACHE_SECONDS, so one no read routes by any more leaves the process. The
reads of a key that miss share one load (`SingleFlight`); a load that fails is
remembered as none for UNREAD_SECONDS, and a read with none reads its rows unrouted. A load
runs without the scan slot account of the request that starts it (`scan_slots.ACCOUNT`), so
no request's refusal is kept as every caller's none.

The coded copies of every class share one (`copy_routers`), and the derived shadows'
clusters keep one of their own (`server/knowledge/app/shadow_clusters.py`).
"""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Awaitable, Callable, Hashable
from typing import Final

from server.core import scan_slots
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


def loaded_weight[V](weigh: Callable[[V], int]) -> Callable[[V | None], int]:
    """The weight of what a `RouterCache` keeps: `weigh` of a loaded value, and 0 for
    the none a failed or empty load keeps, so a store that fails takes no room."""
    return lambda held: 0 if held is None else weigh(held)


class RouterCache[K: Hashable, V]:
    """The routers of one kind of read, by key, kept in `held`: a cache of
    ROUTER_CACHE_SECONDS weighed by `loaded_weight`. The caller builds it at module
    level under its own name and hands it in, as every process cache is built
    (`ttl_cache.CACHE_NAMES`). `unread` words a failed load of a key, and what a read
    takes then, for the log alone."""

    def __init__(self, held: TtlCache[K, V | None], *, unread: Callable[[K], str]):
        self._held = held
        self._unread = unread
        self._loads: SingleFlight[K, V | None] = SingleFlight()

    def clear(self) -> None:
        """Tests only."""
        self._held.clear()

    async def get(self, key: K, load: Callable[[], Awaitable[V | None]]) -> V | None:
        """The routers of `key`, from the cache, else from `load`, kept; none when `load`
        fails, which is logged."""
        held = self._held.get(key, MISS)
        if held is not MISS:
            return held
        # Every caller of the key takes the answer, so the load counts on no request's
        # scan slots: one request's refusal or Postgres wait must not fail it for all.
        context = contextvars.copy_context()
        context.run(scan_slots.ACCOUNT.set, None)
        return await self._loads.run(key, lambda: self._load(key, load), context=context)

    async def _load(self, key: K, load: Callable[[], Awaitable[V | None]]) -> V | None:
        started_at = self._held.generation
        try:
            found = await load()
        except Exception as e:  # noqa: BLE001 — unread centroids route no read: it reads its rows unrouted
            log.warning("%s: %s", self._unread(key), error_summary(e))
            self._held.put(key, None, ttl_s=UNREAD_SECONDS, generation=started_at)
            return None
        self._held.put(key, found, generation=started_at)
        return found

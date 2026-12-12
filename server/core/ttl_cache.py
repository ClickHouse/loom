"""Process-local caches with a time-to-live and a size bound.

A request path keeps small per-process answers (a person's spellings, a namespace's
rules, a mirror's lag) for seconds to minutes so a burst of calls reads once. Each is
a `TtlCache`: an entry lives `ttl_s` after it is stored (a `put` may name its own
TTL, e.g. a shorter one for a failed read; a cache whose TTL is a setting takes a
callable that reads it at each `put`; `math.inf` never expires), and past `maxsize`
entries the least recently used one is dropped, so no cache grows without bound and
none empties itself when full. A cache of values whose size a repository chooses (a
file's text) also takes `weigh` and `maxweight`: past `maxweight` in total, the least
recently used entries are dropped too.

Each cache has a `name`, unique in the code. `process_cache_entries` (a setting, read
when the cache is built) may replace its `maxsize`, and `evicted` counts the entries
the bound dropped while a request could still have been served from them: unexpired,
and put or read within the entry's `fresh_s`. `loom.cache.evictions` reports that
count per name, so a rising one names the cache whose cap its working set outgrew.

Every cache registers itself; `clear_all()` empties them all, which is how the
unit suite starts each test from cold caches.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any, overload

log = logging.getLogger(__name__)

_CACHES: list[TtlCache[Any, Any]] = []
_MISS = object()

# How long after its last use a dropped entry still counts as an eviction, for the caches
# that track recent use.
# not a setting: it defines what loom.cache.evictions counts, alike on every deployment
RECENT_USE_S = 3600.0

# Every name a `TtlCache` in server/ is built with, so a `process_cache_entries` entry
# for a cache whose module is not imported yet is still known. The census in
# tests/unit/test_no_clear_on_full.py keeps it equal to the names in the code.
CACHE_NAMES = frozenset(
    {
        "auth.account_active",
        "auth.aliases",
        "auth.attempts_over",
        "auth.device_polls",
        "auth.ended",
        "auth.grants",
        "auth.inheriting_tokens",
        "auth.org_values",
        "auth.personal_namespace",
        "auth.sa_creators",
        "auth.tenancy_absent",
        "auth.tenancy_elsewhere",
        "auth.tenancy_not_held",
        "code.as_of",
        "code.barrels",
        "code.blame",
        "code.conventions",
        "code.coverage_note",
        "code.ctor_coverage",
        "code.empty_verdicts",
        "code.error_codes",
        "code.fork_failed",
        "code.fork_upstream",
        "code.go_listing",
        "code.go_module_index",
        "code.guard_stage",
        "code.held_rebuilds",
        "code.history_chunks",
        "code.index_definitions",
        "code.lag",
        "code.ledger_passes",
        "code.manifest_views",
        "code.map",
        "code.override_probe",
        "code.package_json",
        "code.pr_file_edges",
        "code.pr_file_facts",
        "code.pr_overlay",
        "code.py_layout",
        "code.recent_commits",
        "code.symbol_stage",
        "code.tsconfig",
        "code.workspace",
        "identity.autoregistered",
        "identity.history_rules",
        "identity.namespace_rows",
        "identity.ontology_cardinality",
        "identity.retention_stamps",
        "identity.taxonomy",
        "identity.traffic_class",
        "identity.visibility",
        "llm.gateway_held",
        "llm.identity",
        "memory.instruction_refs_org",
        "memory.instruction_refs_present",
        "memory.own_namespace",
        "storage.retention_backfills",
        "storage.warm_volume_tables",
        "transport.budget_windows",
        "transport.mcp_agents",
        "transport.mcp_begin_failed",
        "transport.mcp_runs",
    }
)


def parse_entries(raw: str) -> dict[str, int]:
    """`process_cache_entries` as {cache name: entries}. ValueError names the cache whose
    value is not a positive integer. A name this build lacks is kept: startup logs it."""
    if not raw.strip():
        return {}
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("not a JSON object")
    for name, value in obj.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"{name!r}: not a positive integer")
    return obj


def _cap(name: str, default: int) -> int:
    from server.settings import settings

    return parse_entries(settings.process_cache_entries).get(name, default)


def warn_unknown_names() -> None:
    """Log, once at startup, each `process_cache_entries` name no cache of this build has.
    It is not refused: builds N-1 and N read one settings file."""
    from server.settings import settings

    unknown = sorted(set(parse_entries(settings.process_cache_entries)) - CACHE_NAMES)
    if unknown:
        log.warning("LOOM_PROCESS_CACHE_ENTRIES names no cache of this build, ignored: %s", unknown)


class _Entry[V]:
    __slots__ = ("expires", "fresh_s", "used_at", "value")

    def __init__(self, expires: float, fresh_s: float, used_at: float, value: V) -> None:
        self.expires = expires
        self.fresh_s = fresh_s
        self.used_at = used_at
        self.value = value


class TtlCache[K, V]:
    """A bounded LRU map whose entries expire `ttl_s` seconds after their `put`.

    `fresh_s`: how long after its last put or read a dropped entry counts as an
    eviction, the entry's TTL by default. A cache that never expires (`math.inf`)
    names it, or every drop of an entry nobody reads any more would count."""

    def __init__(
        self,
        ttl_s: float | Callable[[], float],
        *,
        name: str,
        maxsize: int = 1024,
        fresh_s: float | None = None,
        weigh: Callable[[V], int] | None = None,
        maxweight: int = 0,
    ) -> None:
        self.name = name
        self._ttl = ttl_s
        self.maxsize = max(1, int(_cap(name, maxsize)))
        self.fresh_s = fresh_s
        if fresh_s is None and math.isinf(self.ttl_s):
            raise ValueError(f"{name}: a cache with no expiry names fresh_s")
        self._items: OrderedDict[K, _Entry[V]] = OrderedDict()
        self._weigh = weigh
        self.maxweight = int(maxweight)
        self.weight = 0  # the sum of `weigh` over the entries held
        self.evicted = 0  # live entries the bound dropped
        _CACHES.append(self)

    def _drop(self, key: K) -> _Entry[V]:
        entry = self._items.pop(key)
        if self._weigh is not None:
            self.weight -= self._weigh(entry.value)
        return entry

    @property
    def ttl_s(self) -> float:
        """The TTL a `put` gives its entry by default, read now."""
        return float(self._ttl() if callable(self._ttl) else self._ttl)

    @overload
    def get(self, key: K) -> V | None: ...
    @overload
    def get[D](self, key: K, default: D) -> V | D: ...
    def get(self, key: K, default: Any = None) -> Any:
        """The live value under `key`, or `default` (absent or expired). A cache that
        stores None as a value passes a sentinel `default` to tell a miss apart."""
        entry = self._items.get(key)
        if entry is None:
            return default
        now = time.monotonic()
        if entry.expires <= now:
            self._drop(key)
            return default
        entry.used_at = now
        self._items.move_to_end(key)
        return entry.value

    def put(
        self, key: K, value: V, *, ttl_s: float | None = None, fresh_s: float | None = None
    ) -> None:
        """Store `value` for `ttl_s` seconds (the cache's TTL by default). Expired entries
        at the least recently used end leave first, then the bound drops from there."""
        now = time.monotonic()
        life = self.ttl_s if ttl_s is None else float(ttl_s)
        fresh = fresh_s if fresh_s is not None else self.fresh_s
        if key in self._items:
            self._drop(key)
        self._items[key] = _Entry(now + life, life if fresh is None else fresh, now, value)
        if self._weigh is not None:
            self.weight += self._weigh(value)
        while self._items and next(iter(self._items.values())).expires <= now:
            self._drop(next(iter(self._items)))
        while len(self._items) > self.maxsize or (
            self.maxweight and self.weight > self.maxweight and len(self._items) > 1
        ):
            dropped = self._drop(next(iter(self._items)))
            if dropped.expires > now and dropped.used_at + dropped.fresh_s > now:
                self.evicted += 1

    @overload
    def pop(self, key: K) -> V | None: ...
    @overload
    def pop[D](self, key: K, default: D) -> V | D: ...
    def pop(self, key: K, default: Any = None) -> Any:
        """Drop `key`; its live value, or `default`."""
        if key not in self._items:
            return default
        entry = self._drop(key)
        return entry.value if entry.expires > time.monotonic() else default

    def pop_where(self, drop: Callable[[K, V], bool]) -> None:
        """Drop every entry for which `drop(key, value)` is true. O(size): the cap bounds it."""
        for key in [k for k, e in self._items.items() if drop(k, e.value)]:
            self._drop(key)

    def clear(self) -> None:
        self._items.clear()
        self.weight = 0

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, key: object) -> bool:
        return self.get(key, _MISS) is not _MISS  # type: ignore[arg-type]  # any key misses


def clear_all() -> None:
    """Empty every registered cache."""
    for cache in _CACHES:
        cache.clear()


def evictions() -> list[tuple[str, int]]:
    """(name, evicted) of every cache built so far, for `loom.cache.evictions`."""
    totals: dict[str, int] = {}
    for cache in _CACHES:
        totals[cache.name] = totals.get(cache.name, 0) + cache.evicted
    return sorted(totals.items())


__all__ = [
    "CACHE_NAMES",
    "RECENT_USE_S",
    "TtlCache",
    "clear_all",
    "evictions",
    "parse_entries",
]

"""The scope-size flag: a namespace whose vectors pass `namespace_scan_ceiling_rows` is past
the size its exact vector scan is sized for (about a million rows), and a `memory.set` or a
`memory.bulk_set` into it says so on `degraded` (`namespace_over_scan_ceiling`). A flag, not
a bound: the write is stored, and a merge, which stores nothing, is not flagged.

The note rides the request's `degraded`, so an op that writes through either path
(`memory.pin`, `memory.move`, a procedure save, `memory.set_from_messages`, ...) carries it
too: the namespace it wrote into is past what its search is sized for.

The write never waits for the count. Each process keeps the namespace's count for
`namespace_scan_size_ttl_s`; a write that finds none, or an expired one, starts a refresh
beside its answer and is judged on what was kept: an expired count until the new one lands,
nothing when there is none yet (after a start, or once the namespace's count was evicted).
At most `namespace_scan_size_max_counts` counts run at once per process; a write that finds
that many running skips its refresh. `namespace.audit` reports the same ceiling from the
same count (`vector_rows`, finding `namespace_over_scan_ceiling`)."""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from typing import Any

from server.auth.context import org_quota_key
from server.core.background import detached_task
from server.core.ch import set_query_tag, set_quota_key
from server.memory.store import embeddings
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# (org, namespace) -> (counted at on the monotonic clock, vector rows)
_counts: dict[tuple[str, str], tuple[float, int]] = {}
# The refreshes running, one per (org, namespace).
_refreshing: dict[tuple[str, str], asyncio.Task[None]] = {}


def reset() -> None:
    _counts.clear()
    for task in _refreshing.values():
        task.cancel()
    _refreshing.clear()


async def vector_rows(org: str, namespace: str, *, ch: Any = None) -> int:
    """The namespace's vector rows its exact scan reads (`namespace_vector_rows`); the audit
    reads it here, as the identity package may not import the memory store."""
    return await embeddings.namespace_vector_rows(org, namespace, ch=ch)


async def refresh(org: str, namespace: str) -> None:
    """Count the namespace's vector rows again and keep the count. A failed count is kept as
    0, which clears the flag for a TTL: the flag is advisory, and a failing ClickHouse is
    not asked again at once."""
    key = (org, namespace)
    set_query_tag("memory.scan_ceiling_count")
    set_quota_key(org_quota_key(org))
    try:
        rows = await vector_rows(org, namespace)
    except Exception as e:  # noqa: BLE001 — an advisory count must not fail anything
        log.warning("scan ceiling count %s/%s failed: %s", org, namespace, e)
        rows = 0
    # Re-inserted last, so the dict's order is the counts' age and the oldest is first; a
    # loop, as the bound is live and a lowered one shrinks the cache.
    _counts.pop(key, None)
    while len(_counts) >= settings.namespace_scan_size_max_namespaces:
        del _counts[next(iter(_counts))]
    _counts[key] = (time.monotonic(), rows)


def _refreshed(key: tuple[str, str], task: asyncio.Task[None]) -> None:
    # Only this task's entry: one started after a `reset()` keeps its own.
    if _refreshing.get(key) is task:
        del _refreshing[key]


def flag_write(org: str, namespace: str) -> None:
    """Note `namespace_over_scan_ceiling` on this write's `degraded` when the kept count of
    the namespace's vector rows is past the ceiling; refresh a missing or expired count
    beside the answer."""
    ceiling = int(settings.namespace_scan_ceiling_rows)
    if ceiling <= 0:
        return
    key = (org, namespace)
    kept = _counts.get(key)
    stale = kept is None or time.monotonic() - kept[0] >= settings.namespace_scan_size_ttl_s
    if (
        stale
        and key not in _refreshing
        and len(_refreshing) < settings.namespace_scan_size_max_counts
    ):
        # Shared by every writer of the namespace: no caller's context, charged to the org.
        task = detached_task(refresh(org, namespace), name="scan-ceiling-count")
        _refreshing[key] = task
        task.add_done_callback(functools.partial(_refreshed, key))
    if kept is not None and kept[1] > ceiling:
        degradations.partial(
            "memory.search",
            "namespace_over_scan_ceiling",
            f"the namespace is past {ceiling} vector rows; its exact scan slows",
        )

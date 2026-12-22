"""The count of stored credentials past `credential_max_age_days`, by kind: what the
credential upkeep worker last counted (`server.identity.workers.credential_upkeep`), which
`LoomCredentialRotationDue` reads as `loom_credentials_overdue`.

The reading is reported while it is younger than two of the worker's intervals and only by
the process that holds the workers' lease, so the alert never holds on a count nobody
refreshes. It carries a kind label and no org or namespace.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from typing import Any

# The worker counts once an hour; a reading lasts two passes.
INTERVAL_S = 3600  # not a setting: the alert's freshness follows the worker's interval
FRESH_FOR_S = 2 * INTERVAL_S

_lock = threading.Lock()
_counts: dict[str, int] = {}
_at: float | None = None


def set_overdue(counts: Mapping[str, int], *, at: float) -> None:
    """Record the overdue counts by kind, read at monotonic time `at`; a kind with none
    reads 0. Never raises."""
    global _at
    try:
        with _lock:
            _counts.clear()
            _counts.update({str(k): int(n) for k, n in counts.items()})
            _at = float(at)
    except Exception:  # noqa: BLE001 — telemetry must never fail the worker's pass
        pass


def readings(now: float | None = None) -> dict[str, int]:
    """The counts by kind while the reading is fresh; {} once it is stale or before the
    first pass."""
    with _lock:
        if _at is None or (time.monotonic() if now is None else now) - _at >= FRESH_FOR_S:
            return {}
        return dict(_counts)


def reading(_options: Any) -> Any:
    """The gauge's callback."""
    from opentelemetry.metrics import Observation

    from server.workers import leader

    lease = leader.current()
    if lease is not None and not lease.held:
        return []
    return [Observation(n, attributes={"kind": kind}) for kind, n in sorted(readings().items())]


def forget() -> None:
    """Drop the reading, as a process that never counted holds none."""
    global _at
    with _lock:
        _counts.clear()
        _at = None

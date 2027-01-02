"""Whether a namespace stores any memory position, and whether one is at 0."""

from __future__ import annotations

from typing import Any

_NUMBERED = """
SELECT 1
FROM loom.memory FINAL
WHERE org = {org:String}
  AND namespace = {ns:String}
  AND seq IS NOT NULL
  AND tombstoned_at IS NULL
LIMIT 1
"""

_AT_ZERO = """
SELECT 1
FROM loom.memory FINAL
WHERE org = {org:String}
  AND namespace = {ns:String}
  AND seq = 0
  AND tombstoned_at IS NULL
LIMIT 1
"""


async def _exists(sql: str, org: str, namespace: str, *, ch: Any | None) -> bool:
    if ch is None:
        from server.core.ch import get_client

        ch = get_client()
    rows = await ch.query_all(sql, params={"org": org, "ns": namespace})
    return bool(rows)


async def any_numbered(org: str, namespace: str, *, ch: Any | None = None) -> bool:
    """True when the namespace holds a live row with a position."""
    return await _exists(_NUMBERED, org, namespace, ch=ch)


async def starts_at_zero(org: str, namespace: str, *, ch: Any | None = None) -> bool:
    """True when a live row is stored at position 0."""
    return await _exists(_AT_ZERO, org, namespace, ch=ch)

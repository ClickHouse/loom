"""Whether a namespace stores any memory position."""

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


async def any_numbered(org: str, namespace: str, *, ch: Any | None = None) -> bool:
    """True when the namespace holds a live row with a position."""
    if ch is None:
        from server.core.ch import get_client

        ch = get_client()
    rows = await ch.query_all(_NUMBERED, params={"org": org, "ns": namespace})
    return bool(rows)

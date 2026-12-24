"""The record of a dry run of a grant of a collection to `public`: an audit row the dry run
writes and waits for, which the confirm reads back to learn the counts the person saw."""

from __future__ import annotations

import json
from typing import Any, Final

from server.core.ch import decision_settings, sequential_reads
from server.core.repo_base import _CHClient, _default_client
from server.identity.domain.public_grant_audit import PREVIEW_EVENT

# The event of the dry run's audit row.
EVENT: Final = PREVIEW_EVENT

# The caller's newest record on the collection within a day that carries the hash, on the
# table's sort key.
_RECORDED: Final = """
SELECT subject FROM loom.audit_log
WHERE org = {org:String} AND namespace = {ns:String} AND event_type = {event:String}
  AND ts >= now64(3) - INTERVAL 1 DAY AND actor = {actor:String}
  AND JSONExtractString(subject, 'preview_sha256') = {h:String}
ORDER BY ts DESC
LIMIT 1
"""


async def recorded(
    org: str, namespace: str, preview_sha256: str, actor: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The subject of `actor`'s newest dry-run record on (org, namespace) within the last
    day whose hash is `preview_sha256`, read past every write a replica acknowledged; None
    when there is none."""
    params = {
        "org": org,
        "ns": namespace,
        "event": EVENT,
        "actor": actor,
        "h": preview_sha256,
    }
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            _RECORDED, params, settings=decision_settings()
        )
    return json.loads(rows[0]["subject"]) if rows else None

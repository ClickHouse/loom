"""The record of a dry run of a grant of a collection to `public`: an audit row the dry run
writes and waits for, which the confirm reads back to learn the counts the person saw."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any, Final

from server.core.ch import decision_settings, sequential_reads
from server.core.repo_base import _CHClient, _default_client
from server.settings import settings

# The event of the dry run's audit row.
PREVIEW_EVENT: Final = "grants.public_preview"
# The label the root secret is keyed under for `keyed`.
_KEY_LABEL: Final = b"loom.public_preview"

# The caller's newest record on the collection within a day that carries the keyed hash,
# on the table's sort key.
_RECORDED: Final = """
SELECT subject FROM loom.audit_log
WHERE org = {org:String} AND namespace = {ns:String} AND event_type = {event:String}
  AND ts >= now64(3) - INTERVAL 1 DAY AND actor = {actor:String}
  AND JSONExtractString(subject, 'preview_hmac') = {h:String}
ORDER BY ts DESC
LIMIT 1
"""


def keyed(preview_sha256: str) -> str:
    """`preview_sha256` keyed with the root secret, as the dry run's record and the
    confirm's op row store it. The plain hash covers the removal entries of the places the
    dry run's caller reads, and every reader of the collection is answered both rows as
    stored: one without the key cannot test a guessed place against the keyed value."""
    key = hmac.new(settings.jwt_secret.encode(), _KEY_LABEL, hashlib.sha256).digest()
    return hmac.new(key, preview_sha256.encode(), hashlib.sha256).hexdigest()


async def recorded(
    org: str, namespace: str, preview_sha256: str, actor: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The subject of `actor`'s newest dry-run record on (org, namespace) within the last
    day whose keyed hash is that of `preview_sha256`, read past every write a replica
    acknowledged; None when there is none."""
    params = {
        "org": org,
        "ns": namespace,
        "event": PREVIEW_EVENT,
        "actor": actor,
        "h": keyed(preview_sha256),
    }
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            _RECORDED, params, settings=decision_settings()
        )
    return json.loads(rows[0]["subject"]) if rows else None

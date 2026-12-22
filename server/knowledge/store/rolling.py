"""The statement behind a rolling source's removal of what outlived its window
(`server/knowledge/app/rolling_sweep.py`, docs/architecture/source-governance.md#rolling-sources).

`loom.chunks` holds every version's chunks under every embedding model, partitioned by the
month of `created_at`, so one keyset read over its key prefix finds every address of a
source that still holds text derived before a time: a live copy, a retired one, or a
version below a newer head. The age test sits in `WHERE`, so the months wholly newer are
pruned and only stale chunks are grouped."""

from __future__ import annotations

from datetime import datetime
from typing import Final

from server.core.ch import decision_reads
from server.core.datetimes import to_naive_utc_second
from server.core.repo_base import _CHClient, _default_client

_STALE: Final = (
    "SELECT source_uri FROM loom.chunks"
    " WHERE org = {org:String} AND namespace = {ns:String} AND has(tags, {tag:String})"
    " AND created_at < {stale_before:DateTime} AND source_uri > {after:String}"
    " GROUP BY source_uri ORDER BY source_uri LIMIT {limit:UInt64}"
)


async def stale_addresses(
    org: str,
    namespace: str,
    tag: str,
    *,
    stale_before: datetime,
    after: str,
    limit: int,
    ch: _CHClient | None = None,
) -> list[str]:
    """The next `limit` addresses past `after`, in address order, holding a chunk written
    under `tag` (`domain.home`) before `stale_before`, of any version, live or superseded.
    No FINAL: chunks are plain rows. A decision read: what it answers is removed."""
    with decision_reads():
        rows = await (ch or _default_client()).query_all(
            _STALE,
            params={
                "org": org,
                "ns": namespace,
                "tag": tag,
                "stale_before": to_naive_utc_second(stale_before),
                "after": after,
                "limit": limit,
            },
        )
    return [str(r["source_uri"]) for r in rows]


__all__ = ["stale_addresses"]

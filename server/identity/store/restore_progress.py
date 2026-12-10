"""Non-content journal for namespace restore plans and batch checkpoints."""

from __future__ import annotations

import json
from typing import Any

from server.core.ch_writes import committed_insert_settings
from server.core.repo_base import _CHClient


async def captured_count(ch: _CHClient, org: str, snapshot_id: str) -> int:
    """Whether a known snapshot can be imported without a capture proof."""
    row = await ch.query_one(
        """
        SELECT max(captured_count) AS captured_count FROM loom.namespace_snapshots
        WHERE org = {org:String} AND snapshot_id = {sid:UUID}
        SETTINGS select_sequential_consistency = 1
        """,
        params={"org": org, "sid": snapshot_id},
    )
    return int(row["captured_count"]) if row else 0


async def read(
    ch: _CHClient, org: str, namespace: str, snapshot_id: str, event: str, batch: int = 0
) -> dict[str, Any] | None:
    row = await ch.query_one(
        """
        SELECT details FROM loom.namespace_restore_progress
        WHERE org = {org:String} AND namespace = {ns:String} AND snapshot_id = {sid:UUID}
          AND event = {event:String} AND batch = {batch:UInt32}
        LIMIT 1
        SETTINGS select_sequential_consistency = 1
        """,
        params={"org": org, "ns": namespace, "sid": snapshot_id, "event": event, "batch": batch},
    )
    return dict(json.loads(row["details"])) if row is not None else None


async def write(
    ch: _CHClient,
    org: str,
    namespace: str,
    snapshot_id: str,
    event: str,
    details: dict[str, Any],
    *,
    batch: int = 0,
) -> None:
    await ch.insert(
        "loom.namespace_restore_progress",
        [
            {
                "org": org,
                "namespace": namespace,
                "snapshot_id": snapshot_id,
                "event": event,
                "batch": batch,
                "details": json.dumps(details, sort_keys=True),
            }
        ],
        settings=committed_insert_settings(),
    )

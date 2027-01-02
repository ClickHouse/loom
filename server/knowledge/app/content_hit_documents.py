"""What a hit of a content namespace carries of its document, read off its live head on its
shard in place of main's document row (`hit_documents`). Postgres mode only: no op, worker,
boot step or CLI command calls it until the content tier's switch routes the stack's read to
the shards.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from server.knowledge.app import copy_freshness, synced_from
from server.knowledge.app.synced_from import Hit
from server.knowledge.store import shard_tables
from server.observability import degradations

log = logging.getLogger(__name__)


async def content_source_states(org: str, hits: Sequence[Hit]) -> dict[tuple[str, str], str]:
    """`hit_documents.source_states` of hits of content namespaces: each copy's writer and
    metadata read off its live head on its shard (`shard_tables.live_heads`, one read by key
    over every copy's namespace) in place of main's document row, the copies a read leaves
    out left unread as `hit_documents.page_rows` leaves them."""
    unread = await synced_from.source_states(org, hits, {})
    if not unread:
        return unread
    try:
        kept = sorted(set(await copy_freshness.kept_at(org, list(unread))))
        heads = await shard_tables.live_heads(
            org,
            sorted({namespace for namespace, _ in kept}),
            where=" AND (h.namespace, h.source_uri) IN {kept:Array(Tuple(String, String))}",
            addresses=[uri for _, uri in kept],
            params={"kept": kept},
            sealed=True,
        )
        found: dict[tuple[str, str], Any] = {
            (h.entry.namespace, str(h.head["source_uri"])): {
                "actor": h.head["actor"],
                "metadata": h.sealed.get("metadata") or "{}",
            }
            for h in heads
        }
        return await synced_from.source_states(org, hits, found)
    except Exception as e:  # noqa: BLE001 — the passage is the answer; its source reads unknown
        degradations.partial("knowledge", "synced_at_unread", e)
        log.warning("source state unread: %s", type(e).__name__)
        return unread


__all__ = ["content_source_states"]

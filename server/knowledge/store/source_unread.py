"""Every statement of `loom.knowledge_source_unread`: the addresses a document source's
full listing saw and did not read, a sample of at most `UNREAD_SAMPLE_MAX` a part, each
under the namespace its copies would be in (`server.knowledge.domain.source_unread`),
with its row builder; and the one read of the copies whose access lists are past the
source's permission lag. The caller sets the query tag."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

from server.core.datetimes import as_aware_utc
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.source_unread import UNREAD_SAMPLE_MAX, Entry
from server.knowledge.domain.sources import KnowledgeSource

TABLE: Final = "loom.knowledge_source_unread"
UNREAD_MIGRATION: Final = 407  # the migration that creates the table
# A copy's time its access list was read, in epoch milliseconds: 0 for none, or for one
# that does not parse, which a read judges no evidence either.
_CHECKED_MS: Final = (
    "ifNull(toUnixTimestamp64Milli(parseDateTime64BestEffortOrNull("
    "JSONExtractString(access_json, 'checked_at'), 3, 'UTC')), 0)"
)


def unread_row(
    src: KnowledgeSource, listing_id: str, entry: Entry, *, namespace: str, at: datetime
) -> dict[str, Any]:
    """The one row builder of the table. The identity tuple's last three are '-': a
    listing is the sync's, no one's."""
    return {
        "org": src.org,
        "namespace": namespace,
        "source_id": src.source_id,
        "home_namespace": src.namespace,
        "source_name": src.name,
        "listing_id": listing_id,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "reason": entry.reason,
        "rule_id": entry.rule_id,
        "address": entry.address,
        "item_key": entry.item_key,
        "item_private": entry.item_private,
        "seen_at": at,
    }


async def insert(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """One insert of `rows` (`unread_row`): at most two samples, one a part."""
    if rows:
        await (ch or _default_client()).insert(TABLE, list(rows))


async def read_listing(
    org: str,
    namespaces: Sequence[str],
    source_id: str,
    listing_id: str,
    *,
    limit: int = 2 * UNREAD_SAMPLE_MAX,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The sampled rows of the listing `listing_id` of `source_id` in `namespaces`, by
    reason and address, at most `limit`."""
    return await (ch or _default_client()).query_all(
        "SELECT namespace, reason, rule_id, address, item_key, item_private, seen_at "
        f"FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace IN {nss:Array(String)} "
        "AND source_id = {sid:String} AND listing_id = {lid:String} "
        "ORDER BY reason, address LIMIT {n:UInt32}",
        params={
            "org": org,
            "nss": sorted(set(namespaces)),
            "sid": source_id,
            "lid": listing_id,
            "n": limit,
        },
    )


async def stale_copies(
    org: str,
    namespace: str,
    tag: str,
    *,
    cutoff: datetime,
    limit: int = UNREAD_SAMPLE_MAX,
    ch: _CHClient | None = None,
) -> tuple[list[str], int]:
    """The addresses of the first `limit` live copies under `tag` in `namespace` whose
    access list was read before `cutoff`, or holds no time it was read, and how many such
    copies there are. Run once a full listing, never by a request: it reads one source's
    copies under FINAL, within 30 seconds."""
    rows = await (ch or _default_client()).query_all(
        "SELECT source_uri, count() OVER () AS total FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND has(tags, {tag:String}) "
        f"AND superseded_at IS NULL AND {_CHECKED_MS} < {{cut:Int64}} "
        "ORDER BY source_uri LIMIT {n:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "tag": tag,
            "cut": int(as_aware_utc(cutoff).timestamp() * 1000),
            "n": limit,
        },
        settings={"max_execution_time": 30},
    )
    return [str(r["source_uri"]) for r in rows], int(rows[0]["total"]) if rows else 0


async def delete_namespaces(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> None:
    """Every row of `namespaces`: the erasure step's alone, which waits for the delete;
    no request does."""
    await (ch or _default_client()).execute(
        f"DELETE FROM {TABLE} "
        "WHERE org = {org:String} AND namespace IN {namespaces:Array(String)} "
        "SETTINGS lightweight_deletes_sync = 2",
        params={"org": org, "namespaces": sorted(set(namespaces))},
    )

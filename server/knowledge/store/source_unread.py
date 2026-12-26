"""Every statement of `loom.knowledge_source_unread`: the addresses a document source's
full listing saw and did not read, a sample of at most `UNREAD_SAMPLE_MAX` a part, each
under the namespace its copies would be in (`server.knowledge.domain.source_unread`),
with its row builder. The caller sets the query tag."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.source_unread import UNREAD_SAMPLE_MAX, Entry
from server.knowledge.domain.sources import KnowledgeSource

TABLE: Final = "loom.knowledge_source_unread"
UNREAD_MIGRATION: Final = 434  # the migration that creates the table


def unread_row(
    src: KnowledgeSource, listing_id: str, entry: Entry, *, namespace: str, at: datetime
) -> dict[str, Any]:
    """The one row builder of the table, `namespace` being the source's for a shared
    entry and a mirror's for a private one (`item_private`). The identity tuple's last
    three are '-': a listing is the sync's, no one's."""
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
        "item_private": namespace != src.namespace,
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
        "SELECT reason, rule_id, address, item_key, seen_at "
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


async def find(
    org: str,
    namespaces: Sequence[str],
    listings: Sequence[tuple[str, str]],
    addresses: Sequence[str],
    *,
    shared_only: bool,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The first sampled row at each of `addresses`, by namespace then reason, of the
    sources' listings named in `listings` (`(source_id, listing_id)`) in `namespaces`;
    with `shared_only`, of the rows whose item is not private. One row an address, so no
    address's rows take another's place under the bound. The caller binds a list that
    fits one parameter (`ch_params.chunks`)."""
    if not (listings and addresses):
        return []
    addrs = sorted(set(addresses))
    return await (ch or _default_client()).query_all(
        "SELECT namespace, source_id, reason, rule_id, address, item_key, item_private, seen_at "
        f"FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace IN {nss:Array(String)} "
        "AND (source_id, listing_id) IN {listings:Array(Tuple(String, String))} "
        "AND address IN {addrs:Array(String)} AND NOT ({shared:Bool} AND item_private) "
        "ORDER BY namespace, address, reason LIMIT 1 BY address LIMIT {n:UInt32}",
        params={
            "org": org,
            "nss": sorted(set(namespaces)),
            "listings": sorted(set(listings)),
            "addrs": addrs,
            "shared": shared_only,
            "n": len(addrs),
        },
    )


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

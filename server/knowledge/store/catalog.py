"""Every statement of `loom.knowledge_source_cards`: an admin's description and tags of a
document source or a repository document set, with its item descriptions and tags
(docs/features/knowledge.md, Source cards); and the catalogue leg's reads of the copies its
tags reach and of the state it keeps per card owner (`catalog_tags`).

A source's card is keyed by its name and the source id it was written for, so a source
re-added under the same name starts with a card of its own; a repository set's by
`repo:<repository>`, with no source id. Every write runs under the namespace's sources
lease and goes through `card_row`, which starts from the row read under that lease and
overlays only the columns the write changes, so a write never resets a column it does not
name, a later build's included (rmt_carry, within the one key)."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypedDict, cast

from server.core import ch_params
from server.core.datetimes import utc_now
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.core.rmt_carry import register
from server.core.versions import next_version
from server.knowledge.domain.catalog_card import CHANNEL_ITEM
from server.knowledge.domain.slack import ADDRESS_PREFIX as CHAT_PREFIX
from server.knowledge.domain.source_fields import (
    AUTHOR_KEY,
    CATALOG_TAGS_KEY,
    CREATED_KEY,
    ITEM_TYPE_KEY,
)
from server.knowledge.domain.sources import json_object
from server.knowledge.store import sources

TABLE_CARDS = "loom.knowledge_source_cards"
# Every admin column with the value a blank card holds (its DDL default). A change that
# adds a column adds its entry here, so the row builder, the blank card and the rmt_carry
# registration name it at once.
CARD_DEFAULTS: dict[str, Any] = {
    "description": "",
    "tags": [],
    "item_descriptions": {},
    "item_tags": {},
    "authority": "unrated",
}
ROW_COLUMNS = (
    "org",
    "namespace",
    "card_key",
    "source_id",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "updated_by",
    "updated_at",
    "version",
)
CARD_COLUMNS = (*ROW_COLUMNS, *CARD_DEFAULTS)
register(TABLE_CARDS, key=("org", "namespace", "card_key", "source_id"), columns=CARD_COLUMNS)
ITEM_MAPS = ("item_descriptions", "item_tags")  # a card's largest columns
STATE_TABLE = "loom.code_index_state"
CARDS_FLEET_READ = 100_000  # not a setting: one row per repository set of the deployment
# `catalog_card.item_key_of` over `source_uri`: `channel:<id>` of a chat address that
# names a channel, else ''.
_CHANNEL_SQL = f"splitByChar('/', substring(source_uri, {len(CHAT_PREFIX) + 1}))[2]"
ITEM_KEY_SQL = (
    f"if(startsWith(source_uri, '{CHAT_PREFIX}') AND {_CHANNEL_SQL} != '',"
    f" concat('{CHANNEL_ITEM}', {_CHANNEL_SQL}), '')"
)
# The metadata a copy's managed tags are computed from: its stamp and these facts, read
# in one parse of each row's metadata, as a named tuple the driver answers by name.
_FACTS = (CREATED_KEY, AUTHOR_KEY, ITEM_TYPE_KEY)
_FACTS_TYPE = f"Tuple({CATALOG_TAGS_KEY} Array(String), {', '.join(f'{k} String' for k in _FACTS)})"


class CardRow(TypedDict):
    org: str
    namespace: str
    card_key: str
    source_id: str
    agent: str
    user_id: str
    session_id: str
    actor: str
    source_class: str
    updated_by: str
    updated_at: datetime
    version: int
    description: str
    tags: list[str]
    item_descriptions: dict[str, str]
    item_tags: dict[str, list[str]]
    authority: str


def card_row(
    stored: CardRow | None,
    org: str,
    namespace: str,
    card_key: str,
    *,
    source_id: str,
    changes: Mapping[str, Any],
    actor: str,
    version: int,
) -> CardRow:
    """The one row builder of the table. It starts from `stored`, the row of the same key
    read under the sources lease, else from CARD_DEFAULTS, and overlays `changes` (column
    -> value; a column outside CARD_DEFAULTS raises ValueError). The writer actor is
    `actor` and `updated_by`, the class `asserted` (an admin wrote it)."""
    if unknown := sorted(set(changes) - set(CARD_DEFAULTS)):
        raise ValueError(f"not a card column: {', '.join(unknown)}")
    base: Mapping[str, Any] = stored or CARD_DEFAULTS
    columns = {c: copy.deepcopy(changes[c] if c in changes else base[c]) for c in CARD_DEFAULTS}
    row = {
        "org": org,
        "namespace": namespace,
        "card_key": card_key,
        "source_id": source_id,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": actor,
        "source_class": "asserted",
        "updated_by": actor,
        "updated_at": utc_now(),
        "version": version,
        **columns,
    }
    return cast("CardRow", row)


def blank_changes() -> dict[str, Any]:
    """Every CARD_DEFAULTS column at its default: what a removed source's card is written
    with."""
    return copy.deepcopy(CARD_DEFAULTS)


async def _select(
    columns: Sequence[str],
    where: str,
    params: Mapping[str, Any],
    keys: Sequence[tuple[str, ...]],
    ch: _CHClient | None,
) -> list[dict[str, Any]]:
    """`columns` of the cards `where` picks among `keys`, bound as `{keys:...}`: one
    statement for each list of keys a parameter carries."""
    client = ch or _default_client()
    rows: list[dict[str, Any]] = []
    for part in ch_params.chunks(sorted(set(keys))):
        rows += await client.query_all(
            f"SELECT {', '.join(columns)} FROM {TABLE_CARDS} FINAL "
            f"WHERE {where} LIMIT {{limit:UInt32}}",
            params={**params, "keys": part, "limit": len(part)},
        )
    return rows


async def read_cards(
    org: str, keys: Sequence[tuple[str, str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str, str], CardRow]:
    """{(namespace, card_key, source_id): row} of the cards among `keys`, every column,
    read across the org's namespaces: the row a write starts from."""
    rows = await _select(
        CARD_COLUMNS,
        "org = {org:String} AND (namespace, card_key, source_id) "
        "IN {keys:Array(Tuple(String, String, String))}",
        {"org": org},
        keys,
        ch,
    )
    return {
        (str(r["namespace"]), str(r["card_key"]), str(r["source_id"])): cast("CardRow", dict(r))
        for r in rows
    }


async def read_card_tags(
    keys: Sequence[tuple[str, str, str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str, str, str], dict[str, Any]]:
    """{(org, namespace, card_key, source_id): its tags, item tags and version} of the
    cards among `keys`, read across orgs on the table's whole key: what the copies of
    each card's owner are to carry (`catalog_tags`)."""
    rows = await _select(
        ("org", "namespace", "card_key", "source_id", "tags", "item_tags", "version"),
        "(org, namespace, card_key, source_id) "
        "IN {keys:Array(Tuple(String, String, String, String))}",
        {},
        keys,
        ch,
    )
    return {
        (str(r["org"]), str(r["namespace"]), str(r["card_key"]), str(r["source_id"])): r
        for r in rows
    }


async def read_shown_cards(
    org: str,
    namespace: str,
    keys: Sequence[tuple[str, str]],
    *,
    maps: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """{(card_key, source_id): what an answer shows} of the cards among `keys`: the row's
    version and every card column but the item maps, and the maps in `maps`. Never a
    write's start: a map left out is not empty."""
    shown = (c for c in CARD_DEFAULTS if c not in ITEM_MAPS)
    rows = await _select(
        ("card_key", "source_id", "version", *shown, *maps),
        "org = {org:String} AND namespace = {ns:String} "
        "AND (card_key, source_id) IN {keys:Array(Tuple(String, String))}",
        {"org": org, "ns": namespace},
        keys,
        ch,
    )
    return {(str(r["card_key"]), str(r["source_id"])): dict(r) for r in rows}


async def card_next_version(
    org: str, namespace: str, card_key: str, source_id: str, *, ch: _CHClient | None = None
) -> int:
    return await next_version(
        ch or _default_client(),
        TABLE_CARDS,
        {"org": org, "namespace": namespace, "card_key": card_key, "source_id": source_id},
    )


async def write_card(row: CardRow, *, ch: _CHClient | None = None) -> None:
    """One row built by `card_row`. The caller holds the namespace's sources lease, read
    the stored row under it and passed `card_next_version`."""
    await (ch or _default_client()).insert(TABLE_CARDS, [dict(row)])


async def delete_namespaces(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> None:
    """Every card of `namespaces`: the erasure step's alone, which waits for the delete;
    no request does."""
    await (ch or _default_client()).execute(
        f"DELETE FROM {TABLE_CARDS} "
        "WHERE org = {org:String} AND namespace IN {namespaces:Array(String)} "
        "SETTINGS lightweight_deletes_sync = 2",
        params={"org": org, "namespaces": sorted(set(namespaces))},
    )


async def source_link_hosts(
    org: str, namespace: str, tag: str, hosts: Sequence[str], *, ch: _CHClient | None = None
) -> list[str]:
    """Those of `hosts` that the links of a worker source's copies in `namespace` (its
    `tag`) name: the origins its card may link to, asked host by host, so the answer
    never depends on which of many hosts a scan reached first. One statement for each
    list of hosts a parameter carries. No FINAL: an older version's host is one the
    source used."""
    client = ch or _default_client()
    found: list[str] = []
    for part in ch_params.chunks(sorted(set(hosts))):
        rows = await client.query_all(
            "SELECT lower(domain(source_link)) AS host FROM loom.documents "
            "WHERE org = {org:String} AND namespace = {ns:String} AND superseded_at IS NULL "
            "AND has(tags, {tag:String}) AND source_link != '' "
            "AND lower(domain(source_link)) IN {hosts:Array(String)} "
            "LIMIT 1 BY host LIMIT {limit:UInt32}",
            params={"org": org, "ns": namespace, "tag": tag, "hosts": part, "limit": len(part)},
        )
        found += [str(r["host"]) for r in rows]
    return found


@dataclass(frozen=True, slots=True)
class CopyRow:
    """One copy a candidate read proposes: its address, its tags, the managed tags a write
    last stamped on it and the metadata facts its managed tags are computed from."""

    uri: str
    tags: list[str]
    stamped: list[str]
    facts: dict[str, str]


async def copy_page(
    org: str,
    namespace: str,
    *,
    tag: str,
    actor: str,
    after: str,
    limit: int,
    ch: _CHClient | None = None,
) -> list[CopyRow]:
    """Up to `limit` copies of `namespace` that carry the ownership `tag` and that `actor`
    wrote, by address after `after`: each address's newest row that is live and matches.
    No FINAL: the read pages by the sort key's prefix, and an older row that names a copy
    since moved is only a proposal, which the heads read under the claims decide. Read in
    key order, it stops a granule past its LIMIT (`sources.IN_ORDER`)."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT source_uri, tags, JSONExtract(metadata, '{_FACTS_TYPE}') AS facts"
        " FROM loom.documents"
        " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri > {after:String}"
        " AND superseded_at IS NULL AND has(tags, {tag:String}) AND actor = {actor:String}"
        " ORDER BY source_uri, version DESC LIMIT 1 BY source_uri LIMIT {n:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "after": after,
            "tag": tag,
            "actor": actor,
            "n": int(limit),
        },
        settings=sources.IN_ORDER,
    )
    return [
        CopyRow(
            uri=str(r["source_uri"]),
            tags=[str(t) for t in r["tags"]],
            stamped=[str(t) for t in r["facts"][CATALOG_TAGS_KEY]],
            facts={key: str(r["facts"][key]) for key in _FACTS},
        )
        for r in rows
    ]


async def repository_cards(*, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """Every repository set's card row of the deployment: org, namespace, card key and
    version. A card written back blank stays a row, so its tags are taken off too."""
    return await (ch or _default_client()).query_all(
        f"SELECT org, namespace, card_key, version FROM {TABLE_CARDS} FINAL"
        " WHERE startsWith(card_key, 'repo:') AND source_id = ''"
        " ORDER BY org, namespace, card_key LIMIT {limit:UInt32}",
        params={"limit": CARDS_FLEET_READ},
    )


async def read_owner_states(
    keys: Sequence[tuple[str, str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """{(org, namespace, state key): detail} of the catalogue leg's states among `keys`,
    read across orgs on the table's sorting key: one statement for each list of keys a
    parameter carries; a key with no row is absent."""
    wanted = sorted(set(keys))
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT org, namespace, state_key, detail FROM {STATE_TABLE} FINAL"
        " WHERE (org, namespace, state_key)"
        " IN {keys:Array(Tuple(String, String, String))} LIMIT {limit:UInt32}",
        {"keys": wanted, "limit": len(wanted)},
        "keys",
    )
    return {
        (str(r["org"]), str(r["namespace"]), str(r["state_key"])): json_object(
            str(r["detail"] or "")
        )
        for r in rows
    }


async def write_owner_state(
    org: str, namespace: str, key: str, detail: dict[str, Any], *, ch: _CHClient | None = None
) -> None:
    """A new full version of a card owner's state row, whose one writer holds the owner's
    lease (`catalog_tags.Owner.lease`)."""
    await sources.write_backfill_state(org, namespace, key, detail, ch=ch)

"""Every statement of `loom.knowledge_source_cards`: an admin's description and tags of a
document source or a repository document set, with its item descriptions and tags
(docs/features/knowledge.md, Source cards).

A source's card is keyed by its name and holds the source id it was written for; a
repository set's by `repo:<repository>`, with no source id. Every write runs under the
namespace's sources lease and goes through `card_row`, which starts from the row read
under that lease and overlays only the columns the write changes, so a write never
resets a column it does not name, a later build's included (rmt_carry)."""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, TypedDict, cast

from server.core import ch_params
from server.core.datetimes import utc_now
from server.core.repo_base import _CHClient, _default_client
from server.core.rmt_carry import register
from server.core.versions import next_version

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
register(TABLE_CARDS, key=("org", "namespace", "card_key"), columns=CARD_COLUMNS)
ITEM_MAPS = ("item_descriptions", "item_tags")  # a card's largest columns
_LINK_HOSTS = 20  # not a setting: the origins one worker source's lint reads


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
    """The one row builder of the table. It starts from `stored` when that row was
    written for `source_id`, else from CARD_DEFAULTS (a row of another id is another
    source's card), and overlays `changes` (column -> value; a column outside
    CARD_DEFAULTS raises ValueError). The writer actor is `actor` and `updated_by`, the
    class `asserted` (an admin wrote it)."""
    if unknown := sorted(set(changes) - set(CARD_DEFAULTS)):
        raise ValueError(f"not a card column: {', '.join(unknown)}")
    base: Mapping[str, Any] = (
        stored if stored is not None and stored["source_id"] == source_id else CARD_DEFAULTS
    )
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


async def _read(
    org: str, namespace: str, keys: Sequence[str], columns: Sequence[str], ch: _CHClient | None
) -> dict[str, dict[str, Any]]:
    """{card_key: `columns`} of the cards among `keys`: one statement for each list of keys
    a parameter carries."""
    client = ch or _default_client()
    out: dict[str, dict[str, Any]] = {}
    for part in ch_params.chunks(sorted(set(keys))):
        rows = await client.query_all(
            f"SELECT {', '.join(columns)} FROM {TABLE_CARDS} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND card_key IN {keys:Array(String)} LIMIT {limit:UInt32}",
            params={"org": org, "ns": namespace, "keys": part, "limit": len(part)},
        )
        out.update((str(r["card_key"]), dict(r)) for r in rows)
    return out


async def read_cards(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, CardRow]:
    """{card_key: row} of the cards among `keys`, every column: the row a write starts
    from."""
    return cast("dict[str, CardRow]", await _read(org, namespace, keys, CARD_COLUMNS, ch))


async def read_shown_cards(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    maps: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> dict[str, dict[str, Any]]:
    """{card_key: what an answer shows} of the cards among `keys`: the source id and every
    card column but the item maps, and the maps in `maps`. Never a write's start: a map
    left out is not empty."""
    columns = ("card_key", "source_id", *(c for c in CARD_DEFAULTS if c not in ITEM_MAPS))
    return await _read(org, namespace, keys, (*columns, *maps), ch)


async def card_next_version(
    org: str, namespace: str, card_key: str, *, ch: _CHClient | None = None
) -> int:
    return await next_version(
        ch or _default_client(),
        TABLE_CARDS,
        {"org": org, "namespace": namespace, "card_key": card_key},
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
    org: str, namespace: str, tag: str, *, ch: _CHClient | None = None
) -> list[str]:
    """The hosts of the links a worker source's copies in `namespace` carry (its `tag`):
    the origins its card may link to. No FINAL: the answer is a set of hosts, and an
    older version's host is one the source used."""
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT lower(domain(source_link)) AS host FROM loom.documents "
        "WHERE org = {org:String} AND namespace = {ns:String} AND superseded_at IS NULL "
        "AND has(tags, {tag:String}) AND source_link != '' "
        f"LIMIT {_LINK_HOSTS}",
        params={"org": org, "ns": namespace, "tag": tag},
    )
    return [str(r["host"]) for r in rows if r.get("host")]

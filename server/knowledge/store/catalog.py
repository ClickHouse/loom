"""Every statement of `loom.knowledge_source_cards`: an admin's description and tags of a
document source or a repository document set, with its item descriptions and tags
(docs/features/knowledge.md, Source cards); the catalogue leg's reads of the copies its
tags reach and of the state it keeps per card owner (`catalog_tags`); and
`loom.knowledge_source_stats`, the items, copy counts and clocks the catalogue shows of
each source, one generation per refresh (`catalog_stats`), and the last probe of a card's
examples with the fields its source's last complete listing provided (`catalog_probe`);
and `loom.knowledge_catalog_index`, each card's line and its vector, which the `catalog`
search section ranks (`catalog_section`).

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
from datetime import date, datetime
from typing import Any, Literal, TypedDict, cast

from server.core import ch_params
from server.core.ch import decision_reads
from server.core.datetimes import as_aware_utc, utc_now
from server.core.hashing import sha256_text
from server.core.naming import not_reserved_sql
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.core.rmt_carry import register
from server.core.versions import next_version
from server.knowledge.domain import card_tags
from server.knowledge.domain.catalog_card import (
    CHANNEL_ITEM,
    COST_WINDOW_DAYS,
    INDEX_INCOMPLETE,
    INDEX_MARKER_TYPE,
    TEAM_ITEM,
)
from server.knowledge.domain.linear_address import ADDRESS_PREFIX as TRACKER_PREFIX
from server.knowledge.domain.slack import ADDRESS_PREFIX as CHAT_PREFIX
from server.knowledge.domain.source_fields import (
    AUTHOR_KEY,
    CATALOG_TAGS_KEY,
    CREATED_KEY,
    ITEM_TYPE_KEY,
    SOURCE_CONTAINER,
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
    "examples": "[]",
    "archived_on": None,
    "preferred_sources": [],
    # The contract an admin set, each canonical JSON (`contract_choice.columns_of`).
    "mode_choices": "{}",
    "lag_bounds": "{}",
    "terms_override": "",
    # flag or withhold: what a native source's reads do past its deletion bound.
    "deletion_lag_action": "flag",
    "owner_webhook": "",
    "derived": False,
    "mail": "",
    # What the table profile a worker source's turn last reported does with the access
    # columns its table holds (`exposure.HONOURED_ACL`); '' for none reported.
    "acl_columns": "",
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
# not a setting: rows of one deployment-wide card read, a card per repository set
# (`repository_cards`) or per source card with examples (`cards_with_examples`)
CARDS_FLEET_READ = 100_000
# `catalog_card.item_key_of` over `source_uri` and `source_container`: `channel:<id>` of
# a chat address that names a channel, `team:<id>` of a tracker issue whose metadata names
# its team, else ''.
_CHANNEL_SQL = f"splitByChar('/', substring(source_uri, {len(CHAT_PREFIX) + 1}))[2]"
_TRACKER_KIND_SQL = f"splitByChar('/', substring(source_uri, {len(TRACKER_PREFIX) + 1}))[2]"
_CONTAINER_SQL = f"JSONExtractString(metadata, '{SOURCE_CONTAINER}')"
ITEM_KEY_SQL = (
    f"multiIf(startsWith(source_uri, '{CHAT_PREFIX}') AND {_CHANNEL_SQL} != '',"
    f" concat('{CHANNEL_ITEM}', {_CHANNEL_SQL}),"
    f" startsWith(source_uri, '{TRACKER_PREFIX}') AND {_TRACKER_KIND_SQL} = 'issue'"
    f" AND {_CONTAINER_SQL} != '', concat('{TEAM_ITEM}', {_CONTAINER_SQL}), '')"
)
# The metadata a copy's managed tags are computed from: its stamp and these facts, read
# in one parse of each row's metadata, as a named tuple the driver answers by name.
_FACTS = (CREATED_KEY, AUTHOR_KEY, ITEM_TYPE_KEY, SOURCE_CONTAINER)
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
    examples: str
    archived_on: date | None
    preferred_sources: list[str]
    mode_choices: str
    lag_bounds: str
    terms_override: str
    deletion_lag_action: str
    owner_webhook: str
    derived: bool
    mail: str
    acl_columns: str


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


async def owner_webhooks(
    org: str, keys: Sequence[tuple[str, str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str, str], str]:
    """{(namespace, card_key, source_id): owner webhook id} of the cards among `keys` that
    name one, read across the org's namespaces."""
    rows = await _select(
        ("namespace", "card_key", "source_id", "owner_webhook"),
        "org = {org:String} AND (namespace, card_key, source_id) "
        "IN {keys:Array(Tuple(String, String, String))} AND owner_webhook != ''",
        {"org": org},
        keys,
        ch,
    )
    return {
        (str(r["namespace"]), str(r["card_key"]), str(r["source_id"])): str(r["owner_webhook"])
        for r in rows
    }


async def read_mail(
    org: str, namespace: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], str]:
    """{(card_key, source_id): its `mail` column} of the cards among `keys` that name a mail
    source's fields: what a claim, a commit and a list read to decide a mail source's
    mailboxes. A decision read."""
    with decision_reads():
        rows = await _select(
            ("card_key", "source_id", "mail"),
            "org = {org:String} AND namespace = {ns:String} "
            "AND (card_key, source_id) IN {keys:Array(Tuple(String, String))} AND mail != ''",
            {"org": org, "ns": namespace},
            keys,
            ch,
        )
    return {(str(r["card_key"]), str(r["source_id"])): str(r["mail"]) for r in rows}


async def read_ack_fields(
    org: str, namespace: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], dict[str, str]]:
    """{(card_key, source_id): its `mail` and `acl_columns` columns} of the cards among
    `keys` that hold either: what the acknowledgement's stamp pass reads to decide whether
    a worker source's card says it needs one (`exposure.card_needs_ack`). A decision
    read."""
    with decision_reads():
        rows = await _select(
            ("card_key", "source_id", "mail", "acl_columns"),
            "org = {org:String} AND namespace = {ns:String} "
            "AND (card_key, source_id) IN {keys:Array(Tuple(String, String))} "
            "AND (mail != '' OR acl_columns != '')",
            {"org": org, "ns": namespace},
            keys,
            ch,
        )
    return {
        (str(r["card_key"]), str(r["source_id"])): {
            "mail": str(r["mail"]),
            "acl_columns": str(r["acl_columns"]),
        }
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


async def _source_cards(
    org: str,
    namespaces: Sequence[str],
    columns: Sequence[str],
    *,
    where: Sequence[str] = (),
    params: Mapping[str, Any] | None = None,
    limit: int,
    ch: _CHClient | None,
) -> list[dict[str, Any]]:
    """`columns` of at most `limit` source cards of `namespaces` that `where` picks, bound
    in `params`, a repository set's (keyed with no source id) aside: one statement for
    each list of names a parameter carries, until `limit` rows are read."""
    client = ch or _default_client()
    picked = " AND ".join(
        ("org = {org:String}", "namespace IN {ns:Array(String)}", "source_id != ''", *where)
    )
    rows: list[dict[str, Any]] = []
    for part in ch_params.chunks(sorted(set(namespaces))):
        rows += await client.query_all(
            f"SELECT {', '.join(columns)} FROM {TABLE_CARDS} FINAL "
            f"WHERE {picked} LIMIT {{limit:UInt32}}",
            params={**(params or {}), "org": org, "ns": part, "limit": limit - len(rows)},
        )
        if len(rows) >= limit:
            break
    return rows


async def card_lifecycles(
    org: str, namespaces: Sequence[str], *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """namespace, card_key, source_id, archived_on, preferred_sources and authority of at
    most `limit` source cards of `namespaces`, a repository set's aside: what a read
    labels its hits with and grades them by. Every card, archived or not, since each
    holds a grade."""
    return await _source_cards(
        org,
        namespaces,
        ("namespace", "card_key", "source_id", "archived_on", "preferred_sources", "authority"),
        limit=limit,
        ch=ch,
    )


async def withholding_cards(
    org: str, namespaces: Sequence[str], *, limit: int, ch: _CHClient | None = None
) -> list[tuple[str, str, str]]:
    """(namespace, source name, source id) of at most `limit` source cards of
    `namespaces` whose deletion action is not `flag`, a repository set's aside: the
    sources whose documents a read leaves out past their deletion bound, before their
    registrations are checked (`copy_freshness`). A read on the key's prefix that answers
    no row in most namespaces."""
    rows = await _source_cards(
        org,
        namespaces,
        ("namespace", "card_key", "source_id"),
        where=("deletion_lag_action != {flag:String}",),
        params={"flag": "flag"},
        limit=limit,
        ch=ch,
    )
    return [(str(r["namespace"]), str(r["card_key"]), str(r["source_id"])) for r in rows]


async def _card_value(
    org: str, namespace: str, card_key: str, source_id: str, column: str, ch: _CHClient | None
) -> Any:
    """`column` of the card of `card_key` written for the source `source_id` in
    `namespace`; None when there is no such card."""
    rows = await _select(
        (column,),
        "org = {org:String} AND namespace = {ns:String} "
        "AND (card_key, source_id) IN {keys:Array(Tuple(String, String))}",
        {"org": org, "ns": namespace},
        [(card_key, source_id)],
        ch,
    )
    return rows[0][column] if rows else None


async def card_authority(
    org: str, namespace: str, card_key: str, source_id: str, *, ch: _CHClient | None = None
) -> str | None:
    """The stored grade of the card of `card_key` written for the source `source_id` in
    `namespace`; None when there is no such card."""
    grade = await _card_value(org, namespace, card_key, source_id, "authority", ch)
    return None if grade is None else str(grade)


async def card_derived(
    org: str, namespace: str, card_key: str, source_id: str, *, ch: _CHClient | None = None
) -> bool:
    """Whether the card of `card_key` written for `source_id` says its source's documents
    are produced from Loom reads; False for no card. A decision read: the flag decides
    whether an entry that declares nothing is refused or labelled as from outside Loom."""
    with decision_reads():
        return bool(await _card_value(org, namespace, card_key, source_id, "derived", ch))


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


# --------------------------------------------------------------------------------------
# loom.knowledge_source_stats: what the catalogue shows of a source that a refresh computes
# --------------------------------------------------------------------------------------

TABLE_STATS = "loom.knowledge_source_stats"
STATS_MIGRATION = 301  # the migration that creates the stats table
STATS_READ_MAX = 100_000  # not a setting: rows one read of the stats returns, a statement's bound
STATS_SOURCES_READ_MAX = 100_000  # not a setting: an org's sources one per-source read returns
# A namespace's document sets are rows of no source (`source_id` ''): `sets` names the
# generation of its `pushed` and `repo_set` rows that stands (`catalog_sets`). A
# `contract` row holds whether a worker source's qualification lost a word
# (`catalog_stats.write_contracts`). `advice` is a source's mode advice, one row a
# generation (`mode_advice`).
StatKind = Literal[
    "item", "count", "clocks", "probe", "fields", "sets", "pushed", "repo_set", "contract", "advice"
]
SETS_SOURCE = ""  # the source id of a namespace's document set rows
# Every column a stats row is written with but STAT_IDENTITY and the version (the column's
# DEFAULT), with the value of a row that does not set it.
STAT_DEFAULTS: dict[str, Any] = {
    "agent": "-",
    "user_id": "-",
    "session_id": "-",
    "item_key": "",
    "access_digest": "",
    "access_json": "",
    "item_name": "",
    "item_private": False,
    "follow_state": "",
    "confirmation": "",
    "pending_since": None,
    "listing_state": "",
    "content_state": "",
    "content_at": None,
    "documents": 0,
    "oldest_at": None,
    "newest_at": None,
    "body": "{}",
}
# The columns every stats row names, which `stat_row` takes by position or keyword.
STAT_IDENTITY = (
    "org",
    "namespace",
    "source_id",
    "home_namespace",
    "source_name",
    "kind",
    "computed_at",
)
STAT_COLUMNS = (*STAT_IDENTITY, *STAT_DEFAULTS)


class StatRow(TypedDict):
    org: str
    namespace: str
    source_id: str
    home_namespace: str
    source_name: str
    kind: str
    computed_at: datetime
    agent: str
    user_id: str
    session_id: str
    item_key: str
    access_digest: str
    access_json: str
    item_name: str
    item_private: bool
    follow_state: str
    confirmation: str
    pending_since: datetime | None
    listing_state: str
    content_state: str
    content_at: datetime | None
    documents: int
    oldest_at: datetime | None
    newest_at: datetime | None
    body: str


class ShownStat(TypedDict):
    """What a catalogue read takes of an item or a count row: the columns that place it
    and those its card shows, of item rows and of count rows."""

    namespace: str
    source_id: str
    kind: str
    item_key: str
    item_name: str
    item_private: bool
    follow_state: str
    confirmation: str
    pending_since: datetime | None
    listing_state: str
    content_state: str
    content_at: datetime | None
    access_json: str
    documents: int
    oldest_at: datetime | None
    newest_at: datetime | None


SHOWN_COLUMNS = tuple(ShownStat.__annotations__)


def stat_row(
    org: str,
    namespace: str,
    source_id: str,
    *,
    home_namespace: str,
    source_name: str,
    kind: StatKind,
    computed_at: datetime,
    **columns: Any,
) -> StatRow:
    """The one row builder of the stats table: every STAT_DEFAULTS column at its default,
    `columns` over them (a column outside them raises ValueError). The identity tuple's
    last three are '-': a row derived from copies is no one's."""
    if unknown := sorted(set(columns) - set(STAT_DEFAULTS)):
        raise ValueError(f"not a stats column: {', '.join(unknown)}")
    row = {
        "org": org,
        "namespace": namespace,
        "source_id": source_id,
        "home_namespace": home_namespace,
        "source_name": source_name,
        "kind": kind,
        "computed_at": computed_at,
        **STAT_DEFAULTS,
        **columns,
    }
    return cast("StatRow", row)


async def count_rows(
    org: str,
    namespace: str,
    *,
    tags: Sequence[str],
    actors: Sequence[str],
    per_owner: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The live copies of `namespace` that carry one of the ownership `tags` and that one of
    `actors` wrote, counted by owner tag, writer, item key and access list, with each group's
    oldest and newest date: one read of a copy namespace for every owner asked, at most
    `per_owner` groups of each (owner tag, writer). FINAL: a count is of the newest
    versions."""
    tags, actors = sorted(set(tags)), sorted(set(actors))
    return await (ch or _default_client()).query_all(
        f"SELECT owner_tag, actor, {ITEM_KEY_SQL} AS item_key, access_json,"
        " count() AS documents, min(dated_at) AS oldest_at, max(dated_at) AS newest_at"
        " FROM loom.documents FINAL"
        " ARRAY JOIN arrayFilter(t -> has({tags:Array(String)}, t), tags) AS owner_tag"
        " WHERE org = {org:String} AND namespace = {ns:String} AND superseded_at IS NULL"
        " AND hasAny(tags, {tags:Array(String)}) AND actor IN {actors:Array(String)}"
        " GROUP BY owner_tag, actor, item_key, access_json"
        " ORDER BY owner_tag, actor, item_key, access_json"
        " LIMIT {per:UInt32} BY owner_tag, actor LIMIT {n:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "tags": tags,
            "actors": actors,
            "per": int(per_owner),
            "n": int(per_owner) * len(tags) * len(actors),
        },
    )


async def copies_marks(
    org: str, namespace: str, tags: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, str]:
    """{ownership tag: its mark} of each of `tags`: how many rows of `namespace` carry the
    tag and their newest row version, as one word, '0:0' for a tag no row carries. A write
    or a delete of an owner's copies moves its mark and no other owner's, so copies counted
    under the same mark are counted again only when their own moved. A background merge
    that drops a copy's older versions moves the row count too, so a write can cause one
    more count of its owner once its versions merge. A mark that a merge leaves alone
    counts distinct addresses, about twice the bytes and six times the memory of this one
    on every read, to save one count after a write. One read of the namespace, which the
    tags' skipping index narrows; no FINAL: two columns of its rows."""
    wanted = sorted(set(tags))
    if not wanted:
        return {}
    rows = await (ch or _default_client()).query_all(
        "SELECT owner_tag, count() AS n, max(version) AS newest FROM loom.documents"
        " ARRAY JOIN arrayFilter(t -> has({tags:Array(String)}, t), tags) AS owner_tag"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND hasAny(tags, {tags:Array(String)})"
        " GROUP BY owner_tag LIMIT {n:UInt32}",
        params={"org": org, "ns": namespace, "tags": wanted, "n": len(wanted)},
    )
    found = {str(r["owner_tag"]): f"{int(r['n'])}:{int(r['newest'])}" for r in rows}
    return {tag: found.get(tag, "0:0") for tag in wanted}


# A generation of one source's rows of one kind: (namespace, source id, kind, computed_at).
GenerationKey = tuple[str, str, StatKind, datetime]


async def read_stats(
    org: str, generations: Sequence[GenerationKey], *, ch: _CHClient | None = None
) -> list[ShownStat]:
    """The SHOWN_COLUMNS of the rows of `generations`, each named by its exact key, which
    the source's newest clocks row holds (`newest_clocks_of`), in key order: at most
    STATS_READ_MAX + 1, so the caller tells a read STATS_READ_MAX cut."""
    if not generations:
        return []
    keys = sorted(set(generations))
    rows = await (ch or _default_client()).query_all(
        f"SELECT {', '.join(SHOWN_COLUMNS)} FROM {TABLE_STATS} FINAL"
        " WHERE org = {org:String} AND namespace IN {nss:Array(String)}"
        " AND source_id IN {ids:Array(String)} AND kind IN {kinds:Array(String)}"
        " AND (namespace, source_id, kind, computed_at)"
        " IN {keys:Array(Tuple(String, String, String, DateTime64(3, 'UTC')))}"
        " ORDER BY namespace, source_id, kind, item_key, access_digest"
        " LIMIT {limit:UInt32}",
        params={
            "org": org,
            "nss": sorted({k[0] for k in keys}),
            "ids": sorted({k[1] for k in keys}),
            "kinds": sorted({k[2] for k in keys}),
            "keys": keys,
            "limit": STATS_READ_MAX + 1,
        },
    )
    return cast("list[ShownStat]", rows)


# A source's newest clocks row: when it was written and its body.
Clocked = tuple[datetime, str]


def _newest_where(where: str) -> str:
    """A WHERE clause that keeps the newest row of each kind of each (org, namespace, source
    id) that `where`, which names the kinds and the orgs, keeps: the newest times are found
    over the key's columns, then the body is read of those rows alone, never of the older
    rows the TTL keeps."""
    return (
        f"{where} AND (org, namespace, source_id, kind, computed_at) IN ("
        f"SELECT org, namespace, source_id, kind, max(computed_at) FROM {TABLE_STATS}"
        f" WHERE {where} GROUP BY org, namespace, source_id, kind)"
    )


def _newest_sql(where: str) -> str:
    # One row per source without FINAL: a retried insert carries its batch's deduplication
    # token, so ClickHouse keeps one copy, and two refreshes of a source, one after the
    # other under its lease, never share a computed_at; of two probes that ran at once the
    # newest stands.
    return (
        f"SELECT org, namespace, source_id, computed_at, body FROM {TABLE_STATS}"
        f" WHERE {_newest_where(where)}"
        " LIMIT 1 BY org, namespace, source_id LIMIT {limit:UInt64}"
    )


def _clocked(rows: Sequence[Mapping[str, Any]]) -> dict[tuple[str, str, str], Clocked]:
    return {
        (str(r["org"]), str(r["namespace"]), str(r["source_id"])): (
            r["computed_at"],
            str(r["body"]),
        )
        for r in rows
    }


# A read pinned to the rows a first page read: those written at or before its time.
_AT_OR_BEFORE = " AND computed_at <= {at:DateTime64(3, 'UTC')}"


def _pinned(where: str, params: dict[str, Any], at_or_before: datetime | None) -> str:
    if at_or_before is None:
        return where
    params["at"] = at_or_before
    return where + _AT_OR_BEFORE


async def newest_clocks_of(
    org: str,
    namespaces: Sequence[str],
    source_ids: Sequence[str],
    *,
    at_or_before: datetime | None = None,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], Clocked]:
    """{(namespace, source id): newest clocks row} of `source_ids` in `namespaces`, which
    says when each source was last refreshed and which item and count generations stand;
    the newest written `at_or_before` when given, so later pages of one catalogue read the
    generations its first page read. No FINAL: a generation has one clocks row
    (`_newest_sql`)."""
    if not namespaces or not source_ids:
        return {}
    params: dict[str, Any] = {
        "org": org,
        "nss": sorted(set(namespaces)),
        "ids": sorted(set(source_ids)),
        "limit": len(set(namespaces)) * len(set(source_ids)),
    }
    where = _pinned(
        "kind = 'clocks' AND org = {org:String} AND namespace IN {nss:Array(String)}"
        " AND source_id IN {ids:Array(String)}",
        params,
        at_or_before,
    )
    rows = await (ch or _default_client()).query_all(_newest_sql(where), params=params)
    return {key[1:]: clocked for key, clocked in _clocked(rows).items()}


async def newest_sets(
    org: str,
    namespaces: Sequence[str],
    *,
    at_or_before: datetime | None = None,
    ch: _CHClient | None = None,
) -> dict[str, Clocked]:
    """{namespace: newest `sets` row} of `namespaces`, which says when its document sets
    were last read and which generation of their rows stands; the newest written
    `at_or_before` when given. No FINAL, as `newest_clocks_of`."""
    if not namespaces:
        return {}
    params: dict[str, Any] = {
        "org": org,
        "nss": sorted(set(namespaces)),
        "none": SETS_SOURCE,
        "limit": len(set(namespaces)),
    }
    where = _pinned(
        "kind = 'sets' AND org = {org:String} AND namespace IN {nss:Array(String)}"
        " AND source_id = {none:String}",
        params,
        at_or_before,
    )
    rows = await (ch or _default_client()).query_all(_newest_sql(where), params=params)
    return {key[1]: clocked for key, clocked in _clocked(rows).items()}


async def pushed_sets(
    org: str,
    namespace: str,
    *,
    reserved: str,
    actors: Sequence[str],
    top: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The `top` tags with the most live documents of `namespace` that every reader of it
    may read (no access list, no user, no removal entry) and none of `actors` wrote, each
    with its count and newest date: the sets pushed to the namespace. A tag `reserved`
    matches (a prefix Loom writes) is none. FINAL: the tags of the newest versions. The
    counts are kept once per namespace and served to each of its readers, so a document a
    removal may hide from one of them is counted for none."""
    return await (ch or _default_client()).query_all(
        "SELECT t AS tag, count() AS documents, max(dated_at) AS newest_at"
        " FROM loom.documents FINAL"
        " ARRAY JOIN arrayFilter(x -> NOT match(x, {reserved:String}), tags) AS t"
        " WHERE org = {org:String} AND namespace = {ns:String} AND superseded_at IS NULL"
        " AND actor NOT IN {actors:Array(String)} AND access_json = '' AND user_id = '-'"
        " AND empty(reach_removed)"
        " GROUP BY t ORDER BY documents DESC, newest_at DESC, t LIMIT {top:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "reserved": reserved,
            "actors": sorted(set(actors)),
            "top": int(top),
        },
    )


async def repo_sets(
    org: str,
    namespace: str,
    *,
    root: str,
    actor: str,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """At most `limit` repository document sets of `namespace`, by their `repo:<id>` tag:
    the live documents at addresses under `root` that `actor` wrote and every reader of
    the namespace may read, counted with their newest date. FINAL, and kept for every
    reader, as `pushed_sets`."""
    return await (ch or _default_client()).query_all(
        "SELECT t AS tag, count() AS documents, max(dated_at) AS newest_at"
        " FROM loom.documents FINAL"
        " ARRAY JOIN arrayFilter(x -> startsWith(x, {tag:String}), tags) AS t"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND startsWith(source_uri, {root:String}) AND superseded_at IS NULL"
        " AND actor = {actor:String} AND access_json = '' AND user_id = '-'"
        " AND empty(reach_removed)"
        " GROUP BY t ORDER BY documents DESC, t LIMIT {limit:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "tag": card_tags.REPO_PREFIX,
            "root": root,
            "actor": actor,
            "limit": int(limit),
        },
    )


async def newest_clocks(
    orgs: Sequence[str], *, ch: _CHClient | None = None
) -> dict[tuple[str, str, str], Clocked]:
    """{(org, namespace, source id): newest clocks row} of every source of `orgs` shown
    to every reader of its namespace, within the table's TTL: when each was last
    refreshed and when its copies were last counted. A mirror's rows are not read: the
    governance pass, whose figures are public, never reaches one. One statement over the
    key's prefix, bounded at STATS_SOURCES_READ_MAX rows for each org asked."""
    wanted = sorted(set(orgs))
    if not wanted:
        return {}
    rows = await (ch or _default_client()).query_all(
        _newest_sql(
            "kind = 'clocks' AND org IN {orgs:Array(String)} AND namespace = home_namespace"
        ),
        params={"orgs": wanted, "limit": STATS_SOURCES_READ_MAX * len(wanted)},
    )
    return _clocked(rows)


async def write_stats(rows: Sequence[StatRow], *, ch: _CHClient | None = None) -> None:
    """One insert of `rows`: a generation, every row of one source and one `computed_at`;
    the `contract` rows of many sources one pass writes (`catalog_stats.write_contracts`),
    each its own source's newest; or the one row of each source of a namespace whose
    generation is a row (`advice`), of one `computed_at`."""
    if rows:
        await (ch or _default_client()).insert(TABLE_STATS, [dict(r) for r in rows])


async def newest_of(
    org: str,
    namespace: str,
    source_ids: Sequence[str],
    kinds: Sequence[StatKind],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, StatKind], Clocked]:
    """{(source id, kind): newest row} of each of `kinds` of `source_ids` in `namespace`, in
    one statement: a card's last probe and the fields its last complete listing provided.
    No FINAL, as `_newest_sql`."""
    ids, wanted = sorted(set(source_ids)), sorted(set(kinds))
    if not ids or not wanted:
        return {}
    rows = await (ch or _default_client()).query_all(
        f"SELECT source_id, kind, computed_at, body FROM {TABLE_STATS} WHERE "
        + _newest_where(
            "kind IN {kinds:Array(String)} AND org = {org:String} AND namespace = {ns:String}"
            " AND source_id IN {ids:Array(String)}"
        )
        + " LIMIT 1 BY source_id, kind LIMIT {limit:UInt64}",
        params={
            "kinds": wanted,
            "org": org,
            "ns": namespace,
            "ids": ids,
            "limit": len(ids) * len(wanted),
        },
    )
    return {(str(r["source_id"]), r["kind"]): (r["computed_at"], str(r["body"])) for r in rows}


async def newest_probes(
    orgs: Sequence[str], *, ch: _CHClient | None = None
) -> dict[tuple[str, str, str], Clocked]:
    """{(org, namespace, source id): newest probe row} of every source of `orgs`, within
    the table's TTL: when each card's examples last ran and whether they flag it. A probe
    row is in its source's own namespace, a mirrored source's too: it holds what a plain
    reader of the namespace finds. One statement, bounded as `newest_clocks`."""
    wanted = sorted(set(orgs))
    if not wanted:
        return {}
    rows = await (ch or _default_client()).query_all(
        _newest_sql(
            "kind = 'probe' AND org IN {orgs:Array(String)} AND namespace = home_namespace"
        ),
        params={"orgs": wanted, "limit": STATS_SOURCES_READ_MAX * len(wanted)},
    )
    return _clocked(rows)


async def newest_contracts(
    orgs: Sequence[str], *, ch: _CHClient | None = None
) -> dict[tuple[str, str, str], Clocked]:
    """{(org, namespace, source id): newest contract row} of every source of `orgs` that
    has one, within the table's TTL. A contract row is in its source's own namespace, a
    mirrored source's too: it holds capability words, nothing of a mirror. One statement,
    bounded as `newest_clocks`."""
    wanted = sorted(set(orgs))
    if not wanted:
        return {}
    rows = await (ch or _default_client()).query_all(
        _newest_sql(
            "kind = 'contract' AND org IN {orgs:Array(String)} AND namespace = home_namespace"
        ),
        params={"orgs": wanted, "limit": STATS_SOURCES_READ_MAX * len(wanted)},
    )
    return _clocked(rows)


async def advised_at(
    orgs: Sequence[str], *, ch: _CHClient | None = None
) -> dict[tuple[str, str, str], datetime]:
    """{(org, namespace, source id): when its newest advice generation was computed} of
    every source of `orgs` advised within the table's TTL. The key's columns alone: no
    body is read."""
    wanted = sorted(set(orgs))
    if not wanted:
        return {}
    rows = await (ch or _default_client()).query_all(
        "SELECT org, namespace, source_id, max(computed_at) AS computed_at"
        f" FROM {TABLE_STATS} WHERE kind = 'advice' AND org IN {{orgs:Array(String)}}"
        " AND namespace = home_namespace GROUP BY org, namespace, source_id"
        " LIMIT {limit:UInt64}",
        params={"orgs": wanted, "limit": STATS_SOURCES_READ_MAX * len(wanted)},
    )
    return {
        (str(r["org"]), str(r["namespace"]), str(r["source_id"])): r["computed_at"] for r in rows
    }


async def cards_with_examples(*, ch: _CHClient | None = None) -> dict[tuple[str, str, str], str]:
    """{(org, namespace, source id): stored examples} of every source card of the
    deployment that holds examples, at most CARDS_FLEET_READ: the cards the catalogue
    leg's probe lane runs. FINAL before the filter, so a card whose examples were cleared
    is none."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT org, namespace, source_id, examples FROM {TABLE_CARDS} FINAL"
        " WHERE source_id != '' AND examples != '[]'"
        " ORDER BY org, namespace, card_key LIMIT {limit:UInt32}",
        params={"limit": CARDS_FLEET_READ},
    )
    return {
        (str(r["org"]), str(r["namespace"]), str(r["source_id"])): str(r["examples"]) for r in rows
    }


FIELDS_READ_MAX = 1_000  # not a setting: distinct tag prefixes one read of a source's copies takes


async def copy_fields(
    org: str, namespace: str, *, tag: str, actor: str, ch: _CHClient | None = None
) -> list[str]:
    """The distinct prefixes of the tags on the live copies of `namespace` that carry the
    ownership `tag` and that `actor` wrote, at most FIELDS_READ_MAX + 1, so the caller
    tells a read the bound cut. FINAL: the prefixes of the newest versions, not of one a
    later write replaced. The fields are kept once per source and served to each reader
    of its namespace, so a copy a removal may hide from one of them gives none, as
    `pushed_sets` counts."""
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT splitByChar(':', t)[1] AS prefix FROM loom.documents FINAL"
        " ARRAY JOIN tags AS t"
        " WHERE org = {org:String} AND namespace = {ns:String} AND superseded_at IS NULL"
        " AND has(tags, {tag:String}) AND actor = {actor:String} AND position(t, ':') > 1"
        " AND empty(reach_removed)"
        " LIMIT {n:UInt32}",
        params={"org": org, "ns": namespace, "tag": tag, "actor": actor, "n": FIELDS_READ_MAX + 1},
    )
    return [str(r["prefix"]) for r in rows]


# Whether a contract row's body says a qualification run lost a word: `requalify` set.
REQUALIFY_SET_SQL = "JSONExtractRaw(body, 'requalify') NOT IN ('', 'null')"
# The reasons a source breaks its contract, each read by one arm of `contract_incidents`.
CONTRACT_REASONS = ("deletion_lag", "card_probe_failing", "requalify_failed")


async def contract_incidents(
    org: str,
    *,
    scope: str,
    scope_params: Mapping[str, Any],
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Every source of the org, newest first, that breaks its contract now, each once a
    reason ({namespace, source_id, source_name, reason, detail, computed_at}), at most
    STATS_SOURCES_READ_MAX in all: `deletion_lag`, a source shown to every reader of its
    namespace whose newest clocks row says it raises the deletion incident by now (its
    `deletion_incident_at`, judged at read), the deletion bound in seconds the detail; and
    `card_probe_failing`, a source whose newest probe row flags its card, that row's body
    the detail; and `requalify_failed`, a worker source whose newest contract row says a
    qualification run lost a word, the words the detail, comma-separated. `scope` is a
    WHERE fragment on `namespace` with its `scope_params`
    (`collection_clause`), Loom's text, never a caller's. Whether each source is still
    active is the caller's to read, which cuts the rows to its own bound once the
    inactive ones are left out."""
    where = f"org = {{org:String}} AND namespace = home_namespace AND {not_reserved_sql()}{scope}"
    clocks = _newest_where(f"kind = 'clocks' AND {where}")
    probes = _newest_where(f"kind = 'probe' AND {where}")
    contracts = _newest_where(f"kind = 'contract' AND {where}")
    rows = await (ch or _default_client()).query_all(
        "SELECT namespace, source_id, source_name, reason, detail, computed_at FROM ("
        "SELECT namespace, source_id, source_name, 'deletion_lag' AS reason,"
        " toString(JSONExtractUInt(body, 'clocks', 'deletion', 'bound_s')) AS detail,"
        f" computed_at FROM {TABLE_STATS} WHERE {clocks}"
        " AND parseDateTime64BestEffortOrNull("
        "JSONExtractString(body, 'deletion_incident_at'), 3, 'UTC') <= now64(3)"
        " UNION ALL "
        "SELECT namespace, source_id, source_name, 'card_probe_failing' AS reason,"
        f" body AS detail, computed_at FROM {TABLE_STATS} WHERE {probes}"
        " AND JSONExtractBool(body, 'failing')"
        " UNION ALL "
        "SELECT namespace, source_id, source_name, 'requalify_failed' AS reason,"
        " arrayStringConcat(JSONExtract(body, 'requalify', 'words', 'Array(String)'), ', ')"
        f" AS detail, computed_at FROM {TABLE_STATS} WHERE {contracts}"
        f" AND {REQUALIFY_SET_SQL})"
        " ORDER BY computed_at DESC, namespace, source_name, reason"
        " LIMIT 1 BY namespace, source_id, reason LIMIT {n:UInt32}",
        params={**scope_params, "org": org, "n": STATS_SOURCES_READ_MAX},
    )
    return [dict(r) for r in rows]


# ---- the spend of a source: the ledger rows its turns (worker rows, a mirror's among them)
# and its own operations (`knowledge.source.*`, such as its worker's puts) book to it
# (`args['source_id']`)

# Read first, on the narrow columns, so the args map is decoded for those rows alone.
_BOOKED_SQL = (
    "(kind = 'worker' OR startsWith(operation, 'knowledge.source.')) AND upstream_cost_usd > 0"
)
# A row's embedding share: its embedding models' entries of `cost_by_model`; a row with no
# entry (no model call, or a build that did not write them) is embedding when it made no
# model call. The rest of a row's spend is its model calls', which extraction makes.
_EMBEDDING_USD_SQL = (
    "if(empty(cost_by_model), if(llm_calls = 0, toFloat64(upstream_cost_usd), 0),"
    " arraySum(e -> if(tupleElement(e, 'kind') = 'embedding',"
    " toFloat64(tupleElement(e, 'cost')), 0), cost_by_model))"
)
# Spend in dollars of each source: (embedding, extraction).
SourceCosts = dict[str, tuple[float, float]]


async def _costs(
    table: str,
    scope: str,
    params: Mapping[str, Any],
    source_ids: Sequence[str],
    ch: _CHClient | None,
    days: int = COST_WINDOW_DAYS,
    per_item: Sequence[str] = (),
    item_work: Sequence[str] = (),
) -> SourceCosts:
    wanted = sorted(set(source_ids))
    if not wanted:
        return {}
    bound: dict[str, Any] = {**params, "days": days, "ids": wanted, "n": len(wanted)}
    left_out = ""
    if per_item and item_work:
        left_out = (
            " AND NOT (operation IN {item_work:Array(String)}"
            " AND args['source_id'] IN {per_item:Array(String)})"
        )
        bound |= {"item_work": sorted(set(item_work)), "per_item": sorted(set(per_item))}
    rows = await (ch or _default_client()).query_all(
        "SELECT args['source_id'] AS source_id,"
        f" sum({_EMBEDDING_USD_SQL}) AS embedding_usd,"
        " greatest(sum(toFloat64(upstream_cost_usd)) - embedding_usd, 0) AS extraction_usd"
        f" FROM {table} PREWHERE {_BOOKED_SQL}"
        f" WHERE org = {{org:String}} AND {scope}"
        " AND ts >= now64(3) - toIntervalDay({days:UInt16})"
        f" AND args['source_id'] IN {{ids:Array(String)}}{left_out}"
        " GROUP BY source_id LIMIT {n:UInt32}",
        params=bound,
    )
    return {
        str(r["source_id"]): (float(r["embedding_usd"]), float(r["extraction_usd"])) for r in rows
    }


async def source_costs(
    org: str,
    namespace: str,
    source_ids: Sequence[str],
    *,
    days: int = COST_WINDOW_DAYS,
    per_item: Sequence[str] = (),
    item_work: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> SourceCosts:
    """{source id: (embedding, extraction) dollars} of `source_ids` over the last `days`,
    from the rows of `namespace`, the sources' own; a source with no spend is absent. A
    mirrored source's mirror rows are no card's, nor are the rows of the operations
    `item_work` (a source's work on its items) booked to one of `per_item`, whose work
    reads copies that only some readers may read. The ledger's sort key
    `(org, namespace, agent, ts)` holds no source, so the read scans up to every row of the
    namespace in the window's monthly partitions, narrow columns first: its cost follows the
    namespace's traffic, not the number of sources asked for."""
    return await _costs(
        "loom.agent_events",
        "namespace = {ns:String}",
        {"org": org, "ns": namespace},
        source_ids,
        ch,
        days,
        per_item,
        item_work,
    )


TABLE_INDEX = "loom.knowledge_catalog_index"
INDEX_MIGRATION = 330  # the migration that creates the catalogue index
INDEX_READ_MAX = 100_000  # not a setting: index rows of one namespace one read returns
INDEXED_NAMESPACES_MAX = 100_000  # not a setting: namespaces one read of the indexed ones returns


class IndexRow(TypedDict):
    """One row of the catalogue index: a card's line and its vector, or a tombstone
    (`removed`, no line and no vector) of a card no longer indexed."""

    org: str
    namespace: str
    card_type: str
    card_key: str
    name: str
    agent: str
    user_id: str
    session_id: str
    source_id: str
    item_key: str
    line: str
    line_sha256: str
    model: str
    embedding: list[float]
    removed: bool
    written_at: datetime


# Every column an index row is written with; the version is the column's DEFAULT.
INDEX_COLUMNS = tuple(IndexRow.__annotations__)


def index_row(
    org: str,
    namespace: str,
    *,
    card_type: str,
    card_key: str,
    name: str,
    source_id: str = "",
    item_key: str = "",
    line: str = "",
    model: str = "",
    embedding: Sequence[float] = (),
    removed: bool = False,
) -> IndexRow:
    """The one row builder of the index table. The identity tuple's last three are '-':
    a line built from a source's configuration is no one's."""
    return {
        "org": org,
        "namespace": namespace,
        "card_type": card_type,
        "card_key": card_key,
        "name": name,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "source_id": source_id,
        "item_key": item_key,
        "line": line,
        "line_sha256": sha256_text(line) if line else "",
        "model": model,
        "embedding": list(embedding),
        "removed": removed,
        "written_at": utc_now(),
    }


def index_marker(org: str, namespace: str, *, at: datetime, complete: bool) -> IndexRow:
    """The namespace's marker row as a refresh writes it: written at `at`, the time the
    refresh started, and named INDEX_INCOMPLETE unless the refresh is `complete`. A marker
    row stands for no card and has no card name, so its `name` holds the refresh's state."""
    row = index_row(
        org,
        namespace,
        card_type=INDEX_MARKER_TYPE,
        card_key="",
        name="" if complete else INDEX_INCOMPLETE,
        removed=True,
    )
    row["written_at"] = at
    return row


@dataclass(frozen=True, slots=True)
class IndexMarker:
    """A namespace's marker as the index lane reads it: when its last refresh started, and
    whether that refresh finished."""

    at: datetime
    complete: bool


@dataclass(frozen=True, slots=True)
class IndexEntry:
    """What a refresh reads of a stored index row: no line text and no vector."""

    card_type: str
    card_key: str
    name: str
    source_id: str
    item_key: str
    line_sha256: str
    model: str
    dim: int
    removed: bool
    written_at: datetime


async def read_index(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> tuple[dict[tuple[str, str], IndexEntry], bool]:
    """{(card_type, card_key): its newest row} of the namespace's index, tombstones
    included, at most INDEX_READ_MAX rows, and whether it holds the namespace's marker
    row, which the map leaves out: no reader takes the marker as a card. A card's width
    is read from the size subcolumn, not the vector."""
    rows = await (ch or _default_client()).query_all(
        "SELECT card_type, card_key, name, source_id, item_key, line_sha256, model,"
        f" embedding.size0 AS dim, removed, written_at FROM {TABLE_INDEX} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} LIMIT {n:UInt32}",
        params={"org": org, "ns": namespace, "n": INDEX_READ_MAX},
    )
    entries = {
        (str(r["card_type"]), str(r["card_key"])): IndexEntry(
            card_type=str(r["card_type"]),
            card_key=str(r["card_key"]),
            name=str(r["name"]),
            source_id=str(r["source_id"]),
            item_key=str(r["item_key"]),
            line_sha256=str(r["line_sha256"]),
            model=str(r["model"]),
            dim=int(r["dim"]),
            removed=bool(r["removed"]),
            written_at=as_aware_utc(r["written_at"]),
        )
        for r in rows
    }
    return entries, entries.pop((INDEX_MARKER_TYPE, ""), None) is not None


async def live_lines(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """{namespace: its live lines} of those of `namespaces` that hold one, read on the
    table's key prefix: a tombstone and the marker are no live line."""
    if not namespaces:
        return {}
    names = sorted(set(namespaces))
    rows = await (ch or _default_client()).query_all(
        f"SELECT namespace, count() AS lines FROM {TABLE_INDEX} FINAL"
        " WHERE org = {org:String} AND namespace IN {ns:Array(String)} AND NOT removed"
        " GROUP BY namespace LIMIT {n:UInt32}",
        params={"org": org, "ns": names, "n": len(names)},
    )
    return {str(r["namespace"]): int(r["lines"]) for r in rows}


async def indexed_namespaces(*, ch: _CHClient | None = None) -> dict[tuple[str, str], IndexMarker]:
    """{(org, namespace): its marker} of every namespace the index holds a marker row of,
    at most INDEXED_NAMESPACES_MAX: those a refresh still has to purge once their sources
    went. Each marker is its row's newest version. The read takes the card type of every
    row, and its other columns of every granule that holds a marker row, since the key
    starts with the org and namespace. Every refresh that leaves a row writes the marker,
    so a namespace with rows and no marker is one whose marker write failed, found again
    through its sources."""
    rows = await (ch or _default_client()).query_all(
        "SELECT org, namespace, argMax(written_at, version) AS at,"
        f" argMax(name, version) AS state FROM {TABLE_INDEX}"
        " WHERE card_type = {marker:String} GROUP BY org, namespace LIMIT {n:UInt32}",
        params={"marker": INDEX_MARKER_TYPE, "n": INDEXED_NAMESPACES_MAX},
    )
    return {
        (str(r["org"]), str(r["namespace"])): IndexMarker(
            at=as_aware_utc(r["at"]), complete=str(r["state"]) != INDEX_INCOMPLETE
        )
        for r in rows
    }


async def write_index(rows: Sequence[IndexRow], *, ch: _CHClient | None = None) -> None:
    """Rows built by `index_row`. The caller holds the namespace's index lease."""
    if rows:
        await (ch or _default_client()).insert(TABLE_INDEX, [dict(r) for r in rows])


async def vectors_by_line(
    org: str,
    namespace: str,
    *,
    model: str,
    dim: int,
    shas: Sequence[str],
    ch: _CHClient | None = None,
) -> dict[str, list[float]]:
    """{line sha256: a stored vector} of the namespace's lines among `shas` that `model`
    embedded at `dim`: the same text needs no second embed. No FINAL: any version of a
    line holds the vector of its text."""
    rows = await query_all_sliced(
        ch or _default_client(),
        "SELECT line_sha256, any(embedding) AS vector FROM "
        f"{TABLE_INDEX} WHERE org = {{org:String}} AND namespace = {{ns:String}}"
        " AND model = {model:String} AND line_sha256 IN {shas:Array(String)}"
        " AND length(embedding) = {dim:UInt32} GROUP BY line_sha256 LIMIT {n:UInt32}",
        {
            "org": org,
            "ns": namespace,
            "model": model,
            "dim": dim,
            "shas": sorted(set(shas)),
            "n": len(set(shas)),
        },
        "shas",
    )
    return {str(r["line_sha256"]): list(r["vector"]) for r in rows}


# The columns the section ranks, of every candidate row.
_CANDIDATE = "namespace, card_type, card_key, name, source_id, item_key"
# A line named exactly: the whole query is its name or key, or one of the query's words is
# a source card's. An item's name, such as a channel's, is often a plain word ("general"),
# so a word of a longer query names no item.
_EXACT = (
    "(lowerUTF8(name) = {whole:String} OR lowerUTF8(card_key) = {whole:String}"
    " OR (card_type = 'source' AND (lowerUTF8(name) IN {words:Array(String)}"
    " OR lowerUTF8(card_key) IN {words:Array(String)})))"
)
_LEXICAL = "arrayCount(t -> positionCaseInsensitiveUTF8(line, t) > 0, {terms:Array(String)})"
# A search narrowed to the lines of some sources: a source's own line and its items' carry
# its id.
_SOURCES = " AND source_id IN {sources:Array(String)}"


def _source_params(sources: Sequence[str] | None) -> dict[str, Any]:
    return {} if sources is None else {"sources": list(sources)}


async def search_index(
    org: str,
    namespaces: Sequence[str],
    query_vector: Sequence[float],
    *,
    whole: str,
    words: Sequence[str],
    terms: Sequence[str],
    model: str,
    floor: float,
    cap: int,
    sources: Sequence[str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The candidates of a query whose vector is known, at most `cap`: each live line
    named exactly (by the `whole` query, or a source's card by one of its `words`,
    whatever model embedded it), or that `model` embedded with a cosine similarity of at
    least `floor` to `query_vector`; with `sources`, only the lines of those source ids.
    Each with `similarity` (0 for a line of another model or width), `lexical` (how many
    of `terms` it holds) and `exact`. FINAL and `NOT removed` together, so a tombstone
    hides its card. The `floor` and `exact` filters sit in an outer query, so no filter
    reads an alias its own SELECT defines (`tests/unit/test_sql_alias_shadow.py`)."""
    dim = len(query_vector)
    return await (ch or _default_client()).query_all(
        f"SELECT {_CANDIDATE}, similarity, lexical, exact FROM (SELECT {_CANDIDATE},"
        " if(model = {model:String} AND length(embedding) = {dim:UInt32},"
        " 1 - cosineDistance(arrayResize(embedding, {dim:UInt32}), {q:Array(Float32)}), 0)"
        f" AS similarity, {_LEXICAL} AS lexical, {_EXACT} AS exact"
        f" FROM {TABLE_INDEX} FINAL"
        " WHERE org = {org:String} AND namespace IN {ns:Array(String)} AND NOT removed"
        f"{_SOURCES if sources is not None else ''}"
        ") WHERE exact OR similarity >= {floor:Float64}"
        " ORDER BY exact DESC, similarity DESC, lexical DESC, namespace, card_type, card_key"
        " LIMIT {cap:UInt32}",
        params={
            "org": org,
            "ns": sorted(set(namespaces)),
            "q": query_vector,
            "dim": dim,
            "model": model,
            "whole": whole,
            "words": list(words),
            "terms": list(terms),
            "floor": floor,
            "cap": cap,
        }
        | _source_params(sources),
    )


async def search_exact(
    org: str,
    namespaces: Sequence[str],
    *,
    whole: str,
    words: Sequence[str],
    terms: Sequence[str],
    cap: int,
    sources: Sequence[str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The live lines named exactly (as `search_index` names them), at most `cap`, for a
    query whose vector could not be had: no vector is bound and none is compared. With
    `sources`, only the lines of those source ids."""
    return await (ch or _default_client()).query_all(
        f"SELECT {_CANDIDATE}, {_LEXICAL} AS lexical FROM {TABLE_INDEX} FINAL"
        " WHERE org = {org:String} AND namespace IN {ns:Array(String)} AND NOT removed"
        f"{_SOURCES if sources is not None else ''} AND {_EXACT}"
        " ORDER BY lexical DESC, namespace, card_type, card_key LIMIT {cap:UInt32}",
        params={
            "org": org,
            "ns": sorted(set(namespaces)),
            "whole": whole,
            "words": list(words),
            "terms": list(terms),
            "cap": cap,
        }
        | _source_params(sources),
    )


async def purge_index_tombstones(
    org: str,
    namespace: str,
    keys: Sequence[tuple[str, str]],
    *,
    cutoff: datetime,
    ch: _CHClient | None = None,
) -> None:
    """Every version of the tombstoned `keys` written before `cutoff`. A line written
    for one of them since is at or after the cutoff and stays. The caller runs it under
    the `knowledge.catalog_index_purge` path (`governance_journal.not_journalled`)."""
    if keys:
        await (ch or _default_client()).execute(
            f"DELETE FROM {TABLE_INDEX} WHERE org = {{org:String}} AND namespace = {{ns:String}}"
            " AND (card_type, card_key) IN {keys:Array(Tuple(String, String))}"
            " AND written_at < {cutoff:DateTime64(3, 'UTC')}",
            params={"org": org, "ns": namespace, "keys": list(keys), "cutoff": cutoff},
        )
